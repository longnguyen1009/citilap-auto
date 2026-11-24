"""
Meta Pages, Messenger OAuth/Webhook, and Read-Only Meta Ads Graph API Engine
(adapted from Javis OS messenger_oauth.py, messenger_setup.py, graph_output.py,
meta-pages-graph, and meta-ads-graph — MIT License).

Safety Invariants:
- All secrets (Page token, App secret, Ads token) are encrypted at rest via `secrets_store`.
- `sanitize_graph_output()` strips credentials from all responses/errors at the output boundary.
- All outbound writes (Fanpage post, comment reply, Messenger reply) strictly enforce `STOP_ALL`,
  `Account.stop_flag`, and `ExternalConnection.enabled`.
- Meta Ads tools are strictly READ-ONLY (GET only — never creates/modifies ads or spends budget).
- Meta Webhook POST verifies `X-Hub-Signature-256` HMAC-SHA256 over raw body bytes; `is_echo`
  automatically transitions the conversation to `HUMAN_ACTIVE` so AI never talks over human Sale.
"""
from __future__ import annotations

import hashlib
import hmac
import html as html_mod
import json
import re
import secrets
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from sqlalchemy.orm import Session

from app.brain.customer_profiles import refresh_customer_profile
from app.config import settings
from app.connectors.secrets_store import decrypt_credentials_dict, encrypt_credentials_dict
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)

GRAPH_VERSION = "v25.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
FACEBOOK_WEB = "https://www.facebook.com"

OAUTH_TTL_SECONDS = 15 * 60
OAUTH_SCOPES = (
    "pages_show_list",
    "pages_messaging",
    "pages_manage_metadata",
    "pages_read_engagement",
    "pages_read_user_content",
    "pages_manage_engagement",
    "pages_manage_posts",
    "business_management",
)
INSIGHTS_SCOPES = ("read_insights",)
ADS_SCOPES = ("ads_read",)

REQUIRED_PAGE_SCOPES = ("pages_messaging", "pages_manage_metadata", "pages_read_engagement")
COMMENT_SCOPES = ("pages_read_user_content", "pages_manage_engagement")
POST_SCOPES = ("pages_manage_posts",)
WEBHOOK_FIELDS_FULL = "messages,messaging_postbacks,message_echoes,messaging_referrals,feed"
WEBHOOK_FIELDS_CORE = "messages,messaging_postbacks,message_echoes"

INSIGHT_FIELDS = "spend,impressions,clicks,ctr,cpc,cpm,reach,frequency,actions,action_values"
CAMPAIGN_FIELDS = "name,status,effective_status,objective,daily_budget,lifetime_budget,start_time,stop_time"
MIN_SCHEDULE_LEAD_SECONDS = 11 * 60

_SECRET_KEYS = frozenset(
    {
        "access_token",
        "page_access_token",
        "user_access_token",
        "api_key",
        "webhook_secret",
        "input_token",
        "appsecret_proof",
        "app_secret",
        "client_secret",
        "refresh_token",
        "fb_exchange_token",
        "authorization",
        "client_token",
    }
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_ASSIGN_RE = re.compile(
    r"((?:page_access_token|user_access_token|access_token|api_key|webhook_secret|input_token|"
    r"appsecret_proof|app_secret|client_secret|refresh_token|"
    r"fb_exchange_token|client_token)\s*[=:]\s*)([^\s&,;\"'<>]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bBearer\s+[^\s,;\"'<>]+", re.IGNORECASE)

_oauth_lock = threading.Lock()
_oauth_pending: dict[str, dict[str, Any]] = {}


# ==================== Output Sanitizer & Crypto Helpers ====================


def _norm_key(value: Any) -> str:
    return unquote(str(value)).casefold().replace("-", "_")


def _scrub_url(match: re.Match[str]) -> str:
    original = match.group(0)
    try:
        parts = urlsplit(original)
        query = parse_qsl(parts.query, keep_blank_values=True)
        safe_q = [(k, v) for k, v in query if _norm_key(k) not in _SECRET_KEYS]
        frag = parse_qsl(parts.fragment, keep_blank_values=True)
        safe_f = [(k, v) for k, v in frag if _norm_key(k) not in _SECRET_KEYS]
        if safe_q == query and safe_f == frag:
            return original
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(safe_q), urlencode(safe_f)))
    except ValueError:
        return "[invalid Graph URL removed]"


