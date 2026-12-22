from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .crawler import Link, canonical, parse_page


def _same_listing_pagination(next_links: list[str], current_url: str) -> list[str]:
    """Keep only links that paginate THIS listing, so discovery can't wander the whole site.

    A crawl link is kept when it shares the current page's path (pagination via query,
    e.g. ?page=2) or extends it with a /page/N or /trang/N segment. Nav links to the
    homepage, rankings, other novels or profiles are dropped.
    """
    base = urlparse(current_url).path.rstrip("/")
    kept: list[str] = []
    for link in next_links:
        path = urlparse(link).path.rstrip("/")
        if path == base or re.fullmatch(re.escape(base) + r"/(?:page|trang|p)/\d+", path, re.I):
            if link not in kept:
                kept.append(link)
    return kept


class SourceAdapter(Protocol):
    """Per-site extension point. Adapters only classify/parse; fetch policies stay central.

    The built-in adapter is fully generic: it handles plain-HTML chapter indexes AND
    JavaScript/SPA sites (Nuxt, Next.js, generic state blobs) without per-site code.
    Register a custom adapter only to override behaviour for an unusual source.
    """

    def can_handle(self, url: str) -> bool: ...

    def parse_listing(self, html: str, url: str, host: str) -> tuple[str, list[Link], list[str]]: ...

    def extract_chapter(self, html: str) -> tuple[str, str]: ...


@dataclass
class GenericSourceAdapter:
    def can_handle(self, url: str) -> bool:
        return True

    def parse_listing(self, html: str, url: str, host: str):
        title, chapters, next_links = parse_page(html, url, host)
        # SPA / data-driven sites render no <a href> chapter links; recover them generically
        # from embedded page data (Nuxt/Next/JSON-LD/inline JSON) and merge.
        from .spa import discover_spa

        spa_chapters = discover_spa(html, url, host)
        if spa_chapters and len(spa_chapters) > len(chapters):
            # SPA records carry reliable chapter numbers; let them win over anchor guesses
            # (e.g. a "read next" link with no number), and only add anchors SPA missed.
            merged = {c.url: c for c in spa_chapters}
            # SPA gave an authoritative numbered list; only fold in anchors that are themselves
            # numbered chapters, so stray unnumbered nav links don't leak in as "chapter 0".
            for anchor in chapters:
                if anchor.chapter_index > 0:
                    merged.setdefault(anchor.url, anchor)
            chapters = sorted(merged.values(), key=lambda c: (c.chapter_index == 0, c.chapter_index, c.url))
        return title, chapters, _same_listing_pagination(next_links, url)

    def extract_chapter(self, html: str):
        from .crawler import extract_content
        return extract_content(html)


