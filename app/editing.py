from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openai import OpenAI

# DeepSeek-R1 and other reasoning models emit a chain-of-thought block. Recent Ollama
# returns it in a separate `reasoning` field (content stays clean), but older builds and
# some models inline it as <think>…</think>. Strip it so it never leaks into a chapter.
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

# qwen2.5 is a Chinese model; on some chunks it renders the romanised Hán-Việt input back
# into the original Chinese hanzi instead of translating to Vietnamese. The source is already
# romanised (no hanzi), so ANY CJK in the output means the model drifted — detect and re-roll.
_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")

# Attempts per chunk. The Chinese-drift above is stochastic, so we re-roll (with rising
# temperature, below) until the output is clean Vietnamese. Tune with NOVEL_EDIT_ATTEMPTS.
_CHUNK_ATTEMPTS = max(2, int(os.environ.get("NOVEL_EDIT_ATTEMPTS", "4")))

# Long chapters can exceed a local model's context window and come back truncated. We
# translate/edit in paragraph-aligned chunks under this budget, then rejoin. Tune with
# NOVEL_EDIT_CHUNK_CHARS (characters, not tokens; ~6000 chars ≈ 2–4k tokens).
CHUNK_CHARS = max(1000, int(os.environ.get("NOVEL_EDIT_CHUNK_CHARS", "6000")))

# Chunks are independent, so we edit them in parallel. The ceiling should match how many
# requests the backend can serve at once (Ollama: the OLLAMA_NUM_PARALLEL it was started
# with) — going higher just queues and can trigger timeouts. Tune with NOVEL_EDIT_WORKERS.
MAX_WORKERS = max(1, int(os.environ.get("NOVEL_EDIT_WORKERS", "4")))

DEFAULT_LOCAL_MODEL = "hy-mt3-7b"

# Token điều khiển giả (<|eos|>…) nằm trong truyện làm Hy-MT dừng sớm và mất phần sau.
_CONTROL_TOKEN_RE = re.compile(r"<\|[^|<>\n]{1,40}\|>")

# Hy-MT chạy với num_ctx 4096: prompt + bản dịch của một đoạn phải nằm gọn trong đó.
MT_CHUNK_CJK = 1100
MT_CHUNK_VI = 3000
MT_WORKERS = 2  # = OLLAMA_NUM_PARALLEL
# Gửi tường minh: cổng /v1 của Ollama đặt temperature/top_p = 1.0 khi thiếu, đè lên Modelfile.
MT_SAMPLING = {"temperature": 0.7, "top_p": 0.6, "max_tokens": 2800}
_LANG_ZH = {"vietnamese": "越南语", "vi": "越南语", "tiếng việt": "越南语", "english": "英语", "en": "英语"}

# Glossary of fixed term replacements + prompt hints. Lives at the project root by default;
# edit it and re-run an edit to apply (no restart needed). Override with NOVEL_GLOSSARY_PATH.
_GLOSSARY_PATH = os.environ.get(
    "NOVEL_GLOSSARY_PATH", str(Path(__file__).resolve().parent.parent / "glossary.json")
)

SYSTEM_PROMPT = (
    "Bạn là dịch giả kiêm biên tập truyện mạng chuyên nghiệp. Viết {lang} tự nhiên như người bản xứ, mượt và dễ đọc.\n"
    "NHIỆM VỤ:\n"
    "- Nguồn là tiếng Trung hoặc tiếng Anh: dịch chính xác sang {lang}.\n"
    "- Nguồn là tiếng Việt Hán Việt thô (máy dịch): viết lại thành {lang} đúng ngữ pháp, đời thường, thoát ý.\n"
    "QUY TẮC:\n"
    "1. Giữ NGUYÊN mọi tình tiết, lời thoại, sắc thái và thứ tự câu/đoạn. KHÔNG tóm tắt, thêm, bớt hay giải thích.\n"
    "2. Giữ tên riêng (nhân vật, địa danh, môn phái, công pháp, chiêu thức) nhất quán; danh từ riêng được để Hán Việt.\n"
    "3. Nếu gặp từ Hán Việt TỐI NGHĨA, cổ ngữ, thành ngữ hay điển cố, hãy DỊCH THOÁT sang {lang} rõ nghĩa, dễ hiểu, "
    "đúng ý ngữ cảnh — tuyệt đối không bê nguyên chữ khó khiến người đọc không hiểu.\n"
    "4. Lời thoại tự nhiên, đúng giọng điệu và xưng hô của từng nhân vật.\n"
    "5. CHỈ xuất nội dung đã biên tập — không thêm tiêu đề, nhãn 'phần 1/2', ghi chú, lời mở đầu hay bình luận.\n"
    "{glossary}"
)


