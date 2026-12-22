from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import json
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup
from openai import AsyncOpenAI

from .browser import VerificationTimeout


CHAPTER_HINT = re.compile(r"(?:chapter|chap\.?|episode|volume|chương|chuong|第\s*[\d一二三四五六七八九十百千]+\s*章|第.{0,8}话|話|回|화|capítulo|capitulo|(?:next|previous|prev)\s+chapter|chương\s+(?:trước|sau|tiếp))\s*[#№：:._-]*\s*\d*", re.I)
NEXT_HINT = re.compile(r"^(?:next|next chapter|older|›|»|→|sau|tiếp|trang sau|下一页|下一章|下页|siguiente|다음)", re.I)
PAGINATION_HINT = re.compile(r"(?:page|paged|p|pagina|trang|页|第\d+页)", re.I)
SKIP_EXT = re.compile(r"\.(?:jpg|jpeg|png|gif|webp|svg|css|js|pdf|zip|mp3|mp4)(?:$|\?)", re.I)

# Dấu hiệu nội dung hỏng: chương bị cắt giữa chừng (bản gõ tay dở dang), đoạn khoá VIP,
# hoặc quảng cáo chèn giữa chương (thường gặp trên các site mirror/番茄). Xem CLAUDE.md
# mục "Quy trình bắt buộc" — mấy dấu hiệu này trước giờ phải tự soát bằng mắt khi dịch.
BAD_CONTENT_HINT = re.compile(
    r"手打中|内容不完整|內容不完整|本章节?内容有缺失|本章未完|章节缺失|"
    r"本章为vip|本章節為vip|vip章节|vip章節|开通vip|開通vip|订阅后|訂閱後|加入书架试读|"
    r"退出阅读模式|退出閱讀模式|番茄小说|番茄小說|加更|催更|禮物|礼物",
    re.I,
)
MIN_CHAPTER_CHARS = 300  # ngắn hơn mức này rất có thể là chương bị cắt, không phải văn phong tác giả


def assess_raw_quality(text: str) -> str | None:
    """Trả lý do nếu nội dung thô có dấu hiệu lỗi (cắt ngang/VIP/quảng cáo); None nếu ổn.

    Không raise để không chặn job: gọi nơi lưu chương, đánh dấu raw_status="flagged"
    thay vì "saved" để chương này tự động bị loại khỏi hàng chờ dịch.
    """
    hit = BAD_CONTENT_HINT.search(text)
    if hit:
        return f"nghi lỗi nội dung (gặp cụm \"{hit.group(0)}\")"
    if len(text) < MIN_CHAPTER_CHARS:
        return f"nội dung quá ngắn ({len(text)} ký tự), có thể bị cắt giữa chừng"
    return None


@dataclass
class Link:
    url: str
    title: str
    chapter_index: int


def canonical(url: str) -> str:
    parsed = urlparse(urldefrag(url).url)
    query = "&".join(x for x in parsed.query.split("&") if not x.lower().startswith(("utm_", "fbclid=", "ref=")))
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path.rstrip("/") or "/", "", query, ""))


_DNS_CACHE: dict[tuple[str, int], tuple[float, str | None]] = {}


def validate_public_url(url: str) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Chỉ hỗ trợ URL HTTP hoặc HTTPS.")
    if p.username or p.password:
        raise ValueError("Không truyền thông tin đăng nhập trong URL.")
    key = (p.hostname, p.port or (443 if p.scheme == "https" else 80))
    cached = _DNS_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        if cached[1]:
            raise ValueError(cached[1])
        return
    error: str | None = None
    try:
        for item in socket.getaddrinfo(*key):
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                error = f"{p.hostname} đang phân giải tới địa chỉ không công khai ({ip}); crawler đã chặn URL này để bảo vệ máy local."
                break
    except socket.gaierror as exc:
        raise ValueError(f"Không phân giải được tên miền: {exc}") from exc
    _DNS_CACHE[key] = (time.monotonic(), error)
    if error:
        raise ValueError(error)