@dataclass
class ChangjinAdapter:
    """changjin.org (長錦小說網): static, clean traditional-Chinese HTML — no font obfuscation.

    Two site-specific shapes the generic adapter can't follow on its own:
    * The catalog paginates via a `下一頁` anchor to /big5/<id>/<N>s.html (not ?page=N),
      which NEXT_HINT doesn't recognise (it lists the simplified 下一页, not 下一頁).
    * Each chapter body is split across /big5/<id>/<cid>.html, <cid>_2.html, <cid>_3.html…
      `next_page` exposes the in-chapter sub-pages so fetch_chapter can rejoin them.
    """

    _NEXT = "下一頁"

    def can_handle(self, url: str) -> bool:
        return urlparse(url).hostname not in (None,) and (
            urlparse(url).hostname.lower().endswith("changjin.org"))

    def _next_anchor(self, html: str, url: str):
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a[href]"):
            if self._NEXT in a.get_text():
                return urljoin(url, a.get("href", "").strip())
        return None

    def parse_listing(self, html: str, url: str, host: str):
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        # The generic anchor parser also sweeps up this site's nav/category/pagination links
        # (all index 0). Restrict to real chapter URLs: /big5/<book>/<digits>.html, and take
        # the chapter number from the 第N章 title so chapter 1 isn't mislabelled as 0.
        book_dir = re.match(r"/big5/\d+", urlparse(url).path)
        book = book_dir.group(0) if book_dir else urlparse(url).path.rstrip("/")
        chapter_path = re.compile(re.escape(book) + r"/\d+\.html$")
        found: dict[str, Link] = {}
        for a in soup.select("a[href]"):
            href = a.get("href", "").strip()
            if not href:
                continue
            absolute = canonical(urljoin(url, href))
            parsed = urlparse(absolute)
            if parsed.netloc != host or not chapter_path.search(parsed.path):
                continue
            text = " ".join(a.stripped_strings)
            number = re.search(r"第\s*(\d+)\s*章", text)
            index = int(number.group(1)) if number else 0
            existing = found.get(absolute)
            if existing is None or (index and not existing.chapter_index):
                found[absolute] = Link(absolute, text[:500], index)

        next_links: list[str] = []
        nxt = self._next_anchor(html, url)
        # Only follow catalog pagination (…/<N>s.html), never a chapter link that also
        # happens to sit under 下一頁 on a single-page catalog.
        if nxt and re.search(r"/\d+s\.html$", urlparse(nxt).path) and canonical(nxt) != canonical(url):
            next_links.append(canonical(nxt))
        return title, list(found.values()), next_links

    def extract_chapter(self, html: str):
        from .crawler import extract_content
        title, body = extract_content(html)
        # Scrub the boilerplate the site injects into the body: the "(第1/3頁)" marker, the
        # "to be continued" footer, the chapter title it re-prints atop each sub-page, and the
        # source-site watermarks (biqupai / 新筆趣閣) that are sometimes spliced mid-sentence.
        body = re.sub(r"[(（]\s*第\s*\d+\s*/\s*\d+\s*頁\s*[)）]", "", body)
        body = re.sub(r"[(（]\s*本章未完[^）)]*[)）]", "", body)
        body = re.sub(r"(?:https?://)?(?:www\.|wap\.|m\.)?biqupai\.c(?:om)?", "", body, flags=re.I)
        body = re.sub(r"新筆趣閣|新笔趣阁", "", body)
        body = re.sub(r"(?m)^\s*第\s*\d+\s*章[^\n]*$", "", body)      # repeated title lines
        body = re.sub(r"(?m)^\s*[A-Za-z.]{1,5}\s*$", "", body)        # stray watermark fragments
        body = re.sub(r"\n{3,}", "\n\n", body)
        return title, body.strip()

    def next_page(self, html: str, url: str) -> str | None:
        """The next SUB-PAGE of the same chapter, or None at the chapter's end."""
        nxt = self._next_anchor(html, url)
        if not nxt:
            return None
        base = re.sub(r"(_\d+)?\.html.*$", "", urlparse(url).path)
        if re.fullmatch(re.escape(base) + r"_\d+\.html", urlparse(nxt).path):
            return canonical(nxt)
        return None


