"""Import saved Biquge pages for Tuần Dạ Ti. Run with HTML files or folders."""
import argparse
import ctypes
import hashlib
import html
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from sqlalchemy import select, text

from app.db import DATA, SessionLocal
from app.models import Book, Chapter

BOOK = "4062657d6a304b1bb618cd0e61f05601"
BASE = "https://m.biquge.tw/book/13011806/"
ROOT = DATA / "books" / BOOK
CATALOG = ROOT / "biquge-catalog.json"
LIST = ROOT / "biquge-missing.html"
NUMBER = re.compile(r"第\s*(\d+)\s*章")
HAN = re.compile(r"[\u3400-\u9fff]")


def read_catalog(path):
    doc = BeautifulSoup(path.read_text(encoding="utf-8-sig"), "html.parser")
    if not doc.title or "苟在巡夜司" not in doc.title.get_text():
        raise ValueError("Sai tên truyện")
    records = {}
    for anchor in doc.select(".booklist a[href]"):
        title = anchor.get_text(strip=True)
        number = NUMBER.match(title)
        if not number:
            continue
        index = int(number[1])
        url = urljoin(BASE, anchor["href"])
        if not re.fullmatch(re.escape(BASE) + r"\d+\.html", url) or index in records:
            raise ValueError(f"Link chương {index} không hợp lệ hoặc bị lặp")
        records[index] = {"title": title, "url": url}
    if len(records) < 252 or sorted(records) != list(range(1, len(records) + 1)):
        raise ValueError("Mục lục thiếu chương")
    if len({r["url"] for r in records.values()}) != len(records):
        raise ValueError("Mục lục trùng URL")
    return records


def fingerprint(body):
    letters = "".join(HAN.findall(body))
    if not letters:
        raise ValueError("Thiếu văn bản tiếng Trung")
    if hasattr(ctypes, "windll"):
        # Compare traditional Biquge text with the simplified Chinese already in the app.
        dest = ctypes.create_unicode_buffer(len(letters) * 2)
        count = ctypes.windll.kernel32.LCMapStringW(0x0804, 0x02000000, letters, len(letters), dest, len(dest))
        if count:
            letters = dest[:count]
    return hashlib.sha256(letters.encode()).digest()


def extract(path, catalog):
    doc = BeautifulSoup(path.read_bytes(), "html.parser")
    headings = [node.get_text(" ", strip=True) for node in doc.select("h1, h2, title")]
    number = next((NUMBER.search(h) for h in headings if NUMBER.search(h)), None)
    if not number or int(number[1]) not in catalog:
        raise ValueError("Thiếu số chương trong tiêu đề")
    index = int(number[1])
    entry = catalog[index]
    compact = lambda s: re.sub(r"\s+", "", s)
    if not any(compact(entry["title"]) in compact(h) for h in headings):
        raise ValueError("Tiêu đề khác mục lục Biquge")
    canonical = doc.select_one('link[rel="canonical"][href]')
    if canonical:
        url = urljoin(BASE, canonical["href"]).replace("://www.biquge.tw/", "://m.biquge.tw/")
        if url.split("?")[0] != entry["url"]:
            raise ValueError("URL khác mục lục Biquge")
    body = doc.select_one("#chaptercontent")
    if body is None:
        raise ValueError("Thiếu vùng nội dung #chaptercontent")
    if any(re.search(r"下[一]?頁|下[一]?页", a.get_text(strip=True)) for a in doc.select("a[href]")):
        raise ValueError("Chương có trang tiếp theo")
    for element in body.select("script,style,noscript,iframe,ins,button,.ads,.advertisement"):
        element.decompose()
    for element in body.select("br"):
        element.replace_with("\n")
    for element in body.select("p,div"):
        element.insert_before("\n")
        element.insert_after("\n")
    paragraphs = [s.strip() for s in body.get_text().splitlines() if s.strip()]
    if paragraphs and compact(paragraphs[0]) == compact(entry["title"]):
        paragraphs.pop(0)
    content = "\n\n".join(paragraphs)
    if len(HAN.findall(content)) < 900 or re.search(r"本章未完|繼續閱讀|继续阅读|\ufffd|[\ue000-\uf8ff]", content):
        raise ValueError("Nội dung ngắn, bị cắt hoặc lỗi ký tự")
    return index, paragraphs


