from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
import io
import zipfile
import logging
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, HttpUrl
from sqlalchemy import func, select, text, update

from .browser import VerificationTimeout, session as browser_session
from .crawler import (canonical, discover, download_image, extract_book_meta, extract_cover, fetch_chapter,
                      fetch_page, validate_public_url)
from .db import DATA, Base, SessionLocal, engine
from .editing import apply_glossary, polish
from .llm_monitor import router as llm_router
from .models import Book, Chapter, Job, Watch, utcnow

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
              "original_title": "TEXT DEFAULT ''", "author": "TEXT DEFAULT ''"}
    with engine.begin() as conn:
        have = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(books)").fetchall()}
        for col, decl in wanted.items():
            if col not in have:
                conn.exec_driver_sql(f"ALTER TABLE books ADD COLUMN {col} {decl}")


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


app = FastAPI(title="Novel Editor", version="2.0", lifespan=lifespan)


class ScanRequest(BaseModel):
    url: HttpUrl
    ongoing: bool = True


class EditRequest(BaseModel):
    chapter_ids: list[str]
    provider: str = "local"
    model: str = "qwen2.5:7b-instruct"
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
        new_links = [link for link in links if link.url not in existing]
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
                with SessionLocal() as db:
                    db.add(Chapter(id=chapter_id, book_id=book_id, source_url=link.url,
                                   canonical_url=link.url, title=title_value, chapter_index=link.chapter_index or i + 1,
                                   raw_path=str(path), raw_status="saved", content_hash=hashlib.sha256(text.encode()).hexdigest()))
                    # Atomic increment so parallel workers don't clobber each other's progress.
                    db.execute(update(Job).where(Job.id == job_id).values(completed=Job.completed + 1, current=title_value[:500]))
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


async def run_edit(job_id: str, book_id: str, chapter_ids: list[str], provider: str, model: str, target: str) -> None:
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        job.status = "running"
        job.total = len(chapter_ids)
        db.commit()
    errors = []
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
        # Raw files are stored as "title\n\nbody". Drop that first title paragraph so the
        # model never re-translates it (we prepend our own cleaned title below). Match the
        # raw's own first line, not chapter.title, which we may have rewritten via glossary.
        body = content
        first_para, sep, rest = content.lstrip().partition("\n\n")
        if sep and len(first_para) <= 200:  # a title line, not a real paragraph
            body = rest
        try:
            # Keep calls off the event loop; local inference can take minutes.
            edited = await asyncio.to_thread(polish, body, title, provider, model, target)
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
        except Exception as exc:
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
        db.commit()


@app.get("/", response_class=HTMLResponse)
def home():
    return (ROOT / "web" / "v2" / "index.html").read_text(encoding="utf-8")


@app.middleware("http")
async def redirect_apex_to_reader(request, call_next):
    # vanmach.bid / www.vanmach.bid -> trang đọc doc.vanmach.bid
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host in ("vanmach.bid", "www.vanmach.bid"):
        from starlette.responses import RedirectResponse
        return RedirectResponse(f"https://doc.vanmach.bid{request.url.path}", status_code=301)
    return await call_next(request)


@app.get("/v2", response_class=HTMLResponse)
def home_v2():
    # Bí danh cũ của trang đọc mới (nay là "/").
    return (ROOT / "web" / "v2" / "index.html").read_text(encoding="utf-8")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return (ROOT / "web" / "admin" / "index.html").read_text(encoding="utf-8")


@app.get("/api/sources")
def list_sources():
    from .sources import SUPPORTED_SOURCES
    return SUPPORTED_SOURCES


@app.get("/api/jobs")
def list_jobs(limit: int = 30):
    limit = max(1, min(limit, 200))
    with SessionLocal() as db:
        jobs = db.scalars(select(Job).order_by(Job.created_at.desc()).limit(limit)).all()
        titles = dict(db.execute(select(Book.id, Book.title)).all())
        return [{**job_payload(j), "book_title": titles.get(j.book_id, ""),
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
        return [{"id": b.id, "title": b.title or b.source_url, "url": b.source_url,
                 "domain": b.domain, "ongoing": b.ongoing,
                 "author": b.author or "", "original_title": b.original_title or "",
                 "cover": f"/api/books/{b.id}/cover" if b.cover_path else None,
                 "cover_url": b.cover_url or None,
                 "last_checked_at": b.last_checked_at.isoformat() if b.last_checked_at else None,
                 "next_check_at": b.next_check_at.isoformat() if b.next_check_at else None,
                 "chapter_count": len(b.chapters),
                 "vi_count": vi_count.get(b.id, 0),
                 "latest_vi": latest.get(b.id)} for b in books]


@app.get("/api/books/{book_id}/chapters")
def list_chapters(book_id: str):
    with SessionLocal() as db:
        chapters = db.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.chapter_index)).all()
        return [{"id": c.id, "title": c.title, "index": c.chapter_index, "url": c.source_url,
                 "raw_status": c.raw_status, "edit_status": c.edit_status} for c in chapters]


@app.post("/api/books/{book_id}/edit")
async def edit(book_id: str, req: EditRequest):
    if req.provider not in {"local", "cloud"}:
        raise HTTPException(400, "Provider phải là local hoặc cloud")
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
        valid = db.scalars(select(Chapter.id).where(Chapter.book_id == book_id,
                      Chapter.id.in_(req.chapter_ids), Chapter.raw_status == "saved")).all()
        if not valid:
            raise HTTPException(400, "Chưa có bản gốc đã tải để biên tập")
        job = create_job(db, book_id, "edit", len(valid))
    add_task(run_edit(job.id, book_id, list(valid), req.provider, req.model, req.target_language))
    return {"job_id": job.id}


@app.post("/api/books/{book_id}/watch")
def set_watch(book_id: str, req: WatchRequest):
    with SessionLocal() as db:
        if not db.get(Book, book_id):
            raise HTTPException(404, "Không tìm thấy truyện")
        watch = db.get(Watch, book_id)
        watch.enabled = req.enabled
        db.get(Book, book_id).ongoing = req.enabled
        db.commit()
        return {"book_id": book_id, "enabled": watch.enabled, "cadence_hours": watch.cadence_hours}


@app.post("/api/books/{book_id}/check-now")
async def check_now(book_id: str):
    with SessionLocal() as db:
        book = db.get(Book, book_id)
        if not book:
            raise HTTPException(404, "Không tìm thấy truyện")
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
        return PlainTextResponse(Path(path).read_text(encoding="utf-8"))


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
