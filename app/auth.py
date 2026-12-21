"""Bảo vệ API quản trị: mọi /api/* (trừ danh sách công khai của trang đọc) phải có JWT Cloudflare Access hợp lệ.

Truy cập thẳng từ máy chủ (127.0.0.1, không qua Cloudflare) không cần đăng nhập.
Cấu hình qua env: CF_TEAM_DOMAIN, CF_ACCESS_AUD. Đặt ADMIN_AUTH=off để tắt (chỉ để gỡ lỗi).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

import jwt
from fastapi.responses import JSONResponse

logger = logging.getLogger("novel_editor")
TEAM_DOMAIN = os.environ.get("CF_TEAM_DOMAIN", "vanmach.cloudflareaccess.com")
AUD = os.environ.get("CF_ACCESS_AUD", "282897844ecbb09eb3f07eac6e9d481f750d583769977ce1561b0998ae72c413")
ENABLED = os.environ.get("ADMIN_AUTH", "on").lower() != "off"

_jwks = jwt.PyJWKClient(f"https://{TEAM_DOMAIN}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10)

# API mà trang đọc công khai cần (chỉ GET, trừ /api/track).
PUBLIC_GET = [re.compile(p) for p in (
    r"^/api/books$", r"^/api/glossary$", r"^/api/search$",
    r"^/api/books/[0-9a-f]{32}/chapters$",
    r"^/api/books/[0-9a-f]{32}/cover$",
    r"^/api/books/[0-9a-f]{32}/chapters/[0-9a-f]{32}/(raw|edited)$",
)]
PUBLIC_POST = [re.compile(r"^/api/track$")]


def is_public(method: str, path: str) -> bool:
    if method in ("GET", "HEAD"):
        return any(p.fullmatch(path) for p in PUBLIC_GET)
    if method == "POST":
        return any(p.fullmatch(path) for p in PUBLIC_POST)
    return False


def is_direct_local(request) -> bool:
    """Request đến thẳng từ chính máy (không đi qua Cloudflare tunnel)."""
    h = request.headers
    via_cf = any(k in h for k in ("cf-ray", "cf-connecting-ip", "cf-ipcountry", "x-forwarded-for"))
    host = request.client.host if request.client else ""
    return not via_cf and host in ("127.0.0.1", "::1", "localhost")


def verify(token: str) -> bool:
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        jwt.decode(token, key, algorithms=["RS256"], audience=AUD, issuer=f"https://{TEAM_DOMAIN}")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Access JWT bị từ chối: %s", exc)
        return False


async def admin_guard(request, call_next):
    path = request.url.path
    if (ENABLED and path.startswith("/api/") and request.method != "OPTIONS"
            and not is_public(request.method, path) and not is_direct_local(request)):
        token = request.cookies.get("CF_Authorization") or request.headers.get("cf-access-jwt-assertion") or ""
        if not token or not await asyncio.to_thread(verify, token):
            return JSONResponse({"detail": "Cần đăng nhập quản trị"}, status_code=401)
    return await call_next(request)
