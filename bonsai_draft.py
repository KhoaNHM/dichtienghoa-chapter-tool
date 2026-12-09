# -*- coding: utf-8 -*-
"""Dịch nháp 吞天妖帝 bằng Qwen4-35B-A3B (UD-IQ2_XXS) chạy local qua llama.cpp (Vulkan/AMD).

Dùng khi Groq hết token. Claude biên tập bản nháp rồi mới ghi vào truyen_VI_ThonThienYeuDe/.

Ratchet (mỗi chương làm prompt tốt hơn):
  - bonsai_terms.json : bảng tên riêng CN->VI; chỉ đưa vào prompt mục có trong đoạn đang dịch.
  - bonsai_rules.md   : quy tắc rút từ lỗi đã gặp (dòng "- ...").
  Sau khi biên tập một chương: thêm tên mới vào terms, thêm lỗi lặp lại vào rules.

Cách dùng:
  python bonsai_draft.py 1272              # dịch cả chương -> data/drafts/1272_bonsai.txt
  python bonsai_draft.py 1272 --chars 1500 # chỉ dịch 1500 ký tự đầu (thử prompt)
  python bonsai_draft.py 1272 --sys zh     # system prompt tiếng Trung (mặc định vi; A/B ch.1271: vi tốt hơn)
Server: tự khởi động C:/llamacpp/llama-server.exe nếu cổng 8090 chưa chạy.
"""
import argparse, json, os, re, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CN_DIR = ROOT / "truyen_CN_ThonThienYeuDe"
OUT_DIR = ROOT / "data" / "drafts"
TERMS = ROOT / "bonsai_terms.json"
RULES = ROOT / "bonsai_rules.md"
SERVER_EXE = os.environ.get("BONSAI_SERVER", "C:/llamacpp/llama-server.exe")
MODEL = os.environ.get("BONSAI_MODEL", "C:/llamacpp/models/Qwen4-35B-A3B-UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf")
PORT = 8090
URL = f"http://127.0.0.1:{PORT}"
CHUNK = 650          # ký tự CN mỗi lần gọi (ctx 8192)
ATTEMPTS = 1         # dịch lại tốn ~7x thời gian mà không hết chữ Hán -> dùng hanviet_fallback
HV_MAP = ROOT / "data" / "hanviet" / "hanviet_map.json"
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
AD = re.compile(r"手打中|內容不完整|退出閱讀模式|番茄|加更|催更|禮物|月票|推薦票")

SYS_ZH = ("你是专业的中译越小说翻译（仙侠/玄幻）。把用户给的中文逐段翻译成流畅自然的越南语。\n"
          "专有名词、境界、功法、法宝用汉越音（Hán-Việt）并首字母大写，保留修仙汉越词，不要意译成纯越南语。\n"
          "固定译名（必须照用）：\n{terms}\n规则：\n{rules}")
SYS_VI = ("Bạn là dịch giả truyện tiên hiệp Trung -> Việt. Dịch từng đoạn sang tiếng Việt mượt, "
          "giữ Hán-Việt cho tên riêng, cảnh giới, công pháp, pháp bảo.\n"
          "Tên cố định (bắt buộc dùng):\n{terms}\nQuy tắc:\n{rules}")


def server_up():
    try:
        return json.load(urllib.request.urlopen(URL + "/health", timeout=3)).get("status") == "ok"
    except Exception:
        return False