def parse_page(document: str, current_url: str, root_host: str) -> tuple[str, list[Link], list[str]]:
    soup = BeautifulSoup(document, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    chapters: list[Link] = []
    crawl_links: list[str] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        href = a.get("href", "").strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        absolute = canonical(urljoin(current_url, href))
        parsed = urlparse(absolute)
        if parsed.netloc != root_host or SKIP_EXT.search(parsed.path):
            continue
        text = " ".join(a.stripped_strings) or a.get("title", "")
        idx_match = re.search(r"\d+", text) or re.search(r"(?:chapter|chap|ch|episode|chương|第)(?:[-_/ ]*)(\d+)", parsed.path, re.I)
        has_chapter_signal = bool(CHAPTER_HINT.search(text) or re.search(r"(?:chapter|chap|episode|chương|第\d+章|\d+)", parsed.path, re.I) or text.strip().isdigit())
        if has_chapter_signal and len(parsed.path.strip("/").split("/")) >= 1 and absolute not in seen:
            seen.add(absolute)
            digits = re.search(r"\d+", idx_match.group(0)) if idx_match else None
            chapters.append(Link(absolute, text[:500], int(digits.group(0)) if digits else 0))
        label = (text + " " + a.get("rel", [""])[0]).strip()
        is_next = bool(NEXT_HINT.search(label)) or a.get("rel") == ["next"]
        is_page = bool(PAGINATION_HINT.search(label) or PAGINATION_HINT.search(href))
        if text.strip().isdigit() and parsed.path.startswith(urlparse(current_url).path.rstrip("/") + "/"):
            is_page = True
        same_section = urlparse(current_url).path.rsplit("/", 1)[0] == parsed.path.rsplit("/", 1)[0]
        if (is_next or is_page) and absolute != canonical(current_url):
            crawl_links.append(absolute)
        elif same_section and (parsed.query or re.search(r"/page/\d+", parsed.path, re.I)):
            crawl_links.append(absolute)
    return title, chapters, crawl_links


async def ai_classify_links(document: str, page_url: str, host: str) -> tuple[list[Link], list[str]]:
    """Local-only fallback to classify candidate links on unfamiliar source layouts."""
    soup = BeautifulSoup(document, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    candidates = []
    for a in soup.select("a[href]")[:120]:
        href = a.get("href", "").strip()
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        absolute = canonical(urljoin(page_url, href))
        if urlparse(absolute).netloc != host:
            continue
        candidates.append({"url": absolute, "text": " ".join(a.stripped_strings)[:160]})
    if not candidates:
        return [], []
    # Model dịch (Hy-MT) phân loại link sai, trả danh sách thiếu chương -> cần model đa năng riêng.
    model = os.environ.get("LOCAL_AI_LINK_MODEL")
    if not model:
        return [], []
    base = os.environ.get("LOCAL_AI_BASE_URL", "http://127.0.0.1:11434/v1")
    client = AsyncOpenAI(base_url=base, api_key=os.environ.get("LOCAL_AI_API_KEY", "local"), timeout=45)
    prompt = ("Classify links from a novel website page. Return only JSON: "
              '{"chapters":[{"url":"...","title":"...","index":1}],"pagination":["..."]}. '
              "Only select links that clearly point to a novel chapter or another catalog/pagination page. "
              "Do not invent URLs. Keep URLs exactly as provided.\n"
              f"Page URL: {page_url}\nPage title: {title}\nLinks: {json.dumps(candidates, ensure_ascii=False)}")
    try:
        response = await client.chat.completions.create(
            model=model, temperature=0,
            messages=[{"role": "system", "content": "Return valid JSON only."},
                      {"role": "user", "content": prompt}],
        )
        raw = response.choices[0].message.content or "{}"
        parsed = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    except Exception:
        return [], []
    found = []
    for item in parsed.get("chapters", []):
        url = canonical(str(item.get("url", "")))
        if urlparse(url).netloc == host and url in {x["url"] for x in candidates}:
            try:
                index = int(item.get("index") or 0)
            except (ValueError, TypeError):
                index = 0
            found.append(Link(url, str(item.get("title", ""))[:500], index))
    pages = []
    candidate_urls = {x["url"] for x in candidates}
    for url in parsed.get("pagination", []):
        value = canonical(str(url))
        if urlparse(value).netloc == host and value in candidate_urls:
            pages.append(value)
    return found, pages


class ChallengeRequired(Exception):
    """The HTTP client received a bot/human-verification page instead of content."""


CHALLENGE_MARKERS = re.compile(r"cf_chl_opt|challenge-platform|cf-browser-verification|<title>\s*(?:just a moment|attention required)", re.I)
BROWSER_HOSTS: set[str] = set()  # hosts that must go through the shared browser for this app run
_LAST_HIT: dict[str, float] = {}
_HOST_LOCKS: dict[str, asyncio.Lock] = {}
MIN_DELAY = float(os.environ.get("NOVEL_MIN_DELAY", "0.4"))
# Hosts that rate-limit harder than the default pace (xszj sends x-ratelimit-limit: 40).
HOST_MIN_DELAY = {"xszj.org": 2.0}


async def throttle(host: str) -> None:
    """Pace request *starts* per host so concurrent workers don't burst the origin.

    A per-host lock makes the spacing exact even with many downloads in flight; the
    fetches themselves still overlap. The gap is small because, once a clearance
    cookie is minted, the curl tier is cheap and safe to run faster.
    """
    lock = _HOST_LOCKS.get(host)
    if lock is None:
        lock = _HOST_LOCKS.setdefault(host, asyncio.Lock())
    async with lock:
        wait = _LAST_HIT.get(host, 0) + max(MIN_DELAY, HOST_MIN_DELAY.get(host, 0)) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_HIT[host] = time.monotonic()


_CLIENTS: dict[tuple[int, str | None], httpx.AsyncClient] = {}


def _shared_client() -> httpx.AsyncClient:
    """One pooled client per event loop (+proxy), so parallel downloads reuse
    keep-alive connections instead of paying a fresh TLS handshake per request.
    Measured on changjin: ~4s/request with a client per call under 16-way
    concurrency vs ~1s with a shared pool."""
    proxy = os.environ.get("NOVEL_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    key = (id(asyncio.get_running_loop()), proxy)
    client = _CLIENTS.get(key)
    if client is None or client.is_closed:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; NovelEditor/1.0; +local-user-agent)"}
        client = httpx.AsyncClient(follow_redirects=False, headers=headers, proxy=proxy,
                                   limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
        _CLIENTS[key] = client
    return client


async def fetch_html(url: str, timeout: float = 25) -> tuple[str, str]:
    validate_public_url(url)
    client = _shared_client()
    target = url
    for redirect in range(6):
        validate_public_url(target)
        response = None
        for attempt in range(2):
            try:
                response = await client.get(target, timeout=timeout)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout):
                if attempt == 1:
                    raise
                await asyncio.sleep(0.4 + random.random() * 0.15)
        if response is None:
            raise httpx.ConnectError("No response after retries")
        if response.is_redirect:
            target = urljoin(target, response.headers.get("location", ""))
            continue
        if response.headers.get("cf-mitigated") == "challenge" or (
                response.status_code in (403, 429, 503) and CHALLENGE_MARKERS.search(response.text[:20000])):
            raise ChallengeRequired(f"HTTP {response.status_code} verification page")
        response.raise_for_status()
        break
    else:
        raise ValueError("Website chuyển hướng quá nhiều lần.")
    if len(response.content) > 12_000_000:
        raise ValueError("Trang vượt quá giới hạn tải 12 MB.")
    encoding = response.encoding or "utf-8"
    document = response.content.decode(encoding, errors="replace")
    if CHALLENGE_MARKERS.search(document[:20000]) and len(document) < 60000:
        raise ChallengeRequired("verification page served with HTTP 200")
    return document, str(response.url)


StatusCallback = Callable[[str], Awaitable[None]]


async def render_html(url: str, interactive: bool = True, on_status: StatusCallback | None = None,
                      expand: bool = True) -> tuple[str, str]:
    """Load a page in the shared, human-verified browser session."""
    from .browser import session
    validate_public_url(url)
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Cần cài Playwright để đọc trang JavaScript: pip install playwright && playwright install chromium") from exc
    await throttle(urlparse(url).netloc.lower())
    return await session.fetch(url, on_status=on_status, expand=expand, guard=validate_public_url)


NEEDS_CLIENT: set[str] = set()   # hosts where plain httpx fails but the impersonating client works


async def _try_curl(url: str) -> tuple[str, str] | None:
    """Tier 2: browserless fetch with a Chrome TLS fingerprint + any minted cookies."""
    from . import httpclient
    if not httpclient.available():
        return None
    result = await asyncio.to_thread(httpclient.fetch, url)
    if result is None or result.is_challenge or result.status >= 400 or len(result.text) < 200:
        return None
    if CHALLENGE_MARKERS.search(result.text[:20000]) and len(result.text) < 60000:
        return None
    return result.text, result.final_url


async def fetch_page(url: str, on_status: StatusCallback | None = None, expand: bool = False) -> tuple[str, str, bool]:
    """Fetch a page via the cheapest tier that works for its host.

    Tier 1 plain httpx -> Tier 2 curl_cffi (Chrome fingerprint, reuses browser-minted
    cookies) -> Tier 3 the real browser (solves a challenge once, then mints cookies so
    later requests drop back to Tier 2). Returns (html, final_url, via_browser).
    """
    host = urlparse(url).netloc.lower()

    # Tier 1: plain httpx — only while the host hasn't already proven it needs more.
    if host not in NEEDS_CLIENT and host not in BROWSER_HOSTS:
        await throttle(host)
        try:
            document, final_url = await fetch_html(url)
            return document, final_url, False
        except (ChallengeRequired, httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                httpx.RemoteProtocolError, httpx.HTTPStatusError) as http_error:
            if isinstance(http_error, httpx.HTTPStatusError) and http_error.response.status_code not in (403, 429, 503):
                raise
            NEEDS_CLIENT.add(host)
            if on_status:
                await on_status(f"{host}: plain HTTP blocked ({type(http_error).__name__}); trying Chrome-fingerprint client.")

    # Tier 1.5: the host already has a human-verified browser tab -> fetch from inside it
    # (same-origin fetch, no navigation), so chapters after the first never re-challenge.
    from .browser import session as _session
    if not expand and _session.has_anchor(url):
        await throttle(host)
        try:
            got = await _session.fetch_in_page(url, guard=validate_public_url)
        except Exception:
            got = None
        if got is not None:
            return got[0], got[1], True

    # Tier 2: curl_cffi impersonation (browserless). Works outright for TLS/fingerprint
    # blocks, and for challenge sites once the browser has minted a clearance cookie.
    if host not in BROWSER_HOSTS:
        await throttle(host)
        curl_result = await _try_curl(url)
        if curl_result is not None:
            return curl_result[0], curl_result[1], False
        from . import httpclient
        if httpclient.available() and on_status and host not in BROWSER_HOSTS:
            await on_status(f"{host}: verification needed; opening browser once to pass it.")
        BROWSER_HOSTS.add(host)

    # Tier 3: real browser — solve the challenge, render JS, and mint cookies for Tier 2.
    try:
        document, final_url = await render_html(url, on_status=on_status, expand=expand)
    except VerificationTimeout:
        raise
    except Exception as browser_error:
        raise RuntimeError(
            f"Browser session failed ({type(browser_error).__name__}: {browser_error}). If Chrome kept showing the "
            "verification page, complete it there and press Check again; otherwise check network/ISP filtering "
            "or configure NOVEL_PROXY_URL to a proxy you trust."
        ) from browser_error
    # If the browser handed usable cookies to the client tier, let later pages skip the browser.
    from . import httpclient
    if httpclient.available() and httpclient.has_clearance(host):
        BROWSER_HOSTS.discard(host)
        NEEDS_CLIENT.add(host)
    return document, final_url, True


def _parse_listing_page(adapter, document: str, final_url: str, host: str, first_page: bool):
    title, found, next_links = adapter.parse_listing(document, final_url, host)
    if first_page and not found:
        direct_chapter = chapter_page_info(document, final_url)
        if direct_chapter:
            # A chapter URL was pasted: keep it and continue from the book's catalog page.
            chapter_title, chapter_number = direct_chapter
            found.append(Link(canonical(final_url), chapter_title, chapter_number))
            parsed_url = urlparse(final_url)
            path_parts = [part for part in parsed_url.path.split("/") if part]
            parent_path = "/" + "/".join(path_parts[:-1])
            next_links.append(canonical(urlunparse((parsed_url.scheme, parsed_url.netloc, parent_path, "", "page=1", ""))))
    return title, found, next_links


def _bump_page_url(url: str) -> str | None:
    """Synthesize the next sequential listing page by incrementing ?page=N (or adding page=2).

    SPA catalogs (e.g. dichtienghoa) render pagination as JS buttons with no real <a href>,
    so the anchor parser exposes no next-page link and discovery stops after page 1. This
    probes the next numeric page directly; an out-of-range page simply returns already-seen
    chapters, so the caller's dedup turns it into a no-op that ends the chain.
    """
    parsed = urlparse(url)
    page_val: str | None = None
    rest: list[str] = []
    for item in parsed.query.split("&"):
        if not item:
            continue
        key, _, value = item.partition("=")
        if key.lower() == "page":
            page_val = value
        else:
            rest.append(item)
    try:
        nxt = (int(page_val) if page_val not in (None, "") else 1) + 1
    except ValueError:
        return None
    if nxt > 300:  # hard safety cap on how deep the probe may go
        return None
    rest.append(f"page={nxt}")
    return canonical(urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "&".join(rest), "")))


