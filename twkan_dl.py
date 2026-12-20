# -*- coding: utf-8 -*-
"""Tải truyện bằng adapter của app (twkan, xszj, xstime, changjin…; hỗ trợ số chương chữ Hán). Usage:
    python twkan_dl.py <book_id twkan | URL> <thư_mục_ra> [<book_id> <thư_mục_ra> ...]
Ghi NNNN_第N章<tiêu đề>.txt (tiêu đề dòng 1, đoạn cách nhau dòng trống); bỏ qua file đã có."""
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.crawler import discover, fetch_chapter  # noqa: E402


def safe(s):
    return re.sub(r'[\\/:*?"<>|\r\n]+', "", s).strip()


async def run(book, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    start = book if book.startswith("http") else f"https://twkan.com/book/{book}.html"
    title, links, why = await discover(start)
    print(f"{book} {title}: {len(links)} chương ({why})", flush=True)
    failed = []
    for link in links:
        n = link.chapter_index
        name = re.sub(r"^第\s*\S+?\s*章\s*", "", link.title)
        name = re.sub(r"\s*\d{4}-\d{2}-\d{2}$", "", name)
        if list(out.glob(f"{n:04d}_*.txt")):
            continue
        try:
            _, text = await fetch_chapter(link.url)
            (out / f"{n:04d}_第{n}章{safe(name)}.txt").write_text(f"第{n}章 {name}\n\n{text}\n", encoding="utf-8")
            print(f"OK {book} {n} {len(text)}", flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(n)
            print(f"FAIL {book} {n}: {type(exc).__name__}: {exc}", flush=True)
    print(f"Xong {book}. Lỗi: {failed or 'không'}", flush=True)


async def main():
    args = sys.argv[1:]
    for book, out in zip(args[::2], args[1::2]):
        await run(book, out)


if __name__ == "__main__":
    asyncio.run(main())
