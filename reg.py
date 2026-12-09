# -*- coding: utf-8 -*-
"""Gan ban VI vao DB. Usage: python reg.py N [M]  (dang ky chuong N..M)
Moi file truyen_VI_ThonThienYeuDe/NNNN_*.txt -> chapter canonical_url='local://thonthienyeude/NNNN':
polished_path = duong dan tuyet doi, edit_status='saved', title = dong dau file VI. Idempotent."""
import re, sqlite3, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "novel_editor.sqlite3"
VI = ROOT / "truyen_VI_ThonThienYeuDe"
BOOK = "39f6e55305e14a61a2a6df47c850b868"
CJK = re.compile(r"[㐀-鿿]")


def main():
    a = int(sys.argv[1]); b = int(sys.argv[2]) if len(sys.argv) > 2 else a
    db = sqlite3.connect(DB)
    ok = 0
    for n in range(a, b + 1):
        files = sorted(VI.glob(f"{n:04d}_*.txt"))
        if len(files) != 1:
            print(f"{n}: SKIP ({len(files)} file VI)"); continue
        text = files[0].read_text(encoding="utf-8")
        if CJK.search(text):
            print(f"{n}: SKIP (con chu Han)"); continue
        title = text.strip().split("\n", 1)[0].strip()
        cur = db.execute(
            "UPDATE chapters SET polished_path=?, edit_status='saved', title=? "
            "WHERE book_id=? AND canonical_url=?",
            (str(files[0]), title, BOOK, f"local://thonthienyeude/{n:04d}"))
        print(f"{n}: {'OK' if cur.rowcount == 1 else f'KHONG KHOP ({cur.rowcount} dong)'}")
        ok += cur.rowcount == 1
    db.commit(); db.close()
    print(f"done {ok}/{b - a + 1}")


if __name__ == "__main__":
    main()