def _load_glossary() -> tuple[dict[str, str], str]:
    """Return (hard replacements, prompt-hint block). Reloaded each edit so changes to
    glossary.json take effect without restarting the server. Missing/invalid file -> empty.

    The hint block can carry three per-novel signals the small local model otherwise lacks,
    because it edits the romanised MT, not the Chinese source: `context` (a cast/setting sheet
    so it knows who/what the names are), `hints` (per-term guidance), and `examples` (before→
    after pairs — few-shot, which a 7B imitates far better than abstract rules)."""
    try:
        data = json.loads(Path(_GLOSSARY_PATH).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - glossary is optional; any error means "no glossary".
        return {}, ""
    replace = {str(k): str(v) for k, v in (data.get("replace") or {}).items() if str(k).strip()}
    parts: list[str] = []
    context = str(data.get("context") or "").strip()
    if context:
        parts.append("BỐI CẢNH TRUYỆN (dùng để hiểu đúng tên riêng & ngữ cảnh — KHÔNG chèn vào bản dịch):\n" + context)
    hints = data.get("hints") or {}
    if hints:
        lines = "\n".join(f"- {k}: {v}" for k, v in hints.items())
        parts.append("TỪ ĐIỂN tham khảo — ưu tiên dịch theo gợi ý sau:\n" + lines)
    examples = data.get("examples") or []
    ex_lines = []
    for item in examples:
        tho = str((item or {}).get("tho", "")).strip()
        thoat = str((item or {}).get("thoat", "")).strip()
        if tho and thoat:
            ex_lines.append(f"THÔ: {tho}\nTHOÁT: {thoat}")
    if ex_lines:
        parts.append("VÍ DỤ dịch thoát (học CÁCH xử lý: sửa calque, đảo trật tự, chọn đúng nghĩa — "
                     "KHÔNG sao chép nội dung ví dụ vào bản dịch):\n" + "\n\n".join(ex_lines))
    hint_block = ("\n" + "\n\n".join(parts)) if parts else ""
    return replace, hint_block


def apply_glossary(text: str) -> str:
    """Public helper: apply the glossary's hard replacements to any text (e.g. a title)."""
    replace, _ = _load_glossary()
    return _apply_replacements(text, replace)


def _apply_replacements(text: str, replace: dict[str, str]) -> str:
    """Deterministic find-replace on whole words (keeps the source's capitalisation)."""
    for src, dst in replace.items():
        pattern = re.compile(rf"(?<!\w){re.escape(src)}(?!\w)", re.IGNORECASE)

        def _sub(match: re.Match, dst=dst) -> str:
            found = match.group(0)
            return dst[:1].upper() + dst[1:] if found[:1].isupper() else dst

        text = pattern.sub(_sub, text)
    return text



_ROOT = Path(__file__).resolve().parent.parent
_API_CFG = _ROOT / "data" / "fpt_api.txt"  # 3 dòng: base_url, model, key (gitignored)


def read_api_config() -> dict:
    try:
        lines = [x.strip() for x in _API_CFG.read_text(encoding="utf-8").splitlines()]
    except OSError:
        lines = []
    lines += [""] * (3 - len(lines))
    return {"base_url": lines[0], "model": lines[1], "key": lines[2]}


def write_api_config(base_url: str, model: str, key: str | None) -> None:
    """key=None/'' giữ nguyên key cũ (giao diện không bao giờ nhận lại key)."""
    old = read_api_config()
    _API_CFG.parent.mkdir(parents=True, exist_ok=True)
    _API_CFG.write_text("\n".join([base_url.strip() or old["base_url"], model.strip() or old["model"],
                                   (key or "").strip() or old["key"]]) + "\n", encoding="utf-8")


def _book_terms(book_id: str) -> dict[str, str]:
    """Bảng tên riêng của riêng từng truyện: data/books/<id>/glossary.txt, mỗi dòng 'Gốc=Dịch'."""
    if not book_id:
        return {}
    try:
        txt = (_ROOT / "data" / "books" / book_id / "glossary.txt").read_text(encoding="utf-8")
    except OSError:
        return {}
    pairs = (line.split("=", 1) for line in txt.splitlines() if "=" in line)
    return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}


def _book_glossary(terms: dict[str, str], text: str) -> str:
    """Khối tên riêng cho system prompt: chỉ các tên có trong `text`, vì bảng có thể dài hàng trăm tên."""
    used = "\n".join(f"{k}={v}" for k, v in terms.items() if k in text)
    return f"\nTÊN RIÊNG & THUẬT NGỮ của truyện này — BẮT BUỘC dịch đúng như sau:\n{used}" if used else ""


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def is_mt_model(model: str) -> bool:
    return "hy-mt" in model.lower()


