"""SEO (robots, sitemap, trang truyện/chương render sẵn) + thống kê lượt truy cập."""
from __future__ import annotations

import hashlib
import unicodedata
import html
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, select

from .db import SessionLocal
from .models import Book, Chapter, Visit

router = APIRouter()
SITE_URL = os.environ.get("SITE_URL", "https://doc.vanmach.bid").rstrip("/")
SALT = os.environ.get("VISIT_SALT", "vanmach")
SITE_NAME = "Văn Mạch"

BOT_RE = re.compile(
    r"(googlebot|bingbot|duckduckbot|baiduspider|yandex|facebookexternalhit|twitterbot|slurp|applebot|"
    r"ahrefs|semrush|mj12bot|petalbot|bytespider|gptbot|claudebot|ccbot|bot\b|crawler|spider|curl|wget|python-requests|httpx|headless)", re.I)


def clean_title(t: str) -> str:
    """Bỏ hậu tố 'Đọc truyện dịch' mà nguồn gắn vào tên truyện."""
    return re.sub(r"\s*[-–|]\s*Đọc truyện dịch\s*$", "", t or "", flags=re.I).strip()


def slugify(t: str) -> str:
    t = clean_title(t).replace("đ", "d").replace("Đ", "D")
    t = re.sub(r"[(（].*?[)）]", " ", t)  # bỏ phần tên gốc Hán trong ngoặc
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()[:60].strip("-")
    return t or "truyen"


def book_path(book) -> str:
    return f"/truyen/{slugify(book.title)}-{book.id}"


def split_ref(ref: str) -> str:
    m = re.search(r"([0-9a-f]{32})$", ref)
    return m.group(1) if m else ref


def book_blurb(db, book, count: int) -> str:
    """Mô tả truyện: thể loại + đoạn mở đầu chương đầu đã dịch."""
    title = clean_title(book.title)
    first = db.scalar(select(Chapter).where(Chapter.book_id == book.id, Chapter.edit_status == "saved")
                      .order_by(Chapter.chapter_index).limit(1))
    excerpt = ""
    if first and first.polished_path and Path(first.polished_path).is_file():
        paras = [p.strip() for p in Path(first.polished_path).read_text(encoding="utf-8", errors="replace").splitlines() if p.strip()]
        if paras and paras[0].lower().lstrip("# ").startswith(("chương", "chuong")) and len(paras[0]) < 160:
            paras = paras[1:]
        excerpt = " ".join(paras[:3])
    title = re.sub(r"\s*[(（][^)）]*[一-鿿][^)）]*[)）]", "", title).strip()
    genres = ", ".join(g.strip() for g in (book.genres or "").split(",") if g.strip() and not re.search(r"[一-鿿]", g))
    head = f"Đọc truyện {title}" + (f" ({genres})" if genres else "") + f" bản dịch tiếng Việt, {count} chương."
    return (head + " " + excerpt)[:300]


def esc(s: str) -> str:
    return html.escape(s or "", quote=True)


def client_ip(request: Request) -> str:
    h = request.headers
    ip = h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip() or h.get("x-real-ip")
    return ip or (request.client.host if request.client else "")


def bot_name(ua: str) -> str:
    m = BOT_RE.search(ua or "")
    if m:
        return m.group(1).lower()[:40]
    return "" if ua else "no-ua"


def record_visit(request: Request, path: str, ref: str = "") -> None:
    ua = request.headers.get("user-agent", "")
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    vid = hashlib.sha256(f"{SALT}|{day}|{client_ip(request)}|{ua}".encode()).hexdigest()[:16]
    ref_host = urlparse(ref).netloc.lower()[:120] if ref else ""
    own = urlparse(SITE_URL).netloc
    if ref_host == own or ref_host.endswith("vanmach.bid"):
        ref_host = ""
    with SessionLocal() as db:
        db.add(Visit(ts=now, day=day, path=path[:300], visitor=vid, bot=bot_name(ua), ref=ref_host,
                    ip=client_ip(request)[:64], country=(request.headers.get("cf-ipcountry") or "")[:8]))
        db.commit()


# ---------- robots / sitemap ----------
@router.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return (f"User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api/\nDisallow: /v1\n\n"
            f"Sitemap: {SITE_URL}/sitemap.xml\n")


@router.get("/sitemap.xml")
def sitemap():
    urls = [f"<url><loc>{SITE_URL}/</loc><changefreq>daily</changefreq><priority>1.0</priority></url>"]
    with SessionLocal() as db:
        for b in db.scalars(select(Book)):
            urls.append(f"<url><loc>{SITE_URL}{book_path(b)}</loc><changefreq>daily</changefreq><priority>0.8</priority></url>")
        paths = {b.id: book_path(b) for b in db.scalars(select(Book))}
        for cid, bid in db.execute(select(Chapter.id, Chapter.book_id).where(Chapter.edit_status == "saved")
                                   .order_by(Chapter.book_id, Chapter.chapter_index)):
            if bid not in paths:
                continue
            urls.append(f"<url><loc>{SITE_URL}{paths[bid]}/{cid}</loc><changefreq>monthly</changefreq><priority>0.6</priority></url>")
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "\n".join(urls) + "\n</urlset>\n")
    return Response(xml, media_type="application/xml")


