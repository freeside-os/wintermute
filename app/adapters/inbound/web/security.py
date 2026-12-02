"""Security boundaries for Wintermute Web Server: loopback guard, auth, CSRF, path canonicalization."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote, urlparse

from blacksheep import Cookie, CookieSameSiteMode, Request, Response, redirect
from blacksheep import json as json_response

from app.adapters.inbound.web.http import request_path

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_PKG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_PUBLIC_PATHS = frozenset({"/health", "/login"})

CSRF_COOKIE_NAME = "wintermute_csrf"
AUTH_COOKIE_NAME = "wintermute_auth"


def is_loopback_host(host: str) -> bool:
    cleaned = (host or "").strip().lower().strip("[]")
    return cleaned in _LOOPBACK_HOSTS


def validate_bind_security(host: str, token: str | None) -> None:
    """Refuse non-loopback binding unless an explicit WINTERMUTE_WEB_TOKEN is set."""
    if not is_loopback_host(host) and not (token and token.strip()):
        raise RuntimeError(
            f"Refusing to bind non-loopback host '{host}' without WINTERMUTE_WEB_TOKEN set."
        )


def validate_safe_id(raw_id: str, *, label: str = "identifier") -> str:
    """Validate path/query IDs against traversal, slashes, and control characters."""
    cleaned = (raw_id or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {label}: path traversal or separator rejected.")
    if not _SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}}$.")
    return cleaned


def validate_package_name(raw_name: str) -> str:
    """Validate a package or group name against traversal and unsafe characters."""
    cleaned = (raw_name or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError("Invalid package name.")
    if not _SAFE_PKG_NAME_RE.match(cleaned):
        raise ValueError("Invalid package name.")
    return cleaned


def safe_resolve_under(base_dir: Path, *parts: str) -> Path:
    """Resolve child path under base_dir and reject any escape via '..' or symlinks."""
    base_resolved = base_dir.resolve()
    candidate = base_dir
    for part in parts:
        validate_safe_id(part, label="path segment")
        candidate = candidate / part
    resolved = candidate.resolve()
    if resolved != base_resolved and not resolved.is_relative_to(base_resolved):
        raise PermissionError(f"Path '{resolved}' escapes allowed root '{base_resolved}'.")
    return resolved


def sign_auth_cookie(token: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_auth_cookie(cookie_val: str | None, token: str, secret: str) -> bool:
    if not cookie_val:
        return False
    expected = sign_auth_cookie(token, secret)
    return hmac.compare_digest(cookie_val, expected)


def _extract_bearer_token(request: Request) -> str | None:
    raw = request.get_first_header(b"authorization")
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return None


def _is_api_request(request: Request) -> bool:
    path = request_path(request)
    if path.startswith("/api/"):
        return True
    accept = request.get_first_header(b"accept")
    if accept and b"application/json" in accept.lower() and b"text/html" not in accept.lower():
        return True
    return False


def _same_origin_check(request: Request) -> bool:
    sec_fetch = request.get_first_header(b"sec-fetch-site")
    if sec_fetch:
        val = sec_fetch.decode("utf-8", errors="replace").strip().lower()
        if val == "cross-site":
            return False

    origin = request.get_first_header(b"origin")
    host_hdr = request.get_first_header(b"host")
    if origin and host_hdr:
        origin_str = origin.decode("utf-8", errors="replace").strip()
        if origin_str != "null":
            parsed = urlparse(origin_str)
            expected_host = host_hdr.decode("utf-8", errors="replace").strip().lower()
            if parsed.netloc.lower() != expected_host:
                return False
    return True


def make_auth_middleware(token: str | None, cookie_secret: str) -> Callable[..., Awaitable[Response]]:
    """Enforce Bearer or signed session cookie authentication when web_token is configured."""

    async def _auth_middleware(
        request: Request, handler: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not token:
            return await handler(request)

        path = request_path(request)
        if path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await handler(request)

        bearer = _extract_bearer_token(request)
        if bearer and hmac.compare_digest(bearer, token):
            return await handler(request)

        cookie_val = request.get_cookie(AUTH_COOKIE_NAME)
        if verify_auth_cookie(cookie_val, token, cookie_secret):
            return await handler(request)

        if _is_api_request(request):
            return json_response(
                {"error": "Authentication required. Provide Authorization: Bearer <token>."},
                status=401,
            )
        next_url = quote(path, safe="/")
        return redirect(f"/login?next={next_url}")

    return _auth_middleware


def make_csrf_middleware() -> Callable[..., Awaitable[Response]]:
    """Protect mutating browser requests with double-submit CSRF cookie + Origin checks."""

    async def _csrf_middleware(
        request: Request, handler: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        method = (request.method or "GET").upper()
        path = request_path(request)
        csrf_cookie = request.get_cookie(CSRF_COOKIE_NAME)

        if method in _SAFE_METHODS:
            token_val = csrf_cookie or secrets.token_urlsafe(24)
            request._wm_csrf_token = token_val  # type: ignore[attr-defined]
            response = await handler(request)
            if not csrf_cookie:
                response.set_cookie(
                    Cookie(
                        name=CSRF_COOKIE_NAME,
                        value=token_val,
                        path="/",
                        http_only=False,
                        same_site=CookieSameSiteMode.LAX,
                    )
                )
            return response

        if csrf_cookie:
            request._wm_csrf_token = csrf_cookie  # type: ignore[attr-defined]

        # Bearer-authenticated programmatic API clients bypass browser CSRF cookie check
        if _extract_bearer_token(request):
            return await handler(request)

        if not _same_origin_check(request):
            return json_response({"error": "CSRF check failed: cross-origin request rejected."}, status=403)

        if not csrf_cookie:
            return json_response({"error": "CSRF token missing (cookie not set)."}, status=403)

        header_tok = request.get_first_header(b"x-csrf-token")
        submitted = header_tok.decode("utf-8", errors="replace").strip() if header_tok else ""
        if not submitted:
            ct = request.content_type() or b""
            if b"application/x-www-form-urlencoded" in ct.lower() or b"multipart/form-data" in ct.lower():
                form_data = await request.form()
                if isinstance(form_data, dict):
                    raw_csrf = form_data.get("_csrf")
                    if isinstance(raw_csrf, list):
                        submitted = str(raw_csrf[0]) if raw_csrf else ""
                    elif raw_csrf is not None:
                        submitted = str(raw_csrf)
            elif request.declares_json():
                try:
                    body = await request.json()
                    if isinstance(body, dict) and "_csrf" in body:
                        submitted = str(body["_csrf"])
                except Exception:
                    pass

        if not submitted or not hmac.compare_digest(submitted, csrf_cookie):
            if path == "/login":
                # Allow login POST if CSRF cookie was obtained on GET /login; reject otherwise
                return json_response({"error": "CSRF validation failed on login."}, status=403)
            return json_response({"error": "CSRF token missing or invalid."}, status=403)

        return await handler(request)

    return _csrf_middleware