def mt_prompt(chunk: str, language: str, terms: dict[str, str]) -> str:
    """Prompt theo đúng mẫu của Hy-MT (không system prompt); chỉ gửi tên riêng có trong đoạn."""
    target = _LANG_ZH.get(language.strip().lower(), language)
    if not has_cjk(chunk):
        return (f"请将以下文本翻译为{target}。\n注意翻译的风格要严格符合"
                f"【流畅自然的现代{target}网络小说】\n\n{chunk}")
    used = "\n".join(f"{k} 翻译成 {v}" for k, v in terms.items() if k in chunk)
    head = f"参考下面的翻译：\n{used}\n\n" if used else ""
    return f"{head}将以下文本翻译为{target}，注意只需要输出翻译后的结果，不要额外解释：\n\n{chunk}"


def _resolve(provider: str, model: str) -> tuple[str, str, str]:
    if provider == "local":
        base_url = os.environ.get("LOCAL_AI_BASE_URL", "http://127.0.0.1:11434/v1")
        api_key = os.environ.get("LOCAL_AI_API_KEY", "local")
        model = model or os.environ.get("LOCAL_AI_MODEL", DEFAULT_LOCAL_MODEL)
    elif provider == "fpt":
        cfg = read_api_config()
        if not cfg["key"] or not cfg["base_url"]:
            raise ValueError("Chưa cấu hình API (địa chỉ + key). Vào ô 'Cấu hình API' để nhập.")
        base_url, api_key, model = cfg["base_url"], cfg["key"], cfg["model"] or model
    elif provider == "cloud":
        base_url = os.environ.get("CLOUD_AI_BASE_URL", "https://api.openai.com/v1")
        api_key = os.environ.get("OPENAI_API_KEY", "")
        model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        if not api_key:
            raise ValueError("Chưa có OPENAI_API_KEY để dùng AI cloud.")
    else:
        raise ValueError("AI provider phải là local hoặc cloud.")
    return base_url, api_key, model


def _chunk(text: str, limit: int) -> list[str]:
    """Split on blank lines, packing paragraphs up to `limit` chars so sentences stay intact."""
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        para = para.strip("\n")
        if not para:
            continue
        if len(para) > limit:
            # A single oversized paragraph: flush, then hard-split it on spaces near the limit.
            if current:
                chunks.append(current)
                current = ""
            while len(para) > limit:
                cut = para.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                chunks.append(para[:cut])
                para = para[cut:].lstrip()
            current = para
        elif current and len(current) + len(para) + 2 > limit:
            chunks.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current)
    return chunks or [text]


def _edit_chunk(client: OpenAI, model: str, system: str, chunk: str, user: str,
                index: int, total: int) -> str:
    mt = is_mt_model(model)
    messages = [{"role": "user", "content": user}]
    if not mt:
        messages.insert(0, {"role": "system", "content": system})
    last_error: Exception | None = None
    for attempt in range(_CHUNK_ATTEMPTS):
        try:
            sampling = MT_SAMPLING if mt else {
                # Escalate temperature per attempt to escape the "revert to Chinese" attractor;
                # a fixed low temp tends to drift the same way every retry.
                "temperature": 0.25 + 0.15 * attempt,
                "frequency_penalty": 0.3,  # discourage the token-repeat loop that aborts generation
            }
            result = client.chat.completions.create(model=model, messages=messages, **sampling)
            if mt:
                got = len([p for p in (result.choices[0].message.content or "").splitlines() if p.strip()])
                want = len(chunk.split("\n\n"))
                if want - got > max(1, want * 0.2):
                    raise ValueError(f"Bản dịch thiếu đoạn ({got}/{want}).")
            if result.choices[0].finish_reason == "length":
                raise ValueError("AI dừng giữa chừng vì hết giới hạn token.")
            out = _THINK_RE.sub("", result.choices[0].message.content or "").strip()
            cjk = len(_CJK_RE.findall(out))
            if cjk > 4:
                # Model echoed the source as Chinese hanzi instead of translating. Re-roll.
                raise ValueError(f"AI xuất {cjk} chữ Hán thay vì dịch sang tiếng Việt.")
            if len(out) < max(20, len(chunk) * 0.3):
                raise ValueError("AI trả về nội dung quá ngắn so với đầu vào (có thể bị cắt cụt).")
            return out
        except Exception as exc:  # noqa: BLE001 - retried a few times, then surfaced to the job
            last_error = exc
    raise ValueError(f"Biên tập thất bại ở phần {index + 1}/{total}: {last_error}")


