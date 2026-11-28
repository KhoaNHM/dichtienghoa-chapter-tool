"""Generic, framework-agnostic discovery for JavaScript-rendered novel sites.

Many sources (Nuxt, Next.js, generic SPAs) render their chapter list from an
embedded JSON/state blob instead of plain <a href> links, so the anchor parser
finds nothing. This module works for *any* such site without per-site code:

1. Pull every embedded data blob (Nuxt `__NUXT_DATA__` devalue, Next.js
   `__NEXT_DATA__`, JSON-LD, any inline application/json, and `self.__next_f`
   streamed chunks).
2. Collect dict records that look like a chapter (a title-ish field plus an
   identifier / number / relative link).
3. Build each chapter's URL *dynamically*:
   - use an explicit relative/same-host link field if present, otherwise
   - derive a URL template from a real anchor on the page that already points
     at one of the records, then apply that template to every sibling record
     (records sharing the same field signature).

No CAPTCHA is solved and no URL is invented: a record only becomes a chapter if
its id/slug matches a real link pattern already present on the page.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .crawler import Link, canonical

TITLE_KEYS = ("title", "name", "chaptername", "chaptertitle", "label", "heading", "text")
SLUG_KEYS = ("slug", "href", "link", "path", "permalink", "url", "canonicalurl", "route", "to")
ID_KEYS = ("id", "chapterid", "_id", "uuid", "key", "hash")
NUMBER_KEYS = ("number", "index", "order", "ordinal", "chapter", "chapterindex", "seq", "no", "num", "position")
LOCK_KEYS = ("locked", "isvip", "vip", "ispaid", "paid", "premium")
UNLOCK_KEYS = ("free", "isfree", "unlocked", "globallyunlocked", "purchased", "owned", "hascontent", "readable")
_NUXT_WRAPPERS = {"ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef"}
_CHAPTERISH = re.compile(r"chapter|chap\b|chuong|chương|episode|ep\.?|tập|quyển|volume|vol\.?|第.*[章话話回]|화", re.I)


@dataclass
class Record:
    title: str
    number: int
    slug: str | None     # explicit relative/same-host link, if any
    ident: str | None    # id or slug token used for template matching
    locked: bool
    signature: frozenset  # the record's lowercased key set, used to group siblings


def _lower_keys(d: dict) -> dict:
    return {str(k).lower(): v for k, v in d.items()}


def resolve_nuxt(payload: list):
    """Resolve devalue-style references (dict/list values are indices into `payload`)."""
    def resolve(index, depth=0):
        if not isinstance(index, int) or index < 0 or index >= len(payload) or depth > 10:
            return None
        value = payload[index]
        if isinstance(value, dict):
            return {k: resolve(ref, depth + 1) for k, ref in value.items()}
        if isinstance(value, list):
            if len(value) == 2 and value[0] in _NUXT_WRAPPERS:
                return resolve(value[1], depth + 1)
            if value and value[0] == "Date" and len(value) > 1:
                return value[1]
            if value and value[0] in ("Set", "Map", "null", "NaN"):
                return None
            return [resolve(ref, depth + 1) for ref in value]
        return value
    return resolve


def _iter_blobs(html: str):
    """Yield decoded Python objects from every embedded data source on the page."""
    soup = BeautifulSoup(html, "html.parser")
    nuxt = soup.find("script", id="__NUXT_DATA__")
    if nuxt and nuxt.string:
        try:
            payload = json.loads(nuxt.string)
            if isinstance(payload, list):
                resolve = resolve_nuxt(payload)
                yield [resolve(i) for i in range(len(payload))]
        except (json.JSONDecodeError, RecursionError):
            pass
    for script in soup.find_all("script"):
        stype = (script.get("type") or "").lower()
        raw = script.string or script.get_text() or ""
        if script.get("id") == "__NUXT_DATA__" or not raw.strip():
            continue
        if script.get("id") == "__NEXT_DATA__" or stype in ("application/json", "application/ld+json"):
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue
        elif "__next_f" in raw or "__NUXT__" in raw:
            # Next.js streamed chunks: push("...json...") — pull out balanced JSON fragments.
            for fragment in re.findall(r"(\{.*?\}|\[.*?\])", raw):
                try:
                    yield json.loads(fragment)
                except json.JSONDecodeError:
                    continue


def _walk_dicts(obj, depth=0):
    if depth > 14:
        return
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_dicts(value, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_dicts(value, depth + 1)


def _first(d: dict, keys) -> object:
    for key in keys:
        if key in d and d[key] not in (None, "", []):
            return d[key]
    return None


def _as_record(raw: dict) -> Record | None:
    d = _lower_keys(raw)
    title = _first(d, TITLE_KEYS)
    if not isinstance(title, (str, int, float)):
        return None
    title = str(title).strip()
    if not title or len(title) > 300:
        return None
    ident = _first(d, ID_KEYS)
    slug_val = _first(d, SLUG_KEYS)
    number_val = _first(d, NUMBER_KEYS)
    # A chapter record needs a way to be addressed: an id, or a usable slug/link.
    slug = None
    if isinstance(slug_val, str) and slug_val and not slug_val.startswith(("javascript:", "mailto:", "#", "data:")):
        slug = slug_val
    ident = str(ident) if isinstance(ident, (str, int)) and str(ident) else None
    if ident is None and slug is None:
        return None
    try:
        number = int(re.search(r"\d+", str(number_val)).group()) if number_val is not None else 0
    except (AttributeError, ValueError):
        number = 0
    if number == 0:
        m = re.search(r"\d+", title)
        number = int(m.group()) if m else 0
    locked = False
    lock = _first(d, LOCK_KEYS)
    if isinstance(lock, bool):
        locked = lock
    unlock = _first(d, UNLOCK_KEYS)
    if unlock is False and _first(d, UNLOCK_KEYS) is not None:
        locked = True
    if any(d.get(k) is True for k in ("globallyunlocked", "unlocked", "purchased", "owned")):
        locked = False
    return Record(title[:500], number, slug, ident, locked, frozenset(d.keys()))


def _collect_records(html: str) -> list[Record]:
    records: list[Record] = []
    seen: set[tuple] = set()
    for blob in _iter_blobs(html):
        for raw in _walk_dicts(blob):
            record = _as_record(raw)
            if not record:
                continue
            key = (record.ident, record.slug, record.title, record.number)
            if key in seen:
                continue
            seen.add(key)
            records.append(record)
    return records


def _same_host_path(value: str, base_url: str, host: str) -> str | None:
    absolute = urljoin(base_url, value)
    parsed = urlparse(absolute)
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host:
        return None
    return absolute


def _chapterish_count(records: list[Record], signature: frozenset) -> int:
    return sum(1 for r in records if r.signature == signature and r.ident
               and (_CHAPTERISH.search(r.title) or r.number > 0))


def _derive_template(records: list[Record], html: str, base_url: str, host: str):
    """Find a DOM anchor pointing at one of the records; return (template_fn, signature).

    template_fn(ident) -> absolute chapter URL. The template is the anchor's path with
    the matched id/slug token replaced, so every sibling record expands the same way.
    Among all anchors that match some record, pick the one whose sibling group is the
    largest and most chapter-like, so a stray nav link can't hijack the pattern.
    """
    soup = BeautifulSoup(html, "html.parser")
    idents: dict[str, Record] = {}
    for record in records:
        if record.ident and record.ident not in idents:
            idents[record.ident] = record
    best = None  # (score, template, signature)
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        absolute = _same_host_path(href, base_url, host)
        if not absolute:
            continue
        segments = [s for s in urlparse(absolute).path.split("/") if s]
        for pos, seg in enumerate(segments):
            record = idents.get(seg)
            if not record:
                continue
            signature = record.signature
            score = _chapterish_count(records, signature)
            if best and score <= best[0]:
                continue
            parsed, prefix, suffix = urlparse(absolute), segments[:pos], segments[pos + 1:]

            def template(ident: str, _p=parsed, _pre=prefix, _suf=suffix) -> str:
                path = "/" + "/".join([*_pre, ident, *_suf])
                return canonical(f"{_p.scheme}://{_p.netloc}{path}")

            best = (score, template, signature)
    if best:
        return best[1], best[2]
    return None, None


def discover_spa(html: str, base_url: str, host: str) -> list[Link]:
    """Return chapter Links from embedded page data, or [] if the page isn't a data-driven list."""
    records = _collect_records(html)
    if len(records) < 2:
        return []
    base_path = urlparse(urljoin(base_url, ".")).path
    links: dict[str, Link] = {}

    def add(url: str, record: Record) -> None:
        if record.locked:
            return
        url = canonical(url)
        path = urlparse(url).path.rstrip("/")
        # Skip self/catalog links (the listing or story root), keep only deeper chapter pages.
        if path in ("", base_path.rstrip("/"), urlparse(canonical(base_url)).path.rstrip("/")):
            return
        links.setdefault(url, Link(url, record.title, record.number))

    # 1) Records that already carry a usable relative/same-host link.
    for record in (r for r in records if r.slug):
        absolute = _same_host_path(record.slug, base_url, host)
        if absolute:
            add(absolute, record)

    # 2) Derive a URL template from a real anchor and expand its sibling records.
    template, signature = _derive_template(records, html, base_url, host)
    if template and signature is not None:
        for record in (r for r in records if r.signature == signature and r.ident):
            add(template(record.ident), record)

    if len(links) < 2:
        return []
    ordered = sorted(links.values(), key=lambda c: (c.chapter_index == 0, c.chapter_index, c.url))
    # Keep links that look like chapters (title signal or a numbered position); drop stray records.
    kept = [c for c in ordered if _CHAPTERISH.search(c.title) or c.chapter_index > 0]
    result = kept if len(kept) >= 2 else ordered
    return result
