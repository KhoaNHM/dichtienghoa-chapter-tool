# -*- coding: utf-8 -*-
"""Dịch 《异世求生：神在末世卖房包租》 bằng FPT Token API (DeepSeek). Usage: python fpt_translate.py N M

CN: truyen_CN_CauSinhDiThe/NNNN_*.txt (tiêu đề dòng 1, các đoạn cách nhau dòng trống)
VI: truyen_VI_CauSinhDiThe/NNNN_<Tieu_De_Khong_Dau>.txt (dòng 1 = tiêu đề, mỗi đoạn một dòng)
Cấu hình API: data/fpt_api.txt (3 dòng: base_url, model, key). Chạy lại được: bỏ qua chương đã có.
Tên riêng: truyen_VI_CauSinhDiThe/_glossary.txt (mỗi dòng 'CN=VI')."""
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CN_DIR = ROOT / "truyen_CN_CauSinhDiThe"
VI_DIR = ROOT / "truyen_VI_CauSinhDiThe"
BASE, MODEL, KEY = (ROOT / "data" / "fpt_api.txt").read_text(encoding="utf-8").split()[:3]
CJK = re.compile(r"[㐀-鿿]")
BATCH = 45
RULES = """Bạn dịch tiểu thuyết khoa học viễn tưởng - mạt thế Trung Quốc sang tiếng Việt (văn phong truyện dịch, giữ từ Hán-Việt đặc trưng, câu mượt đúng ngữ pháp Việt, không theo trật tự từ tiếng Trung).
Bám sát từng đoạn: không thêm câu, không bỏ đoạn, không đổi thứ tự, không bịa hội thoại. Bỏ mọi lời tác giả/quảng cáo (nếu đoạn thuần quảng cáo thì trả về "[BỎ]").
Tên người, địa danh, tổ chức, kỹ năng dùng âm Hán-Việt (không pinyin). Nhân vật chính Ngu Trường Tuế là nữ: lời kể gọi "cô". Giữ nhất quán xưng hô theo bảng tên và ngữ cảnh.
Đầu vào là các dòng đánh số [n]. Trả về đúng bấy nhiêu dòng, giữ nguyên số [n], mỗi đoạn một dòng, không chú thích, TUYỆT ĐỐI không để sót chữ Hán. Giữ dấu 【】, con số, dấu câu."""


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def glossary():
    p = VI_DIR / "_glossary.txt"
    return dict(l.split("=", 1) for l in p.read_text(encoding="utf-8").splitlines() if "=" in l) if p.exists() else {}


def call(system, items):
    body = json.dumps({"model": MODEL, "temperature": 0.3, "messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(f"[{i}] {t}" for i, t in items)}]}).encode()
    for attempt in range(6):
        try:
            req = urllib.request.Request(BASE + "/chat/completions", body,
                                         {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=240) as r:
                data = json.load(r)
            text = re.sub(r"<think>.*?</think>", "", data["choices"][0]["message"]["content"], flags=re.S)
            return {int(m[1]): m[2].strip() for m in re.finditer(r"^\[(\d+)\]\s*(.+)$", text, re.M)}
        except urllib.error.HTTPError as e:
            say("HTTP", e.code, e.read().decode("utf-8", "replace")[:300])
        except (OSError, ValueError, KeyError) as e:
            say("LỖI", e)
        time.sleep(15 + attempt * 20)
    raise SystemExit("API lỗi liên tục")


def slug(title):
    s = unicodedata.normalize("NFD", title.replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


def translate(path):
    n = int(path.name[:4])
    raw = [x.strip() for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]
    title_cn = re.sub(r"^第\s*\d+\s*章\s*", "", raw[0])
    paras = raw[1:]
    src = "\n".join(raw)
    system = RULES + "\nTên bắt buộc: " + "; ".join(f"{k}={v}" for k, v in glossary().items() if k in src)
    done = {}
    for _ in range(3):
        todo = [(i, t) for i, t in enumerate([title_cn] + paras) if i not in done]
        for s in range(0, len(todo), BATCH):
            chunk = todo[s:s + BATCH]
            prev = " / ".join(done[i] for i in range(max(0, chunk[0][0] - 3), chunk[0][0]) if i in done)
            got = call(system + (f"\nĐoạn trước đã dịch (giữ xưng hô): {prev}" if prev else ""), chunk)
            done.update({i: t for i, t in got.items() if i in dict(chunk) and not CJK.search(t)})
        if len(done) == len(paras) + 1:
            break
    missing = [i for i in range(len(paras) + 1) if i not in done]
    if missing:
        say(n, "KHÔNG GHI, thiếu đoạn", missing)
        return False
    out = [(i, done[i]) for i in range(len(paras) + 1) if done[i] != "[BỎ]"]
    for i in range(len(paras) + 1):
        if done[i] == "[BỎ]":
            say(n, "ĐÃ BỎ đoạn", i, ":", ([title_cn] + paras)[i][:80])
    title = f"Chương {n}: " + re.sub(r"^Chương\s*\d+\s*[:：.]?\s*", "", out[0][1])
    VI_DIR.mkdir(exist_ok=True)
    (VI_DIR / f"{n:04d}_{slug(title.split(':', 1)[1])}.txt").write_text(
        "\n".join([title] + [t for _, t in out[1:]]) + "\n", encoding="utf-8")
    say(n, "xong", len(out) - 1, "đoạn /", len(paras), "CN")
    return True


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    for n in range(int(sys.argv[1]), int(sys.argv[2]) + 1):
        if list(VI_DIR.glob(f"{n:04d}_*.txt")):
            continue
        src = list(CN_DIR.glob(f"{n:04d}_*.txt"))
        if not src:
            say(n, "chưa có bản CN")
            continue
        translate(src[0])


if __name__ == "__main__":
    main()
