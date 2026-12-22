# -*- coding: utf-8 -*-
"""Phase 2 of the zh->vi pivot: translate every cached Chinese chapter (raw_cn/) of book 2892
DIRECTLY from Chinese to Vietnamese with the local model (Hy-MT3), write to edited/<base>, mark edit_status='saved'
so the reader shows it. Resumable via a done-list. Overwrites old Hán-Việt edits.

Tuning found empirically:
- Ollama context here is 4096 tokens -> COMPACT prompt + SMALL chunks (~600 Chinese chars),
  num_predict capped, via the NATIVE /api/chat (OpenAI-compat ignores these options).
- qwen2.5 is a Chinese model: a CHINESE system prompt makes it actually TRANSLATE; a Vietnamese
  prompt makes it echo the source hanzi. A compact name map fixes wrong Hán-Việt readings."""
import json, os, re, sys, time, sqlite3, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app.editing import DEFAULT_LOCAL_MODEL, _apply_replacements, _load_glossary, is_mt_model, mt_prompt

BID = "27e5c7166bb8476baa5f08a6fb0e7a40"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "novel_editor.sqlite3")
CN_DIR = os.path.join(ROOT, "data", "books", BID, "raw_cn")
ED_DIR = os.path.join(ROOT, "data", "books", BID, "edited")
DONE = os.path.join(ROOT, "data", "books", BID, "cn_translate_done.txt")
LOG = os.path.join(ROOT, "data", "books", BID, "translate_cn_log.txt")
os.makedirs(ED_DIR, exist_ok=True)

OLLAMA = "http://127.0.0.1:11434/api/chat"
MODEL = os.environ.get("LOCAL_AI_MODEL", DEFAULT_LOCAL_MODEL)
CHUNK = 600
NUM_CTX = 4096
NUM_PREDICT = 1300
ATTEMPTS = 4
_CJK = re.compile(r"[㐀-䶿一-鿿]")
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)

SYSTEM = (
    "你是专业的中越翻译。把用户给的中文小说翻译成流畅自然的越南语（Tiếng Việt）。\n"
    "要求：\n"
    "1. 完整翻译每一句，保留全部情节、对话和句子顺序，不要概括、增删或解释。\n"
    "2. 专有名词（人名/地名/门派/功法/招式/境界）用汉越音（Hán-Việt）并首字母大写，保留修仙术语的汉越词"
    "（nội khí, chân khí, khí huyết, công pháp, tu vi, cảnh giới...）。固定译名：\n"
    "伊阳=Y Dương; 姜月欣=Khương Nguyệt Hân; 杨惠=Dương Huệ; 陈无涯=Trần Vô Nhai; 冯海元=Phùng Hải Nguyên; "
    "裴宗岳=Bùi Tông Nhạc; 卢权安=Lư Quyền An; 大虞帝国=Đại Ngu Đế Quốc; 青州=Thanh Châu; 云林县=Vân Lâm Huyện; "
    "三木村=Tam Mộc Thôn; 云纹镇=Vân Văn Trấn; 巡天司=Tuần Thiên Ti; 巡监=Tuần Giám; 镇抚卫=Trấn Phủ Vệ; "
    "九邪教=Cửu Tà Giáo; 内气=Nội Khí; 真罡=Chân Cương; 通玄=Thông Huyền; 法身=Pháp Thân; 炼脏境=Luyện Tạng cảnh; "
    "虎啸=Hổ Khiếu; 乙木养生功=Ất Mộc Dưỡng Sinh Công。\n"
    "3. 只输出越南语译文，绝对不要输出任何中文汉字或拼音。"
)

TERMS = dict(re.findall(r"([\u4e00-\u9fff]+)=([^;。]+)", SYSTEM))


def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")


def chunk_cn(text):
    paras = text.split("\n")
    out, buf, n = [], [], 0
    for p in paras:
        if n + len(p) > CHUNK and buf:
            out.append("\n".join(buf)); buf, n = [], 0
        buf.append(p); n += len(p) + 1
    if buf:
        out.append("\n".join(buf))
    return [c for c in out if c.strip()]


def _call(text, temp):
    if is_mt_model(MODEL):
        messages = [{"role": "user", "content": mt_prompt(text, "Vietnamese", TERMS)}]
        options = {"num_ctx": NUM_CTX, "num_predict": 2000}
    else:
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": "翻译成越南语：\n\n" + text}]
        options = {"num_ctx": NUM_CTX, "num_predict": NUM_PREDICT, "temperature": temp}
    body = {"model": MODEL, "stream": False, "messages": messages, "options": options}
    req = urllib.request.Request(OLLAMA, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))["message"]["content"]


def translate_chunk(chunk):
    best, best_hz = "", 10**9
    for attempt in range(ATTEMPTS):
        try:
            out = _THINK.sub("", _call(chunk, 0.2 + 0.15 * attempt)).strip()
        except Exception as e:
            log(f"    api-err {type(e).__name__}: {str(e)[:60]}"); time.sleep(1.5); continue
        hz = len(_CJK.findall(out))
        if out and hz < best_hz:
            best, best_hz = out, hz
        if hz <= 5 and out:
            return out
    return best


def main():
    replace, _ = _load_glossary()
    db = sqlite3.connect(DB); db.row_factory = sqlite3.Row
    rows = db.execute("SELECT id, chapter_index, raw_path FROM chapters WHERE book_id=? "
                      "ORDER BY chapter_index", (BID,)).fetchall()
    db.close()
    done = set()
    if os.path.exists(DONE):
        done = {int(x) for x in open(DONE, encoding="utf-8").read().split() if x.strip().isdigit()}
    log(f"==== START translate zh->vi: {len(rows)} chapters, already done={len(done)} ====")
    ok = fail = 0
    for row in rows:
        idx = row["chapter_index"]
        if idx in done:
            continue
        base = os.path.basename(row["raw_path"]) if row["raw_path"] else f"{idx:06d}.txt"
        cn_path = os.path.join(CN_DIR, base)
        if not (os.path.exists(cn_path) and os.path.getsize(cn_path) > 100):
            log(f"ch{idx} SKIP no raw_cn"); continue
        cn = open(cn_path, encoding="utf-8").read()
        chunks = chunk_cn(cn)
        t0 = time.time()
        parts = [translate_chunk(c) for c in chunks]
        vi = "\n\n".join(p.strip() for p in parts if p and p.strip())
        vi = _apply_replacements(vi, replace)
        if len(vi) < 80:
            fail += 1; log(f"ch{idx} EMPTY"); continue
        left = len(_CJK.findall(vi))
        dest = os.path.join(ED_DIR, base)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(vi)
        db = sqlite3.connect(DB)
        db.execute("UPDATE chapters SET edit_status='saved', polished_path=? WHERE id=?", (dest, row["id"]))
        db.commit(); db.close()
        with open(DONE, "a", encoding="utf-8") as f:
            f.write(f"{idx}\n")
        ok += 1
        warn = f" WARN hanzi={left}" if left > 8 else ""
        log(f"ch{idx} OK {len(chunks)}ch {int(time.time()-t0)}s {len(vi)}c{warn} [{ok}ok {fail}fail]")
    log(f"==== FINISHED ok={ok} fail={fail} ====")


if __name__ == "__main__":
    main()