def ensure_server():
    if server_up():
        return
    log = open(OUT_DIR / "server.log", "w", encoding="utf-8")
    subprocess.Popen([SERVER_EXE, "-m", MODEL, "-c", "8192", "-np", "1", "-fa", "on", "--port", str(PORT),
                      # card 8GB + RAM 16GB: 24 lớp MoE trên CPU (<=20 tràn VRAM, chậm hẳn), bảng engram đọc từ SSD
                      "-ngl", "99", "-ncmoe", "24", "--load-mode", "mmap", "--lazy-mode", "on",
                      "-ot", "per_layer_token_embd=CPU"],
                     stdout=log, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(120):
        time.sleep(3)
        if server_up():
            return
    sys.exit("llama-server không lên được; xem data/drafts/server.log")


def load_terms():
    return json.loads(TERMS.read_text(encoding="utf-8"))["terms"]


def load_rules():
    return "\n".join(l for l in RULES.read_text(encoding="utf-8").splitlines() if l.startswith("- "))


def terms_for(text, terms):
    hits = [k for k in sorted(terms, key=len, reverse=True) if k in text]
    return "\n".join(f"{k} = {terms[k]}" for k in hits) or "(không có)"


def chunks(paras):
    out, buf, n = [], [], 0
    for p in paras:
        if n + len(p) > CHUNK and buf:
            out.append(buf); buf, n = [], 0
        buf.append(p); n += len(p)
    if buf:
        out.append(buf)
    return out


def call(system, user, temp):
    body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": 2500, "temperature": temp, "top_p": 0.8, "top_k": 20, "min_p": 0,
            "presence_penalty": 1.0, "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(URL + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=1800))
    return THINK.sub("", r["choices"][0]["message"]["content"]).strip(), r.get("timings", {})


def translate(block, terms, rules, sysfmt):
    src = "\n\n".join(block)
    system = sysfmt.format(terms=terms_for(src, terms), rules=rules)
    best, toks, secs = None, 0, 0.0
    for i in range(ATTEMPTS):
        user = src if i == 0 else (src + "\n\n（注意：上次译文残留了汉字：" + "、".join(sorted(set(CJK.findall(best[0]))))[:200]
                                   + "。这次全部译成越南语，不要留任何汉字。）")
        out, tm = call(system, user, 0.7 if i == 0 else 0.3)
        toks += tm.get("predicted_n", 0); secs += tm.get("predicted_ms", 0) / 1000
        n = len(CJK.findall(out))
        if best is None or n < best[1]:
            best = (out, n)
        if n == 0:
            break
    return best[0], best[1], toks, secs


def hanviet_fallback(text, hv):
    """Chữ Hán còn sót -> âm Hán-Việt trong ngoặc ⟦…⟧ để Claude dễ thấy và sửa khi biên tập."""
    run = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
    return run.sub(lambda m: "⟦" + " ".join(hv.get(c, c) for c in m.group()) + "⟧", text)


def save_progress(**kw):
    """Cho trang /admin#/llm; lỗi ghi file không được làm hỏng bản dịch."""
    try:
        (OUT_DIR / "progress.json").write_text(json.dumps({**kw, "updated": time.time()}), encoding="utf-8")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("chapter", type=int)
    ap.add_argument("--chars", type=int, default=0, help="chỉ dịch N ký tự đầu (thử)")
    ap.add_argument("--sys", choices=["zh", "vi"], default="vi")
    ap.add_argument("--tag", default="", help="hậu tố tên file output")
    a = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    src = next(CN_DIR.glob(f"{a.chapter:04d}_*.txt"), None)
    if not src:
        sys.exit(f"không có file CN chương {a.chapter}")
    text = src.read_text(encoding="utf-8")
    if a.chars:
        text = text[:a.chars]
    paras = []
    for p in (p.strip() for p in text.splitlines()):
        if not p or AD.search(p):
            continue
        # nguồn hay ngắt dòng giữa câu ("…，讓" / "兩人…") -> nối lại
        if len(paras) > 1 and not re.search(r"[。！？…”」』）\.!?~—]$", paras[-1]):
            paras[-1] += p
        else:
            paras.append(p)
    ensure_server()
    terms, rules = load_terms(), load_rules()
    sysfmt = SYS_ZH if a.sys == "zh" else SYS_VI

    t0, outs, left, toks, secs = time.time(), [], 0, 0, 0.0
    blocks = chunks(paras)
    for i, b in enumerate(blocks, 1):
        save_progress(chapter=a.chapter, chunk=i, chunks=len(blocks), started=t0, done=False)
        out, n, tk, sc = translate(b, terms, rules, sysfmt)
        outs.append(out); left += n; toks += tk; secs += sc
        print(f"chunk {i}/{len(blocks)} cjk={n}", flush=True)

    hv = json.loads(HV_MAP.read_text(encoding="utf-8")) if HV_MAP.exists() else {}
    draft = hanviet_fallback("\n\n".join(outs), hv)
    name = f"{a.chapter:04d}_bonsai{a.tag}.txt"
    (OUT_DIR / name).write_text(draft + "\n", encoding="utf-8")
    if not a.chars:  # file song ngữ CN/VI đánh số đoạn để biên tập
        import bientap
        bientap.pair(a.chapter, a.tag)
    vi_paras = [p for p in draft.splitlines() if p.strip()]
    stat = (f"{name}: {len(blocks)} chunk, CN {len(paras)} đoạn / VI {len(vi_paras)} đoạn, "
            f"chữ Hán sót {left}, {toks} tok, {toks / max(secs, 1e-9):.1f} tok/s, tổng {time.time() - t0:.0f}s")
    with open(OUT_DIR / "bonsai_runs.log", "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M ") + f"sys={a.sys} " + stat + "\n")
    save_progress(chapter=a.chapter, chunk=len(blocks), chunks=len(blocks), started=t0, done=True)
    print("done", left, round(time.time() - t0))


if __name__ == "__main__":
    main()
