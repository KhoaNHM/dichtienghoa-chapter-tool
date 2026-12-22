from __future__ import annotations

import asyncio
import hashlib
import shutil
import subprocess
import json
import os
import uuid
import io
import zipfile
import logging
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, HttpUrl
from sqlalchemy import func, or_, select, text, update

from .browser import VerificationTimeout, session as browser_session
from .crawler import (assess_raw_quality, canonical, discover, download_image, extract_book_meta, extract_cover,
                      fetch_chapter, fetch_page, validate_public_url)
from .db import DATA, Base, SessionLocal, engine
from .editing import apply_glossary, polish, read_api_config, translate_title, write_api_config
from .llm_monitor import router as llm_router
from .models import Book, Chapter, Job, Watch, utcnow
from .sources import is_domain_blocked
from . import agent_run, auth, seo

ROOT = Path(__file__).resolve().parent.parent
scheduler = AsyncIOScheduler(timezone="UTC")
tasks: set[asyncio.Task] = set()
logger = logging.getLogger("novel_editor")
LOG_DIR = DATA / "logs"
LOG_FILE = LOG_DIR / "app.log"


def configure_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if any(getattr(handler, "baseFilename", None) == str(LOG_FILE) for handler in logger.handlers):
        return
    handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.propagate = True
    for name in ("uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).addHandler(handler)


def ensure_schema() -> None:
    """Add columns introduced after a DB was first created (SQLite has no auto-migrate)."""
    wanted = {"cover_url": "TEXT DEFAULT ''", "cover_path": "TEXT",
              "original_title": "TEXT DEFAULT ''", "author": "TEXT DEFAULT ''",
              "genres": "TEXT DEFAULT ''"}
    with engine.begin() as conn:
        have = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(books)").fetchall()}
        for col, decl in wanted.items():
            if col not in have:
                conn.exec_driver_sql(f"ALTER TABLE books ADD COLUMN {col} {decl}")
        vhave = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(visits)").fetchall()}
        for col in ("ip", "country"):
            if vhave and col not in vhave:
                conn.exec_driver_sql(f"ALTER TABLE visits ADD COLUMN {col} TEXT DEFAULT ''")


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    Base.metadata.create_all(engine)
    ensure_schema()
    scheduler.add_job(daily_check, "interval", hours=1, id="watch-reconcile", replace_existing=True)
    scheduler.start()
    task = asyncio.create_task(recover_jobs())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    yield
    scheduler.shutdown(wait=False)
    await browser_session.close()


app = FastAPI(title="Novel Editor", version="2.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # không công khai schema API
app.middleware("http")(auth.admin_guard)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000",
    # Trang dùng script/style inline và font Google; không nạp script từ nơi khác.
    "Content-Security-Policy": ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                "font-src https://fonts.gstatic.com; img-src 'self' data: https:; "
                                "connect-src 'self'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'"),
}


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


class ScanRequest(BaseModel):
    url: HttpUrl
    ongoing: bool = True


class EditRequest(BaseModel):
    chapter_ids: list[str]
    provider: str = "fpt"  # "fpt" = API đã cấu hình; "claude" = xếp hàng chờ Claude dịch
    model: str = ""
    review: bool = False  # dịch bằng API xong thì xếp hàng cho Claude biên tập
    target_language: str = "Vietnamese"


class WatchRequest(BaseModel):
    enabled: bool = True


class BookPatch(BaseModel):
    title: str


def add_task(coro) -> None:
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def create_job(db, book_id: str, kind: str, total: int = 0) -> Job:
    job = Job(id=uuid.uuid4().hex, book_id=book_id, kind=kind, status="queued", total=total)
    db.add(job)
    db.commit()
    return job


def job_payload(job: Job) -> dict:
    return {"id": job.id, "book_id": job.book_id, "kind": job.kind, "status": job.status,
            "total": job.total, "completed": job.completed,
            "percent": round(job.completed * 100 / job.total) if job.total else 0,
            "current": job.current, "errors": json.loads(job.errors_json or "[]"),
            "stop_reason": job.stop_reason}


_COVER_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
              "image/gif": ".gif", "image/avif": ".avif"}


