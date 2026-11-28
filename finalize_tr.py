# -*- coding: utf-8 -*-
"""Finalize chapters I (Claude) translated by hand.
Usage: python finalize_tr.py 267 268 269 ...
For each chapter_index given: read the Vietnamese I already wrote to edited/<base>,
apply glossary name-standardization, update DB edit_status='saved'+polished_path,
and append the index to cn_translate_done.txt (resumable progress)."""
import os, sys, re, sqlite3
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app.editing import _apply_replacements, _load_glossary

BID = "27e5c7166bb8476baa5f08a6fb0e7a40"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "novel_editor.sqlite3")
ED_DIR = os.path.join(ROOT, "data", "books", BID, "edited")
DONE = os.path.join(ROOT, "data", "books", BID, "cn_translate_done.txt")
_CJK = re.compile(r"[㐀-䶿一-鿿]")


def main():
    idxs = [int(x) for x in sys.argv[1:] if x.strip().isdigit()]
    if not idxs:
        print("no indices given"); return
    replace, _ = _load_glossary()
    db = sqlite3.connect(DB); db.row_factory = sqlite3.Row
    rows = {r["chapter_index"]: r for r in db.execute(
        "SELECT id, chapter_index, raw_path FROM chapters WHERE book_id=?", (BID,)).fetchall()}
    for idx in idxs:
        row = rows.get(idx)
        if not row:
            print(f"ch{idx} NOT IN DB"); continue
        base = os.path.basename(row["raw_path"]) if row["raw_path"] else f"{idx:06d}.txt"
        dest = os.path.join(ED_DIR, base)
        if not os.path.exists(dest):
            print(f"ch{idx} MISSING edited/{base}"); continue
        vi = open(dest, encoding="utf-8").read()
        vi2 = _apply_replacements(vi, replace)
        if vi2 != vi:
            with open(dest, "w", encoding="utf-8") as f:
                f.write(vi2)
        left = len(_CJK.findall(vi2))
        db.execute("UPDATE chapters SET edit_status='saved', polished_path=? WHERE id=?", (dest, row["id"]))
        with open(DONE, "a", encoding="utf-8") as f:
            f.write(f"{idx}\n")
        warn = f"  WARN hanzi={left}" if left > 0 else ""
        print(f"ch{idx} OK  {len(vi2)}c -> edited/{base}{warn}")
    db.commit(); db.close()


if __name__ == "__main__":
    main()
