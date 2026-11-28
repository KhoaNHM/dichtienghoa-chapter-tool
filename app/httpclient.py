"""Browserless fetch tier using a real-Chrome TLS fingerprint (curl_cffi).

Why this exists
---------------
Plain httpx is reset at the TLS layer by some ISPs (SNI filtering) and is also
trivially fingerprinted/blocked by Cloudflare. `curl_cffi` impersonates Chrome's
TLS/HTTP2 fingerprint, so it *reaches* those origins without a browser.

It still cannot execute JavaScript, so it cannot by itself solve an interactive
"Just a moment" challenge. The strategy is therefore:

* Use the real browser (see `browser.py`) **once** to clear the challenge and
  mint the `cf_clearance` cookie.
* `remember()` stores those cookies + the browser's User-Agent here.
* Every later request to that host goes through `fetch()` — curl_cffi with the
  minted cookies and a matching Chrome fingerprint — so no browser is needed per
  chapter. The browser is only revisited if the cookie later stops working.

Nothing here solves a CAPTCHA or forges a challenge token; it only reuses a
clearance the person already passed in their own browser.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from urllib.parse import urlparse

CHALLENGE_MARKERS = re.compile(
    r"cf_chl_opt|challenge-platform|cf-browser-verification|just a moment|attention required|"
    r"checking if the site connection is secure|__cf_chl",
    re.I,
)

_lock = threading.Lock()
_cookies: dict[str, dict[str, str]] = {}   # host -> {name: value}
_user_agent: dict[str, str] = {}           # host -> UA string
_impersonate = os.environ.get("NOVEL_IMPERSONATE", "chrome")


def available() -> bool:
    try:
        import curl_cffi  # noqa: F401
        return True
    except Exception:
        return False


def _registrable(host: str) -> str:
    host = (host or "").lower().lstrip(".")
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def remember(host: str, cookies: list[dict], user_agent: str | None) -> None:
    """Store cookies (Playwright format) and UA minted by the browser for `host`."""
    if not host:
        return
    base = _registrable(host)
    jar = {}
    for cookie in cookies or []:
        name, value = cookie.get("name"), cookie.get("value")
        domain = _registrable(cookie.get("domain", ""))
        if name and value is not None and (domain == base or not domain):
            jar[name] = value
    if not jar:
        return
    with _lock:
        _cookies.setdefault(base, {}).update(jar)
        if user_agent:
            _user_agent[base] = user_agent


def has_clearance(host: str) -> bool:
    with _lock:
        return bool(_cookies.get(_registrable(host)))


@dataclass
class Result:
    text: str
    final_url: str
    status: int
    is_challenge: bool


def fetch(url: str, timeout: float = 30) -> Result | None:
    """Blocking curl_cffi GET with stored cookies/UA. Returns None if curl_cffi is missing."""
    try:
        from curl_cffi import requests
    except Exception:
        return None
    base = _registrable(urlparse(url).hostname or "")
    with _lock:
        cookies = dict(_cookies.get(base, {}))
        ua = _user_agent.get(base)
    headers = {"User-Agent": ua} if ua else {}
    headers.setdefault("Accept-Language", "vi,en-US;q=0.9,en;q=0.8")
    proxy = os.environ.get("NOVEL_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    response = requests.get(url, impersonate=_impersonate, timeout=timeout, headers=headers,
                            cookies=cookies or None, proxies=proxies, allow_redirects=True)
    text = response.text or ""
    challenge = response.status_code in (403, 429, 503) and bool(CHALLENGE_MARKERS.search(text[:20000]))
    if not challenge and len(text) < 60000 and CHALLENGE_MARKERS.search(text[:20000]):
        challenge = True
    # Persist any fresh cookies the origin set (e.g. refreshed cf_clearance).
    try:
        fresh = {c.name: c.value for c in response.cookies.jar if _registrable(c.domain) == base}
        if fresh:
            with _lock:
                _cookies.setdefault(base, {}).update(fresh)
    except Exception:
        pass
    return Result(text, str(response.url), response.status_code, challenge)
