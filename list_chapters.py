#!/usr/bin/env python3
"""Create a local chapter-link catalog for a Dịch Tiếng Hoa novel.

This stores chapter numbers, titles, and URLs only; it does not copy chapter text.
"""

from __future__ import annotations

import argparse
import csv
import html
import re
import sys
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen


CHAPTER_PATH = re.compile(r"^/truyen/(\d+)/(\d+)/?$")


@dataclass
class Chapter:
    novel_id: str
    chapter_id: str
    title: str
    url: str


class LinksParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None
            self._text = []


def get_html(url: str, timeout: int) -> str:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; ChapterLinkCatalog/1.0)"})
    with urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def page_url(base: str, page: int) -> str:
    parsed = urlparse(base)
    query = parse_qs(parsed.query)
    query["page"] = [str(page)]
    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def main() -> int:
    parser = argparse.ArgumentParser(description="Export chapter titles and links, without chapter text.")
    parser.add_argument("url", help="Novel list URL, e.g. https://dichtienghoa.net/truyen/2892?page=1")
    parser.add_argument("-o", "--output", default="dichtienghoa_chapters.csv", help="CSV output path")
    parser.add_argument("--max-pages", type=int, default=500, help="Safety limit for list pages (default: 500)")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds between requests (default: 1)")
    parser.add_argument("--timeout", type=int, default=20, help="Request timeout in seconds")
    args = parser.parse_args()

    match = re.search(r"/truyen/(\d+)(?:/|$)", urlparse(args.url).path)
    if not match:
        parser.error("URL must be a novel list URL containing /truyen/<id>")
    novel_id = match.group(1)
    chapters: dict[str, Chapter] = {}

    for page in range(1, args.max_pages + 1):
        url = page_url(args.url, page)
        try:
            document = get_html(url, args.timeout)
        except (HTTPError, URLError, TimeoutError) as exc:
            print(f"Stopped at page {page}: {exc}", file=sys.stderr)
            break

        links = LinksParser()
        links.feed(document)
        found_on_page = 0
        for href, title in links.links:
            absolute = urljoin(url, html.unescape(href))
            parsed = urlparse(absolute)
            chapter_match = CHAPTER_PATH.match(parsed.path)
            if not chapter_match or chapter_match.group(1) != novel_id:
                continue
            chapter_id = chapter_match.group(2)
            chapters[chapter_id] = Chapter(novel_id, chapter_id, title, absolute)
            found_on_page += 1

        print(f"Page {page}: found {found_on_page} chapter links ({len(chapters)} unique)")
        if found_on_page == 0:
            break
        if page < args.max_pages:
            time.sleep(max(0.0, args.delay))

    if not chapters:
        print("No chapter links found. The site may require JavaScript, login, or a reachable connection.", file=sys.stderr)
        return 1

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=["novel_id", "chapter_id", "title", "url"])
        writer.writeheader()
        writer.writerows(chapter.__dict__ for chapter in chapters.values())
    print(f"Saved {len(chapters)} chapter links to {output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