# ---------- trang render sẵn ----------
CSS = """:root{--bg:#0b0c10;--fg:#e8e6ef;--mut:#a9a7b8;--gold:#e8c372;--line:rgba(255,255,255,.1)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:18px/1.8 'Noto Serif',Georgia,serif}
a{color:var(--gold);text-decoration:none}a:hover{text-decoration:underline}
header,main,footer{max-width:760px;margin:0 auto;padding:16px 20px}header{display:flex;gap:16px;align-items:center;border-bottom:1px solid var(--line)}
header b{font-size:22px;color:#f6dca0}nav.crumb{color:var(--mut);font-size:14px}h1{line-height:1.3;font-size:30px;color:#fff;margin:.4em 0}
.meta{color:var(--mut);font-size:15px}.cover{float:right;width:150px;margin:0 0 12px 18px;border-radius:6px}
p{margin:0 0 1em}.pager{display:flex;justify-content:space-between;gap:12px;margin:28px 0;font-family:sans-serif;font-size:15px}
.pager a{padding:10px 16px;border:1px solid var(--line);border-radius:20px}.toc{columns:2 280px;font-size:16px;padding:0;list-style:none}
.toc li{break-inside:avoid;padding:2px 0}footer{color:var(--mut);font-size:13px;border-top:1px solid var(--line);margin-top:30px}"""


def page(title: str, desc: str, path: str, body: str, *, image: str = "", jsonld: str = "", og_type: str = "article") -> HTMLResponse:
    url = SITE_URL + path
    desc = re.sub(r"\s+", " ", desc).strip()[:300]
    img = f'<meta property="og:image" content="{esc(image)}"><meta name="twitter:image" content="{esc(image)}">' if image else ""
    ld = f'<script type="application/ld+json">{jsonld}</script>' if jsonld else ""
    doc = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title><meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{esc(url)}"><meta name="robots" content="index,follow,max-image-preview:large">
