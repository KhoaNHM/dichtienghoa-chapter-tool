# -*- coding: utf-8 -*-
"""Đăng bản dịch 《苟在巡夜司，我在黑夜靠邪祟加点》 vào DB. Usage: python reg_tuanda.py N [M]

data/drafts/tuanda/NNNN.txt (dòng đầu là tiêu đề) đối chiếu cn/NNNN.txt -> books/<id>/edited/chNNNN.txt,
rồi cập nhật polished_path + edit_status của chương sẵn có. Chỉ đăng khi số đoạn khớp và không còn chữ Hán."""
import sqlite3
import sys
from pathlib import Path

from reg_meoden import CJK, lines

ROOT = Path(__file__).resolve().parent
BOOK = "4062657d6a304b1bb618cd0e61f05601"
DRAFTS = ROOT / "data" / "drafts" / "tuanda"


def register(first, last):
    db = sqlite3.connect(ROOT / "data" / "novel_editor.sqlite3", timeout=30)
    out_dir = ROOT / "data" / "books" / BOOK / "edited"
    out_dir.mkdir(parents=True, exist_ok=True)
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
        out = out_dir / f"ch{n:04d}.txt"
        out.write_text("\n\n".join(vi) + "\n", encoding="utf-8")
        if not db.execute("UPDATE chapters SET title=?, polished_path=?, edit_status='saved' WHERE book_id=? AND chapter_index=?",
                          (vi[0], str(out), BOOK, n)).rowcount:
            print(f"{n}: LỖI không có chương trong DB")
            continue
        db.commit()
        print(f"{n}: OK {len(vi)} đoạn — {vi[0]}")
    db.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    register(int(sys.argv[1]), int(sys.argv[-1]))
