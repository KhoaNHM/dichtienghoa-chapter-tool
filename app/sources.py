from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

from .crawler import Link, parse_page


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


ADAPTERS: list[SourceAdapter] = [GenericSourceAdapter()]


def register_adapter(adapter: SourceAdapter) -> None:
    ADAPTERS.insert(0, adapter)


def adapter_for(url: str) -> SourceAdapter:
    return next((adapter for adapter in ADAPTERS if adapter.can_handle(url)), ADAPTERS[-1])
