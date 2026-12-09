# -*- coding: utf-8 -*-
"""Dịch nháp truyện mèo đen bằng Groq (qua OmniRoute, cổng 20128). Usage: python groq_meoden.py N M

Ghi data/drafts/meoden/nhap/NNNN.txt rồi đăng DB với tiêu đề "[Nháp] ...". Chạy lại được:
bỏ qua chương đã có bản nháp hoặc bản dịch kỹ. Chương còn thiếu đoạn / sót chữ Hán không được ghi.
Hết hạn mức ngày thì chờ rồi làm tiếp; máy tắt thì chạy lại cùng lệnh."""
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from reg_meoden import BOOK, CJK, DRAFTS, ROOT, SKIP, lines, register

KEY = (Path.home() / "omniroute-trial" / "api-key.txt").read_text().strip()
URL = "http://127.0.0.1:20128/v1/chat/completions"
MODEL = "groq/qwen/qwen3.8-27b"
OUT = DRAFTS / "nhap"
BATCH = 22  # Groq: tối đa 1000 token đầu ra mỗi phút
NOTES = {311}  # lời tác giả, không phải chương truyện
RULES = """Bạn dịch truyện đô thị dị năng Trung sang tiếng Việt. Bám sát từng đoạn, không thêm bớt. Câu phải mượt, đúng ngữ pháp tiếng Việt, không theo trật tự từ tiếng Trung. Tên người, tên quỷ dị, tổ chức, kỹ năng đặc biệt dùng âm Hán-Việt, không dùng pinyin.
Bối cảnh hiện đại. Con người nói với nhau dùng tôi/cậu/anh/em/cô tùy quan hệ, không dùng ta/ngươi; sinh viên, cư dân mạng xưng "tôi"/"tớ", KHÔNG xưng "ta".
Nhân vật chính Lâm Dạ là mèo đen, giống đực: lời kể gọi là "hắn"; hắn tự xưng "ta", "bản đại gia", với động vật và quỷ dị xưng "bản vương", gọi "ngươi". Mèo tiểu đệ gọi hắn là "Dạ Vương", "ngài". Con người nói về hắn gọi "nó" hoặc "Tiểu Hắc học trưởng". Tô Lung Nguyệt nói với hắn xưng "chị", gọi "mày". Nhân vật nữ là "cô", nam là "anh" hoặc "hắn ta", nữ quỷ là "ả".
Mèo không xưng "tôi", không gọi phụ nữ là "con đàn bà" hay "nó" (这个女人 = "cô nàng này"). Người yêu mèo nói với mèo: xưng "chị"/"anh", gọi "mày", nhất quán trong cả chương.
Cụm hay gặp: 看到这一幕 = thấy cảnh này; 此话一出 = lời này vừa nói ra; 话音刚落 = vừa dứt lời; 下一秒 = giây tiếp theo; 同一时间 = cùng lúc đó; 里三层外三层 = vòng trong vòng ngoài; 哈气 (mèo) = khè; 全身而退 = rút lui an toàn; 翻白眼/给白眼 = lườm, trợn mắt.
Đầu vào là các dòng đánh số [n]. Trả về đúng bấy nhiêu dòng, giữ nguyên số [n], mỗi đoạn một dòng. Giữ dấu 【】 và các con số. TUYỆT ĐỐI không để sót chữ Hán, không chú thích."""


LEFTOVER = set()  # chữ Hán bị sót trong chương đang dịch, để nhắc ở lượt thử lại


PARTIAL = {}  # đoạn đã dịch nhưng còn sót chữ Hán


class Stop(Exception):
    pass


class DailyLimit(Exception):
    pass


