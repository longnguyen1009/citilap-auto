"""Fail-closed Admin Authentication, Signed Web Session Cookies & CSRF Guards."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response

from app.config import settings

CSRF_COOKIE_NAME = "bridge_csrf"
SESSION_COOKIE_NAME = "bridge_session"
SALE_SESSION_COOKIE_NAME = "bridge_sale_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


def _sign_csrf_nonce(nonce: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"csrf:{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{nonce}.{mac}"


def issue_csrf_token(secret: str) -> str:
    return _sign_csrf_nonce(secrets.token_urlsafe(24), secret)


def is_valid_csrf_token(token: str | None, secret: str) -> bool:
    if not token or "." not in token or not secret:
        return False
    nonce, provided_mac = token.split(".", 1)
    if not nonce or not provided_mac:
        return False
    expected = _sign_csrf_nonce(nonce, secret)
    return hmac.compare_digest(expected, token)


def ensure_csrf_token(request: Request) -> str:
    secret = require_admin_secret()
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if is_valid_csrf_token(existing, secret):
        assert existing is not None
        return existing
    return issue_csrf_token(secret)


def attach_csrf_cookie(response: Response, csrf_token: str) -> None:
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=True,
        samesite="strict",
        path="/",
    )


def issue_session_cookie_value(username: str, secret: str) -> str:
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{username}:{exp}"
    mac = hmac.new(secret.encode("utf-8"), f"sess:{payload}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{mac}"


def is_valid_session_cookie(cookie_value: str | None, secret: str) -> bool:
    if not cookie_value or "." not in cookie_value or not secret:
        return False
    payload, provided_mac = cookie_value.rsplit(".", 1)
    if ":" not in payload or not provided_mac:
        return False
    user, exp_str = payload.rsplit(":", 1)
    if not hmac.compare_digest(user, settings.admin_username):
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected_mac = hmac.new(
        secret.encode("utf-8"), f"sess:{payload}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_mac, provided_mac)


def issue_sale_session_cookie_value(
    session_id: str,
    secret: str,
    ttl_seconds: int = SESSION_TTL_SECONDS,
) -> str:
    clean_sid = (session_id or "").strip()
    if not clean_sid or ":" in clean_sid or "." in clean_sid:
        raise ValueError("Invalid DeskSession id for sale cookie")
    exp = int(time.time()) + max(60, int(ttl_seconds))
    payload = f"ds:{clean_sid}:{exp}"
    mac = hmac.new(secret.encode("utf-8"), f"sale_sess:{payload}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{mac}"


def parse_sale_session_cookie(cookie_value: str | None, secret: str) -> str | None:
    if not cookie_value or "." not in cookie_value or not secret:
        return None
    payload, provided_mac = cookie_value.rsplit(".", 1)
    if not payload.startswith("ds:") or not provided_mac:
        return None
    parts = payload.split(":", 2)
    if len(parts) != 3:
        return None
    _prefix, session_id, exp_str = parts
    if not session_id or not exp_str:
        return None
    try:
        exp = int(exp_str)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    expected_mac = hmac.new(
        secret.encode("utf-8"), f"sale_sess:{payload}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_mac, provided_mac):
        return None
    return session_id


def require_admin_secret() -> str:
    secret = settings.admin_api_token.strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="ADMIN_AUTH_NOT_CONFIGURED",
        )
    return secret


def verify_admin_auth(request: Request) -> str:
    """
    Fail-closed Admin authentication (IMP-01).
    Accepts:
    - `X-Admin-Token: <admin_api_token>`
    - `Authorization: Bearer <admin_api_token>`
    - `Authorization: Basic base64(<admin_username>:<admin_api_token>)`
    - Signed HttpOnly cookie `bridge_session` issued via `/login`
    Returns auth method identifier ("header_token" | "bearer_token" | "basic" | "session_cookie").
    """
    secret = require_admin_secret()

    x_token = request.headers.get("X-Admin-Token")
    if x_token and hmac.compare_digest(x_token.strip(), secret):
        return "header_token"

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer = auth_header[len("Bearer ") :].strip()
        if bearer and hmac.compare_digest(bearer, secret):
            return "bearer_token"
    elif auth_header.startswith("Basic "):
        b64_part = auth_header[len("Basic ") :].strip()
        try:
            decoded = base64.b64decode(b64_part, validate=True).decode("utf-8")
            user, password = decoded.split(":", 1)
        except Exception:
            user, password = "", ""
        if hmac.compare_digest(user, settings.admin_username) and hmac.compare_digest(password, secret):
            return "basic"

    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if is_valid_session_cookie(session_cookie, secret):
        return "session_cookie"

    raise HTTPException(
        status_code=401,
        detail="ADMIN_AUTH_REQUIRED",
        headers={"WWW-Authenticate": 'Basic realm="CitiLap Bridge Admin"'},
    )


def verify_same_origin(request: Request) -> None:
    expected_host = request.url.netloc
    origin = request.headers.get("Origin")
    if origin:
        parsed = urlparse(origin)
        if parsed.netloc != expected_host:
            raise HTTPException(status_code=403, detail="CSRF_ORIGIN_MISMATCH")
        return
    referer = request.headers.get("Referer")
    if referer:
        parsed = urlparse(referer)
        if parsed.netloc != expected_host:
            raise HTTPException(status_code=403, detail="CSRF_REFERER_MISMATCH")


def verify_admin_form_csrf(request: Request, csrf_token: str | None) -> None:
    """Block CSRF on all Admin HTML form mutations (IMP-01)."""
    secret = require_admin_secret()
    verify_same_origin(request)
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    submitted_token = (csrf_token or request.headers.get("X-CSRF-Token") or "").strip()
    if (
        not cookie_token
        or not submitted_token
        or not is_valid_csrf_token(cookie_token, secret)
        or not hmac.compare_digest(cookie_token, submitted_token)
    ):
        raise HTTPException(status_code=403, detail="CSRF_TOKEN_INVALID_OR_MISSING")


def require_admin_read(request: Request) -> str:
    return verify_admin_auth(request)


def require_admin_json_mutation(request: Request) -> str:
    auth_kind = verify_admin_auth(request)
    verify_same_origin(request)
    if auth_kind in ("basic", "session_cookie"):
        verify_admin_form_csrf(request, None)
    return auth_kind


def is_browser_html_navigation(request: Request) -> bool:
    """Return True only when a real browser requests an HTML page (not API / TestClient `*/*`)."""
    accept = (request.headers.get("Accept") or "").lower()
    return "text/html" in accept and not request.headers.get("Authorization") and not request.headers.get("X-Admin-Token")


def safe_redirect_path(target: str | None, fallback: str = "/") -> str:
    if not target:
        return fallback
    cleaned = target.strip()
    allowed_prefixes = ("/", "/accounts", "/leads", "/inbox", "/publish", "/ai-hub", "/brain", "/connections", "/settings", "/system", "/extension")
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        base = cleaned.split("?", 1)[0]
        if base in allowed_prefixes:
            return cleaned
    return fallback
