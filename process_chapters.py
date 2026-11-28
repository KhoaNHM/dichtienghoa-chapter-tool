#!/usr/bin/env python3
"""Download chapters and optionally translate/polish them with the OpenAI API."""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from list_chapters import Chapter, LinksParser, get_html, page_url


class ContentParser(HTMLParser):
    """Extract readable text from likely chapter containers, ignoring page chrome."""

    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "button"}
    CANDIDATES = ("chapter-content", "chapter_content", "reading-content", "content")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.captures: list[list[str]] = []
        self.current: list[str] | None = None
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        classes = (attrs_dict.get("class") or "").lower()
        ident = (attrs_dict.get("id") or "").lower()
        is_candidate = tag.lower() in {"article", "main"} or any(
            name in classes or name in ident for name in self.CANDIDATES
        )
        self.stack.append((tag.lower(), is_candidate))
        if tag.lower() in self.SKIP:
            self.skip_depth += 1
        if is_candidate and self.current is None and self.skip_depth == 0:
            self.current = []
        if tag.lower() in {"p", "br", "div", "h1", "h2", "h3"} and self.current is not None:
            self.current.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"p", "div", "h1", "h2", "h3"} and self.current is not None:
            self.current.append("\n")
        if not self.stack:
            return
        # HTML can be imperfect; unwind through the matching open tag.
        while self.stack:
            popped, candidate = self.stack.pop()
            if popped in self.SKIP:
                self.skip_depth = max(0, self.skip_depth - 1)
            if candidate and self.current is not None:
                text = clean_text("".join(self.current))
                if text:
                    self.captures.append(text.splitlines())
                self.current = None
            if popped == tag:
                break

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.skip_depth == 0:
            self.current.append(data)

    def best_text(self) -> str:
        choices = ["\n".join(lines) for lines in self.captures]
        return max(choices, key=len, default="")


def clean_text(text: str) -> str:
    text = html.unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return "\n\n".join(line for line in lines if line)


def extract_chapters(document: str, novel_id: str, base_url: str) -> list[Chapter]:
    parser = LinksParser()
    parser.feed(document)
    found: dict[str, Chapter] = {}
    for href, title in parser.links:
        from urllib.parse import urljoin
        absolute = urljoin(base_url, html.unescape(href))
        match = re.match(r"^/truyen/(\d+)/(\d+)/?$", urlparse(absolute).path)
        if match and match.group(1) == novel_id:
            found[match.group(2)] = Chapter(novel_id, match.group(2), title, absolute)
    return list(found.values())


def load_chapters(args: argparse.Namespace) -> list[Chapter]:
    if args.links:
        with Path(args.links).open(encoding="utf-8-sig", newline="") as file:
            return [Chapter(**row) for row in csv.DictReader(file)]
    match = re.search(r"/truyen/(\d+)(?:/|$)", urlparse(args.url).path)
    if not match:
        raise ValueError("URL phải là trang danh sách chương có dạng /truyen/<id>")
    novel_id = match.group(1)
    found: dict[str, Chapter] = {}
    for page in range(1, args.max_pages + 1):
        url = page_url(args.url, page)
        document = get_html(url, args.timeout)
        chapters = extract_chapters(document, novel_id, url)
        if not chapters:
            break
        found.update((chapter.chapter_id, chapter) for chapter in chapters)
        print(f"Trang {page}: {len(chapters)} chương")
        if page < args.max_pages:
            time.sleep(max(0, args.delay))
    return list(found.values())


def get_chapter_text(url: str, timeout: int) -> str:
    document = get_html(url, timeout)
    parser = ContentParser()
    parser.feed(document)
    text = parser.best_text()
    if not text:
        raise ValueError("Không tìm thấy vùng nội dung chương; cấu trúc trang có thể đã thay đổi")
    return text


def polish_with_openai(text: str, title: str, args: argparse.Namespace) -> str:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("Thiếu OPENAI_API_KEY. Hãy đặt biến môi trường hoặc chạy với --raw để chỉ tải bản gốc.")
    endpoint = args.api_base.rstrip("/") + "/chat/completions"
    system_prompt = (
        "Bạn là biên dịch viên và biên tập viên truyện tiếng Việt. Nếu đầu vào là tiếng Trung hoặc Hán Việt, "
        "hãy chuyển thành tiếng Việt tự nhiên, đúng nghĩa theo ngữ cảnh. Biên tập câu cho rõ ý, mạch lạc, dễ đọc; "
        "giữ nguyên tình tiết, tên riêng, xưng hô, sắc thái và thứ tự đoạn. Không tóm tắt, không thêm nội dung, "
        "không giải thích. Chỉ trả về nội dung chương đã biên tập."
    )
    payload = {
        "model": args.model,
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Tên chương: {title}\n\nNội dung:\n{text}"},
        ],
    }
    request = Request(endpoint, data=json.dumps(payload).encode(), headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
    })
    with urlopen(request, timeout=args.timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    return result["choices"][0]["message"]["content"].strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Tải chương truyện và biên tập tiếng Việt bằng AI.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="URL danh sách truyện, ví dụ https://dichtienghoa.net/truyen/2892?page=1")
    source.add_argument("--links", help="CSV link chương do list_chapters.py tạo")
    parser.add_argument("-o", "--output-dir", default="chapters", help="Thư mục lưu chương (mặc định: chapters)")
    parser.add_argument("--raw", action="store_true", help="Chỉ tải bản gốc, không gọi AI")
    parser.add_argument("--model", default="gpt-4o-mini", help="Tên model OpenAI (mặc định: gpt-4o-mini)")
    parser.add_argument("--api-base", default="https://api.openai.com/v1", help="Địa chỉ API tương thích OpenAI")
    parser.add_argument("--max-pages", type=int, default=500)
    parser.add_argument("--limit", type=int, help="Chỉ xử lý tối đa N chương")
    parser.add_argument("--delay", type=float, default=1.0, help="Thời gian nghỉ giữa các lần tải (giây)")
    parser.add_argument("--timeout", type=int, default=60, help="Thời gian chờ mỗi yêu cầu (giây)")
    args = parser.parse_args()

    try:
        chapters = load_chapters(args)
    except (ValueError, HTTPError, URLError, TimeoutError, OSError) as exc:
        print(f"Lỗi lấy danh sách chương: {exc}", file=sys.stderr)
        return 1
    chapters.sort(key=lambda ch: int(ch.chapter_id))
    if args.limit:
        chapters = chapters[:args.limit]
    if not chapters:
        print("Không tìm thấy chương nào.", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for index, chapter in enumerate(chapters, start=1):
        output_path = output_dir / f"chuong-{int(chapter.chapter_id):05d}.txt"
        if output_path.exists():
            print(f"Bỏ qua chương đã có: {output_path.name}")
            continue
        try:
            original = get_chapter_text(chapter.url, args.timeout)
            final_text = original if args.raw else polish_with_openai(original, chapter.title, args)
            output_path.write_text(f"{chapter.title}\n\n{final_text}\n", encoding="utf-8")
            print(f"[{index}/{len(chapters)}] Đã lưu {chapter.title or chapter.chapter_id}")
        except (ValueError, HTTPError, URLError, TimeoutError, OSError, KeyError, IndexError) as exc:
            print(f"Lỗi chương {chapter.chapter_id} ({chapter.url}): {exc}", file=sys.stderr)
        if index < len(chapters):
            time.sleep(max(0, args.delay))
    print(f"Hoàn tất. Nội dung nằm trong: {output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