async def discover(start_url: str, max_pages: int = 500, on_status: StatusCallback | None = None) -> tuple[str, list[Link], str]:
    from .sources import adapter_for
    validate_public_url(start_url)
    adapter = adapter_for(start_url)
    host = urlparse(start_url).netloc.lower()
    queue = [canonical(start_url)]
    visited: set[str] = set()
    chapters: dict[str, Link] = {}
    fetch_errors: list[str] = []
    book_title = ""
    stop_reason = "no_more_pagination_links"  # chỉ thành page_limit khi thật sự chạm max_pages (xem sau vòng lặp)
    while queue and len(visited) < max_pages:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        first_page = len(visited) == 1
        try:
            document, final_url, via_browser = await fetch_page(url, on_status=on_status, expand=True)
            title, found, next_links = _parse_listing_page(adapter, document, final_url, host, first_page)
            if first_page and not found and not via_browser:
                # Static HTML had no chapter links; the list may be rendered by JavaScript.
                document, final_url = await render_html(url, on_status=on_status, expand=True)
                title, found, next_links = _parse_listing_page(adapter, document, final_url, host, first_page)
            if first_page and not found:
                ai_found, ai_pages = await ai_classify_links(document, final_url, host)
                found.extend(ai_found)
                next_links.extend(x for x in ai_pages if x not in next_links)
            if not book_title:
                book_title = title
            before = len(chapters)
            for chapter in found:
                chapters.setdefault(chapter.url, chapter)
            contributed = len(chapters) - before
            for next_url in next_links:
                if next_url not in visited and next_url not in queue and len(queue) < 100:
                    queue.append(next_url)
            # SPA listings paginate via JS buttons (no <a href>), so no next-page anchor is
            # exposed. When this page gave new chapters but no pagination link, probe the next
            # numeric page; if that page is out of range it adds nothing and the chain stops.
            probe = _bump_page_url(final_url) if contributed and not next_links else None
            if probe and probe not in visited and probe not in queue and len(queue) < 100:
                queue.append(probe)
            if not next_links and not probe and chapters:
                stop_reason = "no_more_pagination_links"
        except VerificationTimeout:
            raise
        except Exception as exc:
            error_name = type(exc).__name__
            detail = str(exc).strip()
            if error_name in {"ConnectError", "ConnectTimeout", "ReadTimeout"}:
                detail = detail or "The HTTPS connection was reset or timed out before the page loaded."
            fetch_errors.append(f"{url}: {error_name}: {detail or 'request failed'}")
            continue
    if len(visited) >= max_pages:
        stop_reason = "page_limit"
    ordered = sorted(chapters.values(), key=lambda c: (c.chapter_index == 0, c.chapter_index, c.url))
    if not ordered:
        if fetch_errors:
            raise ValueError("Could not load any source pages. " + " | ".join(fetch_errors[:3]))
        raise ValueError("Không tìm thấy link chương. Thử dán trang mục lục hoặc kiểm tra website có yêu cầu đăng nhập/CAPTCHA không.")
    if fetch_errors:
        stop_reason = "fetch_errors"
    return book_title, ordered, stop_reason