async def grab_cover(book_id: str, source_url: str, report=None, force: bool = False) -> dict | None:
    """Best-effort: save the novel's author/original title and clone its cover to local disk."""
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            return None
        if not force and book.author and book.cover_path and Path(book.cover_path).is_file():
            return {"cover": f"/api/books/{book_id}/cover", "cover_url": book.cover_url or None}
    try:
        html, final_url, _ = await fetch_page(source_url, on_status=report)
    except Exception as exc:  # noqa: BLE001 - cover is optional, never fail a scan over it
        logger.warning("Cover page fetch failed for %s: %s", book_id, exc)
        return None
    meta = extract_book_meta(html)
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if book:
            book.author = meta["author"] or book.author
            book.original_title = meta["original_title"] or book.original_title
            book.genres = meta["genres"] or book.genres
            db.commit()
    cover_url = extract_cover(html, final_url)
    if not cover_url:
        return None
    img = await download_image(cover_url, referer=final_url)
    if not img:  # keep the remote URL as a hotlink fallback even if the download was blocked
        with SessionLocal() as db:
            book = db.get(Book, book_id)
            if book:
                book.cover_url = cover_url
                db.commit()
        return {"cover": None, "cover_url": cover_url}
    data, ctype = img
    path = DATA / "books" / book_id / ("cover" + _COVER_EXT.get(ctype, ".img"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if book:
            book.cover_url = cover_url
            book.cover_path = str(path)
            db.commit()
    return {"cover": f"/api/books/{book_id}/cover", "cover_url": cover_url}


async def run_scan(job_id: str, book_id: str, ongoing: bool = True) -> None:
    async def report_status(message: str) -> None:
        with SessionLocal() as status_db:
            status_job = status_db.get(Job, job_id)
            if status_job:
                status_job.current = message[:500]
                status_db.commit()

    with SessionLocal() as db:
        job = db.get(Job, job_id)
        book = db.get(Book, book_id)
        if not job or not book:
            return
        if is_domain_blocked(book.domain):
            job.status = "failed"
            job.stop_reason = "source_disabled"
            job.current = f"Nguồn {book.domain} đã bị khoá (xem tab Nguồn), không crawl."
            db.commit()
            return
        job.status = "running"
        job.current = "Đang tìm danh sách chương…"
        db.commit()
        source_url = book.source_url
    try:
        title, links, stop_reason = await discover(source_url, on_status=report_status)
    except Exception as exc:
        logger.exception("Chapter discovery failed for book %s (%s)", book_id, source_url)
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            job.status = "failed"
            job.errors_json = json.dumps([{"error": str(exc)}], ensure_ascii=False)
            job.current = "Không tìm được danh sách chương"
            job.stop_reason = "discovery_error"
            book = db.get(Book, book_id)
            book.last_checked_at = utcnow()
            book.next_check_at = utcnow() + timedelta(days=1)
            db.commit()
        return

    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if title and not book.title:
            book.title = title[:500]
        existing = set(db.scalars(select(Chapter.canonical_url).where(Chapter.book_id == book_id)).all())
        # Chương đăng bằng script có canonical dạng local://… nên không khớp URL nguồn;
        # coi chương đã có nếu trùng số chương, kẻo quét lại sẽ tải lại từ đầu.
        local_idx = {i for (i,) in db.execute(select(Chapter.chapter_index).where(
            Chapter.book_id == book_id, Chapter.canonical_url.like("local://%")))}
        new_links = [link for link in links
                     if link.url not in existing
                     and not (link.chapter_index and link.chapter_index in local_idx)]
        job = db.get(Job, job_id)
        job.total = len(new_links)
        job.current = f"Đã tìm {len(links)} link chương; đang tải bản gốc…"
        job.stop_reason = stop_reason
        db.commit()

    try:
        await grab_cover(book_id, source_url, report_status)
    except Exception:  # noqa: BLE001 - cover is cosmetic; never block the scan
        logger.warning("Cover grab errored for %s", book_id, exc_info=True)

    errors: list[dict] = []
    errors_lock = asyncio.Lock()
    stop_event = asyncio.Event()
    output_dir = DATA / "books" / book_id / "raw"
    output_dir.mkdir(parents=True, exist_ok=True)
    concurrency = max(1, int(os.environ.get("NOVEL_CONCURRENCY", "5")))
    semaphore = asyncio.Semaphore(concurrency)

    async def download(i: int, link) -> None:
        # Pending chapters are skipped once a verification stop is triggered.
        if stop_event.is_set():
            return
        async with semaphore:
            if stop_event.is_set():
                return
            chapter_id = uuid.uuid4().hex
            try:
                chapter_title, text = await fetch_chapter(link.url, on_status=report_status)
                title_value = link.title or chapter_title or f"Chapter {link.chapter_index or i + 1}"
                filename = f"{link.chapter_index or i + 1:06d}-{chapter_id[:8]}.txt"
                path = output_dir / filename
                path.write_text(f"{title_value}\n\n{text}\n", encoding="utf-8")
                # Soát nội dung trước khi cho vào hàng dịch: chương cắt ngang/VIP/quảng cáo
                # được lưu lại để xem (raw_status="flagged") nhưng không "saved" nên hàng chờ
                # dịch (/api/books/{id}/edit lọc raw_status=="saved") sẽ tự bỏ qua nó.
                quality_issue = assess_raw_quality(text)
                raw_status = "flagged" if quality_issue else "saved"
                with SessionLocal() as db:
                    db.add(Chapter(id=chapter_id, book_id=book_id, source_url=link.url,
                                   canonical_url=link.url, title=title_value, chapter_index=link.chapter_index or i + 1,
                                   raw_path=str(path), raw_status=raw_status, content_hash=hashlib.sha256(text.encode()).hexdigest()))
                    # Atomic increment so parallel workers don't clobber each other's progress.
                    db.execute(update(Job).where(Job.id == job_id).values(completed=Job.completed + 1, current=title_value[:500]))
                    db.commit()
                if quality_issue:
                    async with errors_lock:
                        errors.append({"url": link.url, "title": title_value,
                                       "error": f"Chương {link.chapter_index or i + 1}: {quality_issue} — đã tải nhưng chưa đưa vào hàng dịch, kiểm tra lại."})
                        with SessionLocal() as db:
                            db.execute(update(Job).where(Job.id == job_id).values(errors_json=json.dumps(errors, ensure_ascii=False)))
                            db.commit()
            except VerificationTimeout as exc:
                logger.warning("Verification not completed for book %s at %s", book_id, link.url)
                stop_event.set()
                async with errors_lock:
                    errors.append({"url": link.url, "title": link.title, "error": str(exc)})
            except Exception as exc:
                logger.warning("Raw download failed for book %s, chapter %s: %s", book_id, link.url, exc)
                async with errors_lock:
                    errors.append({"url": link.url, "title": link.title, "error": str(exc)})
                    errors_snapshot = json.dumps(errors, ensure_ascii=False)
                with SessionLocal() as db:
                    db.execute(update(Job).where(Job.id == job_id).values(
                        completed=Job.completed + 1, current=(link.title or "")[:500], errors_json=errors_snapshot))
                    db.commit()

    await asyncio.gather(*(download(i, link) for i, link in enumerate(new_links)), return_exceptions=True)
    if stop_event.is_set():
        stop_reason = "verification_required"

    with SessionLocal() as db:
        job = db.get(Job, job_id)
        book = db.get(Book, book_id)
        job.errors_json = json.dumps(errors, ensure_ascii=False)
        job.status = "partial" if errors or stop_reason in {"page_limit", "fetch_errors", "verification_required"} else "completed"
        job.stop_reason = stop_reason
        job.current = "Tải bản gốc hoàn tất"
        book.last_checked_at = utcnow()
        book.next_check_at = utcnow() + timedelta(days=1) if ongoing else None
        watch = db.get(Watch, book_id)
        if watch:
            watch.last_new_count = len(new_links)
            watch.last_error = "" if not errors else f"{len(errors)} chương tải lỗi"
        db.commit()


CLAUDE_QUEUE = DATA / "claude_queue.json"
_QUOTA_WORDS = ("quota", "insufficient", "balance", "402", "billing", "exceeded", "hết hạn mức", "credit")


def _queue_load() -> list[dict]:
    try:
        return json.loads(CLAUDE_QUEUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _queue_add(items: list[dict]) -> None:
    # Chương vừa dịch máy xong cần biên tập: thay mục "translate" cũ của nó bằng mục "review".
    review = {x["chapter_id"] for x in items if x.get("kind") == "review"}
    q = [x for x in _queue_load() if x["chapter_id"] not in review]
    have = {x["chapter_id"] for x in q}
    q += [x for x in items if x["chapter_id"] not in have]
    CLAUDE_QUEUE.write_text(json.dumps(q, ensure_ascii=False), encoding="utf-8")


_local_lock = asyncio.Lock()  # GPU chỉ đủ cho một chương mỗi lúc


def _chapter_body(content: str) -> str:
    """Raw lưu dạng "tiêu đề\\n\\nnội dung": bỏ đoạn tiêu đề để model không dịch lại (tiêu đề được ghép riêng)."""
    first_para, sep, rest = content.lstrip().partition("\n\n")
    return rest if sep and len(first_para) <= 200 else content


async def run_edit(job_id: str, book_id: str, chapter_ids: list[str], provider: str, model: str, target: str,
                   review: bool = False) -> None:
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        job.status = "running"
        job.total = len(chapter_ids)
        db.commit()
    errors = []
    done_ids: list[str] = []
    for chapter_id in chapter_ids:
        with SessionLocal() as db:
            chapter = db.get(Chapter, chapter_id)
            if not chapter or chapter.book_id != book_id or chapter.raw_status != "saved":
                continue
            job = db.get(Job, job_id)
            job.current = chapter.title
            chapter.edit_status = "editing"
            db.commit()
            source_path = Path(chapter.raw_path)
            content = source_path.read_text(encoding="utf-8")
            title = chapter.title
        body = _chapter_body(content)
        try:
            # Keep calls off the event loop; local inference can take minutes.
            async with _local_lock if provider == "local" else nullcontext():
                edited = await asyncio.to_thread(polish, body, title, provider, model, target, book_id)
                if provider in ("fpt", "local"):
                    title = await asyncio.to_thread(translate_title, title, provider, model, book_id)
            # The title bypasses the model (it is prepended, not translated), so run it through
            # the glossary too — otherwise fixed terms stay raw in the title. [[glossary]]
            clean_title = apply_glossary(title)
            path = DATA / "books" / book_id / "edited" / source_path.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{clean_title}\n\n{edited}\n", encoding="utf-8")
            with SessionLocal() as db:
                chapter = db.get(Chapter, chapter_id)
                chapter.title = clean_title
                chapter.polished_path = str(path)
                chapter.edit_status = "saved"
                job = db.get(Job, job_id)
                job.completed += 1
                db.commit()
            done_ids.append(chapter_id)
        except Exception as exc:
            if provider == "fpt" and any(w in str(exc).lower() for w in _QUOTA_WORDS):
                # API hết hạn mức: chuyển phần còn lại sang hàng chờ Claude, không đánh dấu lỗi.
                rest = chapter_ids[chapter_ids.index(chapter_id):]
                _queue_add([{"chapter_id": c, "job_id": job_id} for c in rest])
                with SessionLocal() as db:
                    db.get(Chapter, chapter_id).edit_status = "pending"
                    job = db.get(Job, job_id)
                    job.status = "waiting_claude"
                    job.current = f"API hết hạn mức — {len(rest)} chương chuyển sang hàng chờ Claude"
                    db.commit()
                return
            errors.append({"chapter_id": chapter_id, "title": title, "error": str(exc)})
            with SessionLocal() as db:
                db.get(Chapter, chapter_id).edit_status = "failed"
                job = db.get(Job, job_id)
                job.completed += 1
                job.errors_json = json.dumps(errors, ensure_ascii=False)
                db.commit()
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        job.status = "partial" if errors else "completed"
        job.errors_json = json.dumps(errors, ensure_ascii=False)
        db.commit()
        if review and done_ids:
            rj = create_job(db, book_id, "edit", len(done_ids))
            rj.status, rj.current = "waiting_claude", "Chờ Claude biên tập bản dịch máy"
            db.commit()
            _queue_add([{"chapter_id": c, "job_id": rj.id, "kind": "review"} for c in done_ids])


# Mỗi truyện chỉ một luồng dịch: job API/local giữ chỗ ở đây, lượt hàng chờ giữ chỗ trong _claude_state["books"].
_editing_books: set[str] = set()


def _translating(book_id: str) -> str:
    """Mô tả luồng đang dịch truyện này, hoặc "" nếu rảnh."""
    if book_id in _editing_books:
        return "một job dịch API/local"
    if _claude_state["active"] and book_id in _claude_state["books"]:
        return f"lượt xử lý hàng chờ bằng {ENGINE_NAME[_claude_state['engine']]}"
    return ""


def _reset_editing(db, book_id: str | None = None) -> None:
    """Chương kẹt ở "editing" khi job chết giữa chừng: trả về trạng thái trước đó để chọn dịch lại được."""
    q = select(Chapter).where(Chapter.edit_status == "editing")
    for ch in db.scalars(q.where(Chapter.book_id == book_id) if book_id else q):
        ch.edit_status = "saved" if ch.polished_path else "pending"


async def run_edit_exclusive(job_id: str, book_id: str, *args) -> None:
    """run_edit cho truyện đã được giữ chỗ trong _editing_books; luôn trả chỗ, kể cả khi job hỏng."""
    try:
        await run_edit(job_id, book_id, *args)
    except Exception as exc:  # noqa: BLE001
        logger.exception("edit job %s failed", job_id)
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            if job:
                job.status, job.current = "failed", f"Job dịch bị lỗi: {exc}"[:500]
            _reset_editing(db, book_id)
            db.commit()
    finally:
        _editing_books.discard(book_id)


async def daily_check() -> None:
    now = utcnow()
    with SessionLocal() as db:
        rows = db.execute(select(Book, Watch).join(Watch).where(Watch.enabled.is_(True))).all()
        for book, watch in rows:
            next_at = book.next_check_at
            if next_at and next_at.replace(tzinfo=timezone.utc) > now:
                continue
            if db.scalar(select(Job.id).where(Job.book_id == book.id, Job.kind == "scan", Job.status.in_(["queued", "running"]))):
                continue
            job = create_job(db, book.id, "scan")
            add_task(run_scan(job.id, book.id, ongoing=True))


async def recover_jobs() -> None:
    with SessionLocal() as db:
        for job in db.scalars(select(Job).where(Job.status.in_(["queued", "running"]))):
            job.status = "interrupted"
            job.current = "Tác vụ gián đoạn khi ứng dụng dừng; dùng kiểm tra lại để tiếp tục."
        _reset_editing(db)
        db.commit()


@app.get("/", response_class=HTMLResponse)
def home():
    return seo.home_page()


@app.middleware("http")
async def redirect_apex_to_reader(request, call_next):
    # vanmach.bid / www.vanmach.bid -> trang đọc doc.vanmach.bid
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host in ("vanmach.bid", "www.vanmach.bid"):
        from starlette.responses import RedirectResponse
        if request.url.path in ("/", "/index.html"):
            # Trang chủ apex = trang giới thiệu sản phẩm.
            return HTMLResponse((ROOT / "web" / "landing.html").read_text(encoding="utf-8"))
        return RedirectResponse(f"https://doc.vanmach.bid{request.url.path}", status_code=301)
    return await call_next(request)


@app.middleware("http")
async def track_and_robots(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith(("/admin", "/api/")):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    elif request.method == "GET" and response.status_code == 200:
        # Người đọc do beacon JS (/api/track) đếm trên mọi trang; ở đây chỉ ghi bot để không đếm hai lần.
        is_bot = bool(seo.bot_name(request.headers.get("user-agent", "")))
        if is_bot and (path.startswith("/truyen/") or path in ("/", "/v2")):
            try:
                await asyncio.to_thread(seo.record_visit, request, path, request.headers.get("referer", ""))
            except Exception:
                logger.exception("record_visit failed")
    return response


@app.get("/v2", response_class=HTMLResponse)
def home_v2():
    # Bí danh cũ của trang đọc mới (nay là "/").
    return seo.home_page()


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return (ROOT / "web" / "admin" / "index.html").read_text(encoding="utf-8")


@app.get("/api/sources")
def list_sources():
    from .sources import load_sources
    return load_sources()


class SourceRequest(BaseModel):
    name: str
    url: str
    language: str = "zh"
    blocked: bool = False


def _clean_source(req: SourceRequest) -> tuple[str, str, str, bool]:
    name, url = req.name.strip(), req.url.strip()
    if not name:
        raise HTTPException(400, "Thiếu tên nguồn")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Link phải bắt đầu bằng http(s)://")
    if req.language not in ("vi", "zh"):
        raise HTTPException(400, "Ngôn ngữ phải là 'vi' hoặc 'zh'")
    return name, url, req.language, req.blocked


@app.post("/api/sources")
def add_source_endpoint(req: SourceRequest):
    from .sources import add_source
    name, url, language, blocked = _clean_source(req)
    return add_source(name, url, language, blocked)


@app.put("/api/sources/{name}")
def update_source_endpoint(name: str, req: SourceRequest):
    from .sources import update_source
    new_name, url, language, blocked = _clean_source(req)
    try:
        return update_source(name, new_name, url, language, blocked)
    except KeyError:
        raise HTTPException(404, "Không tìm thấy nguồn")


@app.delete("/api/sources/{name}")
def delete_source_endpoint(name: str):
    from .sources import remove_source
    return remove_source(name)


def _queue_view(job: Job, queue: list[dict]) -> dict:
    """Tình trạng thật của job hàng chờ, tính từ hàng chờ thay vì nhãn ghi lúc bấm."""
    if job.status != "waiting_claude":
        return {}
    left = sum(x["job_id"] == job.id for x in queue)
    if not left:  # các chương còn lại đã được dịch bằng luồng khác
        return {"status": "completed", "completed": job.total, "percent": 100, "current": "Không còn chương nào chờ dịch"}
    active = _claude_state["active"] and job.id in _claude_state["jobs"]
    done = max(job.completed, job.total - left)
    return {"active": active, "completed": done, "percent": round(done * 100 / job.total) if job.total else 0,
            "current": f"{ENGINE_NAME[_claude_state['engine']]} đang xử lý, còn {left} chương" if active
            else f"Còn {left} chương, chưa chạy"}


@app.get("/api/jobs")
def list_jobs(limit: int = 30):
    limit = max(1, min(limit, 200))
    with SessionLocal() as db:
        jobs = db.scalars(select(Job).order_by(Job.created_at.desc()).limit(limit)).all()
        titles = dict(db.execute(select(Book.id, Book.title)).all())
        queue = claude_queue() if any(j.status == "waiting_claude" for j in jobs) else []
        return [{**job_payload(j), **_queue_view(j, queue), "book_title": titles.get(j.book_id, ""),
                 "created_at": j.created_at.isoformat() if j.created_at else None,
                 "updated_at": j.updated_at.isoformat() if j.updated_at else None} for j in jobs]


@app.get("/api/stats")
def stats():
    with SessionLocal() as db:
        count = lambda q: db.scalar(q) or 0
        return {"books": count(select(func.count()).select_from(Book)),
                "chapters": count(select(func.count()).select_from(Chapter)),
                "raw_saved": count(select(func.count()).where(Chapter.raw_status == "saved")),
                "vi_saved": count(select(func.count()).where(Chapter.edit_status == "saved")),
                "edit_failed": count(select(func.count()).where(Chapter.edit_status == "failed")),
                "jobs_running": count(select(func.count()).where(Job.status.in_(["queued", "running"]))),
                "watching": count(select(func.count()).where(Watch.enabled.is_(True)))}


@app.patch("/api/books/{book_id}")
def rename_book(book_id: str, req: BookPatch):
    title = req.title.strip()
    if not title:
        raise HTTPException(400, "Tên truyện không được trống")
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        book.title = title[:500]
        db.commit()
        return {"id": book_id, "title": book.title}


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str):
    # Chỉ xoá bản ghi trong DB (truyện, chương, theo dõi, job); KHÔNG xoá file .txt trên đĩa.
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        if db.scalar(select(func.count()).where(Job.book_id == book_id, Job.status.in_(["queued", "running"]))):
            raise HTTPException(409, "Truyện đang có tác vụ chạy, đợi xong rồi xoá")
        db.execute(Job.__table__.delete().where(Job.book_id == book_id))
        watch = db.get(Watch, book_id)
        if watch:
            db.delete(watch)
        db.delete(book)
        db.commit()
        return {"deleted": book_id}


@app.get("/api/glossary")
def glossary_terms():
    path = ROOT / "glossary.json"
    if not path.exists():
        return {"terms": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    terms = [{"src": k, "dst": v} for k, v in (data.get("replace") or {}).items()
             if isinstance(v, str) and not k.startswith("_")]
    return {"terms": terms}


@app.post("/api/scan")
async def scan(req: ScanRequest):
    url = str(req.url)
    try:
        validate_public_url(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    normalized_url = canonical(url)
    with SessionLocal() as db:
        book = db.scalar(select(Book).where(Book.canonical_url == normalized_url).order_by(Book.created_at))
        if book:
            book_id = book.id
            book.ongoing = req.ongoing
            watch = db.get(Watch, book_id)
            if watch:
                watch.enabled = req.ongoing
            else:
                db.add(Watch(book_id=book_id, enabled=req.ongoing))
        else:
            book_id = uuid.uuid4().hex
            book = Book(id=book_id, source_url=url, canonical_url=normalized_url, domain=urlparse(url).netloc,
                        ongoing=req.ongoing, source_language="auto", target_language="vi")
            db.add(book)
            db.add(Watch(book_id=book_id, enabled=req.ongoing))
        db.commit()
        job = create_job(db, book_id, "scan")
    add_task(run_scan(job.id, book_id, ongoing=req.ongoing))
    return {"book_id": book_id, "job_id": job.id, "status": "queued"}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job:
            raise HTTPException(404, "Không tìm thấy tác vụ")
        return job_payload(job)


@app.get("/api/books")
def list_books():
    with SessionLocal() as db:
        books = db.scalars(select(Book).order_by(Book.created_at.desc())).all()
        # Số chương đã dịch (VI) + chương VI mới nhất của mỗi truyện, cho trang chủ v2.
        vi_count = dict(db.execute(select(Chapter.book_id, func.count()).where(Chapter.edit_status == "saved")
                                   .group_by(Chapter.book_id)).all())
        latest_idx = select(Chapter.book_id, func.max(Chapter.chapter_index).label("mx")).where(
            Chapter.edit_status == "saved").group_by(Chapter.book_id).subquery()
        latest = {c.book_id: {"id": c.id, "index": c.chapter_index, "title": c.title}
                  for c in db.scalars(select(Chapter).join(latest_idx, (Chapter.book_id == latest_idx.c.book_id)
                                                           & (Chapter.chapter_index == latest_idx.c.mx)))}
        return [{"id": b.id, "path": seo.book_path(b), "title": b.title or b.source_url, "url": b.source_url,
                 "domain": b.domain, "ongoing": b.ongoing,
                 "author": b.author or "", "original_title": b.original_title or "",
                 "genres": [g.strip() for g in (b.genres or "").split(",") if g.strip()],
                 "cover": seo.cover_path(b) or None,
                 "cover_url": b.cover_url or None,
                 "last_checked_at": b.last_checked_at.isoformat() if b.last_checked_at else None,
                 "next_check_at": b.next_check_at.isoformat() if b.next_check_at else None,
                 "chapter_count": len(b.chapters),
                 "vi_count": vi_count.get(b.id, 0),
                 "latest_vi": latest.get(b.id)} for b in books]


@app.get("/api/search")
def search(q: str = "", limit: int = 20):
    # Tìm truyện (tên, tên gốc, tác giả, nguồn) và chương (tiêu đề, hoặc số chương nếu q là số).
    term = q.strip()[:200]
    limit = max(1, min(limit, 100))
    if not term:
        return {"books": [], "chapters": []}
    like = "%" + term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with SessionLocal() as db:
        books = db.scalars(select(Book).where(or_(
            func.lower(Book.title).like(like, escape="\\"),
            func.lower(Book.original_title).like(like, escape="\\"),
            func.lower(Book.author).like(like, escape="\\"),
            func.lower(Book.domain).like(like, escape="\\"))).order_by(Book.created_at.desc()).limit(limit)).all()
        conds = [func.lower(Chapter.title).like(like, escape="\\")]
        if term.isdigit():
            conds.append(Chapter.chapter_index == int(term))
        rows = db.execute(select(Chapter, Book.title).join(Book, Chapter.book_id == Book.id)
                          .where(or_(*conds)).order_by(Book.created_at.desc(), Chapter.chapter_index)
                          .limit(limit)).all()
        return {
            "books": [{"id": b.id, "title": b.title or b.source_url, "domain": b.domain,
                       "author": b.author or "", "cover": f"/api/books/{b.id}/cover" if b.cover_path else None}
                      for b in books],
            "chapters": [{"id": c.id, "book_id": c.book_id, "book_title": bt or "", "index": c.chapter_index,
                          "title": c.title, "raw_status": c.raw_status, "edit_status": c.edit_status}
                         for c, bt in rows],
        }


_WEB_CACHE: dict[str, tuple[float, list]] = {}


@app.get("/api/web-search")
def web_search(q: str = ""):
    # Tìm trên internet qua DuckDuckGo (HTML, không cần API key). Kết quả được cache 10 phút.
    import re
    import time
    import html as htmlmod
    import urllib.parse
    import urllib.request

    term = q.strip()[:200]
    if not term:
        return {"results": []}
    hit = _WEB_CACHE.get(term)
    if hit and time.time() - hit[0] < 600:
        return {"results": hit[1]}
    strip = lambda s: htmlmod.unescape(re.sub(r"<[^>]+>", "", s)).strip()
    brave_key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
    if brave_key:
        # Brave Search API (có key, ổn định). Đặt biến môi trường BRAVE_SEARCH_API_KEY để bật.
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": term, "count": 15})
        req = urllib.request.Request(url, headers={"Accept": "application/json", "X-Subscription-Token": brave_key})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as exc:
            raise HTTPException(502, f"Tìm trên internet lỗi (Brave): {exc}") from exc
        results = []
        for it in (data.get("web") or {}).get("results", [])[:15]:
            href = it.get("url", "")
            if not re.match(r"^https?://", href):
                continue
            results.append({"title": strip(it.get("title", "")) or href, "url": href,
                            "domain": urllib.parse.urlparse(href).netloc.removeprefix("www."),
                            "snippet": strip(it.get("description", ""))})
        _WEB_CACHE[term] = (time.time(), results)
        return {"results": results}

    # Không có key: DuckDuckGo HTML. DDG hay trả trang thử thách bot cho truy vấn từ Python.
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": term, "kl": "vn-vi"})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            page = r.read().decode("utf-8", "replace")
    except Exception as exc:
        raise HTTPException(502, f"Không tìm được trên internet: {exc}") from exc
    if "result__a" not in page and "Unfortunately, bots" in page:
        raise HTTPException(502, "DuckDuckGo chặn truy vấn này (thử thách bot). Hãy đặt BRAVE_SEARCH_API_KEY để tìm ổn định.")

    anchors = re.findall(r'<a\b[^>]*class="[^"]*result__a[^"]*"[^>]*>', page)
    titles = re.findall(r'<a\b[^>]*class="[^"]*result__a[^"]*"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>', page, re.S)
    results = []
    for i, tag in enumerate(anchors):
        m = re.search(r'href="([^"]+)"', tag)
        if not m:
            continue
        href = htmlmod.unescape(m.group(1))
        if href.startswith("//"):
            href = "https:" + href
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        if "uddg" in qs:
            href = qs["uddg"][0]
        if not re.match(r"^https?://", href):
            continue
        results.append({"title": strip(titles[i]) if i < len(titles) else href, "url": href,
                        "domain": urllib.parse.urlparse(href).netloc.removeprefix("www."),
                        "snippet": strip(snippets[i]) if i < len(snippets) else ""})
        if len(results) >= 15:
            break
    _WEB_CACHE[term] = (time.time(), results)
    return {"results": results}


@app.get("/api/books/{book_id}/chapters")
def list_chapters(book_id: str):
    with SessionLocal() as db:
        chapters = db.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.chapter_index)).all()
        return [{"id": c.id, "title": c.title, "index": c.chapter_index, "url": c.source_url,
                 "raw_status": c.raw_status, "edit_status": c.edit_status} for c in chapters]


@app.post("/api/books/{book_id}/edit")
async def edit(book_id: str, req: EditRequest):
    if req.provider not in {"local", "fpt", "claude", "codex"}:
        raise HTTPException(400, "Nguồn dịch phải là local, fpt, claude hoặc codex")
    if req.provider == "codex":
        if not shutil.which("codex"):
            raise HTTPException(400, "Không tìm thấy lệnh 'codex' trên máy")
        if codex_login_ok() is False:
            raise HTTPException(401, "Codex chưa đăng nhập. Mở terminal chạy: codex login rồi bấm lại.")
        if _claude_state["active"]:
            raise HTTPException(409, "Đang có lượt xử lý hàng chờ khác, chờ nó xong rồi thử lại")
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        valid = db.scalars(select(Chapter.id).where(Chapter.book_id == book_id,
                      Chapter.id.in_(req.chapter_ids), Chapter.raw_status == "saved")).all()
        if not valid:
            raise HTTPException(400, "Chưa có bản gốc đã tải để biên tập")
        # "claude" chỉ xếp hàng chờ, chưa dịch gì nên không cần chặn; lúc chạy hàng chờ mới kiểm tra.
        busy = _translating(book_id) if req.provider != "claude" else ""
        if busy:
            raise HTTPException(409, f"Truyện này đang được dịch bởi {busy}. Chờ xong rồi bấm lại để khỏi dịch trùng.")
        job = create_job(db, book_id, "edit", len(valid))
        if req.provider == "claude":
            job.status = "waiting_claude"
            job.current = "Chờ Claude dịch — nhắn Claude: «dịch hàng chờ»"
            db.commit()
            _queue_add([{"chapter_id": c, "job_id": job.id} for c in valid])
            return {"job_id": job.id, "queued_for_claude": len(valid)}
        if req.provider == "codex":
            job.status = "waiting_claude"
            job.current = "Codex đang dịch"
            db.commit()
            _queue_add([{"chapter_id": c, "job_id": job.id} for c in valid])
            mine = set(valid)
            items = [x for x in claude_queue() if x["chapter_id"] in mine][:CLAUDE_MAX_RUN]
            if not items:
                raise HTTPException(400, "Không có chương nào cần dịch")
            _claude_state.update(active=True, engine="codex", books={book_id}, jobs={x["job_id"] for x in items}, done=0, total=len(items), stop=False)
            add_task(_claude_driver(items, "codex"))
            return {"job_id": job.id, "started": len(items), "engine": "codex"}
    _editing_books.add(book_id)
    add_task(run_edit_exclusive(job.id, book_id, list(valid), req.provider, req.model, req.target_language, req.review))
    return {"job_id": job.id}


class ApiConfigRequest(BaseModel):
    base_url: str = ""
    model: str = ""
    key: str = ""  # để trống = giữ key cũ


@app.get("/api/ai-config")
def get_ai_config():
    c = read_api_config()  # không bao giờ trả key ra ngoài
    return {"base_url": c["base_url"], "model": c["model"], "key_set": bool(c["key"]),
            "key_hint": ("…" + c["key"][-4:]) if len(c["key"]) > 8 else ""}


@app.put("/api/ai-config")
def put_ai_config(req: ApiConfigRequest):
    if req.base_url and not req.base_url.startswith(("http://", "https://")):
        raise HTTPException(400, "Địa chỉ API phải bắt đầu bằng http(s)://")
    write_api_config(req.base_url, req.model, req.key)
    return get_ai_config()


@app.get("/api/claude-queue")
def claude_queue():
    out = []
    with SessionLocal() as db:
        for it in _queue_load():
            ch = db.get(Chapter, it["chapter_id"])
            kind = it.get("kind", "translate")
            if ch and ch.raw_path and (kind == "review" or ch.edit_status != "saved"):
                out.append({"chapter_id": ch.id, "book_id": ch.book_id, "index": ch.chapter_index, "kind": kind,
                            "job_id": it.get("job_id"),
                            "title": ch.title, "raw_path": ch.raw_path,
                            "draft_path": ch.polished_path if kind == "review" else None,
                            "glossary_path": str(DATA / "books" / ch.book_id / "glossary.txt")})
    return out


class EditedBody(BaseModel):
    title: str = ""
    text: str


@app.put("/api/books/{book_id}/chapters/{chapter_id}/edited")
def put_edited(book_id: str, chapter_id: str, req: EditedBody):
    """Claude (hoặc người) nộp bản dịch của một chương: ghi file + đánh dấu đã dịch + cập nhật tiến độ job."""
    with SessionLocal() as db:
        ch = db.get(Chapter, chapter_id)
        if not ch or ch.book_id != book_id:
            raise HTTPException(404, "Không tìm thấy chương")
        if not req.text.strip():
            raise HTTPException(400, "Bản dịch rỗng")
        path = DATA / "books" / book_id / "edited" / Path(ch.raw_path).name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():  # giữ bản nháp của API để so sánh
            (path.parent / (path.stem + ".draft.txt")).write_bytes(path.read_bytes())
        title = req.title.strip() or ch.title
        path.write_text(f"{title}\n\n{req.text.strip()}\n", encoding="utf-8")
        ch.title, ch.polished_path, ch.edit_status = title, str(path), "saved"
        q = _queue_load()
        mine = [x for x in q if x["chapter_id"] == chapter_id]
        if mine:
            CLAUDE_QUEUE.write_text(json.dumps([x for x in q if x["chapter_id"] != chapter_id], ensure_ascii=False), encoding="utf-8")
            job = db.get(Job, mine[0].get("job_id"))
            if job:
                job.completed += 1
                if job.completed >= job.total or not any(x.get("job_id") == job.id for x in q if x["chapter_id"] != chapter_id):
                    job.status, job.current = "completed", "Đã dịch xong (Claude/Codex)"
        db.commit()
    return {"ok": True}


CLAUDE_IN, CLAUDE_OUT, CLAUDE_LOG = DATA / "claude_in", DATA / "claude_out", DATA / "claude_run.log"
_claude_proc: "subprocess.Popen | None" = None
CLAUDE_CHUNK = max(1, int(os.environ.get("CLAUDE_CHUNK", "8")))  # số chương mỗi phiên claude (phiên ngắn, ít hỏng)
CLAUDE_DEFAULT_RUN, CLAUDE_MAX_RUN = 100, 500                      # số chương mỗi lần bấm: mặc định / tối đa
_claude_state = {"active": False, "engine": "claude", "books": set(), "jobs": set(), "done": 0, "total": 0, "stop": False}


def ingest_claude_out() -> int:
    """Nhận các file data/claude_out/<chapter_id>.txt (dòng 1 = tiêu đề, rồi nội dung) vào DB."""
    n = 0
    CLAUDE_OUT.mkdir(parents=True, exist_ok=True)
    for f in sorted(CLAUDE_OUT.glob("*.txt")):
        try:
            with SessionLocal() as db:
                ch = db.get(Chapter, f.stem)
            if not ch:
                continue
            first, _, rest = f.read_text(encoding="utf-8").lstrip().partition("\n")
            if not rest.strip():
                continue
            put_edited(ch.book_id, ch.id, EditedBody(title=first.strip(), text=rest))
            f.unlink()
            n += 1
        except Exception:  # noqa: BLE001 - file hỏng thì để lại, báo qua log
            logger.exception("ingest_claude_out failed for %s", f)
    return n


CLAUDE_LAST = DATA / "claude_last.json"
ENGINE_NAME = {"claude": "Claude", "codex": "Codex", "local": "AI local"}
LOGIN_WARN_HOURS = 48
_login_cache: dict = {"at": 0.0, "info": None}
AUTH_MSG = "Phiên đăng nhập Claude đã hết hạn hoặc chưa đăng nhập. Mở terminal chạy: claude auth login (hoặc claude setup-token) rồi bấm lại."
_AUTH_PATTERNS = ("401 unauthorized", "please log in", "codex login", "not logged in", "please run /login", "failed to authenticate", "oauth session expired",
                  "oauth token", "authentication_error", "invalid api key", "api error: 401", "http 401")
_LIMIT_PATTERNS = ("usage limit", "limit reached", "rate limit", "rate_limit", "api error: 429", "overloaded", "quota")


def classify_claude_output(text: str, exit_code: int | None) -> tuple[str, str]:
    """Trả về (state, message). state: ok | auth | limit | error. Nhận diện theo thông báo thật của claude -p."""
    low = text.lower()
    if any(k in low for k in _AUTH_PATTERNS):
        return "auth", AUTH_MSG
    if any(k in low for k in _LIMIT_PATTERNS):
        lines = [x.strip() for x in text.splitlines() if x.strip() and "ignoring" not in x.lower()]
        hit = next((x for x in reversed(lines) if any(k in x.lower() for k in _LIMIT_PATTERNS)), "")
        return "limit", f"Claude đã hết hạn mức sử dụng, thử lại sau. ({hit[:160]})"
    if exit_code not in (0, None):
        lines = [x.strip() for x in text.splitlines() if x.strip() and "ignoring" not in x.lower()]
        return "error", f"Claude kết thúc với lỗi (mã {exit_code}): {(lines[-1] if lines else 'không có thông báo')[:200]}"
    return "ok", ""


def claude_login_info(force: bool = False) -> dict | None:
    """Đăng nhập Claude hiện tại (cache 5 phút). Không trả email/org. None = không kiểm tra được."""
    import time
    now = time.time()
    if not force and _login_cache["info"] is not None and now - _login_cache["at"] < 300:
        return _login_cache["info"]
    exe = shutil.which("claude")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, encoding="utf-8",
                             timeout=25, stdin=subprocess.DEVNULL).stdout
        data = json.loads(out[out.index("{"):])
    except Exception:  # noqa: BLE001 - không kiểm tra được thì đừng chặn người dùng
        return None
    exp = data.get("loginExpiresAt")
    hours = None
    if exp:
        try:
            hours = (datetime.fromisoformat(exp.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 3600
        except ValueError:
            hours = None
    info = {"logged_in": bool(data.get("loggedIn")), "expires_at": exp, "hours_left": None if hours is None else round(hours, 1)}
    _login_cache.update(at=now, info=info)
    return info


def codex_login_ok() -> bool | None:
    """Codex đã đăng nhập chưa (cache 5 phút). None = không kiểm tra được."""
    import time
    now = time.time()
    c = _login_cache.setdefault("codex", (0.0, None))
    if c[1] is not None and now - c[0] < 300:
        return c[1]
    exe = shutil.which("codex")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "login", "status"], capture_output=True, text=True, encoding="utf-8",
                           timeout=25, stdin=subprocess.DEVNULL)
        ok = r.returncode == 0 and "logged in" in (r.stdout + r.stderr).lower() and "not logged" not in (r.stdout + r.stderr).lower()
    except Exception:  # noqa: BLE001
        return None
    _login_cache["codex"] = (now, ok)
    return ok


def login_problem(info: dict | None) -> str:
    """Chuỗi cảnh báo (rỗng nếu ổn)."""
    if not info:
        return ""
    if not info["logged_in"] or (info["hours_left"] is not None and info["hours_left"] <= 0):
        return AUTH_MSG
    if info["hours_left"] is not None and info["hours_left"] < LOGIN_WARN_HOURS:
        return f"Đăng nhập Claude sẽ hết hạn sau khoảng {max(1, round(info['hours_left']))} giờ. Chạy claude auth login (hoặc claude setup-token) trước khi hết."
    return ""


def _save_last(state: str, message: str, ingested: int = 0) -> None:
    CLAUDE_LAST.write_text(json.dumps({"state": state, "message": message, "ingested": ingested,
                                       "at": utcnow().isoformat()}, ensure_ascii=False), encoding="utf-8")


def _claude_spawn(items: list[dict], engine: str = "claude"):
    exe = shutil.which("codex" if engine == "codex" else "claude")
    work = agent_run.prepare(items)
    cmd = agent_run.command(engine, exe, work)
    log_offset = CLAUDE_LOG.stat().st_size if CLAUDE_LOG.exists() else 0
    with open(CLAUDE_LOG, "ab") as log:
        proc = subprocess.Popen(cmd, cwd=str(work), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.PIPE)
    try:
        proc.stdin.write(agent_run.prompt(engine, work).encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass
    return proc, log_offset, work


async def _local_driver(items: list[dict]) -> None:
    """Dịch `items` của hàng chờ bằng model local, từng chương một; chương lỗi được bỏ qua và giữ trong hàng chờ."""
    st = _claude_state
    st.update(active=True, engine="local", done=0, total=len(items), stop=False)
    failed, state, msg, last_error = 0, "ok", "", ""
    try:
        for it in items:
            if st["stop"]:
                state, msg = "stopped", f"Đã dừng theo yêu cầu sau {st['done']}/{len(items)} chương."
                break
            try:
                body = _chapter_body(Path(it["raw_path"]).read_text(encoding="utf-8"))
                async with _local_lock:
                    text = await asyncio.to_thread(polish, body, it["title"], "local", "", "Vietnamese", it["book_id"])
                    title = await asyncio.to_thread(translate_title, it["title"], "local", "", it["book_id"])
                put_edited(it["book_id"], it["chapter_id"], EditedBody(title=apply_glossary(title), text=text))
                st["done"] += 1
            except Exception as exc:  # noqa: BLE001 - một chương hỏng không chặn cả hàng chờ
                logger.exception("local driver: chapter %s", it["chapter_id"])
                failed, last_error = failed + 1, str(exc)
                if failed >= 3 and not st["done"]:
                    break
        if state == "ok" and failed:
            state, msg = "error", f"AI local lỗi {failed} chương (đã xong {st['done']}/{len(items)}): {last_error[:200]}"
    finally:
        st["active"] = False
        _save_last(state, msg, st["done"])


async def _claude_driver(items: list[dict], engine: str = "claude") -> None:
    """Xử lý `items` theo từng lượt CLAUDE_CHUNK chương (mỗi lượt một phiên claude mới). Dừng ngay khi gặp
    lỗi đăng nhập/hết hạn mức; có thể dừng giữa chừng (sau lượt hiện tại)."""
    global _claude_proc
    st = _claude_state
    st.update(active=True, engine=engine, done=0, total=len(items), stop=False)
    ingested, state, msg = 0, "ok", ""
    try:
        size = agent_run.session_size(engine, CLAUDE_CHUNK)
        for i in range(0, len(items), size):
            if st["stop"]:
                state, msg = "stopped", f"Đã dừng theo yêu cầu sau {ingested}/{len(items)} chương."
                break
            batch = items[i:i + size]
            _claude_proc, offset, work = await asyncio.to_thread(_claude_spawn, batch, engine)
            try:
                code = await asyncio.to_thread(_claude_proc.wait)
                await asyncio.to_thread(agent_run.collect, batch, work, CLAUDE_OUT, [read_api_config()["key"]])
            finally:
                shutil.rmtree(work, ignore_errors=True)
            n = await asyncio.to_thread(ingest_claude_out)
            ingested += n
            st["done"] = ingested
            try:
                with open(CLAUDE_LOG, "rb") as fh:
                    fh.seek(offset)
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                text = ""
            s_, m_ = classify_claude_output(text, code)
            if s_ == "ok" and n == 0:
                s_, m_ = "error", f"{ENGINE_NAME[engine]} chạy xong nhưng không tạo bản dịch nào (xem data/claude_run.log)."
            if s_ != "ok":
                state, msg = s_, (f"{m_} (đã xong {ingested}/{len(items)} chương)" if ingested else m_)
                break
    except Exception as exc:  # noqa: BLE001
        logger.exception("claude driver failed")
        state, msg = "error", f"Lỗi khi chạy {ENGINE_NAME[engine]}: {exc}"
    finally:
        st["active"] = False
        _save_last(state, msg, ingested)
        _login_cache["info"] = None  # đọc lại trạng thái đăng nhập sau mỗi lần chạy


@app.get("/api/claude-run")
def claude_run_status():
    running = _claude_state["active"]
    try:
        last = json.loads(CLAUDE_LAST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = None
    info = claude_login_info()
    queue = claude_queue()
    return {"running": running, "engine": _claude_state["engine"], "pending": len(queue),
            "pending_local": sum(x["kind"] == "translate" for x in queue), "available": bool(shutil.which("claude")),
            "codex": {"available": bool(shutil.which("codex")), "logged_in": codex_login_ok()},
            "login": info, "login_warning": login_problem(info), "last": last,
            "progress": {"done": _claude_state["done"], "total": _claude_state["total"]},
            "default_count": CLAUDE_DEFAULT_RUN, "max_count": CLAUDE_MAX_RUN, "chunk": agent_run.session_size(_claude_state["engine"], CLAUDE_CHUNK)}


class ClaudeRunRequest(BaseModel):
    count: int = CLAUDE_DEFAULT_RUN
    engine: str = "claude"  # claude | codex | local


@app.post("/api/claude-run")
async def claude_run(req: ClaudeRunRequest | None = None):
    """Xử lý tối đa `count` chương của hàng chờ bằng Claude/Codex (thư mục tạm cô lập, xem agent_run) hoặc AI local."""
    if _claude_state["active"]:
        raise HTTPException(409, "Đang có lượt xử lý hàng chờ khác")
    engine = (req.engine if req else "claude")
    if engine not in ENGINE_NAME:
        raise HTTPException(400, "engine phải là claude, codex hoặc local")
    if engine != "local" and not shutil.which(engine):
        raise HTTPException(400, f"Không tìm thấy lệnh '{engine}' trên máy")
    if engine == "codex":
        _login_cache["codex"] = (0.0, None)
        if codex_login_ok() is False:
            msg = "Codex chưa đăng nhập. Mở terminal chạy: codex login rồi bấm lại."
            _save_last("auth", msg)
            raise HTTPException(401, msg)
    elif engine == "claude":
        problem = login_problem(claude_login_info(force=True))
        if problem and problem == AUTH_MSG:
            _save_last("auth", AUTH_MSG)
            raise HTTPException(401, AUTH_MSG)
    count = max(1, min(CLAUDE_MAX_RUN, (req.count if req else CLAUDE_DEFAULT_RUN) or CLAUDE_DEFAULT_RUN))
    queue = claude_queue()
    if engine == "local":  # model dịch không biên tập được bản nháp
        queue = [x for x in queue if x["kind"] == "translate"]
    if not queue:
        raise HTTPException(400, "Hàng chờ trống")
    items = [x for x in queue if x["book_id"] not in _editing_books][:count]  # truyện đang có job API/local: để lại hàng chờ
    if not items:
        raise HTTPException(409, "Các truyện trong hàng chờ đang được job API/local dịch. Chờ xong rồi bấm lại để khỏi dịch trùng.")
    _claude_state.update(active=True, engine=engine, books={x["book_id"] for x in items}, jobs={x["job_id"] for x in items}, done=0, total=len(items), stop=False)  # chiếm chỗ ngay, chặn bấm đôi
    add_task(_local_driver(items) if engine == "local" else _claude_driver(items, engine))
    return {"started": len(items), "sessions": -(-len(items) // agent_run.session_size(engine, CLAUDE_CHUNK))}


@app.post("/api/claude-run/stop")
def claude_stop():
    """Dừng sau lượt (phiên) hiện tại; các chương đã xong vẫn được giữ."""
    if not _claude_state["active"]:
        raise HTTPException(400, "Không có lượt nào đang chạy")
    _claude_state["stop"] = True
    return {"stopping": True}


@app.post("/api/claude-queue/ingest")
def claude_ingest():
    return {"ingested": ingest_claude_out()}


@app.post("/api/books/{book_id}/watch")
def set_watch(book_id: str, req: WatchRequest):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        if req.enabled and is_domain_blocked(book.domain):
            raise HTTPException(400, f"Nguồn {book.domain} đã bị khoá (xem tab Nguồn), không crawl.")
        watch = db.get(Watch, book_id)
        if watch is None:  # sách đăng bằng script có thể chưa có dòng Watch
            watch = Watch(book_id=book_id, enabled=req.enabled)
            db.add(watch)
        watch.enabled = req.enabled
        book.ongoing = req.enabled
        db.commit()
        return {"book_id": book_id, "enabled": watch.enabled, "cadence_hours": watch.cadence_hours}


@app.post("/api/books/{book_id}/check-now")
async def check_now(book_id: str):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        if is_domain_blocked(book.domain):
            raise HTTPException(400, f"Nguồn {book.domain} đã bị khoá (xem tab Nguồn), không crawl.")
        job = create_job(db, book_id, "scan")
    add_task(run_scan(job.id, book_id, ongoing=True))
    return {"job_id": job.id}


@app.get("/api/books/{book_id}/chapters/{chapter_id}/{kind}")
def chapter_text(book_id: str, chapter_id: str, kind: str):
    with SessionLocal() as db:
        chapter = db.get(Chapter, chapter_id)
        if not chapter or chapter.book_id != book_id:
            raise HTTPException(404, "Không tìm thấy chương")
        path = chapter.raw_path if kind == "raw" else chapter.polished_path if kind == "edited" else None
        if not path or not Path(path).exists():
            raise HTTPException(404, "Chưa có nội dung")
        # no-store: nội dung chương đổi khi dịch lại, trình duyệt không được dùng bản cũ.
        return PlainTextResponse(Path(path).read_text(encoding="utf-8"),
                                 headers={"Cache-Control": "no-store"})


@app.get("/api/books/{book_id}/export")
def export_book(book_id: str):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        chapters = db.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.chapter_index)).all()
        title = book.title or "novel"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for chapter in chapters:
                prefix = f"{chapter.chapter_index:06d}-{chapter.title[:70]}".replace("/", "_").replace("\\", "_")
                if chapter.raw_path and Path(chapter.raw_path).is_file():
                    bundle.write(chapter.raw_path, f"raw/{prefix}.txt")
                if chapter.polished_path and Path(chapter.polished_path).is_file():
                    bundle.write(chapter.polished_path, f"edited/{prefix}.txt")
        archive.seek(0)
        safe_title = "".join(c if c.isalnum() or c in "-_." else "_" for c in title)[:70] or "novel"
        return StreamingResponse(archive, media_type="application/zip",
                                 headers={"Content-Disposition": f'attachment; filename="{safe_title}.zip"'})


@app.get("/api/books/{book_id}/cover")
def book_cover(book_id: str):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book or not book.cover_path or not Path(book.cover_path).is_file():
            raise HTTPException(404, "Chưa có ảnh bìa")
        ext = Path(book.cover_path).suffix.lower()
        media = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif"}.get(ext, "application/octet-stream")
        return FileResponse(book.cover_path, media_type=media)


@app.post("/api/books/{book_id}/refresh-cover")
async def refresh_cover(book_id: str):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        source_url = book.source_url
    result = await grab_cover(book_id, source_url, force=True)
    return result or {"cover": None, "cover_url": None}


app.include_router(llm_router)
app.include_router(seo.router)


@app.get("/api/config")
def config():
    return {"local_base_url": os.environ.get("LOCAL_AI_BASE_URL", "http://127.0.0.1:11434/v1"),
            "cloud_available": bool(os.environ.get("OPENAI_API_KEY")), "default_provider": "local"}


@app.get("/api/logs")
def recent_logs(lines: int = 150):
    lines = max(1, min(lines, 500))
    if not LOG_FILE.exists():
        return {"path": str(LOG_FILE), "lines": []}
    with LOG_FILE.open("r", encoding="utf-8", errors="replace") as log_file:
        content = log_file.readlines()[-lines:]
    return {"path": str(LOG_FILE), "lines": content}
