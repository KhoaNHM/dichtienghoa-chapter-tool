"""Test Playwright cho trang quản trị: hàng chờ, chặn dịch trùng, giờ hiển thị.

  python tests/test_admin_ui.py                             # DB tạm, bộ dịch giả, không đụng data/
  python tests/test_admin_ui.py --live http://127.0.0.1:8765  # chỉ mở xem các trang của server đang chạy
"""
import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
ROOT = Path(__file__).resolve().parent.parent
A, B = "a" * 32, "b" * 32
failed = []


def check(name, fn):
    try:
        fn()
        print("OK  ", name)
    except Exception as exc:  # noqa: BLE001 - chạy hết các mục rồi mới báo
        failed.append(name)
        print("FAIL", name, "\n     ", str(exc)[:700].replace("\n", "\n      "))


def smoke(browser, base, routes):
    """Mọi trang mở được, không lỗi JS, không tràn ngang."""
    for label, width in (("desktop", 1280), ("mobile", 375)):
        page = browser.new_page(viewport={"width": width, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        for r in routes:
            def visit():
                errors.clear()
                page.goto(f"{base}/admin#/{r}")
                page.reload()
                expect(page.locator("h1").first).to_be_visible(timeout=15000)
                page.wait_for_timeout(500)
                assert not page.get_by_text("Lỗi:", exact=False).filter(has=page.locator(".empty")).count()
                assert not errors, errors
                over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
                assert over <= 1, f"tràn ngang {over}px"
            check(f"{label}: trang /{r}", visit)
        page.close()


def start_server():
    os.environ["NOVEL_DATA_DIR"] = tempfile.mkdtemp(prefix="vanmach_test_")
    sys.path.insert(0, str(ROOT))
    import uvicorn
    import app.main as m
    assert m.DATA != (ROOT / "data").resolve()
    gate, release = threading.Event(), threading.Event()
    m.Base.metadata.create_all(m.engine)
    raw = m.DATA / "raw.txt"
    raw.write_text("t\n\nbody", encoding="utf-8")
    with m.SessionLocal() as db:
        for b, title in ((A, "Truyen A"), (B, "Truyen B")):
            db.add(m.Book(id=b, title=title, source_url=f"http://x.test/{b}", canonical_url=b, domain="x.test"))
            db.flush()
            for i in range(1, 4):
                db.add(m.Chapter(id=f"{b[:31]}{i}", book_id=b, source_url="u", canonical_url=f"{b}{i}", title=f"Chuong {i}",
                                 chapter_index=i, source_language="zh", raw_path=str(raw), raw_status="saved", edit_status="pending"))
        # Hàng chờ cũ mang nhãn lỗi thời, cập nhật 2 giờ trước, 1/3 chương đã được luồng khác dịch.
        old = m.utcnow() - timedelta(hours=2)
        db.add(m.Job(id="q", book_id=A, kind="edit", status="waiting_claude", total=3, completed=0,
                     current="Codex đang dịch", created_at=old, updated_at=old))
        db.get(m.Chapter, f"{A[:31]}1").edit_status = "saved"
        db.commit()
    m._queue_add([{"chapter_id": f"{A[:31]}{i}", "job_id": "q"} for i in (1, 2, 3)])

    m.polish = lambda *a: (gate.wait(30), "ban dich")[1]
    m.translate_title = lambda t, *a: t
    m.apply_glossary = lambda t: t
    m.shutil.which = lambda x: "stub"
    m.claude_login_info = lambda force=False: None
    m.login_problem = lambda info: ""
    m.codex_login_ok = lambda: True

    async def driver(items, engine="claude"):
        await asyncio.to_thread(release.wait, 30)
        for it in items:
            m.put_edited(it["book_id"], it["chapter_id"], m.EditedBody(title="Da dich", text="x"))
        m._claude_state["active"] = False
    m._claude_driver = driver

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(m.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", gate, release


def main():
    live = sys.argv[sys.argv.index("--live") + 1].rstrip("/") if "--live" in sys.argv else None
    with sync_playwright() as p:
        browser = p.chromium.launch()
        if live:
            smoke(browser, live, ["", "books", "jobs", "llm", "traffic", "logs"])
        else:
            base, gate, release = start_server()
            flow(browser, base, gate, release)
            smoke(browser, base, ["", "books", "jobs", f"book/{A}", "traffic", "logs"])
        browser.close()
    print(f"\n{len(failed)} lỗi" if failed else "\nTẤT CẢ ĐẠT")
    os._exit(bool(failed))


def flow(browser, base, gate, release):
    ctx = browser.new_context(timezone_id="Asia/Ho_Chi_Minh", viewport={"width": 1280, "height": 900})
    ctx.set_default_timeout(8000)
    expect.set_options(timeout=12000)
    jobs, book = ctx.new_page(), ctx.new_page()
    jobs.goto(f"{base}/admin#/jobs")
    run, wait, done = jobs.locator("#jRun"), jobs.locator("#jWait"), jobs.locator("#jDone")

    def idle():
        expect(run).to_have_text("Không có tác vụ nào đang chạy.")
        expect(wait).to_contain_text("Còn 2 chương, chưa chạy")
        expect(wait).to_contain_text("1/3")
        expect(wait).not_to_contain_text("Codex đang dịch")
        expect(jobs.locator("#jobBadge")).to_be_hidden()
    check("hàng chờ đứng yên không nằm ở Đang chạy", idle)
    check("giờ đúng múi giờ VN", lambda: expect(wait).to_contain_text("2 giờ trước"))

    def open_book(b):
        book.goto(f"{base}/admin#/book/{b}")
        book.reload()
        expect(book.locator("#runEdit")).to_be_visible()

    def translate(b, prov):
        open_book(b)
        book.select_option("#prov", prov)
        book.select_option("#scope", "next")
        if book.locator("#revChk").is_visible():
            book.uncheck("#revChk")
        book.click("#runEdit")

    def start_queue():
        open_book(A)
        book.select_option("#cqEng", "claude")
        expect(book.locator("#cqRun")).to_be_enabled()
        book.click("#cqRun")
        expect(run).to_contain_text("Claude đang xử lý, còn 2 chương")
        expect(run).to_contain_text("Đang chạy")
        expect(jobs.locator("#jWaitBox")).to_be_hidden()
        expect(jobs.locator("#jobBadge")).to_have_text("1")
    check("chạy hàng chờ: chuyển lên Đang chạy", start_queue)

    def blocked(b, prov):
        translate(b, prov)
        expect(book.locator("#toast")).to_contain_text("đang được dịch bởi")
        expect(run.locator(".job")).to_have_count(1)
    check("dịch API khi hàng chờ đang chạy: bị chặn", lambda: blocked(A, "fpt"))

    def finish_queue():
        release.set()
        expect(run).to_have_text("Không có tác vụ nào đang chạy.")
        expect(done).to_contain_text("3/3")
    check("hàng chờ xong: chuyển xuống Gần đây, đủ 3/3", finish_queue)

    def api_job():
        translate(B, "fpt")
        expect(run.locator(".job")).to_have_count(1)
        blocked(B, "fpt")
        gate.set()
        expect(run).to_have_text("Không có tác vụ nào đang chạy.")
    check("bấm dịch API hai lần: lần hai bị chặn", api_job)
    ctx.close()


if __name__ == "__main__":
    main()