def extract_content(document: str) -> tuple[str, str]:
    soup = BeautifulSoup(document, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for node in soup.select("script,style,noscript,svg,nav,header,footer,aside,form,button"):
        node.decompose()
    selectors = ["[class*=chapter-content]", "[class*=chapter_content]", "[class*=chapter-body]",
                 "[class*=reading-content]", "[class*=article-content]", "[class*=post-content]",
                 "[class*=entry-content]", "[id*=content]", "article", "main"]
    candidates = [soup.select_one(sel) for sel in selectors]
    candidates = [node for node in candidates if node]
    node = max(candidates, key=lambda n: len(n.get_text(" ", strip=True)), default=soup.body or soup)
    for br in node.select("br"):
        br.replace_with("\n")
    paragraphs = [" ".join(p.stripped_strings) for p in node.select("p")]
    text = "\n\n".join(p for p in paragraphs if p)
    if len(text) < 100:
        # No <p> structure (common on SPA chapters where each word is its own inline tag).
        # Join on "" so real whitespace text nodes between tags survive, then split on blank lines.
        raw = node.get_text("")
        blocks = re.split(r"\n{2,}", raw)
        if len(blocks) < 2:
            blocks = raw.split("\n")
        text = "\n\n".join(re.sub(r"[ \t ]+", " ", block).strip() for block in blocks if block.strip())
    if len(text) < 80:
        raise ValueError("Nội dung chương quá ngắn hoặc không tìm thấy; có thể trang cần JavaScript/login hoặc parser cần cấu hình.")
    return title, text


_COVER_META = ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src")


def extract_cover(document: str, base_url: str) -> str | None:
    """Find a novel cover image URL on a listing/detail page (og:image first)."""
    soup = BeautifulSoup(document, "html.parser")
    for prop in _COVER_META:
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content", "").strip():
            return urljoin(base_url, tag["content"].strip())
    link = soup.find("link", rel=lambda v: v and "image_src" in (v if isinstance(v, str) else " ".join(v)))
    if link and link.get("href"):
        return urljoin(base_url, link["href"].strip())
    for sel in ("[class*=cover] img", "[class*=thumb] img", "[class*=poster] img",
                "[class*=book] img", "[itemprop=image]", "article img"):
        img = soup.select_one(sel)
        if img:
            src = img.get("src") or img.get("data-src") or img.get("data-original") or img.get("content")
            if src and not src.startswith("data:"):
                return urljoin(base_url, src.strip())
    return None


# Chinese site categories -> Hán-Việt genre names. "Other" buckets map to "" (dropped).
_GENRE_VI = {"玄幻": "Huyền huyễn", "奇幻": "Kỳ huyễn", "武侠": "Võ hiệp", "武俠": "Võ hiệp",
             "修真": "Tu chân", "仙侠": "Tiên hiệp", "仙俠": "Tiên hiệp", "都市": "Đô thị",
             "言情": "Ngôn tình", "历史": "Lịch sử", "曆史": "Lịch sử", "歷史": "Lịch sử",
             "军事": "Quân sự", "軍事": "Quân sự", "科幻": "Khoa huyễn", "网游": "Võng du",
             "網遊": "Võng du", "游戏": "Trò chơi", "悬疑": "Huyền nghi", "懸疑": "Huyền nghi",
             "灵异": "Linh dị", "靈異": "Linh dị", "穿越": "Xuyên việt", "重生": "Trọng sinh",
             "末世": "Mạt thế", "女生": "Nữ sinh", "同人": "Đồng nhân", "其他": "", "其它": ""}


def _genre_vi(raw: str) -> list[str]:
    """'玄幻奇幻' -> ['Huyền huyễn', 'Kỳ huyễn']; unknown Chinese text is kept as-is."""
    raw = re.sub(r"(小说|小說)$", "", raw.strip())
    found = [vi for cn, vi in _GENRE_VI.items() if cn in raw]
    if found:
        return [g for g in dict.fromkeys(found) if g]
    return [raw] if raw else []


def extract_book_meta(document: str) -> dict[str, str]:
    """Original (Chinese) title, author and genres ("A, B") from a novel's detail page; "" when not found."""
    soup = BeautifulSoup(document, "html.parser")

    def meta(name: str) -> str:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        return (tag.get("content") or "").strip() if tag else ""

    def text(selector: str) -> str:
        tag = soup.select_one(selector)
        return tag.get_text(" ", strip=True) if tag else ""

    # <meta name="author"> is skipped on purpose: sites put their own name there.
    author = meta("og:novel:author") or re.sub(r"^(Tác giả|作者)\s*[:：]\s*", "", text("p.author"))
    if not author:
        found = re.search(r"tác giả ([^.]+)\.|由作家(.+?)所作", meta("description"))
        author = (found.group(1) or found.group(2)) if found else ""
    original = meta("og:novel:book_name") or text(".original-title .chinese-text")
    if not re.search(r"[一-鿿]", original):
        original = ""
    genres = [t.get_text(strip=True) for t in soup.select(".genre-tag")]
    if not genres:
        category = meta("og:novel:category")
        if not category:
            found = re.search(r"本书属于(\S+?)[,，。]", meta("description"))
            category = found.group(1) if found else ""
        genres = _genre_vi(category)
    genres = [g for g in dict.fromkeys(genres) if g][:6]
    return {"author": author.strip()[:255], "original_title": original[:500], "genres": ", ".join(genres)[:255]}


async def download_image(url: str, referer: str = "", timeout: float = 25) -> tuple[bytes, str] | None:
    """Download an image with a browser-like UA/Referer. Returns (bytes, content_type) or None."""
    try:
        validate_public_url(url)
    except ValueError:
        return None
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
               "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
    if referer:
        headers["Referer"] = referer
    proxy = os.environ.get("NOVEL_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, headers=headers, proxy=proxy) as client:
            target = url
            for _ in range(5):
                validate_public_url(target)
                resp = await client.get(target)
                if resp.is_redirect:
                    target = urljoin(target, resp.headers.get("location", ""))
                    continue
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                data = resp.content
                if not ctype.startswith("image/") or len(data) < 500 or len(data) > 8_000_000:
                    return None
                return data, ctype
    except Exception:
        return None
    return None


_CJK_SRC = re.compile(r"[㐀-䶿一-鿿]")


def extract_chapter_cn(document: str) -> str | None:
    """Pull the ORIGINAL Chinese chapter text embedded in a convert-site page (dichtienghoa).

    These pages ship both the romanised Hán-Việt and the source Chinese inside the page's
    embedded data blobs. The chapter body is a single string that is predominantly Chinese
    with <br> paragraph breaks; we pick the longest such string, strip tags, and return it.
    Returns None when the page carries no Chinese body.
    """
    from .spa import _iter_blobs

    best = ""
    for blob in _iter_blobs(document):
        stack = [blob]
        while stack:
            cur = stack.pop()
            if isinstance(cur, str):
                hanzi = len(_CJK_SRC.findall(cur))
                if hanzi >= 50 and hanzi / max(len(cur), 1) > 0.25 and len(cur) > len(best):
                    best = cur
            elif isinstance(cur, dict):
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    if not best:
        return None
    text = re.sub(r"<br\s*/?>", "\n", best, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or None


def chapter_page_info(document: str, url: str) -> tuple[str, int] | None:
    """Recognize a directly pasted chapter page so discovery can start there."""
    soup = BeautifulSoup(document, "html.parser")
    heading = soup.select_one("h1, [class*=chapter-title], [class*=title]")
    title = " ".join(heading.stripped_strings)[:500] if heading else (soup.title.get_text(" ", strip=True) if soup.title else "")
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    last = parts[-1]
    explicit = re.search(r"(?:chapter|chap|episode|volume|chương|chuong)[-_ ]*(\d+)", last, re.I)
    numeric_slug = re.fullmatch(r"\d+", last)
    title_signal = bool(CHAPTER_HINT.search(title))
    try:
        _, body = extract_content(document)
    except ValueError:
        return None
    if not (explicit or numeric_slug or title_signal) or len(body) < 300:
        return None
    number_match = explicit or re.search(r"\d+", title) or numeric_slug
    try:
        number = int(number_match.group(1) if explicit else number_match.group(0)) if number_match else 0
    except (ValueError, TypeError):
        number = 0
    return title or last, number


async def fetch_chapter(url: str, on_status: StatusCallback | None = None) -> tuple[str, str]:
    from .sources import adapter_for
    adapter = adapter_for(url)
    document, final_url, via_browser = await fetch_page(url, on_status=on_status)
    try:
        title, body = adapter.extract_chapter(document)
    except ValueError:
        if via_browser:
            raise
        document, final_url = await render_html(final_url, on_status=on_status, expand=False)
        title, body = adapter.extract_chapter(document)

    # Some sources split one chapter across sequential sub-pages (e.g. changjin's
    # <cid>_2.html). When the adapter can point at the next sub-page, rejoin them so the
    # editor receives the whole chapter as one body. The title stays from the first page.
    next_page = getattr(adapter, "next_page", None)
    if callable(next_page):
        current_doc, current_url, seen = document, final_url, {canonical(final_url)}
        for _ in range(30):  # hard cap on sub-pages per chapter
            following = next_page(current_doc, current_url)
            if not following or following in seen:
                break
            seen.add(following)
            current_doc, current_url, _via = await fetch_page(following, on_status=on_status)
            try:
                _part_title, part = adapter.extract_chapter(current_doc)
            except ValueError as exc:
                # Fail the chapter so a later scan retries it; never save a truncated one.
                raise RuntimeError(f"Thiếu trang con {following}: {exc}") from exc
            if part:
                body = f"{body}\n\n{part}"
    return title, body
