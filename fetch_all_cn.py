# -*- coding: utf-8 -*-
"""Phase 1 of the zh->vi pivot: fetch the ORIGINAL Chinese for every chapter of book 2892
from dichtienghoa (the convert-site page embeds the source Chinese) and cache it under
data/books/<id>/raw_cn/<same basename as raw>.txt. Resumable: skips chapters already saved."""
import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app.crawler import fetch_page, extract_chapter_cn
import sqlite3

BID = "27e5c7166bb8476baa5f08a6fb0e7a40"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "novel_editor.sqlite3")
CN_DIR = os.path.join(ROOT, "data", "books", BID, "raw_cn")
LOG = os.path.join(ROOT, "data", "books", BID, "fetch_cn_log.txt")
os.makedirs(CN_DIR, exist_ok=True)


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


async def main():
    db = sqlite3.connect(DB); db.row_factory = sqlite3.Row
    rows = db.execute("SELECT chapter_index, source_url, raw_path FROM chapters "
                      "WHERE book_id=? ORDER BY chapter_index", (BID,)).fetchall()
    db.close()
    total = len(rows)
    with open(LOG, "w", encoding="utf-8") as f:
        f.write(f"START fetch CN: {total} chapters\n")
    done = 0; fail = 0; skip = 0
    for row in rows:
        base = os.path.basename(row["raw_path"]) if row["raw_path"] else f"{row['chapter_index']:06d}.txt"
        dest = os.path.join(CN_DIR, base)
        if os.path.exists(dest) and os.path.getsize(dest) > 100:
            skip += 1; done += 1
            continue
        try:
            html, _, _ = await fetch_page(row["source_url"])
            cn = extract_chapter_cn(html)
        except Exception as e:
            fail += 1
            log(f"ch{row['chapter_index']} FETCH-ERR {type(e).__name__}: {str(e)[:80]}")
            continue
        if not cn or len(cn) < 100:
            fail += 1
            log(f"ch{row['chapter_index']} NO-CN url={row['source_url']}")
            continue
        with open(dest, "w", encoding="utf-8") as f:
            f.write(cn)
        done += 1
        if done % 20 == 0 or done == total:
            log(f"progress {done}/{total} (skip={skip} fail={fail})")
    log(f"DONE fetched/cached={done}/{total} fail={fail} skip={skip}")

asyncio.run(main())
