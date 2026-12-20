"""Tải truyện từ twkan.com (book 128177) -> truyen_CN_<tên>/NNNN_第N章<tiêu đề>.txt

Dùng cho mục đích cá nhân, không thương mại. Tôn trọng throttle của project
(NOVEL_MIN_DELAY). Chạy:
    set NOVEL_MIN_DELAY=0.8
    python twkan_fetch.py [--out truyen_CN_TuBenTauVoThan] [--start 1] [--end 493]
Bỏ qua chương đã có file (chạy lại an toàn, tiếp tục từ chỗ dừng).
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import unicodedata
from pathlib import Path

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.crawler import fetch_page  # noqa: E402

BID = "128177"  # đổi bằng --book
LIST_URL = ""
AD_LINE = re.compile(r"首發|twkan|台灣小說網|請記住|本章未完|最新章節|手打|加更|催更|禮物", re.I)


def safe(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "", s).strip()


async def load_chapters() -> list[tuple[int, str, str]]:
    doc, _, _ = await fetch_page(f"https://twkan.com/ajax_novels/chapterlist/{BID}.html")
    soup = BeautifulSoup(doc, "html.parser")
    out: dict[int, tuple[int, str, str]] = {}
    for a in soup.select("a[href]"):
        href = a["href"]
        if f"/txt/{BID}/" not in href:
            continue
        text = a.get_text(strip=True)
        m = re.match(r"第\s*(\d+)\s*章\s*(.*)", text)
        if m:
            n = int(m.group(1))
            out[n] = (n, href, m.group(2).strip())
    return [out[k] for k in sorted(out)]


def chapter_text(doc: str) -> str:
    soup = BeautifulSoup(doc, "html.parser")
    node = soup.select_one(".txtnav")
    if node is None:
        raise ValueError("không thấy .txtnav")
    for junk in node.select("script,style,ins,h1,.txtinfo,.txtcenter,.txtad"):
        junk.decompose()
    # Nội dung chính nằm trong div không class; phần còn lại là nhãn/quảng cáo.
    body = [d for d in node.find_all("div", recursive=False) if not d.get("class")]
    if body:
        node = max(body, key=lambda d: len(d.get_text("")))
    for br in node.select("br"):
        br.replace_with("\n")
    lines = [ln.strip() for ln in node.get_text("").split("\n")]
    lines = [ln for ln in lines if ln and not AD_LINE.search(unicodedata.normalize('NFKC', ln))]
    text = "\n\n".join(lines)
    if len(text) < 200:
        raise ValueError(f"nội dung quá ngắn ({len(text)} ký tự)")
    return text


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="128177")
    ap.add_argument("--out", default="truyen_CN_TuBenTauVoThan")
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--end", type=int, default=10**9)
    args = ap.parse_args()
    global BID
    BID = args.book

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    chapters = await load_chapters()
    print(f"Mục lục: {len(chapters)} chương", flush=True)
    failed: list[int] = []
    for n, url, title in chapters:
        if not (args.start <= n <= args.end):
            continue
        name = f"{n:04d}_第{n}章{safe(title)}.txt"
        path = out / name
        if path.exists() and path.stat().st_size > 200:
            continue
        try:
            doc, _, _ = await fetch_page(url)
            text = chapter_text(doc)
            header = f"第{n}章 {title}\n\n"
            path.write_text(header + text + "\n", encoding="utf-8")
            print(f"OK {n:4d} {len(text)} ký tự", flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(n)
            print(f"FAIL {n}: {type(exc).__name__}: {exc}", flush=True)
    print(f"Xong. Lỗi: {failed or 'không'}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