def sanitize_graph_output(value: Any) -> Any:
    """Strip Graph access tokens & secrets recursively without mutating public API fields."""
    if isinstance(value, dict):
        return {k: sanitize_graph_output(v) for k, v in value.items() if _norm_key(k) not in _SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [sanitize_graph_output(item) for item in value]
    if isinstance(value, str):
        cleaned = _URL_RE.sub(_scrub_url, value)
        cleaned = _ASSIGN_RE.sub(lambda m: m.group(1) + "[REDACTED]", cleaned)
        return _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    return value


def appsecret_proof(access_token: str, app_secret: str) -> str:
    return hmac.new(app_secret.encode("utf-8"), access_token.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_meta_webhook_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Verify Meta `X-Hub-Signature-256: sha256=<hex>` strictly over raw bytes."""
    if not app_secret or not signature_header:
        return False
    sig = signature_header.strip()
    if not sig.startswith("sha256="):
        return False
    provided = sig[len("sha256=") :].strip().lower()
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(expected, provided)


def _explain_meta_error(data: dict[str, Any], fallback: str = "Meta API error") -> str:
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return fallback
    code = err.get("code")
    msg = str(err.get("message") or fallback)
    if code == 190:
        return f"Token đã hết hạn hoặc bị thu hồi (190): {msg}"
    if code in (10, 200):
        return f"App thiếu quyền hoặc chưa chuyển Live ({code}): {msg}"
    if code == 100:
        return f"Tham số hoặc loại token không khớp (100): {msg}"
    return f"Meta API ({code}): {msg}" if code is not None else msg


def _graph_get(path: str, params: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any]:
    url = f"{GRAPH_BASE}/{path.lstrip('/')}"
    own = client is None
    cli = client or httpx.Client(timeout=25.0)
    try:
        resp = cli.get(url, params=params)
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"error": {"message": f"HTTP {resp.status_code}: {resp.text[:200]}"}}
    except Exception as exc:
        return {"error": {"message": f"{type(exc).__name__}: {exc}"}}
    finally:
        if own:
            cli.close()


def _graph_post(
    path: str,
    data_payload: dict[str, Any],
    *,
    as_json: bool = False,
    params: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    url = f"{GRAPH_BASE}/{path.lstrip('/')}"
    own = client is None
    cli = client or httpx.Client(timeout=25.0)
    try:
        if as_json:
            resp = cli.post(url, params=params, json=data_payload)
        else:
            resp = cli.post(url, params=params, data=data_payload)
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"error": {"message": f"HTTP {resp.status_code}: {resp.text[:200]}"}}
    except Exception as exc:
        return {"error": {"message": f"{type(exc).__name__}: {exc}"}}
    finally:
        if own:
            cli.close()


# ==================== Facebook Login OAuth Flow (adapted from Javis OS) ====================


def _purge_expired_oauth() -> None:
    now = time.time()
    with _oauth_lock:
        for k in [key for key, v in _oauth_pending.items() if now - float(v.get("created", 0)) > OAUTH_TTL_SECONDS]:
            _oauth_pending.pop(k, None)


def check_meta_app_credentials_format(app_id: str, app_secret: str) -> str:
    if not str(app_id or "").strip().isdigit():
        return "App ID phải là dãy số."
    if len(str(app_secret or "").strip()) != 32:
        return "App secret phải đủ 32 ký tự."
    return ""


def build_facebook_login_url(
    app_id: str,
    redirect_uri: str,
    state: str,
    *,
    include_insights: bool = False,
    include_ads: bool = False,
) -> str:
    scopes = list(OAUTH_SCOPES)
    if include_insights:
        scopes.extend(INSIGHTS_SCOPES)
    if include_ads:
        scopes.extend(ADS_SCOPES)
    query = urlencode(
        {
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "response_type": "code",
            "scope": ",".join(scopes),
            "auth_type": "rerequest",
        }
    )
    return f"{FACEBOOK_WEB}/{GRAPH_VERSION}/dialog/oauth?{query}"


def start_facebook_oauth(
    *,
    app_id: str,
    app_secret: str,
    redirect_uri: str,
    include_insights: bool = False,
    include_ads: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    clean_id = (app_id or "").strip()
    clean_secret = (app_secret or "").strip()
    fmt_err = check_meta_app_credentials_format(clean_id, clean_secret)
    if fmt_err:
        return {"ok": False, "error": fmt_err}
    if not (redirect_uri or "").startswith(("https://", "http://127.0.0.1", "http://localhost")):
        return {"ok": False, "error": "Địa chỉ callback OAuth cần HTTPS (hoặc localhost khi test)."}

    app_info = _graph_get(clean_id, {"fields": "id,name", "access_token": f"{clean_id}|{clean_secret}"}, client=client)
    if app_info.get("error") or str(app_info.get("id") or "") != clean_id:
        return {
            "ok": False,
            "error": "App ID hoặc App secret không đúng. Vui lòng kiểm tra lại tại developers.facebook.com.",
        }

    _purge_expired_oauth()
    state = secrets.token_urlsafe(24)
    with _oauth_lock:
        _oauth_pending[state] = {
            "created": time.time(),
            "status": "pending",
            "app_id": clean_id,
            "app_secret": clean_secret,
            "app_name": str(app_info.get("name") or ""),
            "redirect_uri": redirect_uri,
            "include_insights": bool(include_insights),
            "include_ads": bool(include_ads),
            "pages": [],
            "error": "",
        }
    url = build_facebook_login_url(
        clean_id,
        redirect_uri,
        state,
        include_insights=include_insights,
        include_ads=include_ads,
    )
    return {"ok": True, "state": state, "url": url, "app_name": str(app_info.get("name") or "")}


def handle_facebook_oauth_callback(
    *,
    state: str,
    code: str = "",
    error: str = "",
    error_description: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    _purge_expired_oauth()
    with _oauth_lock:
        sess = dict(_oauth_pending.get(state or "") or {})
    if not sess:
        return {"ok": False, "error": "Phiên đăng nhập Facebook đã hết hạn. Vui lòng bấm đăng nhập lại."}
    if error or not code:
        msg = "Bạn đã hủy đăng nhập trên Facebook." if error == "access_denied" else (error_description or error or "Facebook không trả mã đăng nhập.")
        with _oauth_lock:
            if state in _oauth_pending:
                _oauth_pending[state].update(status="error", error=msg)
        return {"ok": False, "error": msg}

    short_res = _graph_get(
        "oauth/access_token",
        {
            "client_id": sess["app_id"],
            "client_secret": sess["app_secret"],
            "redirect_uri": sess["redirect_uri"],
            "code": code,
        },
        client=client,
    )
    short_tok = str(short_res.get("access_token") or "")
    if not short_tok:
        msg = "Không đổi được mã đăng nhập: " + _explain_meta_error(short_res)
        with _oauth_lock:
            if state in _oauth_pending:
                _oauth_pending[state].update(status="error", error=msg)
        return {"ok": False, "error": msg}

    long_res = _graph_get(
        "oauth/access_token",
        {
            "grant_type": "fb_exchange_token",
            "client_id": sess["app_id"],
            "client_secret": sess["app_secret"],
            "fb_exchange_token": short_tok,
        },
        client=client,
    )
    user_token = str(long_res.get("access_token") or "") or short_tok

    acct_res = _graph_get(
        "me/accounts",
        {
            "fields": "id,name,category,access_token",
            "limit": 100,
            "access_token": user_token,
            "appsecret_proof": appsecret_proof(user_token, sess["app_secret"]),
        },
        client=client,
    )
    if acct_res.get("error"):
        msg = _explain_meta_error(acct_res, "Không đọc được danh sách Fanpage")
        with _oauth_lock:
            if state in _oauth_pending:
                _oauth_pending[state].update(status="error", error=msg)
        return {"ok": False, "error": msg}

    pages = [
        {
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or ""),
            "category": str(item.get("category") or ""),
        }
        for item in (acct_res.get("data") or [])
        if isinstance(item, dict) and str(item.get("id") or "").isdigit()
    ]
    if not pages:
        msg = "Tài khoản chưa quản lý Fanpage nào hoặc bạn chưa tick chọn Fanpage khi đăng nhập."
        with _oauth_lock:
            if state in _oauth_pending:
                _oauth_pending[state].update(status="error", error=msg)
        return {"ok": False, "error": msg}

    with _oauth_lock:
        if state in _oauth_pending:
            _oauth_pending[state].update(status="ready", pages=pages, user_token=user_token)
    return {"ok": True, "pages": pages}


def get_oauth_result(state: str) -> dict[str, Any]:
    """Poll status of a pending Facebook OAuth login (never leaks tokens)."""
    _purge_expired_oauth()
    with _oauth_lock:
        sess = _oauth_pending.get(state or "")
        if not sess:
            return {"ok": False, "status": "expired", "error": "Phiên đăng nhập đã hết hạn."}
        return {
            "ok": True,
            "status": sess["status"],
            "error": sess.get("error", ""),
            "app_id": sess["app_id"],
            "app_name": sess.get("app_name", ""),
            "pages": list(sess.get("pages") or []),
            "include_ads": bool(sess.get("include_ads")),
        }


def take_oauth_session(state: str) -> dict[str, Any]:
    _purge_expired_oauth()
    with _oauth_lock:
        sess = _oauth_pending.get(state or "")
        if not sess or sess.get("status") != "ready":
            return {}
        return dict(sess)


def forget_oauth_session(state: str) -> None:
    with _oauth_lock:
        _oauth_pending.pop(state or "", None)


def privacy_policy_html(brand_name: str = "CitiLap Auto", page_names: list[str] | None = None) -> str:
    """Built-in Privacy Policy & Data Deletion HTML page accepted by Meta App Live mode."""
    brand = html_mod.escape(brand_name)
    pages_txt = ", ".join(html_mod.escape(p) for p in (page_names or []) if p.strip())
    suffix = f" ({pages_txt})" if pages_txt else ""
    return (
        "<!doctype html><html lang='vi'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{brand} - Chính sách Quyền riêng tư</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:740px;margin:0 auto;"
        "padding:24px 16px;line-height:1.65;color:#1c1c1e;background:#fff}h1{font-size:24px}</style>"
        f"</head><body><h1>Chính sách Quyền riêng tư — {brand}{suffix}</h1>"
        "<p>Hệ thống chỉ xử lý tin nhắn và bình luận mà khách hàng gửi tới Fanpage nhằm tư vấn sản phẩm laptop, "
        "bảo hành và hỗ trợ đơn hàng. Dữ liệu không được bán hoặc chia sẻ cho bên thứ ba.</p>"
        "<h2>Yêu cầu xóa dữ liệu / Data Deletion</h2>"
        "<p>Khách hàng có thể nhắn trực tiếp cho Fanpage hoặc liên hệ hotline CitiLap để yêu cầu xóa toàn bộ "
        "lịch sử hội thoại trong hệ thống nội bộ.</p></body></html>"
    )


# ==================== Token Exchange, Health Check & Connection Registry ====================


def debug_meta_token(
    token: str,
    *,
    app_id: str = "",
    app_secret: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    inspector = f"{app_id}|{app_secret}" if app_id and app_secret else token
    res = _graph_get("debug_token", {"input_token": token, "access_token": inspector}, client=client)
    data = res.get("data") if isinstance(res, dict) else None
    if res.get("error") or not isinstance(data, dict):
        return {"ok": False, "error": _explain_meta_error(res, "debug_token thất bại")}
    return {
        "ok": True,
        "valid": bool(data.get("is_valid")),
        "type": str(data.get("type") or "").upper(),
        "app_id": str(data.get("app_id") or ""),
        "profile_id": str(data.get("profile_id") or ""),
        "scopes": [str(s) for s in (data.get("scopes") or [])],
        "expires_at": int(data.get("expires_at") or 0),
    }


def derive_non_expiring_page_token(
    *,
    token: str,
    page_id: str,
    app_id: str,
    app_secret: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Convert either a User token or Page token into a verified non-expiring Page token."""
    info = debug_meta_token(token, app_id=app_id, app_secret=app_secret, client=client)
    if not info.get("ok"):
        return {"ok": False, "error": info.get("error")}
    if not info.get("valid"):
        return {"ok": False, "error": "Token đã hết hạn hoặc bị thu hồi. Hãy tạo token mới."}
    if info.get("app_id") and info["app_id"] != str(app_id):
        return {"ok": False, "error": f"Token thuộc app {info['app_id']}, không khớp app {app_id}."}

    if info.get("type") == "PAGE":
        if info.get("profile_id") and info["profile_id"] != str(page_id):
            return {"ok": False, "error": f"Token này của Trang {info['profile_id']}, không phải Trang {page_id}."}
        pg_meta = _graph_get(page_id, {"fields": "id,name", "access_token": token}, client=client)
        return {
            "ok": True,
            "page_token": token,
            "page_name": str(pg_meta.get("name") or page_id),
            "scopes": info.get("scopes") or [],
            "expires_at": info.get("expires_at", 0),
        }

    if info.get("type") != "USER":
        return {"ok": False, "error": f"Loại token không hỗ trợ: {info.get('type') or '?'}"}

    ex = _graph_get(
        "oauth/access_token",
        {
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": token,
        },
        client=client,
    )
    long_user = str(ex.get("access_token") or "")
    if not long_user:
        return {"ok": False, "error": "Không đổi được sang user token dài hạn: " + _explain_meta_error(ex)}

    pg = _graph_get(
        page_id,
        {
            "fields": "id,name,access_token",
            "access_token": long_user,
            "appsecret_proof": appsecret_proof(long_user, app_secret),
        },
        client=client,
    )
    page_token = str(pg.get("access_token") or "")
    if not page_token:
        return {
            "ok": False,
            "error": _explain_meta_error(
                pg,
                "Không lấy được Page access token. Hãy đảm bảo bạn là Admin của Trang và đã cấp quyền pages_show_list.",
            ),
        }
    pt_info = debug_meta_token(page_token, app_id=app_id, app_secret=app_secret, client=client)
    return {
        "ok": True,
        "page_token": page_token,
        "page_name": str(pg.get("name") or page_id),
        "scopes": pt_info.get("scopes") if pt_info.get("ok") else (info.get("scopes") or []),
        "expires_at": pt_info.get("expires_at", 0) if pt_info.get("ok") else 0,
    }


def _ensure_fanpage_account(db: Session, *, page_id: str, page_name: str) -> Account:
    acc_id = f"acc_meta_{page_id[:24]}"
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Fanpage {page_name}"[:120],
            persona_id="sale_3",
            channel_type=ChannelType.FANPAGE.value,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.AI_DRAFT.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
            created_at=utcnow(),
        )
        db.add(acc)
        db.flush()
    else:
        acc.name = f"Fanpage {page_name}"[:120]
    return acc


def register_meta_webhook_and_subscribe(
    *,
    app_id: str,
    app_secret: str,
    page_id: str,
    page_token: str,
    callback_url: str,
    verify_token: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Register App webhook + subscribe Page to App (falls back gracefully if `feed` unavailable)."""
    wh_ok = False
    wh_note = "Chưa có HTTPS callback URL để tự đăng ký webhook"
    if callback_url.startswith("https://"):
        for fields in (WEBHOOK_FIELDS_FULL, WEBHOOK_FIELDS_CORE):
            res = _graph_post(
                f"{app_id}/subscriptions",
                {
                    "object": "page",
                    "callback_url": callback_url,
                    "fields": fields,
                    "include_values": "true",
                    "verify_token": verify_token,
                    "access_token": f"{app_id}|{app_secret}",
                },
                client=client,
            )
            if res.get("success") and not res.get("error"):
                wh_ok = True
                wh_note = f"Đã đăng ký webhook ({fields})"
                break
            wh_note = _explain_meta_error(res, "Đăng ký webhook thất bại")

    sub_ok = False
    sub_note = ""
    for sub_fields in ("messages,messaging_postbacks,message_echoes,feed", "messages,messaging_postbacks"):
        s_res = _graph_post(
            f"{page_id}/subscribed_apps",
            {"subscribed_fields": sub_fields, "access_token": page_token},
            client=client,
        )
        if s_res.get("success") and not s_res.get("error"):
            sub_ok = True
            sub_note = f"Đã gắn Trang vào App ({sub_fields})"
            break
        sub_note = _explain_meta_error(s_res, "Gắn Trang vào App thất bại")

    return {"webhook_ok": wh_ok, "webhook_note": wh_note, "page_subscribed": sub_ok, "subscribe_note": sub_note}


def check_meta_page_health(
    db: Session,
    *,
    connection_id: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run Javis OS green/yellow/red health checklist on a saved Meta Page connection."""
    conn = db.get(ExternalConnection, connection_id)
    if conn is None or conn.connector_type != "meta_page":
        return {"ok": False, "error": f"META_CONNECTION_NOT_FOUND:{connection_id}"}
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    page_id = str(creds.get("page_id") or conn.external_id or "")
    app_id = str(creds.get("app_id") or "")
    app_secret = str(creds.get("app_secret") or "")
    page_token = str(creds.get("page_token") or "")

    checks: list[dict[str, Any]] = []
    info = debug_meta_token(page_token, app_id=app_id, app_secret=app_secret, client=client)
    scopes = set(info.get("scopes") or []) if info.get("ok") else set()

    token_ok = bool(info.get("ok") and info.get("valid"))
    checks.append(
        {
            "key": "token",
            "title": "Page Access Token hợp lệ",
            "status": "ok" if token_ok else "error",
            "detail": (
                "Không hết hạn" if (token_ok and info.get("expires_at") == 0) else (f"Hết hạn timestamp {info.get('expires_at')}" if token_ok else str(info.get("error") or "Token lỗi"))
            ),
        }
    )

    missing_req = [s for s in REQUIRED_PAGE_SCOPES if s not in scopes]
    checks.append(
        {
            "key": "messaging_scopes",
            "title": "Quyền nhận/trả lời Messenger",
            "status": "ok" if not missing_req else "error",
            "detail": "Đủ quyền cốt lõi" if not missing_req else f"Thiếu: {', '.join(missing_req)}",
        }
    )

    missing_cmt = [s for s in COMMENT_SCOPES if s not in scopes]
    checks.append(
        {
            "key": "comment_scopes",
            "title": "Nhận & trả lời Bình luận Fanpage",
            "status": "ok" if not missing_cmt else "warn",
            "detail": "Sẵn sàng" if not missing_cmt else f"Thiếu quyền tùy chọn: {', '.join(missing_cmt)}",
        }
    )

    missing_post = [s for s in POST_SCOPES if s not in scopes]
    checks.append(
        {
            "key": "post_scopes",
            "title": "Đăng bài lên Fanpage",
            "status": "ok" if not missing_post else "warn",
            "detail": "Sẵn sàng" if not missing_post else f"Thiếu quyền: {', '.join(missing_post)}",
        }
    )

    sub_res = _graph_get(f"{page_id}/subscribed_apps", {"access_token": page_token}, client=client)
    sub_found = any(str(a.get("id") or "") == app_id for a in (sub_res.get("data") or []) if isinstance(a, dict))
    checks.append(
        {
            "key": "page_subscribed",
            "title": "Trang đã gắn vào Webhook App",
            "status": "ok" if sub_found else "warn",
            "detail": "Đã đăng ký nhận sự kiện" if sub_found else "Chưa gắn Trang vào App — bấm Sửa tự động",
        }
    )

    overall_ok = all(c["status"] != "error" for c in checks)
    report = {
        "ok": True,
        "healthy": overall_ok,
        "checked_at": utcnow().isoformat(),
        "page_id": page_id,
        "checks": checks,
    }
    conn.status = "CONNECTED" if overall_ok else "NEEDS_AUTH"
    conn.health_json = json.dumps(report, ensure_ascii=False)
    conn.updated_at = utcnow()
    db.commit()
    return report


def connect_meta_page(
    db: Session,
    *,
    page_id: str,
    app_id: str,
    app_secret: str,
    token: str,
    comment_mode: str = "inbox_only",
    perm_level: str = "full",
    callback_url: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Connect/upsert a Meta Fanpage using either a User token or Page token (auto-upgrades to non-expiring Page token)."""
    clean_pid = (page_id or "").strip()
    clean_aid = (app_id or "").strip()
    clean_sec = (app_secret or "").strip()
    clean_tok = (token or "").strip()
    if not clean_pid.isdigit():
        return {"ok": False, "error": "Page ID phải là dãy số."}
    fmt_err = check_meta_app_credentials_format(clean_aid, clean_sec)
    if fmt_err:
        return {"ok": False, "error": fmt_err}
    if not clean_tok:
        return {"ok": False, "error": "Thiếu Access Token."}

    derived = derive_non_expiring_page_token(
        token=clean_tok,
        page_id=clean_pid,
        app_id=clean_aid,
        app_secret=clean_sec,
        client=client,
    )
    if not derived.get("ok"):
        return derived

    page_token = str(derived["page_token"])
    page_name = str(derived.get("page_name") or clean_pid)
    acc = _ensure_fanpage_account(db, page_id=clean_pid, page_name=page_name)

    wh_res = register_meta_webhook_and_subscribe(
        app_id=clean_aid,
        app_secret=clean_sec,
        page_id=clean_pid,
        page_token=page_token,
        callback_url=callback_url,
        verify_token=settings.meta_webhook_verify_token,
        client=client,
    )

    clean_cm = comment_mode if comment_mode in ("inbox_only", "auto_reply", "off") else "inbox_only"
    clean_perm = perm_level if perm_level in ("readonly", "safe", "full") else "full"

    existing = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "meta_page", ExternalConnection.external_id == clean_pid)
        .first()
    )
    enc = encrypt_credentials_dict(
        {
            "page_id": clean_pid,
            "app_id": clean_aid,
            "app_secret": clean_sec,
            "page_token": page_token,
        }
    )
    meta_dict = {
        "page_name": page_name,
        "app_id": clean_aid,
        "scopes": derived.get("scopes") or [],
        "webhook": wh_res,
    }
    now = utcnow()
    if existing is None:
        conn = ExternalConnection(
            id=f"conn_mp_{uuid.uuid4().hex[:10]}",
            connector_type="meta_page",
            label=page_name[:120],
            external_id=clean_pid,
            account_id=acc.id,
            perm_level=clean_perm,
            comment_mode=clean_cm,
            enabled=True,
            status="CONNECTED",
            credentials_encrypted=enc,
            meta_json=json.dumps(meta_dict, ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        db.add(conn)
    else:
        conn = existing
        conn.label = page_name[:120]
        conn.account_id = acc.id
        conn.perm_level = clean_perm
        conn.comment_mode = clean_cm
        conn.enabled = True
        conn.status = "CONNECTED"
        conn.credentials_encrypted = enc
        conn.meta_json = json.dumps(meta_dict, ensure_ascii=False)
        conn.updated_at = now
    db.commit()

    health = check_meta_page_health(db, connection_id=conn.id, client=client)
    return {
        "ok": True,
        "connection_id": conn.id,
        "account_id": acc.id,
        "page_id": clean_pid,
        "page_name": page_name,
        "webhook": wh_res,
        "health": health,
    }


def repair_meta_page_webhook(
    db: Session,
    *,
    connection_id: str,
    callback_url: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    conn = db.get(ExternalConnection, connection_id)
    if conn is None or conn.connector_type != "meta_page":
        return {"ok": False, "error": f"META_CONNECTION_NOT_FOUND:{connection_id}"}
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    wh_res = register_meta_webhook_and_subscribe(
        app_id=str(creds.get("app_id") or ""),
        app_secret=str(creds.get("app_secret") or ""),
        page_id=str(creds.get("page_id") or conn.external_id or ""),
        page_token=str(creds.get("page_token") or ""),
        callback_url=callback_url,
        verify_token=settings.meta_webhook_verify_token,
        client=client,
    )
    health = check_meta_page_health(db, connection_id=conn.id, client=client)
    return {"ok": True, "webhook": wh_res, "health": health}


def connect_meta_ads(
    db: Session,
    *,
    label: str,
    access_token: str,
    default_ad_account_id: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Connect a strictly READ-ONLY Meta Ads Graph API token."""
    clean_tok = (access_token or "").strip()
    if not clean_tok:
        return {"ok": False, "error": "Thiếu Meta Ads Access Token."}
    res = _graph_get(
        "me/adaccounts",
        {"fields": "account_id,name,currency,account_status", "limit": 20, "access_token": clean_tok},
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res, "Không đọc được danh sách tài khoản quảng cáo.")}
    accounts = res.get("data") or []
    first_act = str(default_ad_account_id or "").strip().replace("act_", "")
    if not first_act and accounts and isinstance(accounts[0], dict):
        first_act = str(accounts[0].get("account_id") or "")

    now = utcnow()
    conn = ExternalConnection(
        id=f"conn_ads_{uuid.uuid4().hex[:10]}",
        connector_type="meta_ads",
        label=(label or "Meta Ads (Chỉ đọc)").strip()[:120],
        external_id=f"act_{first_act}" if first_act else None,
        perm_level="readonly",
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"access_token": clean_tok}),
        meta_json=json.dumps({"ad_accounts_count": len(accounts), "ad_accounts": sanitize_graph_output(accounts[:10])}, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    db.add(conn)
    db.commit()
    return {"ok": True, "connection_id": conn.id, "ad_accounts_count": len(accounts)}


# ==================== Meta Pages & Ads Operational Tools ====================


def _resolve_meta_page_conn(db: Session, page_ref: str | None = None) -> tuple[ExternalConnection | None, dict[str, Any], str]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "meta_page", ExternalConnection.enabled.is_(True))
        .order_by(ExternalConnection.created_at.asc())
        .all()
    )
    if not rows:
        return None, {}, "Chưa kết nối Fanpage Meta nào. Vào trang Kết nối (/connections) để đấu nối."
    ref = (page_ref or "").strip()
    if ref:
        for r in rows:
            if r.id == ref or r.external_id == ref or ref.lower() in (r.label or "").lower():
                return r, decrypt_credentials_dict(r.credentials_encrypted), ""
        return None, {}, f"Không tìm thấy Fanpage khớp '{ref}'."
    if len(rows) == 1:
        return rows[0], decrypt_credentials_dict(rows[0].credentials_encrypted), ""
    names = ", ".join(f"{r.label} ({r.external_id})" for r in rows)
    return None, {}, f"Đang có nhiều Fanpage, hãy chỉ rõ page_id: {names}"


