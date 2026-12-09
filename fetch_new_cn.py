# -*- coding: utf-8 -*-
"""Tải chương CN mới của 吞天妖帝 từ changjin (chỉ chương > số lớn nhất đang có, không ghi đè).
Usage: python fetch_new_cn.py   (chưa đụng DB)"""
import asyncio, re
from pathlib import Path
from app.crawler import fetch_page, fetch_chapter
from app.sources import adapter_for

OUT = Path(__file__).resolve().parent / "truyen_CN_ThonThienYeuDe"
BASE = "https://m.changjin.org/big5/8079/"


async def main():
    top = max(int(p.name[:4]) for p in OUT.glob("[0-9][0-9][0-9][0-9]_*.txt"))
    found, url = {}, f"{BASE}{top // 20 + 1}s.html"   # 20 chương/trang mục lục
    while url:
        html, final, _ = await fetch_page(url)
        _, links, nxt = adapter_for(url).parse_listing(html, url, "m.changjin.org")
        found.update({l.chapter_index: l for l in links if l.chapter_index > top})
        url = nxt[0] if nxt else None
    print("đang có tới", top, "| chương mới:", sorted(found))
    for n, l in sorted(found.items()):
        try:
            _, body = await fetch_chapter(l.url)
        except Exception as e:
            print(n, "LỖI", repr(e)[:150]); continue
        name = re.sub(r'[\/:*?"<>|\r\n\t]+', "_", l.title).strip()
        (OUT / f"{n:04d}_{name}.txt").write_text(f"{l.title}\n\n{body}\n", encoding="utf-8")
        print(n, len(body), "莫凡", body.count("莫凡"), "|", body[-25:].replace("\n", " "))

asyncio.run(main())
