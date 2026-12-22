"""Xuất trình đọc thành site tĩnh để host lên Cloudflare Pages.

Chỉ ĐỌC data/ và DB, không ghi gì vào đó. Kết quả nằm trong site_export/.
Dùng chính app FastAPI (TestClient) để sinh dữ liệu, nên khớp 100% với bản local.

Cấu trúc đầu ra:
  index.html                              (trang đọc, đã đổi đường dẫn /api -> /data)
  data/books.json                         (danh sách truyện)
  data/glossary.json
  data/books/<id>/chapters.json           (danh sách chương)
  data/books/<id>/cover.<ext>             (ảnh bìa, nếu có)
  data/books/<id>/chapters/<cid>/raw.txt     (bản CN)
  data/books/<id>/chapters/<cid>/edited.txt  (bản VI)

Chạy: python export_static.py [--raw]   (mặc định xuất cả bản CN lẫn VI)
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app, SessionLocal  # noqa: E402
from app.models import Book, Chapter  # noqa: E402
from sqlalchemy import select  # noqa: E402

OUT = ROOT / "site_export"
DATA = OUT / "data"


def write(rel: Path, content: bytes) -> None:
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)


def replace_once(text: str, old: str, new: str) -> str:
    n = text.count(old)
    if n == 0:
        raise SystemExit(f"Không tìm thấy chuỗi trong index.html: {old}")
    return text.replace(old, new)


def patch_index(html: str) -> str:
    # Trình đọc gọi API; ở bản tĩnh thì đổi sang file JSON tương ứng.
    html = replace_once(html, "api('/api/books')", "api('/data/books.json')")
    html = replace_once(html, "api(`/api/books/${id}/chapters`)", "api(`/data/books/${id}/chapters.json`)")
    html = replace_once(html, "api('/api/glossary')", "api('/data/glossary.json')")
    html = replace_once(html, "fetch(`/api/books/${bid}/chapters/${cid}/${kind}?t=${Date.now()}`",
                        "fetch(`/data/books/${bid}/chapters/${cid}/${kind}.txt`")
    return html


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", action="store_true", help="chỉ xuất bản VI (bỏ bản CN)")
    args = parser.parse_args()

    if OUT.exists():
        shutil.rmtree(OUT)  # chỉ xoá thư mục đầu ra do script tạo ra
    OUT.mkdir(parents=True)

    client = TestClient(app)  # không gọi `with`, nên không chạy lifespan (scheduler, watcher)

    def get_json(url: str):
        r = client.get(url)
        r.raise_for_status()
        return r

    # Trang đọc
    html = (ROOT / "web" / "v2" / "index.html").read_text(encoding="utf-8")
    write(Path("index.html"), patch_index(html).encode("utf-8"))
    write(Path("_redirects"), b"/truyen/* /index.html 200\n")  # URL thật /truyen/... do JS xử lý

    # Danh sách truyện + bìa (đổi đường dẫn bìa sang file tĩnh)
    books = get_json("/api/books").json()
    for b in books:
        if b.get("cover"):
            r = client.get(b["cover"])
            if r.status_code == 200:
                ext = Path(b["cover"].split("?")[0]).suffix or ".bin"
                # Bìa thường là .png/.jpg; lấy đuôi từ content-type nếu cần
                ctype = r.headers.get("content-type", "")
                if ctype.startswith("image/") and ctype.split("/")[1] in ("png", "jpeg", "jpg", "webp", "gif"):
                    ext = "." + ctype.split("/")[1].replace("jpeg", "jpg")
                write(Path("data/books") / b["id"] / f"cover{ext}", r.content)
                b["cover"] = f"/data/books/{b['id']}/cover{ext}"
    write(Path("data/books.json"), json.dumps(books, ensure_ascii=False).encode("utf-8"))

    write(Path("data/glossary.json"), get_json("/api/glossary").content)

    # Chương: danh sách + nội dung
    counts = {"chapters": 0, "raw": 0, "edited": 0}
    kinds = ["edited"] if args.raw else ["raw", "edited"]
    with SessionLocal() as db:
        book_ids = [b.id for b in db.scalars(select(Book)).all()]
    for bid in book_ids:
        chapters = get_json(f"/api/books/{bid}/chapters").json()
        write(Path("data/books") / bid / "chapters.json",
              json.dumps(chapters, ensure_ascii=False).encode("utf-8"))
        counts["chapters"] += len(chapters)
        for ch in chapters:
            for kind in kinds:
                r = client.get(f"/api/books/{bid}/chapters/{ch['id']}/{kind}")
                if r.status_code == 200:
                    write(Path("data/books") / bid / "chapters" / ch["id"] / f"{kind}.txt", r.content)
                    counts[kind] += 1

    total_files = sum(1 for p in OUT.rglob("*") if p.is_file())
    total_bytes = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    largest = max((p for p in OUT.rglob("*") if p.is_file()), key=lambda p: p.stat().st_size)
    print(f"Truyện: {len(books)} | chương: {counts['chapters']} | raw: {counts['raw']} | edited: {counts['edited']}")
    print(f"Tổng: {total_files} file, {total_bytes / 1048576:.1f} MiB")
    print(f"File lớn nhất: {largest.relative_to(OUT)} ({largest.stat().st_size / 1048576:.2f} MiB)")


if __name__ == "__main__":
    main()