def list_connected_meta_pages(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "meta_page")
        .order_by(ExternalConnection.created_at.desc())
        .all()
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "id": r.id,
                "page_id": r.external_id,
                "name": r.label,
                "account_id": r.account_id,
                "enabled": r.enabled,
                "perm_level": r.perm_level,
                "comment_mode": r.comment_mode,
                "status": r.status,
            }
        )
    return out


def fb_page_posts(
    db: Session,
    *,
    page_ref: str | None = None,
    limit: int = 10,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    conn, creds, err = _resolve_meta_page_conn(db, page_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    page_id = str(creds.get("page_id") or conn.external_id or "")
    res = _graph_get(
        f"{page_id}/feed",
        {
            "fields": "id,message,story,created_time,permalink_url,comments.summary(true).limit(0)",
            "limit": max(1, min(50, int(limit))),
            "access_token": str(creds.get("page_token") or ""),
        },
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {"ok": True, "page_id": page_id, "page_name": conn.label, "posts": sanitize_graph_output(res.get("data") or [])}


def fb_page_comments(
    db: Session,
    *,
    post_id: str,
    page_ref: str | None = None,
    limit: int = 25,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    inferred_ref = page_ref or (post_id.split("_", 1)[0] if "_" in post_id else None)
    conn, creds, err = _resolve_meta_page_conn(db, inferred_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    res = _graph_get(
        f"{post_id.strip()}/comments",
        {
            "fields": "id,from,message,created_time,like_count",
            "order": "reverse_chronological",
            "limit": max(1, min(100, int(limit))),
            "access_token": str(creds.get("page_token") or ""),
        },
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {"ok": True, "post_id": post_id, "comments": sanitize_graph_output(res.get("data") or [])}


def _guard_meta_write(db: Session, conn: ExternalConnection) -> str | None:
    if is_stop_all_enabled(db):
        return "STOP_ALL_ACTIVE"
    if not conn.enabled:
        return "CONNECTION_DISABLED"
    if conn.perm_level == "readonly":
        return "CONNECTION_READONLY"
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return f"ACCOUNT_INACTIVE_OR_STOPPED:{acc.id}"
    return None


def fb_page_post(
    db: Session,
    *,
    message: str,
    page_ref: str | None = None,
    link: str | None = None,
    schedule_unix: int | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Publish or schedule a Fanpage post (honors STOP_ALL & Account.stop_flag)."""
    conn, creds, err = _resolve_meta_page_conn(db, page_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}

    payload: dict[str, Any] = {"access_token": str(creds.get("page_token") or "")}
    if message.strip():
        payload["message"] = message.strip()
    if link and link.strip():
        payload["link"] = link.strip()
    if schedule_unix is not None:
        if schedule_unix < int(time.time()) + MIN_SCHEDULE_LEAD_SECONDS:
            return {"ok": False, "error": "Facebook yêu cầu giờ hẹn cách hiện tại tối thiểu 10 phút."}
        payload["published"] = "false"
        payload["scheduled_publish_time"] = str(int(schedule_unix))
        payload["unpublished_content_type"] = "SCHEDULED"

    page_id = str(creds.get("page_id") or conn.external_id or "")
    res = _graph_post(f"{page_id}/feed", payload, client=client)
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {
        "ok": True,
        "page_id": page_id,
        "page_name": conn.label,
        "post_id": res.get("id"),
        "scheduled": schedule_unix is not None,
    }


def fb_page_reply_comment(
    db: Session,
    *,
    comment_id: str,
    message: str,
    page_ref: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    conn, creds, err = _resolve_meta_page_conn(db, page_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    res = _graph_post(
        f"{comment_id.strip()}/comments",
        {"message": message.strip(), "access_token": str(creds.get("page_token") or "")},
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {"ok": True, "reply_id": res.get("id"), "comment_id": comment_id}


def fb_page_send_messenger_reply(
    db: Session,
    *,
    recipient_psid: str,
    message: str,
    page_ref: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a Messenger text reply via Meta Send API (honors STOP_ALL)."""
    conn, creds, err = _resolve_meta_page_conn(db, page_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    page_id = str(creds.get("page_id") or conn.external_id or "")
    res = _graph_post(
        f"{page_id}/messages",
        {
            "messaging_type": "RESPONSE",
            "recipient": {"id": recipient_psid.strip()},
            "message": {"text": message.strip()},
        },
        as_json=True,
        params={"access_token": str(creds.get("page_token") or "")},
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {"ok": True, "message_id": res.get("message_id"), "recipient_id": res.get("recipient_id")}


def _resolve_meta_ads_token(db: Session, connection_id: str | None = None) -> tuple[str | None, str | None, str]:
    q = db.query(ExternalConnection).filter(
        ExternalConnection.connector_type == "meta_ads",
        ExternalConnection.enabled.is_(True),
    )
    conn = q.filter(ExternalConnection.id == connection_id).first() if connection_id else q.order_by(ExternalConnection.created_at.asc()).first()
    if conn is None:
        return None, None, "Chưa kết nối Meta Ads (Chỉ đọc). Vào trang Kết nối (/connections) để thêm token ads_read."
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    tok = str(creds.get("access_token") or "").strip()
    if not tok:
        return None, None, "Token Meta Ads bị trống hoặc lỗi giải mã."
    return tok, conn.external_id, ""


def meta_ads_read_insights(
    db: Session,
    *,
    account_id: str | None = None,
    date_preset: str = "last_7d",
    level: str = "account",
    include_campaigns: bool = True,
    connection_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Strictly READ-ONLY Meta Ads Graph API report (accounts + insights + campaigns)."""
    tok, default_act, err = _resolve_meta_ads_token(db, connection_id)
    if err or not tok:
        return {"ok": False, "error": err}

    act = (account_id or default_act or "").strip()
    if not act:
        accts = _graph_get("me/adaccounts", {"fields": "account_id,name", "limit": 5, "access_token": tok}, client=client)
        if accts.get("error"):
            return {"ok": False, "error": _explain_meta_error(accts)}
        rows = accts.get("data") or []
        if not rows:
            return {"ok": False, "error": "Không tìm thấy tài khoản quảng cáo nào."}
        act = str(rows[0].get("account_id") or "")
    act_norm = act if act.startswith("act_") else f"act_{act}"

    ins = _graph_get(
        f"{act_norm}/insights",
        {
            "fields": INSIGHT_FIELDS,
            "date_preset": date_preset or "last_7d",
            "level": level if level in ("account", "campaign", "adset", "ad") else "account",
            "access_token": tok,
        },
        client=client,
    )
    if ins.get("error"):
        return {"ok": False, "error": _explain_meta_error(ins)}

    campaigns: list[Any] = []
    if include_campaigns:
        camp_res = _graph_get(
            f"{act_norm}/campaigns",
            {"fields": CAMPAIGN_FIELDS, "limit": 30, "access_token": tok},
            client=client,
        )
        if not camp_res.get("error"):
            campaigns = sanitize_graph_output(camp_res.get("data") or [])

    return {
        "ok": True,
        "ad_account_id": act_norm,
        "date_preset": date_preset,
        "insights": sanitize_graph_output(ins.get("data") or []),
        "campaigns": campaigns,
    }


# ==================== Meta Webhook Ingestion -> CitiLap Inbox ====================


def ingest_meta_webhook_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """
    Ingest Meta Page webhook events (Messenger messages, echoes, and Fanpage comments) directly
    into CitiLap `Conversation` + `Message` + `CustomerProfile`.
    """
    ingested_messages = 0
    ingested_comments = 0
    human_takeovers = 0

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        page_id = str(entry.get("id") or "").strip()
        if not page_id:
            continue
        conn = (
            db.query(ExternalConnection)
            .filter(ExternalConnection.connector_type == "meta_page", ExternalConnection.external_id == page_id)
            .first()
        )
        if conn is None or not conn.enabled:
            continue
        acc_id = conn.account_id or _ensure_fanpage_account(db, page_id=page_id, page_name=conn.label or page_id).id

        # 1. Messenger private messages & echoes
        for event in entry.get("messaging") or []:
            if not isinstance(event, dict):
                continue
            msg_obj = event.get("message")
            if not isinstance(msg_obj, dict):
                continue
            text = str(msg_obj.get("text") or "").strip()
            mid = str(msg_obj.get("mid") or "").strip()
            if not mid or not text:
                continue
            is_echo = bool(msg_obj.get("is_echo"))
            sender_id = str((event.get("sender") or {}).get("id") or "").strip()
            recip_id = str((event.get("recipient") or {}).get("id") or "").strip()
            customer_psid = recip_id if is_echo else sender_id
            if not customer_psid or customer_psid == page_id:
                continue

            ext_thread = f"meta_msg:{page_id}:{customer_psid}"
            conv = (
                db.query(Conversation)
                .filter(
                    Conversation.channel_type == ChannelType.FANPAGE.value,
                    Conversation.account_id == acc_id,
                    Conversation.external_thread_id == ext_thread,
                )
                .first()
            )
            if conv is None:
                conv = Conversation(
                    id=f"conv_meta_{uuid.uuid4().hex[:10]}",
                    channel_type=ChannelType.FANPAGE.value,
                    account_id=acc_id,
                    external_thread_id=ext_thread,
                    customer_name=f"Khách Messenger {customer_psid[-6:]}",
                    source_tag=f"src:meta_messenger:{page_id}",
                    handoff_state=HandoffState.HUMAN_ACTIVE.value if is_echo else HandoffState.AI_DRAFT.value,
                    handoff_version=1,
                    context_version=1,
                    sync_state=SyncState.READY.value,
                    created_at=utcnow(),
                )
                db.add(conv)
                db.flush()
            elif is_echo and conv.handoff_state != HandoffState.HUMAN_ACTIVE.value:
                # Echo from Meta Business Suite / human Sale -> immediate HUMAN_ACTIVE takeover!
                conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
                conv.handoff_version = (conv.handoff_version or 1) + 1
                human_takeovers += 1

            exists = (
                db.query(Message)
                .filter(
                    Message.channel_type == ChannelType.FANPAGE.value,
                    Message.account_id == acc_id,
                    Message.external_msg_id == mid,
                )
                .first()
            )
            if exists is None:
                db.add(
                    Message(
                        id=f"msg_meta_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=ChannelType.FANPAGE.value,
                        account_id=acc_id,
                        external_msg_id=mid,
                        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if is_echo else SenderOrigin.CUSTOMER.value,
                        content_text=text,
                        created_at=utcnow(),
                    )
                )
                conv.context_version = (conv.context_version or 1) + 1
                db.flush()
                ingested_messages += 1
                refresh_customer_profile(db, conversation_id=conv.id)

        # 2. Fanpage public comments (`field == "feed"`, `item == "comment"`)
        if conn.comment_mode != "off":
            for change in entry.get("changes") or []:
                if not isinstance(change, dict) or change.get("field") != "feed":
                    continue
                val = change.get("value")
                if not isinstance(val, dict) or val.get("item") != "comment":
                    continue
                if str(val.get("verb") or "").lower() not in ("add", "edited", ""):
                    continue
                cmt_id = str(val.get("comment_id") or "").strip()
                post_id = str(val.get("post_id") or "").strip()
                cmt_text = str(val.get("message") or "").strip()
                author_raw = val.get("from")
                author: dict[str, Any] = author_raw if isinstance(author_raw, dict) else {}
                author_id = str(author.get("id") or "")
                author_name = str(author.get("name") or "Khách bình luận Fanpage")
                if not cmt_id or not cmt_text:
                    continue
                is_page_self = author_id == page_id

                parent_key = str(val.get("parent_id") or post_id or cmt_id)
                ext_thread = f"meta_cmt:{page_id}:{parent_key}"
                conv = (
                    db.query(Conversation)
                    .filter(
                        Conversation.channel_type == ChannelType.FANPAGE.value,
                        Conversation.account_id == acc_id,
                        Conversation.external_thread_id == ext_thread,
                    )
                    .first()
                )
                if conv is None:
                    conv = Conversation(
                        id=f"conv_cmt_{uuid.uuid4().hex[:10]}",
                        channel_type=ChannelType.FANPAGE.value,
                        account_id=acc_id,
                        external_thread_id=ext_thread,
                        customer_name=f"[Bình luận] {author_name}",
                        source_tag=f"src:meta_comment:{post_id[:48]}",
                        handoff_state=HandoffState.HUMAN_ACTIVE.value if conn.comment_mode == "inbox_only" else HandoffState.AI_DRAFT.value,
                        handoff_version=1,
                        context_version=1,
                        sync_state=SyncState.READY.value,
                        created_at=utcnow(),
                    )
                    db.add(conv)
                    db.flush()

                exists = (
                    db.query(Message)
                    .filter(
                        Message.channel_type == ChannelType.FANPAGE.value,
                        Message.account_id == acc_id,
                        Message.external_msg_id == cmt_id,
                    )
                    .first()
                )
                if exists is None:
                    db.add(
                        Message(
                            id=f"msg_cmt_{uuid.uuid4().hex[:10]}",
                            conversation_id=conv.id,
                            channel_type=ChannelType.FANPAGE.value,
                            account_id=acc_id,
                            external_msg_id=cmt_id,
                            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if is_page_self else SenderOrigin.CUSTOMER.value,
                            content_text=cmt_text,
                            created_at=utcnow(),
                        )
                    )
                    conv.context_version = (conv.context_version or 1) + 1
                    db.flush()
                    ingested_comments += 1

        conn.last_synced_at = datetime.now(UTC)

    db.commit()
    return {
        "ok": True,
        "ingested_messages": ingested_messages,
        "ingested_comments": ingested_comments,
        "human_takeovers": human_takeovers,
    }