<meta property="og:site_name" content="{SITE_NAME}"><meta property="og:type" content="{og_type}">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{esc(url)}"><meta property="og:locale" content="vi_VN">{img}
<meta name="twitter:card" content="summary_large_image">{ld}<style>{CSS}</style></head><body>
<header><a href="/"><b>{SITE_NAME}</b></a><span class="meta">Đọc truyện dịch Hán–Việt</span></header>
<main>{body}</main><footer>© {SITE_NAME} · <a href="/">Trang chủ</a></footer></body></html>"""
    return HTMLResponse(doc)


def _json(obj: dict) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


@router.get("/truyen/{book_id}", response_class=HTMLResponse)
def book_page(book_id: str, request: Request):
    ref = book_id
    book_id = split_ref(ref)
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        if ref != f"{slugify(book.title)}-{book.id}":
            return RedirectResponse(book_path(book), status_code=301)
        chs = db.execute(select(Chapter.id, Chapter.chapter_index, Chapter.title).where(
            Chapter.book_id == book_id, Chapter.edit_status == "saved").order_by(Chapter.chapter_index)).all()
        title = clean_title(book.title) or "Truyện"
        author = book.author or ""
        cover = f"{SITE_URL}/api/books/{book.id}/cover" if book.cover_path else ""
        desc = book_blurb(db, book, len(chs))
        bp = book_path(book)
        toc = "".join(f'<li><a href="{bp}/{c.id}">Chương {c.chapter_index}: {esc(c.title)}</a></li>' for c in chs)
        body = (f'<nav class="crumb"><a href="/">Trang chủ</a> › {esc(title)}</nav>'
                + (f'<img class="cover" src="{esc(cover)}" alt="Bìa truyện {esc(title)}">' if cover else "")
                + f'<h1>{esc(title)}</h1><div class="meta">'
                + (f'Tác giả: {esc(author)} · ' if author else "")
                + (f'Thể loại: {esc(book.genres)} · ' if book.genres else "")
                + f'{"Đang ra" if book.ongoing else "Hoàn thành"} · {len(chs)} chương</div>'
                + (f'<p class="meta">Tên gốc: {esc(book.original_title)}</p>' if book.original_title else "")
                + f'<h2>Danh sách chương</h2><ul class="toc">{toc or "<li>Chưa có chương dịch.</li>"}</ul>')
        ld = _json({"@context": "https://schema.org", "@type": "Book", "name": title, "inLanguage": "vi",
                    **({"author": {"@type": "Person", "name": author}} if author else {}),
                    **({"image": cover} if cover else {}), "url": f"{SITE_URL}{bp}", "description": desc})
        return page(f"{title} - Đọc truyện dịch | {SITE_NAME}", desc, bp, body,
                    image=cover, jsonld=ld, og_type="book")


@router.get("/truyen/{book_id}/{chapter_id}", response_class=HTMLResponse)
def chapter_page(book_id: str, chapter_id: str, request: Request):
    ref = book_id
    book_id = split_ref(ref)
    with SessionLocal() as db:
        ch = db.get(Chapter, chapter_id)
        book = db.get(Book, book_id)
        if not ch or not book or ch.book_id != book_id or not ch.polished_path or not Path(ch.polished_path).is_file():
            raise HTTPException(404, "Không tìm thấy chương")
        bp = book_path(book)
        if ref != bp.rsplit("/", 1)[1]:
            return RedirectResponse(f"{bp}/{chapter_id}", status_code=301)
        text = Path(ch.polished_path).read_text(encoding="utf-8", errors="replace")
        nbr = {}
        for key, cmp, order in (("prev", Chapter.chapter_index < ch.chapter_index, Chapter.chapter_index.desc()),
                                ("next", Chapter.chapter_index > ch.chapter_index, Chapter.chapter_index.asc())):
            nbr[key] = db.scalar(select(Chapter.id).where(Chapter.book_id == book_id, Chapter.edit_status == "saved",
                                                           cmp).order_by(order).limit(1))
        btitle = clean_title(book.title) or "Truyện"
        cover = f"{SITE_URL}/api/books/{book.id}/cover" if book.cover_path else ""
        paras = [p.strip() for p in text.splitlines() if p.strip()]
        # Dòng đầu thường lặp tiêu đề chương → bỏ để không trùng với <h1>.
        if paras and paras[0].lower().lstrip("# ").startswith(("chương", "chuong")) and len(paras[0]) < 160:
            paras = paras[1:]
        ctitle = f"Chương {ch.chapter_index}: {ch.title}" if ch.title and not ch.title.lower().startswith(("chương", "chuong")) else (ch.title or f"Chương {ch.chapter_index}")
        desc = " ".join(paras[:3])[:200] or f"Đọc {ctitle} - {btitle}"
        pager = '<div class="pager">' + (f'<a href="{bp}/{nbr["prev"]}" rel="prev">← Chương trước</a>' if nbr["prev"] else "<span></span>") \
            + f'<a href="{bp}">Mục lục</a>' \
            + (f'<a href="{bp}/{nbr["next"]}" rel="next">Chương sau →</a>' if nbr["next"] else "<span></span>") + "</div>"
        body = (f'<nav class="crumb"><a href="/">Trang chủ</a> › <a href="{bp}">{esc(btitle)}</a></nav>'
                f'<h1>{esc(ctitle)}</h1>{pager}<article>' + "".join(f"<p>{esc(p)}</p>" for p in paras) + f"</article>{pager}")
        ld = _json({"@context": "https://schema.org", "@type": "Chapter", "name": ctitle, "inLanguage": "vi",
                    "isPartOf": {"@type": "Book", "name": btitle, "url": f"{SITE_URL}{bp}"},
                    "position": ch.chapter_index, "url": f"{SITE_URL}{bp}/{chapter_id}"})
        return page(f"{ctitle} - {btitle} | {SITE_NAME}", desc, f"{bp}/{chapter_id}", body,
                    image=cover, jsonld=ld)


# ---------- thống kê lượt truy cập ----------
_hits: dict[str, list[float]] = {}
TRACK_LIMIT, TRACK_WINDOW = 60, 60.0  # tối đa 60 lượt/phút mỗi IP


def rate_limited(key: str) -> bool:
    now = time.monotonic()
    if len(_hits) > 5000:  # dọn khoá cũ để không phình bộ nhớ
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > TRACK_WINDOW]:
            _hits.pop(k, None)
    bucket = [t for t in _hits.get(key, []) if now - t < TRACK_WINDOW]
    if len(bucket) >= TRACK_LIMIT:
        _hits[key] = bucket
        return True
    bucket.append(now)
    _hits[key] = bucket
    return False


class Track(BaseModel):
    path: str
    ref: str = ""


@router.post("/api/track", status_code=204)
def track(req: Track, request: Request):
    p = req.path.strip()
    if not p.startswith("/") or len(p) > 300:
        raise HTTPException(400, "path không hợp lệ")
    if rate_limited(client_ip(request)):
        raise HTTPException(429, "Quá nhiều yêu cầu")
    record_visit(request, p, req.ref)
    return Response(status_code=204)


@router.get("/api/visitors")
def visitors(limit: int = 100, bots: bool = False):
    """Lượt truy cập gần đây kèm IP; gộp thêm top IP trong 7 ngày."""
    limit = max(1, min(limit, 500))
    week = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    cond = Visit.bot != "" if bots else Visit.bot == ""
    with SessionLocal() as db:
        books = {k: clean_title(v) for k, v in db.execute(select(Book.id, Book.title)).all()}

        def label(path: str) -> str:
            parts = [x for x in path.strip("/").split("/") if x]
            if not parts or parts == ["v2"]:
                return "Trang chủ"
            bid = split_ref(parts[1]) if parts[0] in ("book", "truyen", "read") and len(parts) > 1 else None
            if bid in books:
                return ("Đọc chương · " if parts[0] == "read" or len(parts) > 2 else "Truyện · ") + (books[bid] or bid)
            return path
        rows = db.scalars(select(Visit).where(cond).order_by(Visit.id.desc()).limit(limit)).all()
        top = db.execute(select(Visit.ip, Visit.country, func.count().label("n"), func.max(Visit.ts))
                         .where(Visit.day >= week, cond, Visit.ip != "").group_by(Visit.ip)
                         .order_by(func.count().desc()).limit(15)).all()
        return {"recent": [{"ts": v.ts.isoformat() if v.ts else None, "ip": v.ip or "—", "country": v.country,
                            "label": label(v.path), "bot": v.bot, "ref": v.ref} for v in rows],
                "top_ips": [{"ip": ip, "country": c, "views": n, "last": t.isoformat() if t else None}
                            for ip, c, n, t in top]}


@router.get("/api/analytics")
def analytics(days: int = 30):
    days = max(1, min(days, 365))
    today = datetime.now(timezone.utc).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    human = Visit.bot == ""
    with SessionLocal() as db:
        def views(day_from: str, cond=human):
            return db.scalar(select(func.count()).where(Visit.day >= day_from, cond)) or 0

        def uniques(day_from: str):
            return db.scalar(select(func.count(func.distinct(Visit.visitor))).where(Visit.day >= day_from, human)) or 0
        t = today.isoformat()
        series = {d: (v, u) for d, v, u in db.execute(
            select(Visit.day, func.count(), func.count(func.distinct(Visit.visitor))).where(Visit.day >= since, human).group_by(Visit.day))}
        daily = [{"day": (today - timedelta(days=i)).isoformat(),
                  "views": series.get((today - timedelta(days=i)).isoformat(), (0, 0))[0],
                  "visitors": series.get((today - timedelta(days=i)).isoformat(), (0, 0))[1]} for i in range(days - 1, -1, -1)]
        top_raw = db.execute(select(Visit.path, func.count().label("n")).where(Visit.day >= since, human)
                             .group_by(Visit.path).order_by(func.count().desc()).limit(15)).all()
        books = {k: clean_title(v) for k, v in db.execute(select(Book.id, Book.title)).all()}
        top = []
        for path, n in top_raw:
            parts = [x for x in path.strip("/").split("/") if x]
            label = "Trang chủ" if not parts or parts == ["v2"] else path
            bid = split_ref(parts[1]) if parts and parts[0] in ("book", "truyen", "read") and len(parts) > 1 else None
            if bid in books:
                label = ("Đọc chương · " if parts[0] == "read" or len(parts) > 2 else "Truyện · ") + (books[bid] or bid)
            top.append({"path": path, "label": label, "views": n})
        refs = db.execute(select(Visit.ref, func.count()).where(Visit.day >= since, human, Visit.ref != "")
                          .group_by(Visit.ref).order_by(func.count().desc()).limit(10)).all()
        bots = db.execute(select(Visit.bot, func.count()).where(Visit.day >= since, Visit.bot != "")
                          .group_by(Visit.bot).order_by(func.count().desc()).limit(10)).all()
        week = (today - timedelta(days=6)).isoformat()
        indexable = (db.scalar(select(func.count()).where(Chapter.edit_status == "saved")) or 0) + (db.scalar(select(func.count()).select_from(Book)) or 0)
        return {"today": {"views": views(t), "visitors": uniques(t)},
                "week": {"views": views(week), "visitors": uniques(week)},
                "period": {"days": days, "views": views(since), "visitors": uniques(since)},
                "total_views": db.scalar(select(func.count()).where(human)) or 0,
                "daily": daily, "top_pages": top,
                "referrers": [{"host": h, "views": n} for h, n in refs],
                "bots": [{"name": b, "hits": n} for b, n in bots],
                "seo": {"site_url": SITE_URL, "indexable_pages": indexable + 1,
                        "sitemap": f"{SITE_URL}/sitemap.xml", "robots": f"{SITE_URL}/robots.txt"}}
