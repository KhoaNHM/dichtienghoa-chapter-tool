"""Long-lived, human-in-the-loop browser session.

Design notes
------------
* One real Chrome instance per app process, reused for every page of every job.
  Re-launching a browser per page (the old behaviour) threw away the verified
  session state and made the user face a new challenge on every chapter.
* Default mode ("cdp") starts the user's installed Chrome as a normal process
  with a dedicated profile and only *attaches* to it over the DevTools protocol
  to read the DOM. The person completes any human verification themselves in
  that window. Nothing here solves CAPTCHAs or spoofs browser fingerprints.
* Playwright's bundled Chromium is only a fallback: on some networks it is
  reset at the TLS layer while installed Chrome is not.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

StatusCallback = Callable[[str], Awaitable[None]]


class VerificationTimeout(RuntimeError):
    """The person did not finish human verification, or the site keeps re-challenging."""

CHALLENGE_TITLE = re.compile(
    r"just a moment|attention required|security check|verify(?:ing)? you are (?:a )?human|ddos-guard|checking your browser",
    re.I,
)
CHALLENGE_TEXT = re.compile(
    r"performing security verification|verif(?:y|ies) you are (?:not a bot|human)|checking if the site connection is secure"
    r"|checking your browser before accessing|enable javascript and cookies to continue|complete the security check",
    re.I,
)
# Only visible challenge widgets; invisible reCAPTCHA v3 iframes stay on normal pages forever
# and previously made the wait loop hang until timeout.
CHALLENGE_SELECTOR = (
    "#challenge-form, #challenge-running, #cf-challenge-running, #challenge-stage, "
    "iframe[src*='challenges.cloudflare.com'], iframe[src*='hcaptcha.com'], "
    ".g-recaptcha:not([data-size='invisible'])"
)

PAGE_STATE_JS = """(sel) => {
  const text = document.body ? document.body.innerText || '' : '';
  return {title: document.title || '', text: text.slice(0, 4000), length: text.length,
          widget: !!document.querySelector(sel)};
}"""

LOAD_MORE = re.compile(r"(?:load more|show more|more chapters|xem thêm|tải thêm|加载更多|更多章节|展开更多)", re.I)


def is_challenge_state(state: dict) -> bool:
    if CHALLENGE_TITLE.search(state.get("title", "")):
        return True
    # Challenge pages are short; long real pages may mention "captcha" in passing.
    if state.get("length", 0) < 3000 and CHALLENGE_TEXT.search(state.get("text", "")):
        return True
    return bool(state.get("widget")) and state.get("length", 0) < 3000


def find_chrome() -> str | None:
    configured = os.environ.get("NOVEL_CHROME_PATH")
    if configured and Path(configured).is_file():
        return configured
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("google-chrome") or shutil.which("chrome") or shutil.which("chromium")


class BrowserSession:
    def __init__(self) -> None:
        self._lock = None  # created lazily on the Playwright loop
        self._pw = None
        self._browser = None
        self._context = None
        self._process: subprocess.Popen | None = None
        self._anchors: dict = {}  # origin -> cleared Playwright page used for in-page fetches
        self.mode = os.environ.get("NOVEL_BROWSER_MODE", "cdp").lower()
        self.port = int(os.environ.get("NOVEL_CDP_PORT", "9333"))
        self.challenge_timeout = float(os.environ.get("NOVEL_CHALLENGE_TIMEOUT", "300"))
        # Playwright spawns its driver via asyncio subprocesses, which require a Proactor
        # event loop on Windows. Under uvicorn the server loop may be a Selector loop (no
        # subprocess support -> NotImplementedError), so we run ALL Playwright work on our
        # own dedicated loop in a background thread, regardless of the caller's loop.
        self._pw_loop: asyncio.AbstractEventLoop | None = None
        self._pw_thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._pw_loop and self._pw_loop.is_running():
                return self._pw_loop
            if os.name == "nt" and hasattr(asyncio, "ProactorEventLoop"):
                loop = asyncio.ProactorEventLoop()
            else:
                loop = asyncio.new_event_loop()
            self._pw_loop = loop
            self._pw_thread = threading.Thread(target=self._run_loop, args=(loop,), name="playwright-loop", daemon=True)
            self._pw_thread.start()
            return loop

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    async def _run(self, coro):
        """Run a coroutine on the dedicated Playwright loop and await it from the caller's loop."""
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(future)

    # ---------- lifecycle ----------
    async def _ensure(self, on_status: StatusCallback | None) -> None:
        if self._context is not None:
            try:
                if self._browser is None or self._browser.is_connected():
                    _ = self._context.pages  # raises if the context is gone
                    return
            except Exception:
                pass
            await self._reset()
        from playwright.async_api import async_playwright
        from .db import DATA

        self._pw = await async_playwright().start()
        proxy = os.environ.get("NOVEL_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        chrome = find_chrome()
        if self.mode == "cdp" and chrome:
            if on_status:
                await on_status("Opening Chrome. If a verification page appears, complete it in that window.")
            endpoint = f"http://127.0.0.1:{self.port}"
            if not await self._cdp_alive(endpoint):
                profile = DATA / "chrome-profile"
                profile.mkdir(parents=True, exist_ok=True)
                args = [chrome, f"--remote-debugging-port={self.port}", "--remote-debugging-address=127.0.0.1",
                        f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "about:blank"]
                if proxy:
                    args.insert(1, f"--proxy-server={proxy}")
                self._process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(60):
                    if await self._cdp_alive(endpoint):
                        break
                    await asyncio.sleep(0.25)
                else:
                    raise RuntimeError(f"Chrome did not open its DevTools endpoint on port {self.port}.")
            self._browser = await self._pw.chromium.connect_over_cdp(endpoint)
            self._context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
        else:
            if on_status:
                await on_status("Opening Chromium. If a verification page appears, complete it in that window.")
            profile = DATA / "browser-profile"
            profile.mkdir(parents=True, exist_ok=True)
            self._context = await self._pw.chromium.launch_persistent_context(
                str(profile), headless=False, channel="chrome" if chrome else None,
                proxy={"server": proxy} if proxy else None, viewport={"width": 1440, "height": 1000},
            )
            self._browser = None

    @staticmethod
    async def _cdp_alive(endpoint: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
                return (await client.get(endpoint + "/json/version")).status_code == 200
        except Exception:
            return False

    async def _reset(self) -> None:
        # CDP mode: closing the Browser only disconnects; the Chrome window keeps its session.
        target = self._browser or self._context
        for closer in (getattr(target, "close", None), getattr(self._pw, "stop", None)):
            if closer:
                try:
                    await closer()
                except Exception:
                    pass
        self._pw = self._browser = self._context = None
        self._anchors.clear()

    async def close(self) -> None:
        if self._pw_loop is None:
            return
        try:
            await self._run(self._close_impl())
        except Exception:
            pass

    async def _close_impl(self) -> None:
        async with self._get_lock():
            await self._reset()
            if self._process and self._process.poll() is None:
                self._process.terminate()
            self._process = None

    def _get_lock(self) -> asyncio.Lock:
        # Must be created on the Playwright loop, where it is awaited.
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # ---------- fetching ----------
    async def fetch(self, url: str, on_status: StatusCallback | None = None, expand: bool = False,
                    guard: Callable[[str], None] | None = None) -> tuple[str, str]:
        """Load `url` in the shared browser; wait for the human if a challenge appears.

        Public entry point: dispatches onto the dedicated Playwright loop. `on_status`
        (bound to the caller's loop) is invoked there via a small cross-loop shim.
        """
        shim = self._status_shim(on_status, asyncio.get_running_loop()) if on_status else None
        return await self._run(self._fetch_impl(url, shim, expand, guard))

    @staticmethod
    def _status_shim(on_status: StatusCallback, caller_loop: asyncio.AbstractEventLoop) -> StatusCallback:
        async def shim(message: str) -> None:
            try:
                future = asyncio.run_coroutine_threadsafe(on_status(message), caller_loop)
                await asyncio.wrap_future(future)
            except Exception:
                pass
        return shim

    async def _fetch_impl(self, url: str, on_status: StatusCallback | None, expand: bool,
                          guard: Callable[[str], None] | None) -> tuple[str, str]:
        async with self._get_lock():
            await self._ensure(on_status)
            page = await self._context.new_page()
            try:
                if guard:
                    async def route_guard(route):
                        request = route.request
                        if request.resource_type == "document" and request.url.startswith("http"):
                            try:
                                guard(request.url)
                            except Exception:
                                await route.abort()
                                return
                        await route.continue_()
                    await page.route("**/*", route_guard)
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await self._wait_past_challenge(page, on_status)
                if expand:
                    await self._expand_listing(page)
                content, final_url = await page.content(), page.url
                await self._mint_cookies(page, url)
                # Keep this cleared tab as the host's "anchor": later chapters are fetched from
                # inside it (same-origin fetch, no navigation), so no new challenge per chapter.
                origin = self._origin(final_url)
                old = self._anchors.get(origin)
                self._anchors[origin] = page
                if old is not None and old is not page:
                    try:
                        await old.close()
                    except Exception:
                        pass
                return content, final_url
            finally:
                if self._anchors.get(self._origin(page.url)) is not page:
                    try:
                        await page.close()
                    except Exception:
                        pass

    @staticmethod
    def _origin(url: str) -> str:
        from urllib.parse import urlparse
        parts = urlparse(url)
        return f"{parts.scheme}://{parts.netloc}".lower()

    def has_anchor(self, url: str) -> bool:
        page = self._anchors.get(self._origin(url))
        return page is not None and not page.is_closed()

    async def fetch_in_page(self, url: str, guard: Callable[[str], None] | None = None) -> tuple[str, str] | None:
        """Fetch `url` from inside the host's already-verified tab. None => caller should navigate."""
        return await self._run(self._fetch_in_page_impl(url, guard))

    async def _fetch_in_page_impl(self, url: str, guard) -> tuple[str, str] | None:
        async with self._get_lock():
            page = self._anchors.get(self._origin(url))
            if page is None or page.is_closed():
                return None
            try:
                if guard:
                    guard(url)
                status, text, final = await page.evaluate(
                    "async (u) => { const r = await fetch(u, {credentials: 'include'});"
                    " return [r.status, await r.text(), r.url]; }", url)
            except Exception:
                return None
            if status >= 400 or len(text) < 200 or self._origin(final) != self._origin(url):
                return None
            head = text[:20000]
            if CHALLENGE_TITLE.search(head) or (len(text) < 60000 and CHALLENGE_TEXT.search(head)) or "cf_chl_opt" in head:
                return None
            return text, final

    async def _mint_cookies(self, page, url: str) -> None:
        """Hand the cleared session (cookies + UA) to the browserless curl_cffi tier."""
        try:
            from urllib.parse import urlparse

            from . import httpclient
            cookies = await self._context.cookies()
            user_agent = await page.evaluate("navigator.userAgent")
            httpclient.remember(urlparse(url).hostname or "", cookies, user_agent)
        except Exception:
            pass

    async def _state(self, page) -> dict | None:
        try:
            return await page.evaluate(PAGE_STATE_JS, CHALLENGE_SELECTOR)
        except Exception:
            return None  # mid-navigation (challenges reload the page when they pass)

    async def _wait_past_challenge(self, page, on_status: StatusCallback | None) -> None:
        loop = asyncio.get_running_loop()
        # Many managed challenges pass by themselves within a few seconds in a real browser.
        auto_deadline = loop.time() + 12
        deadline = loop.time() + self.challenge_timeout
        announced = False
        while True:
            state = await self._state(page)
            if state is not None and not is_challenge_state(state) and state["length"] > 50:
                if announced and on_status:
                    await on_status("Verification completed. Resuming…")
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
                return
            now = loop.time()
            if now > auto_deadline and not announced:
                announced = True
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
                if on_status:
                    await on_status(f"Human verification required. Complete it in the Chrome window "
                                    f"(waiting up to {int(self.challenge_timeout // 60)} min).")
            if now > deadline:
                raise VerificationTimeout("Human verification was not completed in time, or the site keeps re-challenging this browser. "
                                          "Finish it in the Chrome window, then press Check again.")
            if page.is_closed():
                raise RuntimeError("The browser tab was closed before verification finished.")
            await asyncio.sleep(1.5)

    @staticmethod
    async def _expand_listing(page) -> None:
        for _ in range(4):
            button = page.get_by_role("button", name=LOAD_MORE)
            try:
                if await button.count() == 0:
                    break
                await button.first.click(timeout=1200)
                await page.wait_for_timeout(500)
            except Exception:
                break
        previous_height = 0
        for _ in range(6):
            try:
                height = await page.evaluate("document.body.scrollHeight")
                if height <= previous_height:
                    break
                previous_height = height
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await page.wait_for_timeout(350)
            except Exception:
                break


session = BrowserSession()
