"""Đổi đường dẫn Windows trong DB sang đường dẫn Linux.

Chạy trên BẢN SAO của DB (không đụng bản gốc):
  python migrate_paths.py <db_in> <db_out> <old_root> <new_root>
Ví dụ:
  python migrate_paths.py novel_editor.sqlite3 /home/ubuntu/app/data/novel_editor.sqlite3 \
      "C:\\Users\\nghoa\\Downloads\\dichtienghoa_chapter_tool" /home/ubuntu/app

Đổi trong các cột raw_path, polished_path, cover_path của bảng chapters và books.
Đường dẫn không bắt đầu bằng old_root sẽ được liệt kê để kiểm tra.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import PureWindowsPath

COLUMNS = {"chapters": ["raw_path", "polished_path"], "books": ["cover_path"]}


def convert(value: str, old_root: str, new_root: str) -> str | None:
    """Trả về đường dẫn mới, hoặc None nếu không đổi được."""
    old_norm = str(PureWindowsPath(old_root)).lower()
    val_norm = str(PureWindowsPath(value)).lower()
    if not val_norm.startswith(old_norm):
        return None
    rel = PureWindowsPath(value).as_posix()[len(PureWindowsPath(old_root).as_posix()):]
    return new_root.rstrip("/") + rel


def main() -> None:
    # Console Windows là cp1252: ép stdout sang UTF-8 để in tiếng Việt.
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    db_in, db_out, old_root, new_root = sys.argv[1:5]

    src = sqlite3.connect(db_in)
    dst = sqlite3.connect(db_out)
    src.backup(dst)  # bản sao nguyên vẹn, rồi sửa trên bản sao
    src.close()

    changed = 0
    unmatched: list[tuple[str, str, str]] = []
    for table, cols in COLUMNS.items():
        for col in cols:
            rows = dst.execute(f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL AND {col} <> ''").fetchall()
            for rowid, value in rows:
                new_value = convert(value, old_root, new_root)
                if new_value is None:
                    unmatched.append((table, col, value))
                    continue
                if new_value != value:
                    dst.execute(f"UPDATE {table} SET {col} = ? WHERE rowid = ?", (new_value, rowid))
                    changed += 1
    dst.commit()
    dst.close()

    print(f"Đã đổi {changed} đường dẫn. Không khớp {len(unmatched)}.")
    for table, col, value in unmatched[:20]:
        print(f"  KHÔNG KHỚP {table}.{col}: {value}")


if __name__ == "__main__":
    main()