@dataclass
class XstimeAdapter:
    """xstime.com (小说时光, mobile site): static simplified-Chinese HTML.

    * Catalog: /index/<book>/ then /index/<book>/<N>/, 50 chapters each, listed in a <select>.
    * Chapter: /read/<book>/<cid>.html, then <cid>_2.html… via the #next_url anchor.
    """

    _NEGATIVE = {start + i: chr(65 + i) for start in (0x1F150, 0x1F170) for i in range(26)}

    def can_handle(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return host == "xstime.com" or host.endswith(".xstime.com")

    def parse_listing(self, html: str, url: str, host: str):
        soup = BeautifulSoup(html, "html.parser")
        book = re.match(r"/(?:book|index|read)/(\d+)", urlparse(url).path)
        if not book:
            return "", [], []
        book_id = book.group(1)
        heading = soup.select_one(f"h1 a[href*='/book/{book_id}']")
        title = heading.get_text(" ", strip=True) if heading else (
            soup.title.get_text(" ", strip=True) if soup.title else "")
        found: dict[str, Link] = {}
        for a in soup.select(f"a[href*='/read/{book_id}/']"):
            absolute = canonical(urljoin(url, a["href"].strip()))
            text = " ".join(a.stripped_strings)
            number = re.search(r"第\s*(\d+)\s*章", text)
            # Unnumbered links are buttons ("start reading") or author notices.
            if number and re.search(r"/\d+\.html$", urlparse(absolute).path):
                found.setdefault(absolute, Link(absolute, text[:500], int(number.group(1))))
        if not urlparse(url).path.startswith("/index/"):
            return title, list(found.values()), [canonical(urljoin(url, f"/index/{book_id}/"))]
        # Forward only: the last page must expose no next link, or discovery reports page_limit.
        options = soup.select("#indexselect option[value]")
        current = next((i for i, o in enumerate(options) if o.has_attr("selected")), len(options))
        next_links = [canonical(urljoin(url, o["value"])) for o in options[current + 1:]]
        return title, list(found.values()), next_links

    def extract_chapter(self, html: str):
        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one("#novelcontent .articlecontent") or soup.select_one("#novelcontent")
        if node is None:
            raise ValueError("Không tìm thấy nội dung chương xstime.")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        kept: list[str] = []
        for p in node.select("p"):
            text = " ".join(p.stripped_strings)
            # The watermark is spelled with spaces and fancy Unicode letters. NFKC folds most of
            # them, but not the negative circled/squared capitals (🅧, 🅢).
            plain = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text.translate(self._NEGATIVE))).lower()
            if not plain or "本章未完" in plain or re.match(r"第\d+章.*\(第\d+/\d+页\)$", plain):
                continue
            if "xstime" in plain and len(plain) < 40:
                continue
            kept.append(text)
        if not kept:
            raise ValueError("Nội dung chương xstime trống.")
        return title, "\n\n".join(kept)

    def next_page(self, html: str, url: str) -> str | None:
        """The next SUB-PAGE of the same chapter, or None at the chapter's end."""
        anchor = BeautifulSoup(html, "html.parser").select_one("a#next_url[href]")
        if not anchor:
            return None
        nxt = urljoin(url, anchor["href"].strip())
        base = re.sub(r"(_\d+)?\.html$", "", urlparse(url).path)
        if re.fullmatch(re.escape(base) + r"_\d+\.html", urlparse(nxt).path):
            return canonical(nxt)
        return None


_CN_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2, "兩": 2}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000, "萬": 10000}


def chinese_number(text: str) -> int | None:
    """'126' / '一百二十六' / '二〇一' -> int; None when it isn't a number."""
    text = text.strip()
    if text.isdigit():
        return int(text)
    if text and all(ch in _CN_DIGIT for ch in text):  # positional: 二〇一
        return int("".join(str(_CN_DIGIT[ch]) for ch in text))
    total = section = digit = 0
    for ch in text:
        if ch in _CN_DIGIT:
            digit = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            if _CN_UNIT[ch] >= 10000:
                total, section = (total + section + digit) * _CN_UNIT[ch], 0
            else:
                section += (digit or (1 if ch == "十" else 0)) * _CN_UNIT[ch]
            digit = 0
        else:
            return None
    return (total + section + digit) or None