def say(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def load_terms():
    """Bảng trong _glossary.md; "甲 / 乙 | A / B" là hai cặp khi số vế bằng nhau."""
    terms = {}
    for line in (DRAFTS / "_glossary.md").read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 2 or not CJK.search(cells[0]):
            continue
        cn, vi = cells[0].split(" / "), cells[1].split(" / ")
        if len(cn) == len(vi):
            terms.update(zip(cn, vi))
    return terms


def call(system, items):
    body = json.dumps({"model": MODEL, "stream": False, "temperature": 0.3, "messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(f"[{i}] {t}" for i, t in items)}]}).encode()
    for attempt in range(6):
        try:
            req = urllib.request.Request(URL, body, {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            msg = exc.read().decode("utf-8", "replace")[:400]
            say("HTTP", exc.code, msg)
            if re.search(r"per day|TPD|RPD|daily|quota", msg, re.I):
                if attempt == 0:
                    say("hết hạn mức ngày, chờ 30 phút")
                raise DailyLimit from exc
        except (OSError, ValueError) as exc:
            say("LỖI", exc)
        time.sleep(30 + attempt * 20)
    else:
        raise Stop("gọi Groq lỗi liên tục")
    usage = data["usage"]
    tokens = usage["total_tokens"]
    # Hạn mức miễn phí: 8000 token/phút, trong đó đầu ra 1000 token/phút.
    time.sleep(max(tokens / 8000, usage.get("completion_tokens", 0) / 1000) * 60)
    text = re.sub(r"<think>.*?</think>", "", data["choices"][0]["message"]["content"], flags=re.S)
    wanted = {i for i, _ in items}
    got = {int(m[1]): m[2].strip() for m in re.finditer(r"^\[(\d+)\]\s*(.+)$", text, re.M)}
    if not got and len(items) == 1 and len(text.strip().splitlines()) == 1:
        got = {items[0][0]: text.strip()}  # một dòng duy nhất thì model hay bỏ số [n]
    got = {i: re.sub("[“”]", '"', t) for i, t in got.items()}
    PARTIAL.update({i: t for i, t in got.items() if i in wanted and CJK.search(t)})
    LEFTOVER.update(w for i, t in got.items() if i in wanted for w in re.findall(CJK.pattern + "+", t))
    return {i: t for i, t in got.items() if i in wanted and not CJK.search(t)}, tokens


def draft(n, raw, terms):
    cn = [x for x in lines(raw) if x not in SKIP]
    cn[0] = re.sub(r"^(第\s*\d+\s*章\s*)+", "", cn[0])
    source = "\n".join(cn)
    system = RULES + "\nTên bắt buộc: " + "; ".join(f"{k}={v}" for k, v in terms.items() if k in source)
    done = {i: t for i, t in enumerate(cn) if not re.search(r"\w", t)}  # "......"
    used = 0
    LEFTOVER.clear()
    PARTIAL.clear()
    for _ in range(3):
        todo = [(i, t) for i, t in enumerate(cn) if i not in done]
        left = sorted(w for w in LEFTOVER if any(w in t for _, t in todo))
        for start in range(0, len(todo), BATCH):
            first = todo[start][0]
            before = " / ".join(done[i] for i in range(max(1, first - 4), first) if i in done)
            hint = f"\nĐoạn ngay trước đã dịch (giữ đúng xưng hô, không dịch lại): {before}" if before else ""
            if left:
                hint += " LẦN TRƯỚC BỊ SÓT CHỮ HÁN, phải dịch hẳn sang tiếng Việt: " + ", ".join(left)
            got, tokens = call(system + hint, todo[start:start + BATCH])
            done.update(got)
            used += tokens
        if len(done) == len(cn):
            break
    # Đoạn cứ sót vài chữ: dịch riêng các chữ đó rồi ghép vào.
    stuck = {i: PARTIAL[i] for i in range(len(cn)) if i not in done and i in PARTIAL}
    words = sorted({w for t in stuck.values() for w in re.findall(CJK.pattern + "+", t)}, key=len, reverse=True)
    if words:
        got, tokens = call("Dịch nghĩa từng cụm từ tiếng Trung sang tiếng Việt thật ngắn gọn, viết thường, "
                           "không giải thích, không chữ Hán. Giữ số [n], mỗi cụm một dòng.", list(enumerate(words)))
        used += tokens
        for i, text in stuck.items():
            for k, word in enumerate(words):
                if k in got:
                    text = text.replace(word, f" {got[k]} ")
            if not CJK.search(text):
                done[i] = re.sub(r" +([,.!?;:]|$)", r"\1", re.sub(" +", " ", text)).strip()
    missing = [i for i in range(len(cn)) if i not in done]
    if missing:
        say(n, "KHÔNG ĐĂNG, thiếu đoạn", missing)
        return False
    done[0] = f"Chương {n}: " + re.sub(r"^Chương\s*\d+\s*[:：.]?\s*", "", done[0])
    (OUT / f"{n:04d}.txt").write_text("\n".join(done[i] for i in range(len(cn))) + "\n", encoding="utf-8")
    say(n, "nháp xong", len(cn), "đoạn,", used, "token")
    return True


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    raw_dir = ROOT / "data" / "books" / BOOK / "raw"
    failed = []
    for n in range(int(sys.argv[1]), int(sys.argv[2]) + 1):
        if n in NOTES or (DRAFTS / f"{n:04d}.txt").exists() or (OUT / f"{n:04d}.txt").exists():
            continue
        raw = next(raw_dir.glob(f"{n:06d}-*.txt"))
        try:
            while True:
                try:
                    ok = draft(n, raw, load_terms())
                    break
                except DailyLimit:
                    time.sleep(1800)
        except Stop as exc:
            say("DỪNG ở chương", n, exc)
            break
        if ok:
            register(n, n, draft=True)
        else:
            failed.append(n)
    say("KẾT THÚC; chương lỗi:", failed)


if __name__ == "__main__":
    main()