def polish(text: str, title: str, provider: str = "local", model: str = "",
           target_language: str = "Vietnamese", book_id: str = "") -> str:
    base_url, api_key, model = _resolve(provider, model)
    # The OpenAI client is thread-safe (one underlying connection pool), so threads share it.
    client = OpenAI(base_url=base_url, api_key=api_key, timeout=180)
    replace, hint_block = _load_glossary()
    mt = is_mt_model(model)
    if mt:
        text = _CONTROL_TOKEN_RE.sub("", text)
        text = "\n\n".join(line.strip() for line in text.splitlines() if line.strip())
        chunks = _chunk(text, MT_CHUNK_CJK if has_cjk(text) else MT_CHUNK_VI)
    else:
        chunks = _chunk(text, CHUNK_CHARS)
    terms = _book_terms(book_id)
    total = len(chunks)

    def _run(index: int) -> str:
        chunk = chunks[index]
        if mt:
            return _edit_chunk(client, model, "", chunk, mt_prompt(chunk, target_language, terms), index, total)
        system = SYSTEM_PROMPT.format(lang=target_language, glossary=hint_block + _book_glossary(terms, chunk))
        # Deliberately NOT sending the title: smaller models re-emit it as a translated
        # heading despite the "no title" rule, duplicating the title run_edit prepends.
        # Frame the task as an explicit Hán-Việt→Vietnamese rewrite ending on "Bản tiếng Việt:".
        # Without this anchor qwen2.5 often "restores" some chunks to Chinese hanzi instead of
        # translating; the CJK guard in _edit_chunk then rejects and re-rolls as a safety net.
        part = f" (phần {index + 1}/{total} của chương)" if total > 1 else ""
        if has_cjk(chunk):  # nguồn tiếng Trung: dịch thẳng, bỏ watermark/quảng cáo của trang
            user = (
                f"Dịch đoạn truyện tiếng Trung sau sang tiếng Việt{part}: mượt, tự nhiên, giữ nguyên toàn bộ "
                f"tình tiết, lời thoại và thứ tự đoạn (mỗi đoạn gốc = một đoạn dịch, cách nhau một dòng trống). "
                f"Bỏ các dòng quảng cáo/watermark của trang web (tên trang, 'bản quyền', 'ghi nhớ tên miền'…). "
                f"Chỉ xuất bản dịch:\n\n{chunk}"
            )
            return _edit_chunk(client, model, system, chunk, user, index, total)
        user = (
            f"Đoạn truyện sau đang ở dạng Hán Việt thô do máy dịch{part}. "
            f"Hãy VIẾT LẠI thành tiếng Việt hiện đại, mượt và tự nhiên, giữ nguyên toàn bộ "
            f"tình tiết, lời thoại và thứ tự câu:\n\n{chunk}\n\nBản tiếng Việt:"
        )
        return _edit_chunk(client, model, system, chunk, user, index, total)

    if total == 1:
        return _apply_replacements(_run(0).strip(), replace)

    # Chunks are independent; edit them concurrently but keep the original order on rejoin.
    # map() yields results in submission order and re-raises the first chunk's exception.
    with ThreadPoolExecutor(max_workers=min(MT_WORKERS if mt else MAX_WORKERS, total)) as pool:
        outputs = list(pool.map(_run, range(total)))
    return _apply_replacements("\n\n".join(outputs).strip(), replace)


def translate_title(title: str, provider: str, model: str, book_id: str = "") -> str:
    """Tiêu đề chương tiếng Trung -> 'Chương N: Tên' tiếng Việt. Không có chữ Hán thì giữ nguyên."""
    if not has_cjk(title):
        return title
    base_url, api_key, model = _resolve(provider, model)
    client = OpenAI(base_url=base_url, api_key=api_key, timeout=120)
    terms = _book_terms(book_id)
    system = ("Dịch tiêu đề chương truyện mạng sang tiếng Việt, dạng 'Chương N: Tên chương' (N là số chương, "
              "viết số Ả Rập). Chỉ xuất tiêu đề, không giải thích." + _book_glossary(terms, title))
    if is_mt_model(model):
        request = {**MT_SAMPLING, "messages": [{"role": "user", "content": mt_prompt(title, "Vietnamese", terms)}]}
    else:
        request = {"temperature": 0.2,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": title}]}
    for _ in range(3):
        out = _THINK_RE.sub("", client.chat.completions.create(
            model=model, **request,
        ).choices[0].message.content or "").strip().splitlines()[0:1]
        out = (out[0] if out else "").strip().strip('"')
        if out and not has_cjk(out):
            return out
    return title