def save(index, entry, paragraphs, seen):
    body = "\n\n".join(paragraphs)
    key = fingerprint(body)
    if key in seen and seen[key] != index:
        raise ValueError(f"Trùng nội dung chương {seen[key]}")
    created = []
    with SessionLocal() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.scalar(select(Chapter).filter_by(book_id=BOOK, chapter_index=index))
        if row and row.raw_status == "saved":
            return False
        if row and (row.polished_path or row.edit_status != "pending" or row.raw_path):
            raise ValueError("Chương có sẵn dữ liệu cần giữ")
        if not row:
            row = Chapter(id=uuid.uuid4().hex, book_id=BOOK, chapter_index=index, source_language="zh")
            db.add(row)
        raw = ROOT / "raw" / f"{index:06d}-biquge-{row.id[:8]}.txt"
        draft = DATA / "drafts" / "tuanda" / "cn" / f"{index:04d}.txt"
        lines = [entry["title"], *paragraphs]
        try:
            for path, separator in ((raw, "\n\n"), (draft, "\n")):
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8", newline="\n") as output:
                    created.append(path)
                    output.write(separator.join(lines) + "\n")
            row.source_url = row.canonical_url = entry["url"]
            row.title = entry["title"]
            row.raw_path = str(raw)
            row.raw_status = "saved"
            row.content_hash = hashlib.sha256(body.encode()).hexdigest()
            db.commit()
        except BaseException:
            db.rollback()
            for path in created:
                path.unlink(missing_ok=True)
            raise
    seen[key] = index
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("pages", nargs="*", type=Path)
    args = parser.parse_args()
    with SessionLocal() as db:
        if db.get(Book, BOOK) is None:
            raise ValueError("Thiếu truyện Tuần Dạ Ti trong app")
        rows = db.scalars(select(Chapter).filter_by(book_id=BOOK, raw_status="saved")).all()
    if args.catalog:
        catalog = read_catalog(args.catalog)
        CATALOG.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        catalog = {int(k): v for k, v in json.loads(CATALOG.read_text(encoding="utf-8")).items()}
    seen = {}
    saved = set()
    for row in rows:
        body = Path(row.raw_path).read_text(encoding="utf-8").partition("\n\n")[2]
        seen[fingerprint(body)] = row.chapter_index
        saved.add(row.chapter_index)
    for item in args.pages:
        files = sorted(item.glob("*.htm*")) if item.is_dir() else [item]
        for path in files:
            try:
                index, paragraphs = extract(path, catalog)
                if save(index, catalog[index], paragraphs, seen):
                    saved.add(index)
                    print(f"OK {index} · {len(paragraphs)} đoạn")
            except (OSError, ValueError) as error:
                print(f"{path.name} · {error}")
    missing = sorted(catalog.keys() - saved)
    links = [f'<p><a href="{catalog[n]["url"]}" target="_blank" rel="noopener">{html.escape(catalog[n]["title"])}</a></p>'
             for n in missing]
    LIST.write_text('<!doctype html><meta charset="utf-8"><title>Tuần Dạ Ti · Biquge</title>'
                    '<style>body{max-width:46em;margin:2em auto;padding:0 1em;font:18px/1.5 system-ui}</style>'
                    f'<h1>Tuần Dạ Ti · {len(missing)} chương còn thiếu</h1>' + "\n".join(links), encoding="utf-8")
    print(f"Đã lưu {len(saved.intersection(catalog))}/{len(catalog)} chương · {LIST}")


if __name__ == "__main__":
    main()