@dataclass
class TwkanAdapter:
    """twkan.com (台灣小說網): static traditional-Chinese HTML, Cloudflare-fronted.

    * Book page /book/<id>.html lists only the latest chapters; the full catalog is the
      AJAX fragment /ajax_novels/chapterlist/<id>.html (all chapters, ascending).
    * Chapter: /txt/<id>/<cid>; body is the single class-less <div> inside .txtnav.
    """

    _AD = re.compile(r"首發|twkan|台灣小說網|請記住|本章未完|最新章節|手打|加更|催更|禮物", re.I)

    def can_handle(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return host == "twkan.com" or host.endswith(".twkan.com")

    def parse_listing(self, html: str, url: str, host: str):
        soup = BeautifulSoup(html, "html.parser")
        match = re.search(r"/(?:book|txt)/(\d+)|/chapterlist/(\d+)", urlparse(url).path)
        if not match:
            return "", [], []
        book_id = match.group(1) or match.group(2)
        heading = soup.select_one("h1")
        og = soup.select_one("meta[property='og:title']")
        title = heading.get_text(" ", strip=True) if heading else (og["content"] if og and og.get("content") else "")
        found: dict[str, Link] = {}
        for a in soup.select("a[href]"):
            absolute = canonical(urljoin(url, a["href"].strip()))
            if f"/txt/{book_id}/" not in absolute:
                continue
            text = " ".join(a.stripped_strings)
            number = re.match(r"第\s*([0-9零〇一二两兩三四五六七八九十百千万萬]+)\s*章", text)
            index = chinese_number(number.group(1)) if number else None
            if index:
                found.setdefault(absolute, Link(absolute, text[:500], index))
        links = sorted(found.values(), key=lambda link: link.chapter_index)
        next_links = []
        if "/ajax_novels/" not in urlparse(url).path:
            next_links = [canonical(urljoin(url, f"/ajax_novels/chapterlist/{book_id}.html"))]
        return title, links, next_links

    def extract_chapter(self, html: str):
        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one(".txtnav")
        if node is None:
            raise ValueError("Không tìm thấy nội dung chương twkan.")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        for junk in node.select("script,style,ins,h1,.txtinfo,.txtcenter,.txtad"):
            junk.decompose()
        body = [d for d in node.find_all("div", recursive=False) if not d.get("class")]
        if body:
            node = max(body, key=lambda d: len(d.get_text("")))
        for br in node.select("br"):
            br.replace_with("\n")
        lines = [ln.strip() for ln in node.get_text("").split("\n")]
        text = "\n\n".join(ln for ln in lines if ln and not self._AD.search(unicodedata.normalize("NFKC", ln)))
        if len(text) < 200:
            raise ValueError("Nội dung chương twkan quá ngắn hoặc trống.")
        return title, text


def _host_in(url: str, domains: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def _vn_chapter_links(root, url: str, host: str, slug: str) -> list[Link]:
    """Chapter anchors of one book: /<slug>/chuong-<N>…; unnumbered extras get index 0."""
    found: dict[str, Link] = {}
    for a in root.select("a[href*='/chuong-']"):
        absolute = canonical(urljoin(url, a["href"].strip()))
        parsed = urlparse(absolute)
        match = re.match(r"/([^/]+)/chuong-(\d+)?", parsed.path)
        if not match or parsed.netloc != host or (slug and match.group(1) != slug):
            continue
        text = " ".join(a.stripped_strings)
        found.setdefault(absolute, Link(absolute, text[:500], int(match.group(2) or 0)))
    return list(found.values())


# Lines holding nothing but other sites' names, e.g. "truyen full, truyenfull, truyenfullvn".
_VN_PROMO = re.compile(r"(?:[\s,]*truyen ?full[\w.]*)+[\s,.]*", re.I)


def _vn_chapter_body(html: str, selector: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    node = soup.select_one(selector)
    if node is None:
        raise ValueError("Không tìm thấy nội dung chương.")
    for junk in node.select("script,style,noscript,iframe,button"):
        junk.decompose()
    for br in node.select("br"):
        br.replace_with("\n")
    for p in node.select("p"):
        p.append("\n")
    lines = (re.sub(r"\s+", " ", line).strip() for line in node.get_text("").split("\n"))
    body = "\n\n".join(line for line in lines if line and not _VN_PROMO.fullmatch(line))
    if len(body) < 80:
        raise ValueError("Nội dung chương quá ngắn hoặc trống.")
    return title, body


@dataclass
class XszjAdapter:
    """xszj.org (小说之家): static simplified-Chinese HTML.

    * Catalog: /b/<book>/cs/<N>, 200 chapters each, listed in a <select>.
    * Chapter: /b/<book>/c/<cid>, then ?page=2… via the rel=next anchor.
    """

    def can_handle(self, url: str) -> bool:
        return _host_in(url, ("xszj.org",))

    def parse_listing(self, html: str, url: str, host: str):
        soup = BeautifulSoup(html, "html.parser")
        book = re.match(r"/b/(\d+)", urlparse(url).path)
        if not book:
            return "", [], []
        book_id = book.group(1)
        heading = soup.select_one(f"h1 a[href='/b/{book_id}']") or soup.select_one("h1")
        title = heading.get_text(" ", strip=True) if heading else ""
        found: dict[str, Link] = {}
        for a in soup.select(f"a[href*='/b/{book_id}/c/']"):
            absolute = canonical(urljoin(url, a["href"].strip()))
            text = " ".join(a.stripped_strings)
            number = re.match(r"第\s*(\d+)\s*章", text)
            if number:
                found.setdefault(absolute, Link(absolute, text[:500], int(number.group(1))))
        if "/cs/" not in urlparse(url).path:
            return title, list(found.values()), [canonical(urljoin(url, f"/b/{book_id}/cs/1"))]
        # Forward only, as for xstime: the last page must expose no next link.
        options = soup.select(f"option[value^='/b/{book_id}/cs/']")
        current = next((i for i, o in enumerate(options) if o.has_attr("selected")), len(options))
        return title, list(found.values()), [canonical(urljoin(url, o["value"])) for o in options[current + 1:]]

    def extract_chapter(self, html: str):
        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one("#booktxt")
        if node is None:
            raise ValueError("Không tìm thấy nội dung chương xszj.")
        heading = soup.select_one("h1")
        title = re.sub(r"（\d+/\d+）$", "", heading.get_text(" ", strip=True)) if heading else ""
        lines = (" ".join(p.stripped_strings) for p in node.select("p"))
        kept = [t for t in lines if t and not re.match(r"小说之家为广大书友|如果您觉得《.*请粘贴以下网址|（\s*本书网址", t)]
        if not kept:
            raise ValueError("Nội dung chương xszj trống.")
        return title, "\n\n".join(kept)

    def next_page(self, html: str, url: str) -> str | None:
        """The next SUB-PAGE of the same chapter, or None at the chapter's end."""
        anchor = BeautifulSoup(html, "html.parser").select_one("a[rel~=next][href*='?page=']")
        if not anchor:
            return None
        nxt = urljoin(url, anchor["href"].strip())
        return canonical(nxt) if urlparse(nxt).path == urlparse(url).path else None


class WetruyenAdapter:
    """wetruyen.com (formerly webtruyen/dtruyen) and truyenhoan.com share one template.

    Catalog /<slug>.<id>/ then /<slug>.<id>/trang-<N>/; chapters /<slug>/chuong-<N>.html.
    """

    def can_handle(self, url: str) -> bool:
        return _host_in(url, ("wetruyen.com", "truyenhoan.com"))

    def parse_listing(self, html: str, url: str, host: str):
        soup = BeautifulSoup(html, "html.parser")
        heading = soup.select_one("h1")
        title = heading.get_text(" ", strip=True) if heading else ""
        path = re.match(r"(/([^/]+)\.\d+)(?:/trang-(\d+))?/?$", urlparse(url).path)
        if not path:
            return title, [], []
        following = f"{path.group(1)}/trang-{int(path.group(3) or 1) + 1}"
        pages = {urlparse(canonical(urljoin(url, a["href"]))).path for a in soup.select("a[href*='/trang-']")}
        next_links = [canonical(urljoin(url, following + "/"))] if following in pages else []
        return title, _vn_chapter_links(soup, url, host, path.group(2)), next_links

    def extract_chapter(self, html: str):
        return _vn_chapter_body(html, "#chapter-c")


@dataclass
class MetruyenchuAdapter:
    """metruyenchu.com.vn: later catalog pages come as JSON from /get/listchap/<id>?page=N."""

    def can_handle(self, url: str) -> bool:
        return _host_in(url, ("metruyenchu.com.vn",))

    def parse_listing(self, html: str, url: str, host: str):
        parsed = urlparse(url)
        title, slug, current = "", "", 1
        if parsed.path.startswith("/get/listchap/"):
            try:
                html = json.loads(html)["data"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError("Mục lục metruyenchu trả về dữ liệu lạ.") from exc
            page = re.search(r"(?:^|&)page=(\d+)", parsed.query)
            current = int(page.group(1)) if page else 1
            root = BeautifulSoup(html, "html.parser")
        else:
            soup = BeautifulSoup(html, "html.parser")
            heading = soup.select_one("h1")
            title = heading.get_text(" ", strip=True) if heading else ""
            slug = parsed.path.strip("/").split("/")[0]
            root = soup.select_one("#chapter-list") or soup
        next_links = []
        for book_id, number in re.findall(r"page\((\d+),\s*(\d+)\)", str(root)):
            if int(number) == current + 1:
                next_links = [canonical(urljoin(url, f"/get/listchap/{book_id}?page={number}"))]
                break
        return title, _vn_chapter_links(root, url, host, slug), next_links

    def extract_chapter(self, html: str):
        # The newest chapter sits behind a code form. Not a ValueError: that would make
        # fetch_chapter retry in Chrome, which cannot help here.
        if re.search(r"id=[\"']formcode[\"']", html):
            raise RuntimeError("Chương này đang bị metruyenchu khoá bằng mã; sẽ thử lại ở lần quét sau.")
        return _vn_chapter_body(html, "#vungdoc .truyen")


# Sources shown in the admin "add novel" form. Generic adapters (Changjin/Xstime/Xszj/Twkan
# above, GenericSourceAdapter otherwise) already handle any domain, so this list is pure UI
# convenience — editable at runtime via /api/sources, persisted to data/sources.json, with
# this tuple only as the seed for a first run / a file that failed to parse.
_DEFAULT_SOURCES = [
    {"name": "Mê Truyện Chữ", "url": "https://metruyenchu.com.vn/", "language": "vi"},
    {"name": "Wetruyen", "url": "https://wetruyen.com/", "language": "vi"},
    {"name": "Truyện Hoàn", "url": "https://truyenhoan.com/", "language": "vi"},
    {"name": "长锦小说 (Changjin)", "url": "https://m.changjin.org/", "language": "zh"},
    {"name": "小说时光 (Xstime)", "url": "https://m.xstime.com/", "language": "zh"},
    {"name": "小说之家 (Xszj)", "url": "https://xszj.org/", "language": "zh"},
    {"name": "台灣小說網 (Twkan)", "url": "https://twkan.com/", "language": "zh"},
    # Từng là nguồn chính (copy thẳng bản dịch có sẵn), đã chủ động bỏ — xem commit 028bb7c.
    # Giữ lại đây ở trạng thái "blocked" để việc chặn crawl/theo dõi là cấu hình (sửa được ở
    # tab Nguồn), không còn là chuỗi "dichtienghoa" hardcode rải rác trong main.py.
    {"name": "dichtienghoa.net", "url": "https://dichtienghoa.net/", "language": "vi", "blocked": True},
]


def _sources_path():
    from .db import DATA
    return DATA / "sources.json"


def load_sources() -> list[dict]:
    path = _sources_path()
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return [dict(s) for s in _DEFAULT_SOURCES]


def save_sources(sources: list[dict]) -> None:
    _sources_path().write_text(json.dumps(sources, ensure_ascii=False, indent=2), encoding="utf-8")


def add_source(name: str, url: str, language: str, blocked: bool = False) -> list[dict]:
    sources = load_sources()
    sources = [s for s in sources if s["name"] != name]  # cùng tên = sửa lại, không bị trùng
    sources.append({"name": name, "url": url, "language": language, "blocked": blocked})
    save_sources(sources)
    return sources


def remove_source(name: str) -> list[dict]:
    sources = [s for s in load_sources() if s["name"] != name]
    save_sources(sources)
    return sources


def update_source(old_name: str, name: str, url: str, language: str, blocked: bool = False) -> list[dict]:
    """Sửa một nguồn, kể cả đổi tên: thay đúng vị trí cũ, không chỉ xoá rồi thêm cuối danh sách."""
    sources = load_sources()
    for i, s in enumerate(sources):
        if s["name"] == old_name:
            sources[i] = {"name": name, "url": url, "language": language, "blocked": blocked}
            save_sources(sources)
            return sources
    raise KeyError(old_name)


def is_domain_blocked(domain: str) -> bool:
    """True nếu domain khớp một nguồn đang đánh dấu blocked trong Nguồn truyện (tab Nguồn)."""
    domain = (domain or "").lower()
    if not domain:
        return False
    for s in load_sources():
        if not s.get("blocked"):
            continue
        host = urlparse(s["url"]).netloc.lower()
        host = host[4:] if host.startswith("www.") else host
        if host and host in domain:
            return True
    return False

ADAPTERS: list[SourceAdapter] = [ChangjinAdapter(), XstimeAdapter(), XszjAdapter(), TwkanAdapter(), WetruyenAdapter(),
                                 MetruyenchuAdapter(), GenericSourceAdapter()]


def register_adapter(adapter: SourceAdapter) -> None:
    ADAPTERS.insert(0, adapter)


def adapter_for(url: str) -> SourceAdapter:
    return next((adapter for adapter in ADAPTERS if adapter.can_handle(url)), ADAPTERS[-1])
