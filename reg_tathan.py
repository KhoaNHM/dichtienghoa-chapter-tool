# -*- coding: utf-8 -*-
"""Đăng bản dịch truyện Tà Thần (mèo đen Giang Nguyên) vào DB. Usage: python reg_tathan.py N [M]

data/drafts/tathan/NNNN.txt (dòng đầu là tiêu đề) + cn/NNNN.txt -> books/<id>/{raw,edited}/.
Chỉ đăng khi số đoạn khớp bản CN và không còn chữ Hán. Chạy lại được để cập nhật."""
import hashlib
import sqlite3
import sys
import uuid
from pathlib import Path

from reg_meoden import CJK, lines

ROOT = Path(__file__).resolve().parent
BOOK = "074082fd2baf423f931a1e4e0e033e8d"
DRAFTS = ROOT / "data" / "drafts" / "tathan"


def register(first, last):
    db = sqlite3.connect(ROOT / "data" / "novel_editor.sqlite3", timeout=30)
    base = ROOT / "data" / "books" / BOOK
    for n in range(first, last + 1):
        source = DRAFTS / f"{n:04d}.txt"
        if not source.exists():
            print(f"{n}: BỎ QUA (chưa có bản dịch)")
            continue
        cn, vi = lines(DRAFTS / "cn" / f"{n:04d}.txt"), lines(source)
        han = [x for x in vi if CJK.search(x)]
        if len(cn) != len(vi) or han:
            print(f"{n}: LỖI đoạn CN={len(cn)} VI={len(vi)}, còn chữ Hán={han[:3]}")
            continue
        raw, out = (base / d / f"ch{n:04d}.txt" for d in ("raw", "edited"))
        for p, body in ((raw, cn), (out, vi)):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("\n\n".join(body) + "\n", encoding="utf-8")
        url, digest = f"local://tathan/{n}", hashlib.sha256(raw.read_bytes()).hexdigest()
        if not db.execute("UPDATE chapters SET title=?, content_hash=? WHERE book_id=? AND canonical_url=?",
                          (vi[0], digest, BOOK, url)).rowcount:
            db.execute("INSERT INTO chapters (id, book_id, source_url, canonical_url, title, chapter_index, source_language,"
                       " raw_path, polished_path, raw_status, edit_status, content_hash)"
                       " VALUES (?,?,?,?,?,?,'zh',?,?,'saved','saved',?)",
                       (uuid.uuid4().hex, BOOK, url, url, vi[0], n, str(raw), str(out), digest))
        db.commit()
        print(f"{n}: OK {len(vi)} đoạn — {vi[0]}")
    db.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    register(int(sys.argv[1]), int(sys.argv[-1]))
