# -*- coding: utf-8 -*-
"""Đăng bản dịch 《异世求生：神在末世卖房包租》 (Cầu Sinh Dị Thế) vào DB + app. Usage:
    python reg_causinh.py [N [M]]        # đăng chương N..M (mặc định: tất cả chương đã dịch)
    python reg_causinh.py --wait         # chờ dịch xong toàn bộ rồi mới đăng

Tạo sách nếu chưa có (id cố định). CN: truyen_CN_CauSinhDiThe, VI: truyen_VI_CauSinhDiThe.
Chỉ đăng chương có số đoạn khớp CN (sau khi bỏ dòng quảng cáo) và không còn chữ Hán. Chạy lại được."""
import hashlib
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CN_DIR, VI_DIR = ROOT / "truyen_CN_CauSinhDiThe", ROOT / "truyen_VI_CauSinhDiThe"
BOOK = "5c1a2b7e9d3f4a60b8e1c2d3f4a5b6c7"
SRC = "https://twkan.com/book/128166.html"
COVER = "https://twkan.com/files/article/image/128/128166/128166s.jpg"
TITLE = "Cầu Sinh Dị Thế: Thần Bán Nhà, Cho Thuê Nhà Trong Mạt Thế (异世求生：神在末世卖房包租)"
CJK = re.compile(r"[㐀-鿿]")
AD = re.compile(r"首發|twkan|台灣小說網|請記住|記住首發", re.I)
TOTAL = 258  # số file CN đã tải


def read(path):
    return [x.strip() for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def ensure_book(db):
    if db.execute("SELECT 1 FROM books WHERE id=?", (BOOK,)).fetchone():
        return
    cover = ROOT / "data" / "books" / BOOK / "cover.jpg"
    cover.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(COVER, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://twkan.com/"})
        cover.write_bytes(urllib.request.urlopen(req, timeout=30).read())
    except Exception as exc:  # noqa: BLE001
        print("không tải được bìa:", exc)
    db.execute("INSERT INTO books (id, source_url, canonical_url, domain, title, original_title, author, genres, cover_url,"
               " cover_path, source_language, target_language, ongoing, created_at)"
               " VALUES (?,?,?,?,?,?,?,?,?,?,'zh','vi',1,datetime('now'))",
               (BOOK, SRC, SRC, "twkan.com", TITLE, "异世求生：神在末世卖房包租", "由鹿",
                "Khoa huyễn, Mạt thế, Trọng sinh", COVER, str(cover) if cover.exists() and cover.stat().st_size > 1000 else None))
    db.commit()
    print("đã tạo sách", BOOK)


def register(first, last):
    db = sqlite3.connect(ROOT / "data" / "novel_editor.sqlite3", timeout=30)
    ensure_book(db)
    base = ROOT / "data" / "books" / BOOK
    done = bad = 0
    for n in range(first, last + 1):
        vi_files, cn_files = list(VI_DIR.glob(f"{n:04d}_*.txt")), list(CN_DIR.glob(f"{n:04d}_*.txt"))
        if not vi_files or not cn_files:
            continue
        vi = read(vi_files[0])
        cn = [x for x in read(cn_files[0]) if not AD.search(unicodedata.normalize("NFKC", x))]
        if len(cn) != len(vi) or any(CJK.search(x) for x in vi):
            print(f"{n}: LỖI đoạn CN={len(cn)} VI={len(vi)} hoặc còn chữ Hán")
            bad += 1
            continue
        raw, out = (base / d / f"ch{n:04d}.txt" for d in ("raw", "edited"))
        for p, body in ((raw, cn), (out, vi)):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("\n\n".join(body) + "\n", encoding="utf-8")
        url, digest = f"local://causinh/{n}", hashlib.sha256(raw.read_bytes()).hexdigest()
        if not db.execute("UPDATE chapters SET title=?, polished_path=?, raw_path=?, content_hash=?, edit_status='saved' "
                          "WHERE book_id=? AND canonical_url=?", (vi[0], str(out), str(raw), digest, BOOK, url)).rowcount:
            db.execute("INSERT INTO chapters (id, book_id, source_url, canonical_url, title, chapter_index, source_language,"
                       " raw_path, polished_path, raw_status, edit_status, content_hash)"
                       " VALUES (?,?,?,?,?,?,'zh',?,?,'saved','saved',?)",
                       (uuid.uuid4().hex, BOOK, url, url, vi[0], n, str(raw), str(out), digest))
        db.commit()
        done += 1
    db.close()
    print(f"đăng {done} chương, lỗi {bad}")
    return done, bad


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--wait" in sys.argv:
        while len(list(VI_DIR.glob("0*.txt"))) < TOTAL:
            time.sleep(120)
        register(1, 400)
    else:
        args = [int(a) for a in sys.argv[1:]]
        register(args[0] if args else 1, args[-1] if args else 400)
