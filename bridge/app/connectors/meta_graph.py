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
import ipaddress
import json
import re
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.brain.customer_profiles import refresh_customer_profile
from app.config import settings
from app.connectors.secrets_store import decrypt_credentials_dict, encrypt_credentials_dict
from app.core.engine import is_stop_all_enabled
from app.core.message_semantics import (
    classify_message_content,
    initial_handoff_state,
    is_safe_inbound_media_path,
    sanitize_message_media_url,
    upsert_conversation_context,
    upsert_message_content,
)
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    PageInboundReceipt,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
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


_META_ERROR_HINTS: dict[int, str] = {
    1545041: "Đã quá thời hạn gửi API của Meta (24 giờ chuẩn / 7 ngày Human Agent kể từ tin cuối khách nhắn) — cần khách nhắn lại để mở cửa sổ chat hoặc nhắn trực tiếp trên Meta Business Suite web",
    2018278: "Đã quá thời hạn gửi API của Meta (24 giờ chuẩn / 7 ngày Human Agent kể từ tin cuối khách nhắn) — cần khách nhắn lại để mở cửa sổ chat hoặc nhắn trực tiếp trên Meta Business Suite web",
    551: "Khách hiện không nhận được tin nhắn (đã chặn Page hoặc tài khoản không khả dụng)",
    190: "Token đã hết hạn, bị thu hồi hoặc Fanpage không còn quyền trên App — vui lòng kết nối lại Fanpage trong mục Kết nối",
    200: "App thiếu quyền, bị Meta tạm hạn chế hoặc còn ở chế độ Development (kiểm tra trạng thái Live và quyền pages_messaging / pages_manage_engagement)",
    10: "Ngoài khung giờ gửi API cho phép của Meta (24 giờ chuẩn / 7 ngày Human Agent) hoặc App chưa bật quyền Human Agent",
    100: "Tham số hoặc loại token không khớp với đối tượng trên Meta",
    10900: "Bình luận này đã được nhắn riêng 1 lần rồi (Meta chỉ cho nhắn riêng 1 lần mỗi bình luận)",
    10903: "Bình luận đã quá 7 ngày hoặc đã bị xóa/ẩn nên không thể nhắn riêng qua Messenger",
    -1: "Bình luận đã nhận tin nhắn riêng trước đó hoặc đối tượng không hỗ trợ nhắn riêng từ bình luận",
    613: "Đạt giới hạn tốc độ gửi (Rate Limit) của Meta — vui lòng thử lại sau ít giây",
    1200: "Meta tạm thời chưa gửi được tin nhắn — có thể thử gửi lại an toàn",
}
_META_SAFE_RETRY_CODES = frozenset({613, 1200})

# ==================== MetaClock Skew Tracker & Directional Staff-Yield (Javis OS 0.712.2 / 0.705.1) ====================

_CLOCK_SAMPLES = 5
_CLOCK_WARN_S = 300.0
_LATE_REPLY_S = 3600.0
_AUTO_REPLY_EARLY_S = 2.0
_AUTO_REPLY_WINDOW_S = 10.0


class MetaClock:
    """
    Measures `server_clock - meta_clock` from the HTTP `Date` header of Graph API responses
    (adapted from Javis OS `messenger_bot.py` #2243). Prevents a fast server clock from
    misclassifying fresh Messenger customer messages as hours-late redeliveries.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.samples: deque[tuple[float, float]] = deque(maxlen=_CLOCK_SAMPLES)

    def note(self, response: Any, now: float | None = None) -> None:
        try:
            headers = getattr(response, "headers", None)
            date_hdr = str(headers.get("date") or "") if headers is not None else ""
            if not date_hdr:
                return
            meta_ts = parsedate_to_datetime(date_hdr).timestamp()
            cur = time.time() if now is None else float(now)
            with self._lock:
                self.samples.append((time.monotonic(), cur - meta_ts))
        except Exception:
            pass

    def offset(self) -> float:
        with self._lock:
            if not self.samples:
                return 0.0
            vals = sorted(v for _t, v in self.samples)
        mid = len(vals) // 2
        return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0

    def warning(self) -> str:
        off = self.offset()
        if abs(off) <= _CLOCK_WARN_S:
            return ""
        mins = round(abs(off) / 60.0)
        span = f"{mins} phút" if mins < 120 else f"{round(mins / 60.0)} tiếng"
        direction = "nhanh" if off > 0 else "chậm"
        return (
            f"Đồng hồ máy chủ đang {direction} hơn giờ Meta khoảng {span}. "
            "Hệ thống đã tự bù độ lệch để bot vẫn trả lời khách, nhưng bạn nên bật đồng bộ giờ NTP."
        )

    def reset(self) -> None:
        with self._lock:
            self.samples.clear()


META_CLOCK = MetaClock()


def get_meta_clock_status() -> dict[str, Any]:
    with META_CLOCK._lock:
        sample_count = len(META_CLOCK.samples)
    return {
        "offset_seconds": round(META_CLOCK.offset(), 2),
        "warning": META_CLOCK.warning(),
        "samples": sample_count,
    }


def is_meta_event_late(event_timestamp_ms: Any, *, received_at: float | None = None) -> bool:
    """Judge whether a Meta Messenger event is a real hours-old redelivery using Meta's clock."""
    try:
        sent_at = float(event_timestamp_ms or 0) / 1000.0
    except (TypeError, ValueError):
        return False
    if sent_at <= 0:
        return False
    cur = time.time() if received_at is None else float(received_at)
    age = cur - META_CLOCK.offset() - sent_at
    return age > _LATE_REPLY_S


def is_channel_auto_reply(staff_ts: float, customer_timestamps: list[float]) -> bool:
    """
    Directional automatic-reply check (Javis OS 0.705.1 #2186 / #2132):
    A Page/OA message counts as an automatic channel greeting ONLY when it occurs
    within `[-2s, +10s]` AFTER one of the customer's gathered messages — never when the
    customer replied shortly after a human staff member.
    """
    for cust_ts in customer_timestamps:
        delta = float(staff_ts) - float(cust_ts)
        if -_AUTO_REPLY_EARLY_S <= delta <= _AUTO_REPLY_WINDOW_S:
            return True
    return False


def _explain_meta_error(data: dict[str, Any], fallback: str = "Meta API error") -> str:
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return fallback
    code = err.get("code")
    subcode = err.get("error_subcode")
    msg = str(err.get("message") or fallback)
    for cand in (subcode, code):
        try:
            ci = int(cand) if cand is not None else None
        except (TypeError, ValueError):
            ci = None
        if ci is not None and ci in _META_ERROR_HINTS:
            return f"{_META_ERROR_HINTS[ci]} ({ci}): {msg}"
    return f"Meta API ({code}): {msg}" if code is not None else msg


def _graph_get(path: str, params: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any]:
    url = f"{GRAPH_BASE}/{path.lstrip('/')}"
    own = client is None
    cli = client or httpx.Client(timeout=25.0)
    try:
        resp = cli.get(url, params=params)
        META_CLOCK.note(resp)
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {
                "error": {"message": f"HTTP {resp.status_code}: {resp.text[:200]}"},
                "_transport_uncertain": resp.status_code >= 500,
            }
    except Exception as exc:
        return {"error": {"message": f"{type(exc).__name__}: {exc}"}, "_transport_uncertain": True}
    finally:
        if own:
            cli.close()


def _graph_post(
    path: str,
    data_payload: dict[str, Any],
    *,
    as_json: bool = False,
    files: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
    retry_rate_limit: bool = True,
) -> dict[str, Any]:
    url = f"{GRAPH_BASE}/{path.lstrip('/')}"
    own = client is None
    cli = client or httpx.Client(timeout=25.0)
    max_attempts = 2 if own and retry_rate_limit else 1
    try:
        for attempt in range(max_attempts):
            if files is not None:
                resp = cli.post(url, params=params, data=data_payload, files=files)
            elif as_json:
                resp = cli.post(url, params=params, json=data_payload)
            else:
                resp = cli.post(url, params=params, data=data_payload)
            META_CLOCK.note(resp)
            try:
                raw = resp.json()
                data: dict[str, Any] = raw if isinstance(raw, dict) else {"data": raw}
            except Exception:
                return {
                    "error": {"message": f"HTTP {resp.status_code}: {resp.text[:200]}"},
                    "_transport_uncertain": resp.is_success or resp.status_code == 408 or resp.status_code >= 500,
                }
            if resp.status_code == 408 or resp.status_code >= 500:
                return {"error": data.get("error") or {"message": f"HTTP {resp.status_code}"}, "_transport_uncertain": True}
            err_obj = data.get("error") if isinstance(data.get("error"), dict) else None
            err_code = err_obj.get("code") if err_obj else None
            try:
                err_code_int = int(err_code) if err_code is not None else None
            except (TypeError, ValueError):
                err_code_int = None
            # Ported from Javis OS messenger_bot._post_json: Meta 429 / 613 / 1200 means Meta refused
            # delivery before sending, so a single short retry cannot duplicate the message.
            if (resp.status_code == 429 or err_code_int in _META_SAFE_RETRY_CODES) and attempt + 1 < max_attempts:
                time.sleep(1.2)
                continue
            return data
        return {"error": {"message": "Meta rate limit exceeded"}}
    except Exception as exc:
        return {"error": {"message": f"{type(exc).__name__}: {exc}"}, "_transport_uncertain": True}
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

    clock_stat = get_meta_clock_status()
    clock_warn = str(clock_stat.get("warning") or "")
    checks.append(
        {
            "key": "clock_sync",
            "title": "Đồng bộ đồng hồ máy chủ (NTP vs Meta)",
            "status": "warn" if clock_warn else "ok",
            "detail": clock_warn or f"Khớp giờ Meta (lệch {clock_stat['offset_seconds']}s)",
        }
    )

    overall_ok = all(c["status"] != "error" for c in checks)
    report = {
        "ok": True,
        "healthy": overall_ok,
        "checked_at": utcnow().isoformat(),
        "page_id": page_id,
        "clock_offset_seconds": clock_stat["offset_seconds"],
        "clock_warning": clock_warn,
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
    acc.status = AccountStatus.ACTIVE.value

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
    clean_perm = "safe" if perm_level == "safe" else "full"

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


def _resolve_meta_page_conn(
    db: Session, page_ref: str | None = None, *, account_id: str | None = None
) -> tuple[ExternalConnection | None, dict[str, Any], str]:
    query = db.query(ExternalConnection).filter(
        ExternalConnection.connector_type == "meta_page", ExternalConnection.enabled.is_(True)
    )
    if account_id is not None:
        ref = (page_ref or "").strip()
        if not ref:
            return None, {}, "Thiếu page_ref để xác định Fanpage."
        rows = (
            query.filter(ExternalConnection.account_id == account_id)
            .order_by(ExternalConnection.created_at.asc())
            .all()
        )
        matches = [r for r in rows if r.id == ref or r.external_id == ref]
        if not matches:
            return None, {}, f"Không tìm thấy Fanpage khớp '{ref}' cho tài khoản."
        if len(matches) > 1:
            return None, {}, f"Trùng kết nối Fanpage cho '{ref}'."
        return matches[0], decrypt_credentials_dict(matches[0].credentials_encrypted), ""
    rows = query.order_by(ExternalConnection.created_at.asc()).all()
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
    if conn.connector_type == "meta_ads" and conn.perm_level == "readonly":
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
    account_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    conn, creds, err = _resolve_meta_page_conn(db, page_ref, account_id=account_id)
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
        out: dict[str, Any] = {"ok": False, "error": _explain_meta_error(res)}
        if res.get("_transport_uncertain"):
            out["uncertain"] = True
        return out
    return {"ok": True, "reply_id": res.get("id"), "comment_id": comment_id}


def fb_page_private_reply_comment(
    db: Session,
    *,
    comment_id: str,
    message: str,
    page_ref: str,
    account_id: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Ported from Javis OS `messenger_bot.private_reply`:
    Send a 1-on-1 private Messenger message to the author of a Fanpage comment (`recipient.comment_id`).
    Meta allows one private reply per comment within 7 days; enforces `STOP_ALL` & `_guard_meta_write`.
    """
    clean_cid = (comment_id or "").strip()
    clean_msg = (message or "").strip()
    clean_ref = (page_ref or "").strip()
    if not clean_cid or not clean_msg or len(clean_msg) > 1900:
        return {"ok": False, "error": "Mã bình luận hoặc độ dài tin nhắn riêng không hợp lệ."}
    matches = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "meta_page",
            ExternalConnection.account_id == account_id,
            ExternalConnection.enabled.is_(True),
            (ExternalConnection.id == clean_ref) | (ExternalConnection.external_id == clean_ref),
        )
        .populate_existing()
        .limit(2)
        .all()
    )
    if len(matches) != 1 or not account_id or db.get(Account, account_id, populate_existing=True) is None:
        return {"ok": False, "error": "Không tìm thấy kết nối đúng Fanpage và tài khoản."}
    conn = matches[0]
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    page_id = str(creds.get("page_id") or conn.external_id or "").strip()
    if not page_id or clean_ref not in (conn.id, conn.external_id or "", page_id) or not creds.get("page_token"):
        return {"ok": False, "error": "Thông tin kết nối Fanpage không khớp."}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    res = _graph_post(
        f"{page_id}/messages",
        {
            "recipient": {"comment_id": clean_cid},
            "message": {"text": clean_msg},
        },
        as_json=True,
        params={"access_token": str(creds.get("page_token") or "")},
        client=client,
        retry_rate_limit=False,
    )
    if res.get("_transport_uncertain"):
        return {"ok": False, "uncertain": True, "error": "Chưa xác nhận được kết quả từ Meta."}
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    mid = res["message_id"].strip() if isinstance(res.get("message_id"), str) else ""
    recip_id = str(res.get("recipient_id") or "").strip()
    if not mid:
        return {"ok": False, "uncertain": True, "error": "Meta chưa xác nhận mã tin nhắn."}
    if recip_id:
        acc_id = account_id
        dm_thread = f"meta_msg:{page_id}:{recip_id}"
        dm_conv = (
            db.query(Conversation)
            .filter(
                Conversation.channel_type == ChannelType.FANPAGE.value,
                Conversation.account_id == acc_id,
                Conversation.external_thread_id == dm_thread,
            )
            .first()
        )
        if dm_conv is None:
            dm_conv = Conversation(
                id=f"conv_meta_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc_id,
                external_thread_id=dm_thread,
                customer_name=f"Khách Messenger {recip_id[-6:]}",
                source_tag=f"src:meta_private_reply:{clean_cid[:36]}",
                handoff_state=HandoffState.HUMAN_ACTIVE.value,
                handoff_version=1,
                context_version=1,
                sync_state=SyncState.READY.value,
                created_at=utcnow(),
            )
            db.add(dm_conv)
            db.flush()
        exists_dm = (
            db.query(Message)
            .filter(
                Message.channel_type == ChannelType.FANPAGE.value,
                Message.account_id == acc_id,
                Message.external_msg_id == mid[:128],
            )
            .first()
        )
        if exists_dm is None:
            db.add(
                Message(
                    id=f"msg_priv_{uuid.uuid4().hex[:10]}",
                    conversation_id=dm_conv.id,
                    channel_type=ChannelType.FANPAGE.value,
                    account_id=acc_id,
                    external_msg_id=mid[:128],
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                    source_id=f"br:meta_priv:{clean_cid[:40]}:{mid[:40]}"[:128],
                    content_text=clean_msg,
                    created_at=utcnow(),
                )
            )
            dm_conv.context_version = (dm_conv.context_version or 1) + 1
            db.commit()
    return {"ok": True, "comment_id": clean_cid, "message_id": mid, "recipient_id": recip_id}


def fb_page_hide_comment(
    db: Session,
    *,
    comment_id: str,
    is_hidden: bool = True,
    page_ref: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Hide or unhide a Fanpage public comment (`POST /{comment_id}` `is_hidden=true`) to shield customer phones."""
    inferred_ref = page_ref or (comment_id.split("_", 1)[0] if "_" in comment_id else None)
    conn, creds, err = _resolve_meta_page_conn(db, inferred_ref)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    res = _graph_post(
        comment_id.strip(),
        {
            "is_hidden": "true" if is_hidden else "false",
            "access_token": str(creds.get("page_token") or ""),
        },
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}
    return {"ok": True, "comment_id": comment_id, "is_hidden": is_hidden}


_META_OUTBOUND_DISPATCH_PREFIX = "meta_out_"
_META_MAX_MESSAGE_ID_LEN = 128 - len(_META_OUTBOUND_DISPATCH_PREFIX)
_META_PLACEHOLDER_IDS = frozenset({
    "0",
    "null",
    "none",
    "undefined",
    "nan",
    "false",
    "true",
    "nil",
    "n/a",
    "unknown",
})


def _is_valid_meta_message_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not value or len(value) > _META_MAX_MESSAGE_ID_LEN:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    return value.casefold() not in _META_PLACEHOLDER_IDS


def _validate_meta_messenger_send_response(
    res: Any,
    *,
    expected_recipient_id: str,
) -> dict[str, Any]:
    if not isinstance(res, dict):
        return {
            "ok": False,
            "uncertain": True,
            "error": "Phản hồi từ Meta không hợp lệ — cần đối soát trước khi gửi lại.",
        }
    if res.get("_transport_uncertain") is True or res.get("uncertain") is True:
        err_msg = str(
            sanitize_graph_output(
                _explain_meta_error(res, "Chưa xác nhận được kết quả gửi tin từ Meta.")
            )
        )
        return {"ok": False, "uncertain": True, "error": err_msg}
    if res.get("error"):
        err_msg = str(sanitize_graph_output(_explain_meta_error(res)))
        has_contradictory_mid = "message_id" in res and res.get("message_id") is not None
        return {
            "ok": False,
            "uncertain": has_contradictory_mid,
            "error": err_msg,
        }
    raw_mid = res.get("message_id")
    if not _is_valid_meta_message_id(raw_mid):
        return {
            "ok": False,
            "uncertain": True,
            "error": "Meta không trả về mã tin nhắn hợp lệ — cần đối soát trước khi gửi lại.",
        }
    returned_recipient: str | None = None
    if "recipient_id" in res and res.get("recipient_id") is not None:
        raw_recipient = res.get("recipient_id")
        if (
            not isinstance(raw_recipient, str)
            or not raw_recipient
            or raw_recipient != expected_recipient_id
        ):
            return {
                "ok": False,
                "uncertain": True,
                "error": "Meta trả về mã người nhận không khớp — cần đối soát trước khi gửi lại.",
            }
        returned_recipient = raw_recipient
    return {"ok": True, "message_id": raw_mid, "recipient_id": returned_recipient}


def _is_meta_pre_delivery_24h_window_error(res: Any) -> bool:
    """Return True strictly when Meta deterministically rejected delivery pre-send due to the 24h window."""
    if not isinstance(res, dict):
        return False
    if res.get("_transport_uncertain") is True or res.get("uncertain") is True:
        return False
    if res.get("message_id") is not None:
        return False
    err = res.get("error")
    if not isinstance(err, dict):
        return False
    raw_code = err.get("code")
    raw_subcode = err.get("error_subcode")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    try:
        subcode = int(raw_subcode) if raw_subcode is not None else None
    except (TypeError, ValueError):
        subcode = None
    return code == 10 or subcode in (2018278, 1545041)


def _is_meta_human_agent_unapproved_error(res: Any) -> bool:
    """Return True when Meta deterministically rejected HUMAN_AGENT because the app lacks approval."""
    if not isinstance(res, dict):
        return False
    if res.get("_transport_uncertain") is True or res.get("uncertain") is True:
        return False
    if res.get("message_id") is not None:
        return False
    err = res.get("error")
    if not isinstance(err, dict):
        return False
    raw_code = err.get("code")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    msg = str(err.get("message") or "").lower()
    return code in (10, 100, 200) and "human_agent" in msg


def _is_meta_pre_delivery_url_fetch_error(res: Any) -> bool:
    """Return True when Meta rejected a remote attachment URL pre-send (so multipart upload can safely run)."""
    if _is_meta_human_agent_unapproved_error(res):
        return False
    if not isinstance(res, dict):
        return False
    if res.get("_transport_uncertain") is True or res.get("uncertain") is True:
        return False
    if res.get("message_id") is not None:
        return False
    err = res.get("error")
    if not isinstance(err, dict):
        return False
    raw_code = err.get("code")
    raw_subcode = err.get("error_subcode")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    try:
        subcode = int(raw_subcode) if raw_subcode is not None else None
    except (TypeError, ValueError):
        subcode = None
    if code in (10, 190, 200, 551, 613, 1200) or subcode in (2018278, 1545041):
        return False
    return code == 100 or "url" in str(err.get("message") or "").lower() or "fetch" in str(err.get("message") or "").lower()


def fb_page_send_messenger_reply(
    db: Session,
    *,
    recipient_psid: str,
    message: str,
    page_ref: str | None = None,
    account_id: str | None = None,
    metadata: str | None = None,
    use_human_agent_tag: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a Messenger text reply via Meta Send API (honors STOP_ALL; human replies auto-fallback to HUMAN_AGENT within 7 days)."""
    conn, creds, err = _resolve_meta_page_conn(db, page_ref, account_id=account_id)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    page_id = str(creds.get("page_id") or conn.external_id or "")
    page_tok = str(creds.get("page_token") or "")
    clean_recipient = recipient_psid.strip()
    msg_body: dict[str, Any] = {"text": message.strip()}
    clean_meta = str(metadata or "").strip()
    if clean_meta and len(clean_meta) <= 1000:
        msg_body["metadata"] = clean_meta
    res = _graph_post(
        f"{page_id}/messages",
        {
            "messaging_type": "RESPONSE",
            "recipient": {"id": clean_recipient},
            "message": msg_body,
        },
        as_json=True,
        params={"access_token": page_tok},
        client=client,
        retry_rate_limit=False,
    )
    if use_human_agent_tag and _is_meta_pre_delivery_24h_window_error(res):
        tag_res = _graph_post(
            f"{page_id}/messages",
            {
                "messaging_type": "MESSAGE_TAG",
                "tag": "HUMAN_AGENT",
                "recipient": {"id": clean_recipient},
                "message": msg_body,
            },
            as_json=True,
            params={"access_token": page_tok},
            client=client,
            retry_rate_limit=False,
        )
        if not _is_meta_human_agent_unapproved_error(tag_res):
            res = tag_res
    return _validate_meta_messenger_send_response(res, expected_recipient_id=clean_recipient)


def fb_page_send_messenger_image(
    db: Session,
    *,
    recipient_psid: str,
    image_url: str = "",
    image_path: str | Path | None = None,
    page_ref: str | None = None,
    account_id: str | None = None,
    metadata: str | None = None,
    use_human_agent_tag: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send an image attachment via Meta Messenger Send API (public HTTPS URL or direct multipart binary upload)."""
    import mimetypes

    clean_url = sanitize_safe_https_attachment_url(image_url) if image_url else ""
    local_file: Path | None = None
    if image_path is not None and str(image_path).strip():
        cand_path = Path(image_path)
        if cand_path.is_file():
            local_file = cand_path
    if not clean_url and local_file is None:
        return {
            "ok": False,
            "error": "URL ảnh gửi qua Meta Graph API phải là HTTPS công khai an toàn (Cloudflare R2 hoặc Tunnel).",
        }
    conn, creds, err = _resolve_meta_page_conn(db, page_ref, account_id=account_id)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_meta_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}
    page_id = str(creds.get("page_id") or conn.external_id or "")
    page_tok = str(creds.get("page_token") or "")
    clean_recipient = recipient_psid.strip()
    clean_meta = str(metadata or "").strip()

    def _send_via_url() -> dict[str, Any]:
        msg_body: dict[str, Any] = {
            "attachment": {
                "type": "image",
                "payload": {"url": clean_url, "is_reusable": True},
            }
        }
        if clean_meta and len(clean_meta) <= 1000:
            msg_body["metadata"] = clean_meta
        r = _graph_post(
            f"{page_id}/messages",
            {
                "messaging_type": "RESPONSE",
                "recipient": {"id": clean_recipient},
                "message": msg_body,
            },
            as_json=True,
            params={"access_token": page_tok},
            client=client,
            retry_rate_limit=False,
        )
        if use_human_agent_tag and _is_meta_pre_delivery_24h_window_error(r):
            tag_r = _graph_post(
                f"{page_id}/messages",
                {
                    "messaging_type": "MESSAGE_TAG",
                    "tag": "HUMAN_AGENT",
                    "recipient": {"id": clean_recipient},
                    "message": msg_body,
                },
                as_json=True,
                params={"access_token": page_tok},
                client=client,
                retry_rate_limit=False,
            )
            if not _is_meta_human_agent_unapproved_error(tag_r):
                r = tag_r
        return r

    def _send_via_multipart(fpath: Path) -> dict[str, Any]:
        mime_type = mimetypes.guess_type(fpath.name)[0] or "image/png"
        raw_bytes = fpath.read_bytes()
        msg_obj: dict[str, Any] = {
            "attachment": {
                "type": "image",
                "payload": {"is_reusable": True},
            }
        }
        if clean_meta and len(clean_meta) <= 1000:
            msg_obj["metadata"] = clean_meta
        form_base = {
            "recipient": json.dumps({"id": clean_recipient}, ensure_ascii=False),
            "message": json.dumps(msg_obj, ensure_ascii=False),
        }
        r = _graph_post(
            f"{page_id}/messages",
            {"messaging_type": "RESPONSE", **form_base},
            files={"filedata": (fpath.name, raw_bytes, mime_type)},
            params={"access_token": page_tok},
            client=client,
            retry_rate_limit=False,
        )
        if use_human_agent_tag and _is_meta_pre_delivery_24h_window_error(r):
            tag_r = _graph_post(
                f"{page_id}/messages",
                {"messaging_type": "MESSAGE_TAG", "tag": "HUMAN_AGENT", **form_base},
                files={"filedata": (fpath.name, raw_bytes, mime_type)},
                params={"access_token": page_tok},
                client=client,
                retry_rate_limit=False,
            )
            if not _is_meta_human_agent_unapproved_error(tag_r):
                r = tag_r
        return r

    from app.catalog.r2_storage import is_r2_configured

    if local_file is not None and not is_r2_configured():
        res = _send_via_multipart(local_file)
    elif clean_url:
        res = _send_via_url()
        if local_file is not None and _is_meta_pre_delivery_url_fetch_error(res):
            res = _send_via_multipart(local_file)
    else:
        assert local_file is not None
        res = _send_via_multipart(local_file)
    return _validate_meta_messenger_send_response(res, expected_recipient_id=clean_recipient)


def _parse_meta_created_time_utc(raw_value: Any) -> tuple[datetime, bool]:
    """Parse Meta Graph `created_time` into aware UTC datetime; fallback to `utcnow()` if missing/invalid."""
    if isinstance(raw_value, datetime):
        try:
            dt_utc = raw_value.replace(tzinfo=UTC) if raw_value.tzinfo is None else raw_value.astimezone(UTC)
            return dt_utc, True
        except (ValueError, OverflowError):
            return utcnow(), False
    if isinstance(raw_value, str):
        clean = raw_value.strip()
        if clean:
            try:
                parsed = datetime.fromisoformat(clean.replace("Z", "+00:00"))
                dt_utc = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
                return dt_utc, True
            except (ValueError, OverflowError):
                return utcnow(), False
    return utcnow(), False


def _normalize_graph_message_attachments(m_obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize Meta Graph API `attachments` (`image_data`/`video_data`/`file_url`/`mime_type`) to canonical list."""
    raw_att = m_obj.get("attachments")
    if isinstance(raw_att, dict):
        att_list = raw_att.get("data")
    elif isinstance(raw_att, list):
        att_list = raw_att
    else:
        att_list = None
    if not isinstance(att_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in att_list[:10]:
        if not isinstance(item, dict):
            continue
        mime = str(item.get("mime_type") or "").strip().lower()
        img_data = item.get("image_data") if isinstance(item.get("image_data"), dict) else None
        vid_data = item.get("video_data") if isinstance(item.get("video_data"), dict) else None
        payload_dict = item.get("payload") if isinstance(item.get("payload"), dict) else None
        explicit_type = str(item.get("type") or "").strip().lower()

        if explicit_type:
            att_type = explicit_type
        elif img_data is not None or mime.startswith("image/"):
            att_type = "image"
        elif vid_data is not None or mime.startswith("video/"):
            att_type = "video"
        elif mime.startswith("audio/"):
            att_type = "audio"
        elif item.get("file_url") or mime:
            att_type = "file"
        else:
            att_type = "attachment"

        raw_url = (
            (img_data.get("url") or img_data.get("preview_url") if img_data else None)
            or (vid_data.get("url") or vid_data.get("preview_url") if vid_data else None)
            or item.get("file_url")
            or (payload_dict.get("url") if payload_dict else None)
            or ""
        )
        out.append({"type": att_type, "payload": {"url": str(raw_url or "").strip()}})
    return out


def _apply_external_meta_takeover(
    db: Session,
    conv: Conversation,
    *,
    source_reason: str,
    echo_timestamp: datetime | None = None,
) -> bool:
    """
    Handle an external Sale message observed via Meta webhook or polling (adapted from Javis OS `chatbot_runtime`):
    - Always cancels PENDING/LEASED AI tasks for the answered turn & clears stale AI draft + marks read.
    - Respects `get_account_yield_minutes`:
      * `-1` (default 'Nhường hẳn'): transitions conversation to `HUMAN_ACTIVE` (100% backwards-compatible).
      * `0` ('Không nhường'): keeps current AI mode without locking to `HUMAN_ACTIVE`.
      * `5 / 10 / 30 / 60` ('Nhường N phút'): records `record_human_yield_window` (ignoring 10s channel auto-greetings)
        while preserving `AI_AUTO` / `AI_DRAFT` so AI automatically resumes after the cooldown.
    Returns True if `handoff_state` transitioned into `HUMAN_ACTIVE`.
    """
    from app.autosale.inbox_pro import (
        clear_conversation_ai_draft,
        get_account_yield_minutes,
        is_likely_channel_auto_greeting,
        mark_conversation_read,
        record_human_yield_window,
    )
    from app.autosale.smart_delay import cancel_inbound_message_batch

    cancel_inbound_message_batch(db, conversation_id=conv.id)
    yield_min = get_account_yield_minutes(db, conv.account_id)
    transitioned = False
    if yield_min < 0:
        transitioned = conv.handoff_state != HandoffState.HUMAN_ACTIVE.value
        conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
        conv.handoff_version = (conv.handoff_version or 1) + 1
        conv.takeover_acked_at = utcnow()
    else:
        if yield_min > 0 and not is_likely_channel_auto_greeting(db, conv.id, echo_timestamp=echo_timestamp):
            record_human_yield_window(db, conv.id, minutes=yield_min, now_utc=utcnow(), commit=False)
        conv.handoff_version = (conv.handoff_version or 1) + 1

    for pending_ai in (
        db.query(Task)
        .filter(
            Task.conversation_id == conv.id,
            Task.origin == TaskOrigin.AI.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .all()
    ):
        pending_ai.status = TaskStatus.CANCELLED_STALE.value
        pending_ai.error_message = f"Cancelled by {source_reason} at handoff_v={conv.handoff_version}"[:240]
    clear_conversation_ai_draft(db, conv.id, commit=False)
    mark_conversation_read(db, conv.id, commit=False)
    return transitioned


def page_remote_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    value = str(value).strip()
    return "" if value.lower() in ("0", "null", "none", "undefined") or "\0" in value else value


def _page_event_key(page_id: str, message_id: str) -> str:
    return hashlib.sha256(f"{page_id}\0{message_id}".encode()).hexdigest()


def claim_page_inbound(db: Session, page_id: str, message_id: str, conversation_id: str) -> bool:
    """Reserve the same Page + native message ID in the import transaction."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    key = _page_event_key(page_id, message_id)
    stmt = insert(PageInboundReceipt).values(event_key=key, conversation_id=conversation_id)
    return db.scalar(stmt.on_conflict_do_nothing().returning(PageInboundReceipt.event_key)) is not None


class PageThreadConflict(ValueError):
    """Conflicting provider evidence must never reassign a thread."""


def page_thread_owner(
    db: Session, account_id: str, thread: str, native_ids: list[str], *, meta_thread: str = "",
) -> Conversation | None:
    """Resolve a whole provider batch before inserting even its first new message."""
    provider, page, peer = thread.split(":", 2)
    if not page or not peer or len(thread) > 128 or len(meta_thread) > 128:
        raise PageThreadConflict
    direct_rows = db.query(Conversation).filter_by(
        channel_type=ChannelType.FANPAGE.value, external_thread_id=thread,
    ).limit(2).all()
    if len(direct_rows) > 1 or (direct_rows and direct_rows[0].account_id != account_id):
        raise PageThreadConflict
    other = "pancake" if provider == "meta_msg" else "meta_msg"
    keys = [_page_event_key(page, mid) for mid in native_ids if mid]
    owners = select(PageInboundReceipt.conversation_id).where(PageInboundReceipt.event_key.in_(keys))
    paired = json.dumps({"paired_thread": thread}, ensure_ascii=False)[1:-1]
    evidence = ConversationContext.evidence_json.contains(paired, autoescape=True)
    if provider == "pancake":
        # Older Meta imports and sent messages can predate the shared receipt.
        evidence |= (Conversation.external_thread_id == meta_thread) | select(Message.id).where(
            Message.channel_type == ChannelType.FANPAGE.value, Message.account_id == Conversation.account_id,
            Message.conversation_id == Conversation.id, Message.external_msg_id.in_([mid for mid in native_ids if mid]),
        ).exists()
    candidates = (
        db.query(Conversation)
        .outerjoin(ConversationContext)
        .filter(
            Conversation.channel_type == ChannelType.FANPAGE.value,
            ((Conversation.external_thread_id == thread) & (Conversation.account_id == account_id))
            | Conversation.id.in_(owners)
            | (Conversation.external_thread_id.startswith(f"{other}:{page}:", autoescape=True) & evidence),
        )
        .limit(2).all()
    )
    if not candidates:
        return None
    owner = candidates[0]
    if len(candidates) > 1:
        raise PageThreadConflict
    if owner.external_thread_id == thread:
        if owner.account_id != account_id:
            raise PageThreadConflict
        expected = meta_thread
    else:
        if (not owner.external_thread_id.startswith(f"{other}:{page}:")
                or (meta_thread and owner.external_thread_id != meta_thread)):
            raise PageThreadConflict
        expected = thread
    if expected and _page_evidence(db, owner).get("paired_thread") not in (None, expected):
        raise PageThreadConflict
    return owner


def _page_evidence(db: Session, owner: Conversation) -> dict[str, Any]:
    ctx = db.get(ConversationContext, owner.id)
    try:
        data = json.loads(ctx.evidence_json) if ctx else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_page_thread(
    db: Session, owner: Conversation, thread: str, *, customer_id: str, display_name: str,
    peer_kind: str = "PERSON", meta_thread: str = "",
) -> None:
    """Remember a verified alias without changing the owner's original route or peer."""
    evidence = _page_evidence(db, owner)
    provider, page, peer = owner.external_thread_id.split(":", 2)
    meta = provider == "meta_msg"
    if thread != owner.external_thread_id:
        if evidence.get("paired_thread") == thread:
            return
        evidence["paired_thread"] = thread
        ctx = db.get(ConversationContext, owner.id)
        if ctx:
            ctx.evidence_json = json.dumps(evidence, ensure_ascii=False)
            db.flush()
            return
        display_name = owner.customer_name or peer
        customer_id = peer if meta else ""
    elif meta_thread:
        evidence["paired_thread"] = meta_thread
    evidence["page_id"] = page
    if customer_id:
        evidence["participant_id" if meta else "customer_id"] = customer_id[:128]
    upsert_conversation_context(
        db, conversation_id=owner.id, peer_kind=peer_kind, native_thread_id=peer,
        thread_type="messenger" if meta else ("group" if peer_kind == "GROUP" else "dm"),
        display_name=display_name, provider="meta" if meta else "pancake", evidence=evidence,
    )
    db.flush()


def find_page_echo(db: Session, conv: Conversation, mid: str) -> Message | None:
    """Match an outbound bubble only through its provider receipt or exact dispatch linkage."""
    outgoing = db.query(Message).filter(
        Message.conversation_id == conv.id, Message.account_id == conv.account_id,
        Message.sender_origin != SenderOrigin.CUSTOMER.value,
    )
    is_pancake = conv.external_thread_id.startswith("pancake:")
    prefix = "pk_out_" if is_pancake else "meta_out_"
    ids = [mid, f"{prefix}{mid}"]
    if is_pancake:
        parts = conv.external_thread_id.split(":", 2)
        if len(parts) == 3 and parts[1].strip():
            ids.append(f"pk_{parts[1]}_{mid}")
    existing = outgoing.filter(Message.external_msg_id.in_(ids)).first()
    if existing:
        return existing
    tasks = (
        db.query(Task, OutboundDispatch)
        .outerjoin(OutboundDispatch, OutboundDispatch.task_id == Task.id)
        .filter(
            Task.conversation_id == conv.id, Task.account_id == conv.account_id,
            OutboundDispatch.external_msg_id.in_(ids) | Task.payload_json.contains(json.dumps(mid), autoescape=True),
        )
    )
    for task, dispatch in tasks:
        try:
            payload = json.loads(task.payload_json)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        sent = payload.get("sent_meta_message_ids")
        if dispatch and (dispatch.account_id != conv.account_id or dispatch.channel_type != conv.channel_type):
            continue
        if not (dispatch and dispatch.external_msg_id in ids) and not (isinstance(sent, list) and mid in sent):
            continue
        sources = [f"br:meta:{task.id}"]
        if dispatch:
            sources.append(dispatch.source_id)
        return outgoing.filter(
            (Message.id == str(payload.get("local_message_id") or "")) | Message.source_id.in_(sources)
        ).first()
    return None


_META_TASK_METADATA_RE = re.compile(r"^citilap:task:([A-Za-z0-9_-]{4,80}):dsp:([A-Za-z0-9_-]{4,80})$")
_FANPAGE_MEDIA_TAG_RE = re.compile(r"\[Ảnh đính kèm:[^\]]*\]\(/api/media/files/([A-Za-z0-9_-]+)\)")
_FANPAGE_VALID_PREFIXES = frozenset({"meta_msg", "meta_cmt", "meta", "pancake"})
_STALE_ECHO_SKEW_SECONDS = 60


def build_meta_task_metadata(task_id: str, dispatch_id: str | None) -> str:
    """Build exact per-task Meta Send API `message.metadata` correlation token."""
    tid = str(task_id or "").strip()
    did = str(dispatch_id or "").strip()
    if not tid or not did:
        return ""
    candidate = f"citilap:task:{tid}:dsp:{did}"
    return candidate if _META_TASK_METADATA_RE.fullmatch(candidate) else ""


def parse_meta_task_metadata(raw_metadata: Any) -> tuple[str, str] | None:
    """Parse exact per-task Meta echo metadata into `(task_id, dispatch_id)` or None."""
    if not isinstance(raw_metadata, str):
        return None
    clean = raw_metadata.strip()
    if not clean or len(clean) > 1000:
        return None
    match = _META_TASK_METADATA_RE.fullmatch(clean)
    if match:
        return match.group(1), match.group(2)
    if clean.startswith("{"):
        try:
            obj = json.loads(clean)
        except ValueError:
            return None
        if isinstance(obj, dict):
            tid = str(obj.get("citilap_task_id") or "").strip()
            did = str(obj.get("dispatch_id") or "").strip()
            if tid and did and _META_TASK_METADATA_RE.fullmatch(f"citilap:task:{tid}:dsp:{did}"):
                return tid, did
    return None


def _extract_fanpage_thread_identity(external_thread_id: str | None) -> tuple[str, str, str] | None:
    raw = str(external_thread_id or "").strip()
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    prefix, page_id, peer_id = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if prefix not in _FANPAGE_VALID_PREFIXES or not page_id or not peer_id:
        return None
    return prefix, page_id, peer_id


def _canonical_fanpage_receipt_id(provider_prefix: str, raw_mid: Any) -> tuple[str, str] | None:
    """Validate provider message ID and return `(raw_mid, canonical_dispatch_receipt)` or None."""
    if provider_prefix == "pancake":
        mid = page_remote_id(raw_mid)
        if not mid or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in mid):
            return None
        canonical = f"pk_out_{mid}"
        if len(canonical) > 128:
            return None
        return mid, canonical
    if not _is_valid_meta_message_id(raw_mid):
        return None
    mid = str(raw_mid)
    return mid, f"{_META_OUTBOUND_DISPATCH_PREFIX}{mid}"


def _strip_fanpage_receipt_prefix(provider_prefix: str, page_id: str, raw_id: str) -> str:
    clean = str(raw_id or "").strip()
    if not clean:
        return ""
    if provider_prefix == "pancake":
        for pfx in ("pk_out_", f"pk_{page_id}_", f"pk_sent_{page_id}_"):
            if clean.startswith(pfx):
                return clean[len(pfx):]
        return clean
    if clean.startswith(_META_OUTBOUND_DISPATCH_PREFIX):
        return clean[len(_META_OUTBOUND_DISPATCH_PREFIX):]
    return clean


def _expected_fanpage_send_parts(provider_prefix: str, payload: dict[str, Any]) -> int:
    if provider_prefix in ("pancake", "meta_cmt"):
        return 1
    msg_text = str(payload.get("text") or "").strip()
    if not msg_text:
        return 1
    media_ids = _FANPAGE_MEDIA_TAG_RE.findall(msg_text)[:4] if "_trial_mid" not in payload else []
    clean_text = _FANPAGE_MEDIA_TAG_RE.sub("", msg_text).strip() if media_ids else msg_text
    parts = len(media_ids) + (1 if clean_text else 0)
    return max(1, parts)


def _as_utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _receipt_claimed_by_other_task(
    db: Session,
    *,
    account_id: str,
    task_id: str,
    candidate_ids: set[str],
) -> bool:
    if not candidate_ids:
        return False
    other = db.scalar(
        select(OutboundDispatch.task_id)
        .where(
            OutboundDispatch.account_id == account_id,
            OutboundDispatch.channel_type == ChannelType.FANPAGE.value,
            OutboundDispatch.task_id != task_id,
            OutboundDispatch.external_msg_id.in_(candidate_ids),
        )
        .limit(1)
    )
    return other is not None


def _atomic_resolve_fanpage_uncertain_task(
    db: Session,
    *,
    conv: Conversation,
    task: Task,
    dispatch: OutboundDispatch | None,
    payload: dict[str, Any],
    provider_prefix: str,
    page_id: str,
    raw_mid: str,
    canonical_receipt: str,
    source: str,
) -> bool:
    """Atomically transition one verified Fanpage UNCERTAIN task to SUCCEEDED with audit trail."""
    now = utcnow()
    changed = db.scalar(
        update(Task)
        .where(
            Task.id == task.id,
            Task.account_id == conv.account_id,
            Task.conversation_id == conv.id,
            Task.type == TaskType.MESSENGER_SEND.value,
            Task.status == TaskStatus.UNCERTAIN.value,
            Task.lease_generation == task.lease_generation,
        )
        .values(
            status=TaskStatus.SUCCEEDED.value,
            completed_at=now,
            error_message=None,
        )
        .returning(Task.id)
    )
    if not changed:
        return False

    if dispatch is not None:
        dispatch.delivery_status = "sent"
        if not (dispatch.external_msg_id or "").strip():
            dispatch.external_msg_id = canonical_receipt

    local_mid = str(payload.get("local_message_id") or "").strip()
    if local_mid:
        local_msg = db.get(Message, local_mid)
        if (
            local_msg is not None
            and local_msg.conversation_id == conv.id
            and local_msg.account_id == conv.account_id
            and local_msg.sender_origin != SenderOrigin.CUSTOMER.value
        ):
            target_ext_id = f"pk_{page_id}_{raw_mid}"[:128] if provider_prefix == "pancake" else raw_mid[:128]
            if str(local_msg.external_msg_id or "").startswith(("m_hum_ui_", "m_desk_", "m_ai_", "meta_out_", "pk_out_")):
                dup_msg = (
                    db.query(Message)
                    .filter(
                        Message.channel_type == local_msg.channel_type,
                        Message.account_id == local_msg.account_id,
                        Message.external_msg_id == target_ext_id,
                        Message.id != local_msg.id,
                    )
                    .first()
                )
                if dup_msg is None:
                    local_msg.external_msg_id = target_ext_id
            if provider_prefix == "pancake":
                local_msg.source_id = f"pancake:{page_id}:{raw_mid}"[:128]

    db.add(
        AuditLog(
            actor="auto_reconcile",
            action="RECONCILE_UNCERTAIN_FANPAGE",
            account_id=conv.account_id,
            task_id=task.id,
            result=TaskStatus.SUCCEEDED.value,
            details_json=json.dumps(
                {
                    "previous_status": TaskStatus.UNCERTAIN.value,
                    "generation": task.lease_generation,
                    "source": source,
                    "provider_msg_id": raw_mid,
                    "canonical_receipt": canonical_receipt,
                    "conversation_id": conv.id,
                    "page_id": page_id,
                },
                ensure_ascii=False,
            ),
            created_at=now,
        )
    )
    from app.core.desk_sync import record_desk_sync_event

    record_desk_sync_event(
        db,
        event_type="delivery.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=task.id,
        source=source,
        payload={
            "task_id": task.id,
            "dispatch_id": dispatch.dispatch_id if dispatch is not None else None,
            "message_id": local_mid or None,
            "delivery_status": "sent",
            "external_msg_id": canonical_receipt,
        },
        commit=False,
        defer_broadcast=True,
    )
    db.flush()
    return True


def reconcile_fanpage_uncertain_task_from_echo(
    db: Session,
    *,
    conv: Conversation,
    page_id: str,
    provider_msg_id: str,
    source: str,
    is_outbound_echo: bool,
    echo_metadata: Any = None,
    echo_page_id: str | None = None,
    echo_thread_id: str | None = None,
    echo_timestamp_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Fail-closed reconciliation of a single Fanpage `MESSENGER_SEND` `TaskStatus.UNCERTAIN` task
    from an exact outbound provider echo (Meta webhook `is_echo`, Meta poll `is_self`, or Pancake sale echo).
    Never clears on customer messages, never infers by text/name, and never resends.
    """
    if not is_outbound_echo:
        return {"resolved": False, "reason": "NOT_OUTBOUND_ECHO"}
    if conv.channel_type != ChannelType.FANPAGE.value:
        return {"resolved": False, "reason": "NOT_FANPAGE"}

    ident = _extract_fanpage_thread_identity(conv.external_thread_id)
    if ident is None:
        return {"resolved": False, "reason": "INVALID_THREAD_IDENTITY"}
    prefix, conv_page_id, _peer_id = ident
    clean_page = str(page_id or "").strip()
    if not clean_page or clean_page != conv_page_id:
        return {"resolved": False, "reason": "CROSS_PAGE"}
    if echo_page_id is not None and str(echo_page_id).strip() != conv_page_id:
        return {"resolved": False, "reason": "CROSS_PAGE"}
    if echo_thread_id is not None:
        clean_echo_thread = str(echo_thread_id).strip()
        paired_thread = str(_page_evidence(db, conv).get("paired_thread") or "").strip()
        if clean_echo_thread != conv.external_thread_id and clean_echo_thread != paired_thread:
            return {"resolved": False, "reason": "CROSS_THREAD"}

    validated = _canonical_fanpage_receipt_id(prefix, provider_msg_id)
    if validated is None:
        return {"resolved": False, "reason": "INVALID_PROVIDER_MSG_ID"}
    raw_mid, canonical_receipt = validated
    parsed_meta = parse_meta_task_metadata(echo_metadata)

    uncertain_tasks = (
        db.scalars(
            select(Task)
            .where(
                Task.conversation_id == conv.id,
                Task.account_id == conv.account_id,
                Task.type == TaskType.MESSENGER_SEND.value,
                Task.status == TaskStatus.UNCERTAIN.value,
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
            .execution_options(populate_existing=True)
        )
        .all()
    )
    if not uncertain_tasks:
        return {"resolved": False, "reason": "NO_UNCERTAIN_TASK"}

    paired_thread = str(_page_evidence(db, conv).get("paired_thread") or "").strip()
    matched: list[tuple[Task, OutboundDispatch | None, dict[str, Any]]] = []
    reject_reason = "NO_MATCH"

    for task in uncertain_tasks:
        try:
            payload = json.loads(task.payload_json or "{}")
        except (TypeError, ValueError):
            reject_reason = "INVALID_TASK_PAYLOAD"
            continue
        if not isinstance(payload, dict):
            reject_reason = "INVALID_TASK_PAYLOAD"
            continue
        payload_channel = str(payload.get("channel_type") or "").strip()
        if payload_channel and payload_channel != ChannelType.FANPAGE.value:
            reject_reason = "CHANNEL_MISMATCH"
            continue
        payload_thread = str(payload.get("external_thread_id") or "").strip()
        if payload_thread and payload_thread not in (conv.external_thread_id, paired_thread):
            reject_reason = "CROSS_THREAD"
            continue

        dispatches = (
            db.scalars(
                select(OutboundDispatch)
                .where(OutboundDispatch.task_id == task.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .all()
        )
        expected_dispatch_id = str(payload.get("dispatch_id") or "").strip()
        dispatch: OutboundDispatch | None = None
        if expected_dispatch_id or task.origin == TaskOrigin.HUMAN.value:
            if len(dispatches) != 1:
                reject_reason = "DISPATCH_AMBIGUOUS_OR_MISSING"
                continue
            dispatch = dispatches[0]
            if (
                dispatch.account_id != conv.account_id
                or dispatch.channel_type != ChannelType.FANPAGE.value
                or (expected_dispatch_id and dispatch.dispatch_id != expected_dispatch_id)
            ):
                reject_reason = "DISPATCH_MISMATCH"
                continue
        elif dispatches:
            if len(dispatches) != 1:
                reject_reason = "DISPATCH_AMBIGUOUS_OR_MISSING"
                continue
            dispatch = dispatches[0]
            if dispatch.account_id != conv.account_id or dispatch.channel_type != ChannelType.FANPAGE.value:
                reject_reason = "DISPATCH_MISMATCH"
                continue

        if dispatch is not None and dispatch.delivery_status in ("failed", "cancelled"):
            reject_reason = "CONTRADICTORY_DISPATCH_STATUS"
            continue

        saved_receipt_raw = str(dispatch.external_msg_id or "").strip() if dispatch is not None else ""
        saved_mid = _strip_fanpage_receipt_prefix(prefix, conv_page_id, saved_receipt_raw) if saved_receipt_raw else ""

        sent_ids_raw = payload.get("sent_meta_message_ids")
        sent_ids = (
            [str(x).strip() for x in sent_ids_raw if isinstance(x, str) and str(x).strip()]
            if isinstance(sent_ids_raw, list)
            else []
        )

        local_mid_match = False
        local_msg_id = str(payload.get("local_message_id") or "").strip()
        if local_msg_id:
            lmsg = db.get(Message, local_msg_id)
            if (
                lmsg is not None
                and lmsg.conversation_id == conv.id
                and lmsg.account_id == conv.account_id
                and lmsg.sender_origin != SenderOrigin.CUSTOMER.value
            ):
                lmsg_stripped = _strip_fanpage_receipt_prefix(prefix, conv_page_id, str(lmsg.external_msg_id or ""))
                if lmsg_stripped == raw_mid:
                    local_mid_match = True

        receipt_id_match = (saved_mid != "" and saved_mid == raw_mid) or (raw_mid in sent_ids) or local_mid_match
        metadata_match = bool(
            parsed_meta is not None
            and parsed_meta[0] == task.id
            and dispatch is not None
            and parsed_meta[1] == dispatch.dispatch_id
        )

        if not receipt_id_match and not metadata_match:
            continue

        if saved_mid and saved_mid != raw_mid:
            reject_reason = "CONTRADICTORY_RECEIPT_ID"
            continue

        if echo_timestamp_utc is not None and task.created_at is not None:
            created_utc = _as_utc_dt(task.created_at)
            echo_utc = _as_utc_dt(echo_timestamp_utc)
            if created_utc is not None and echo_utc is not None:
                if echo_utc < created_utc - timedelta(seconds=_STALE_ECHO_SKEW_SECONDS):
                    reject_reason = "STALE_ECHO_TIMESTAMP"
                    continue

        expected_parts = _expected_fanpage_send_parts(prefix, payload)
        if expected_parts > 1 or payload.get("partial_sent_count") is not None:
            confirmed_parts = set(sent_ids)
            confirmed_parts.add(raw_mid)
            if len(confirmed_parts) < expected_parts:
                reject_reason = "PARTIAL_SEND_INCOMPLETE"
                continue

        matched.append((task, dispatch, payload))

    if len(matched) > 1:
        return {"resolved": False, "reason": "AMBIGUOUS_MATCH"}
    if not matched:
        return {"resolved": False, "reason": reject_reason}

    task, dispatch, payload = matched[0]
    claim_ids = {raw_mid, canonical_receipt}
    if prefix == "pancake":
        claim_ids.add(f"pk_{conv_page_id}_{raw_mid}")
    if _receipt_claimed_by_other_task(db, account_id=conv.account_id, task_id=task.id, candidate_ids=claim_ids):
        return {"resolved": False, "reason": "CONFLICTING_RECEIPT_OWNER"}

    resolved = _atomic_resolve_fanpage_uncertain_task(
        db,
        conv=conv,
        task=task,
        dispatch=dispatch,
        payload=payload,
        provider_prefix=prefix,
        page_id=conv_page_id,
        raw_mid=raw_mid,
        canonical_receipt=canonical_receipt,
        source=source,
    )
    if not resolved:
        return {"resolved": False, "reason": "STALE_TASK_STATE"}
    return {
        "resolved": True,
        "task_id": task.id,
        "status": TaskStatus.SUCCEEDED.value,
        "canonical_receipt": canonical_receipt,
        "source": source,
    }


def _is_own_meta_task_echo(
    db: Session,
    conv: Conversation,
    echo_metadata: Any,
    *,
    provider_msg_id: str,
) -> bool:
    """Return True strictly when echo metadata matches an active/completed Meta send task and dispatch."""
    parsed_meta = parse_meta_task_metadata(echo_metadata)
    if parsed_meta is None:
        return False
    if not _is_valid_meta_message_id(provider_msg_id):
        return False
    clean_mid = str(provider_msg_id)
    task_id, dispatch_id = parsed_meta
    task = db.get(Task, task_id, populate_existing=True)
    if (
        task is None
        or task.conversation_id != conv.id
        or task.account_id != conv.account_id
        or task.type != TaskType.MESSENGER_SEND.value
        or task.status not in (TaskStatus.SENDING.value, TaskStatus.SUCCEEDED.value)
    ):
        return False
    disp = db.scalar(
        select(OutboundDispatch)
        .where(
            OutboundDispatch.task_id == task.id,
            OutboundDispatch.dispatch_id == dispatch_id,
            OutboundDispatch.account_id == conv.account_id,
            OutboundDispatch.channel_type == ChannelType.FANPAGE.value,
        )
        .execution_options(populate_existing=True)
        .limit(1)
    )
    if disp is None:
        return False
    saved_raw = str(disp.external_msg_id or "").strip()
    saved_mid = _strip_fanpage_receipt_prefix("meta_msg", "", saved_raw) if saved_raw else ""
    if task.status == TaskStatus.SENDING.value:
        if disp.delivery_status != "sending":
            return False
        if saved_mid and saved_mid != clean_mid:
            return False
        return True
    return disp.delivery_status == "sent" and bool(saved_mid) and saved_mid == clean_mid


def reconcile_fanpage_uncertain_tasks_with_recorded_receipts(
    db: Session,
    conv: Conversation,
) -> list[str]:
    """
    Atomically reconcile Fanpage `TaskStatus.UNCERTAIN` tasks ONLY when `OutboundDispatch` already
    holds an exact, verified, non-contradictory terminal provider receipt (`delivery_status == "sent"`
    and valid non-placeholder `external_msg_id` on the same account/channel/thread/dispatch_id).
    Never mutates on missing, uncertain, partial, cross-account, or contradictory evidence.
    """
    if conv.channel_type != ChannelType.FANPAGE.value:
        return []
    ident = _extract_fanpage_thread_identity(conv.external_thread_id)
    if ident is None:
        return []
    prefix, conv_page_id, _peer_id = ident
    paired_thread = str(_page_evidence(db, conv).get("paired_thread") or "").strip()

    uncertain_tasks = (
        db.scalars(
            select(Task)
            .where(
                Task.conversation_id == conv.id,
                Task.account_id == conv.account_id,
                Task.type == TaskType.MESSENGER_SEND.value,
                Task.status == TaskStatus.UNCERTAIN.value,
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
            .execution_options(populate_existing=True)
        )
        .all()
    )
    resolved_ids: list[str] = []
    for task in uncertain_tasks:
        try:
            payload = json.loads(task.payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        payload_channel = str(payload.get("channel_type") or "").strip()
        if payload_channel and payload_channel != ChannelType.FANPAGE.value:
            continue
        payload_thread = str(payload.get("external_thread_id") or "").strip()
        if payload_thread and payload_thread not in (conv.external_thread_id, paired_thread):
            continue
        if _expected_fanpage_send_parts(prefix, payload) > 1 or payload.get("partial_sent_count") is not None:
            continue

        dispatches = (
            db.scalars(
                select(OutboundDispatch)
                .where(OutboundDispatch.task_id == task.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .all()
        )
        if len(dispatches) != 1:
            continue
        dispatch = dispatches[0]
        expected_dispatch_id = str(payload.get("dispatch_id") or "").strip()
        if (
            dispatch.account_id != conv.account_id
            or dispatch.channel_type != ChannelType.FANPAGE.value
            or (expected_dispatch_id and dispatch.dispatch_id != expected_dispatch_id)
            or dispatch.delivery_status != "sent"
        ):
            continue

        saved_receipt = str(dispatch.external_msg_id or "").strip()
        if not saved_receipt:
            continue
        stripped_mid = _strip_fanpage_receipt_prefix(prefix, conv_page_id, saved_receipt)
        validated = _canonical_fanpage_receipt_id(prefix, stripped_mid)
        if validated is None:
            continue
        raw_mid, canonical_receipt = validated
        sent_ids_raw = payload.get("sent_meta_message_ids")
        if isinstance(sent_ids_raw, list) and sent_ids_raw:
            clean_sent = [str(x).strip() for x in sent_ids_raw if isinstance(x, str) and str(x).strip()]
            if raw_mid not in clean_sent:
                continue

        claim_ids = {raw_mid, canonical_receipt}
        if prefix == "pancake":
            claim_ids.add(f"pk_{conv_page_id}_{raw_mid}")
        if _receipt_claimed_by_other_task(db, account_id=conv.account_id, task_id=task.id, candidate_ids=claim_ids):
            continue

        if _atomic_resolve_fanpage_uncertain_task(
            db,
            conv=conv,
            task=task,
            dispatch=dispatch,
            payload=payload,
            provider_prefix=prefix,
            page_id=conv_page_id,
            raw_mid=raw_mid,
            canonical_receipt=canonical_receipt,
            source="recorded_provider_receipt",
        ):
            resolved_ids.append(task.id)
    return resolved_ids


def _safe_page_media_url(raw_url: str | None) -> str | None:
    """Allow exact cached inbound image paths or validated public HTTPS URLs without traversal/credentials."""
    if is_safe_inbound_media_path(raw_url):
        return raw_url
    safe_ext = sanitize_safe_https_attachment_url(raw_url)
    if safe_ext is None:
        return None
    return sanitize_message_media_url(safe_ext)


def store_page_content(
    db: Session, message: Message, raw: dict[str, Any], *, conn: ExternalConnection | None,
    thread: str, mid: str, caption: str, sender_id: str, sender_name: str, historical: bool,
) -> None:
    provider, page, _ = thread.split(":", 2)
    pancake = provider == "pancake"
    if not pancake:
        raw = {**raw, "attachments": [
            {"type": a["type"], "url": _safe_page_media_url(a["payload"]["url"])}
            for a in _normalize_graph_message_attachments(raw)
        ]}
    classification = classify_message_content(raw, caption)
    safe_media_urls: list[str] = []
    for url in classification["media_urls"]:
        if is_safe_inbound_media_path(url):
            safe_media_urls.append(url)
        else:
            safe_ext = _safe_page_media_url(url)
            if safe_ext:
                safe_media_urls.append(sanitize_graph_output(safe_ext))
    classification["media_urls"] = safe_media_urls
    classification.update({
        "source_provider": "pancake_chat" if pancake else "meta_page", "connection_id": conn.id if conn else None,
        "page_id": page, "external_thread_id": thread, "remote_message_id": mid,
        "native_message_id": raw.get("native_mid") if pancake else mid, "is_historical": historical,
    })
    reply = raw.get("reply_to") or raw.get("reply_to_id")
    if isinstance(reply, dict):
        reply = reply.get("mid") or reply.get("id")
    if reply_id := page_remote_id(reply):
        classification["reply_to_id"] = reply_id[:128]
    upsert_message_content(
        db, message_id=message.id, classification=classification, sender_id=sender_id, sender_name=sender_name,
    )


def sync_meta_page_conversations_to_inbox(
    db: Session,
    *,
    connection_id: str | None = None,
    limit_conversations: int = 15,
    limit_messages_per_conv: int = 15,
    since_utc: datetime | None = None,
    max_pages: int = 1,
    only_thread: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Pull recent Messenger conversations & messages directly from a connected Meta Fanpage via Graph API
    (`GET /{page_id}/conversations`) so Fanpage Inbox stays synced 2-way even without Pancake or if a webhook is missed.
    When `since_utc` and `max_pages > 1` are supplied, follows Graph pagination cursors back to `since_utc`.
    """
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.inbox_pro import (
        mark_conversation_unread,
        trigger_ai_for_inbound_conversation,
    )

    conn, creds, err = _resolve_meta_page_conn(db, connection_id)
    if err or conn is None:
        return {"ok": False, "error": err or "META_PAGE_NOT_FOUND"}
    page_id = str(creds.get("page_id") or conn.external_id or "").strip()
    page_token = str(creds.get("page_token") or "").strip()
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu page_id hoặc page_token của Fanpage."}
    if ":" in page_id or (conn.external_id and page_id != conn.external_id):
        return {"ok": False, "error": "META_PAGE_MISMATCH"}

    acc_id = conn.account_id or _ensure_fanpage_account(db, page_id=page_id, page_name=conn.label or page_id).id
    acc = db.get(Account, acc_id)
    fields = (
        f"id,updated_time,senders,messages.limit({max(1, min(50, int(limit_messages_per_conv)))})"
        "{id,message,from,created_time,attachments{id,mime_type,name,file_url,image_data,video_data}}"
    )
    safe_pages = max(1, min(20, int(max_pages)))
    cutoff_utc: datetime | None = None
    if since_utc is not None:
        cutoff_utc = since_utc.replace(tzinfo=UTC) if since_utc.tzinfo is None else since_utc.astimezone(UTC)

    if only_thread is not None:
        user_id = only_thread.removeprefix(f"meta_msg:{page_id}:")
        if (not user_id.isdecimal() or only_thread != f"meta_msg:{page_id}:{user_id}"
                or user_id == page_id or cutoff_utc is None or client is None):
            raise ValueError("Invalid Meta trial scope")

    all_conv_rows: list[dict[str, Any]] = []
    after_cursor: str | None = None
    last_cursor_used: str | None = None
    partial_read = False
    page_cap = False
    for page_idx in range(safe_pages):
        q_params: dict[str, Any] = {
            "platform": "messenger",
            "fields": fields,
            "limit": max(1, min(50, int(limit_conversations))),
            "access_token": page_token,
        }
        if only_thread is not None:
            q_params["user_id"] = user_id
        if after_cursor:
            q_params["after"] = after_cursor
        res = _graph_get(f"{page_id}/conversations", q_params, client=client)
        if res.get("error"):
            if page_idx == 0:
                return {"ok": False, "error": _explain_meta_error(res)}
            partial_read = True
            break
        if not isinstance(res.get("data"), list) or not all(isinstance(r, dict) for r in res["data"]):
            partial_read = True
            break
        page_rows = res["data"]
        if not page_rows:
            break
        reached_cutoff = False
        for c_row in page_rows:
            if cutoff_utc is not None and c_row.get("updated_time"):
                upd_dt, upd_ok = _parse_meta_created_time_utc(c_row.get("updated_time"))
                if upd_ok and upd_dt < cutoff_utc:
                    reached_cutoff = True
                    continue
            all_conv_rows.append(c_row)
        raw_paging = res.get("paging")
        paging = raw_paging if isinstance(raw_paging, dict) else {}
        raw_cursors = paging.get("cursors")
        cursors = raw_cursors if isinstance(raw_cursors, dict) else {}
        next_after = str(cursors.get("after") or "").strip() if paging.get("next") else ""
        if next_after:
            last_cursor_used = next_after
        if reached_cutoff:
            break
        if not next_after or next_after == after_cursor or page_idx + 1 == safe_pages:
            page_cap = bool(next_after and page_idx + 1 == safe_pages)
            partial_read |= bool(paging.get("next"))
            break
        after_cursor = next_after

    imported = 0
    deduped = 0
    human_takeovers = 0
    reconciled_uncertain = 0
    touched_convs: set[str] = set()
    latest_customer_text_by_conv: dict[str, tuple[str, str | None]] = {}
    for c_row in all_conv_rows:
        if not isinstance(c_row, dict):
            continue
        senders_list = (c_row.get("senders") or {}).get("data") if isinstance(c_row.get("senders"), dict) else []
        customer_psid = ""
        customer_name = ""
        for s_obj in senders_list or []:
            if isinstance(s_obj, dict) and str(s_obj.get("id") or "") != page_id:
                customer_psid = str(s_obj.get("id") or "").strip()
                customer_name = str(s_obj.get("name") or "").strip()
                break
        if not customer_psid:
            continue

        ext_thread = f"meta_msg:{page_id}:{customer_psid}"
        if only_thread is not None and (
            ext_thread != only_thread or any(s.get("id") not in (page_id, user_id) for s in senders_list or [])
        ):
            continue
        bundle = c_row.get("messages") or {}
        raw_msgs = list(bundle.get("data") or []) if isinstance(bundle, dict) else []
        # Follow only Graph cursors, never fetch a URL returned in paging.next.
        if only_thread is None and cutoff_utc is not None and isinstance(bundle, dict):
            cursors_seen: set[str] = set()
            while (bundle.get("paging") or {}).get("next"):
                if raw_msgs and isinstance(raw_msgs[-1], dict):
                    oldest, valid = _parse_meta_created_time_utc(raw_msgs[-1].get("created_time"))
                    if valid and oldest < cutoff_utc:
                        break
                after = str((bundle["paging"].get("cursors") or {}).get("after") or "")
                thread = str(c_row.get("id") or "")
                if (not after or after in cursors_seen or len(cursors_seen) >= safe_pages
                        or not re.fullmatch(r"[A-Za-z0-9_:-]+", thread)):
                    partial_read = True
                    break
                cursors_seen.add(after)
                bundle = _graph_get(f"{thread}/messages", {
                    "access_token": page_token, "after": after, "limit": 50,
                    "fields": "id,message,from,created_time,attachments{id,mime_type,name,file_url,image_data,video_data}",
                }, client=client)
                if bundle.get("error") or not isinstance(bundle.get("data"), list):
                    partial_read = True
                    break
                raw_msgs.extend(bundle["data"])
        prepared_msgs: list[tuple[int, datetime, bool, dict[str, Any]]] = []
        for orig_idx, m_obj in enumerate(reversed(raw_msgs or [])):
            if not isinstance(m_obj, dict):
                partial_read = True
                continue
            parsed_ts, ts_ok = _parse_meta_created_time_utc(m_obj.get("created_time"))
            prepared_msgs.append((orig_idx, parsed_ts, ts_ok, m_obj))
        if only_thread is not None and any(
            not valid or (msg.get("from") or {}).get("id") not in (page_id, user_id)
            for _, _, valid, msg in prepared_msgs
        ):
            continue
        all_ts_valid = all(item[2] for item in prepared_msgs)
        if all_ts_valid and len(prepared_msgs) > 1:
            prepared_msgs.sort(key=lambda item: (item[1], item[0]))

        try:
            conv = page_thread_owner(db, acc_id, ext_thread, [page_remote_id(m.get("id")) for _, _, _, m in prepared_msgs])
        except PageThreadConflict:
            partial_read = True
            continue
        if only_thread is not None and (conv is None or conv.external_thread_id != only_thread or conv.account_id != acc_id):
            continue
        new_thread = conv is None
        if conv is None:
            conv = Conversation(
                id=f"conv_meta_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc_id,
                external_thread_id=ext_thread,
                customer_name=(customer_name or f"Khách Messenger {customer_psid[-6:]}")[:200],
                source_tag=f"src:meta_messenger:{page_id}",
                handoff_state=initial_handoff_state(acc.messenger_mode if acc is not None else None),
                handoff_version=1,
                context_version=1,
                sync_state=SyncState.READY.value,
                created_at=utcnow(),
            )
            db.add(conv)
            db.flush()
        elif customer_name and conv.customer_name and conv.customer_name.startswith("Khách Messenger "):
            conv.customer_name = customer_name[:200]
        record_page_thread(
            db, conv, ext_thread, customer_id=customer_psid, display_name=customer_name or conv.customer_name or customer_psid,
        )

        inflight_started_at: datetime | None = None
        if not new_thread:
            inflight_cutoff = utcnow() - timedelta(seconds=120)
            inflight_starts = [
                started_dt
                for s_at, c_at in db.query(Task.sending_started_at, Task.created_at)
                .filter(
                    Task.conversation_id == conv.id,
                    Task.account_id == conv.account_id,
                    Task.type == TaskType.MESSENGER_SEND.value,
                    Task.status == TaskStatus.SENDING.value,
                )
                .all()
                for started_dt in (_as_utc_dt(s_at) or _as_utc_dt(c_at),)
                if started_dt is not None and started_dt >= inflight_cutoff
            ]
            if inflight_starts:
                inflight_started_at = min(inflight_starts)

        for _orig_idx, msg_ts, ts_ok, m_obj in prepared_msgs:
            if cutoff_utc is not None and ts_ok and msg_ts < cutoff_utc:
                continue
            mid = page_remote_id(m_obj.get("id"))
            raw_caption = str(m_obj.get("message") or "").strip()
            norm_atts = _normalize_graph_message_attachments(m_obj)
            text, has_text_caption, _has_attachments = _format_meta_message_content(
                {
                    "text": raw_caption,
                    "attachments": norm_atts,
                    "sticker_id": m_obj.get("sticker_id"),
                }
            )
            if not mid or len(mid) > 128 or not text:
                continue
            from_id = str((m_obj.get("from") or {}).get("id") or "").strip() if isinstance(m_obj.get("from"), dict) else ""
            is_self = from_id == page_id
            reconciled_task_id: str | None = None

            if is_self:
                rec = reconcile_fanpage_uncertain_task_from_echo(
                    db,
                    conv=conv,
                    page_id=page_id,
                    provider_msg_id=mid,
                    source="meta_poll_echo",
                    is_outbound_echo=True,
                    echo_page_id=from_id or page_id,
                    echo_thread_id=ext_thread,
                    echo_timestamp_utc=msg_ts if ts_ok else None,
                )
                if rec.get("resolved"):
                    reconciled_task_id = str(rec.get("task_id") or "") or None
                    reconciled_uncertain += 1
                    touched_convs.add(conv.id)
            exists = db.query(Message).filter_by(
                channel_type=conv.channel_type, account_id=conv.account_id, external_msg_id=mid,
            ).first()
            if is_self and exists is None:
                exists = find_page_echo(db, conv, mid)
                if exists and exists.external_msg_id.startswith(("m_hum_ui_", "m_desk_", "m_ai_", "meta_out_")):
                    exists.external_msg_id = mid
            if exists is None and not is_self and not claim_page_inbound(db, page_id, mid, conv.id):
                deduped += 1
                latest_customer_text_by_conv.pop(conv.id, None)
                continue
            if is_self and exists is None and not reconciled_task_id and inflight_started_at is not None:
                msg_utc = _as_utc_dt(msg_ts) if ts_ok else None
                if msg_utc is None or msg_utc >= inflight_started_at - timedelta(seconds=_STALE_ECHO_SKEW_SECONDS):
                    partial_read = True
                    latest_customer_text_by_conv.pop(conv.id, None)
                    continue
            if is_self and exists is None:
                if not reconciled_task_id:
                    if _apply_external_meta_takeover(db, conv, source_reason="external Meta polling takeover"):
                        human_takeovers += 1
                latest_customer_text_by_conv.pop(conv.id, None)

            if exists is None:
                reconciled_task = db.get(Task, reconciled_task_id) if (is_self and reconciled_task_id) else None
                stored_origin = (
                    SenderOrigin.CUSTOMER.value
                    if not is_self
                    else (
                        SenderOrigin.AI.value
                        if reconciled_task is not None and reconciled_task.origin == TaskOrigin.AI.value
                        else SenderOrigin.HUMAN_CHATWOOT.value
                    )
                )
                stored_message = Message(
                    id=f"msg_meta_{time.time_ns()}_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=ChannelType.FANPAGE.value,
                    account_id=conv.account_id,
                    external_msg_id=mid,
                    sender_origin=stored_origin,
                    content_text=text,
                    created_at=msg_ts,
                )
                db.add(stored_message)
                store_page_content(
                    db, stored_message, m_obj, conn=conn, thread=ext_thread, mid=mid, caption=raw_caption,
                    sender_id=from_id, sender_name=customer_name if not is_self else "",
                    historical=not ts_ok or is_meta_event_late(msg_ts.timestamp() * 1000),
                )
                conv.context_version = (conv.context_version or 1) + 1
                db.flush()
                from app.core.desk_sync import record_desk_sync_event

                record_desk_sync_event(
                    db,
                    event_type="message.created",
                    conversation_id=conv.id,
                    account_id=conv.account_id,
                    entity_id=stored_message.id,
                    source="meta_poll",
                    payload={
                        "message_id": stored_message.id,
                        "external_msg_id": stored_message.external_msg_id,
                        "sender_origin": stored_message.sender_origin,
                        "content_text": stored_message.content_text,
                        "context_version": conv.context_version,
                    },
                    commit=False,
                    defer_broadcast=True,
                )
                imported += 1
                touched_convs.add(conv.id)
                if not is_self:
                    unread_mp = mark_conversation_unread(db, conv.id, increment=True, commit=False)
                    record_desk_sync_event(
                        db,
                        event_type="read_watermark.updated",
                        conversation_id=conv.id,
                        account_id=conv.account_id,
                        entity_id=conv.id,
                        source="meta_poll",
                        payload={
                            "conversation_id": conv.id,
                            "is_unread": bool(unread_mp.get("is_unread", True)),
                            "unread_count": int(unread_mp.get("unread_count") or 1),
                            "unread_version": unread_mp.get("unread_version"),
                        },
                        commit=False,
                        defer_broadcast=True,
                    )
                    if not has_text_caption or not ts_ok or is_meta_event_late(msg_ts.timestamp() * 1000):
                        # Older messages and files without captions supersede preceding text.
                        latest_customer_text_by_conv.pop(conv.id, None)
                    elif has_text_caption:
                        latest_customer_text_by_conv[conv.id] = (text, mid)
                    if has_text_caption:
                        capture_customer_phones_from_text(
                            db,
                            text=raw_caption,
                            conversation_id=conv.id,
                            channel_type=ChannelType.FANPAGE.value,
                            customer_name=conv.customer_name or "",
                            source_label=f"Meta Page {conn.label}",
                            account_id=conv.account_id,
                            commit=False,
                        )
            else:
                deduped += 1
                # A known newer message also supersedes a newly imported older message with identical text.
                latest_customer_text_by_conv.pop(conv.id, None)

        if new_thread and conv.id not in touched_convs:
            # No message belonged to this newly flushed shell (e.g. Pancake won the claim).
            db.delete(conv)
            db.flush()
        if not all_ts_valid:
            latest_customer_text_by_conv.pop(conv.id, None)

    if only_thread is None:
        for cid in touched_convs:
            refresh_customer_profile(db, conversation_id=cid, on_sync=True)
        if not partial_read:
            conn.last_synced_at = datetime.now(UTC)
    db.commit()

    queued = None
    for cid, (cust_txt, ext_mid) in latest_customer_text_by_conv.items():
        try:
            # A trial attaches its recipient and expiry guards before making the task visible.
            result = trigger_ai_for_inbound_conversation(
                db,
                conversation_id=cid,
                customer_text=cust_txt,
                event_id=ext_mid,
                commit=only_thread is None,
                trial=only_thread is not None,
            )
            if only_thread is not None and result.get("action") == "AI_AUTO_TASK_QUEUED":
                queued = result["task_id"]
            elif only_thread is not None:
                db.commit()
        except Exception:
            if only_thread is not None:
                raise
            db.rollback()

    if client is None and settings.chatwoot_api_access_token.strip():
        from app.transport.chatwoot import sync_single_conversation_to_chatwoot

        for cid in touched_convs:
            c_obj = db.get(Conversation, cid)
            if c_obj is not None:
                try:
                    sync_single_conversation_to_chatwoot(db, c_obj)
                except Exception:
                    pass

    if reconciled_uncertain > 0 and imported == 0:
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(source="meta_poll", imported=0)

    return {
        "ok": True,
        "connection_id": conn.id,
        "page_id": page_id,
        "imported_messages": imported,
        "deduped_messages": deduped,
        "reconciled_uncertain": reconciled_uncertain,
        "partial_read": partial_read,
        "page_cap": page_cap,
        "human_takeovers": human_takeovers,
        **({"task_id": queued} if only_thread is not None else {}),
        "conversations_updated": len(touched_convs),
        "last_cursor": last_cursor_used,
    }


def audit_meta_page_missed_messages(
    db: Session,
    *,
    connection_id: str | None = None,
    backfill: bool = False,
    limit: int = 15,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Compare Meta Page Messenger inbox against local DB (Javis OS 0.711.0 #2229).
    Detects missed customer messages and, when `backfill=True`, imports them safely
    into Inbox WITHOUT triggering AI auto-replies on old messages.
    """
    from app.autosale.inbox_pro import mark_conversation_unread

    conn, creds, err = _resolve_meta_page_conn(db, connection_id)
    if err or conn is None:
        return {"ok": False, "error": err}
    page_id = str(creds.get("page_id") or conn.external_id or "")
    if not page_id or ":" in page_id or (conn.external_id and page_id != conn.external_id):
        return {"ok": False, "error": "META_PAGE_MISMATCH"}
    page_token = str(creds.get("page_token") or "")
    acc_id = conn.account_id or _ensure_fanpage_account(db, page_id=page_id, page_name=conn.label or page_id).id
    acc = db.get(Account, acc_id)

    res = _graph_get(
        f"{page_id}/conversations",
        {
            "fields": "id,updated_time,participants,messages.limit(20){id,created_time,from,message,attachments,sticker_id}",
            "limit": max(1, min(30, int(limit))),
            "access_token": page_token,
        },
        client=client,
    )
    if res.get("error"):
        return {"ok": False, "error": _explain_meta_error(res)}

    raw_rows = res.get("data")
    rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
    missed: list[dict[str, Any]] = []
    imported = 0

    for c_row in rows:
        if not isinstance(c_row, dict):
            continue
        participants = (c_row.get("participants") or {}).get("data") if isinstance(c_row.get("participants"), dict) else []
        customer_psid = ""
        customer_name = ""
        for p in participants or []:
            if isinstance(p, dict) and str(p.get("id") or "") != page_id:
                customer_psid = str(p.get("id") or "").strip()
                customer_name = str(p.get("name") or "").strip()
                break
        if not customer_psid:
            continue

        ext_thread = f"meta_msg:{page_id}:{customer_psid}"
        raw_msgs = (c_row.get("messages") or {}).get("data") if isinstance(c_row.get("messages"), dict) else []
        mids = [page_remote_id(m.get("id")) for m in raw_msgs or [] if isinstance(m, dict)]
        try:
            conv = page_thread_owner(db, acc_id, ext_thread, mids)
        except PageThreadConflict:
            continue
        if conv and backfill:
            record_page_thread(db, conv, ext_thread, customer_id=customer_psid, display_name=customer_name or customer_psid)
        for m_obj in reversed(raw_msgs or []):
            if not isinstance(m_obj, dict):
                continue
            mid = page_remote_id(m_obj.get("id"))
            from_id = str((m_obj.get("from") or {}).get("id") or "").strip() if isinstance(m_obj.get("from"), dict) else ""
            if not mid or len(mid) > 128 or from_id == page_id:
                continue
            if db.get(PageInboundReceipt, _page_event_key(page_id, mid)) or db.query(Message).filter_by(
                channel_type=ChannelType.FANPAGE.value, account_id=conv.account_id if conv else acc_id, external_msg_id=mid,
            ).first():
                continue

            raw_caption = str(m_obj.get("message") or "").strip()
            norm_atts = _normalize_graph_message_attachments(m_obj)
            text, _ht, _ha = _format_meta_message_content(
                {"text": raw_caption, "attachments": norm_atts, "sticker_id": m_obj.get("sticker_id")}
            )
            if not text:
                continue
            msg_ts, _ok_ts = _parse_meta_created_time_utc(m_obj.get("created_time"))
            missed.append(
                {
                    "mid": mid,
                    "customer_psid": customer_psid,
                    "customer_name": customer_name or f"Khách Messenger {customer_psid[-6:]}",
                    "preview": text[:120],
                    "created_time": msg_ts.isoformat(),
                }
            )
            if backfill:
                new_thread = conv is None
                if conv is None:
                    conv = Conversation(
                        id=f"conv_meta_{uuid.uuid4().hex[:10]}",
                        channel_type=ChannelType.FANPAGE.value,
                        account_id=acc_id,
                        external_thread_id=ext_thread,
                        customer_name=(customer_name or f"Khách Messenger {customer_psid[-6:]}")[:200],
                        source_tag=f"src:meta_reconcile:{page_id}",
                        handoff_state=initial_handoff_state(acc.messenger_mode if acc is not None else None),
                        handoff_version=1,
                        context_version=1,
                        sync_state=SyncState.READY.value,
                        created_at=utcnow(),
                    )
                    db.add(conv)
                    db.flush()
                    record_page_thread(
                        db, conv, ext_thread, customer_id=customer_psid, display_name=customer_name or customer_psid,
                    )
                if not claim_page_inbound(db, page_id, mid, conv.id):
                    if new_thread:
                        db.delete(conv)
                        db.flush()
                        conv = None
                    continue
                stored = Message(
                    id=f"msg_meta_{uuid.uuid4().hex[:10]}", conversation_id=conv.id,
                    channel_type=conv.channel_type, account_id=conv.account_id, external_msg_id=mid,
                    sender_origin=SenderOrigin.CUSTOMER.value, content_text=text, created_at=msg_ts,
                )
                db.add(stored)
                store_page_content(
                    db, stored, m_obj, conn=conn, thread=ext_thread, mid=mid, caption=raw_caption,
                    sender_id=from_id, sender_name=customer_name, historical=True,
                )
                conv.context_version = (conv.context_version or 1) + 1
                mark_conversation_unread(db, conv.id, increment=True, commit=False)
                imported += 1

    if backfill:
        db.commit()
    return {
        "ok": True,
        "connection_id": conn.id,
        "page_id": page_id,
        "missed_count": len(missed),
        "backfilled_count": imported,
        "missed": missed[:30],
    }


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

_UNSAFE_URL_CHARS_RE = re.compile(r"[\s<>\"'`()\[\]\\]")
_LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_LOCAL_HOST_EXACT = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_ATTACHMENT_TYPE_LABELS: dict[str, str] = {
    "video": "Video đính kèm",
    "audio": "Âm thanh đính kèm",
    "file": "Tệp đính kèm",
}


def sanitize_safe_https_attachment_url(raw_url: str | None) -> str | None:
    """Validate that an attachment URL is public HTTPS without private/local targets or unsafe characters."""
    candidate = str(raw_url or "").strip()
    if not candidate or len(candidate) > 2048 or _UNSAFE_URL_CHARS_RE.search(candidate):
        return None
    try:
        parsed = urlsplit(candidate)
    except Exception:
        return None
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in _LOCAL_HOST_EXACT or host.endswith(_LOCAL_HOST_SUFFIXES):
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            return None
    else:
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return None
    return candidate


_META_LIKE_STICKERS = frozenset({"369239263222822", "369239343222814", "369239383222810"})


def extract_meta_referral_and_story_note(event: dict[str, Any]) -> str:
    """
    Ported from Javis OS `messenger_bot.referral_note` & `reply_to.story`:
    Extract Click-to-Messenger Ad title, `m.me?ref=...`, Website Chat Plugin, or Story reply context.
    """
    raw_msg = event.get("message")
    msg_obj: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
    raw_pb = event.get("postback")
    pb_obj: dict[str, Any] = raw_pb if isinstance(raw_pb, dict) else {}
    ref = (
        msg_obj.get("referral")
        or pb_obj.get("referral")
        or event.get("referral")
    )
    notes: list[str] = []
    if isinstance(ref, dict) and ref:
        src = str(ref.get("source") or "").upper()
        raw_ctx = ref.get("ads_context_data")
        ctx: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else {}
        ad_title = str(ctx.get("ad_title") or "").strip()[:120]
        ref_tag = str(ref.get("ref") or "").strip()[:80]
        if src == "ADS" or ref.get("ad_id"):
            detail = f": {ad_title}" if ad_title else ""
            if ref_tag:
                detail += f" (ref {ref_tag})"
            notes.append(f"[Khách nhắn từ quảng cáo{detail}]")
        elif src == "CUSTOMER_CHAT_PLUGIN":
            notes.append(f"[Khách nhắn từ khung chat Website{f' (ref {ref_tag})' if ref_tag else ''}]")
        elif ref_tag:
            notes.append(f"[Khách mở chat qua link m.me: {ref_tag}]")

    raw_reply_to = msg_obj.get("reply_to")
    reply_to: dict[str, Any] = raw_reply_to if isinstance(raw_reply_to, dict) else {}
    raw_story = reply_to.get("story")
    story: dict[str, Any] = raw_story if isinstance(raw_story, dict) else {}
    if story:
        safe_story_url = sanitize_safe_https_attachment_url(story.get("url"))
        notes.append(
            f"[Khách phản hồi Story của Fanpage]({safe_story_url})"
            if safe_story_url
            else "[Khách phản hồi Story của Fanpage]"
        )
    return "\n".join(notes).strip()


def _format_meta_message_content(
    msg_obj: dict[str, Any],
    *,
    cache_live_images: bool = False,
    cached_urls_out: dict[str, str] | None = None,
) -> tuple[str, bool, bool]:
    """Return `(content_text, has_text_caption, has_attachments)` from a Meta Messenger message object."""
    raw_text = str(msg_obj.get("text") or "").strip()
    attachments_raw = msg_obj.get("attachments")
    attachments = attachments_raw if isinstance(attachments_raw, list) else []
    att_lines: list[str] = []
    sticker_top = str(msg_obj.get("sticker_id") or "").strip()
    for att in attachments[:10]:
        if not isinstance(att, dict):
            continue
        att_type = str(att.get("type") or "attachment").strip().lower()
        raw_payload = att.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        att_sticker = str(payload.get("sticker_id") or "").strip()
        if att_sticker:
            att_lines.append(
                "[Khách thả nút Thích 👍]"
                if att_sticker in _META_LIKE_STICKERS
                else "[Sticker từ Messenger]"
            )
            continue
        safe_url = sanitize_safe_https_attachment_url(payload.get("url"))
        if att_type == "image":
            if safe_url:
                final_url = safe_url
                if cache_live_images:
                    from app.autosale.inbox_pro import cache_inbound_remote_image

                    cached_path, _err = cache_inbound_remote_image(safe_url)
                    if is_safe_inbound_media_path(cached_path):
                        assert cached_path is not None
                        final_url = cached_path
                        if cached_urls_out is not None:
                            cached_urls_out[safe_url] = cached_path
                att_lines.append(f"[Ảnh đính kèm: Ảnh Messenger]({final_url})")
            else:
                att_lines.append("[Ảnh đính kèm từ Messenger (URL không hợp lệ hoặc bị ẩn)]")
        elif att_type in _ATTACHMENT_TYPE_LABELS:
            lbl = _ATTACHMENT_TYPE_LABELS[att_type]
            if safe_url:
                att_lines.append(f"[{lbl}]({safe_url})")
            else:
                att_lines.append(f"[{lbl} (chưa hỗ trợ xem trực tiếp)]")
        else:
            att_lines.append(f"[Đính kèm {att_type or 'khác'} (chưa hỗ trợ xem trực tiếp)]")

    if not att_lines and not raw_text and sticker_top:
        att_lines.append(
            "[Khách thả nút Thích 👍]"
            if sticker_top in _META_LIKE_STICKERS
            else "[Sticker từ Messenger (chưa hỗ trợ xem trực tiếp)]"
        )

    parts = ([raw_text] if raw_text else []) + att_lines
    return "\n".join(parts).strip(), bool(raw_text), bool(att_lines)


def ingest_meta_webhook_payload(
    db: Session,
    payload: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Ingest Meta Page webhook events (Messenger messages, echoes, and Fanpage comments) directly
    into CitiLap `Conversation` + `Message` + `CustomerProfile` + Phone Shield (A1) & Customer 360 (A2).
    """
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.inbox_pro import (
        mark_conversation_unread,
        trigger_ai_for_inbound_conversation,
    )
    from app.core.models import AuditLog

    ingested_messages = 0
    ingested_comments = 0
    human_takeovers = 0
    hidden_phone_comments = 0
    reconciled_uncertain = 0
    touched_conv_ids: set[str] = set()
    latest_webhook_customer_text: dict[str, tuple[str, str | None]] = {}

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        page_id = page_remote_id(entry.get("id"))
        if not page_id or ":" in page_id:
            continue
        conn = (
            db.query(ExternalConnection)
            .filter(ExternalConnection.connector_type == "meta_page", ExternalConnection.external_id == page_id)
            .first()
        )
        if conn is None or not conn.enabled:
            continue
        acc_id = conn.account_id or _ensure_fanpage_account(db, page_id=page_id, page_name=conn.label or page_id).id
        acc = db.get(Account, acc_id)

        # 1. Messenger private messages & echoes
        for event in entry.get("messaging") or []:
            if not isinstance(event, dict):
                continue
            msg_obj = event.get("message")
            if not isinstance(msg_obj, dict):
                continue
            should_cache_img = client is None and settings.ai_provider_mode != "heuristic_fallback"
            cached_img_urls: dict[str, str] = {}
            text, has_text_caption, has_attachments = _format_meta_message_content(
                msg_obj,
                cache_live_images=should_cache_img,
                cached_urls_out=cached_img_urls,
            )
            ref_note = extract_meta_referral_and_story_note(event)
            if ref_note and not bool(msg_obj.get("is_echo")):
                text = f"{ref_note}\n{text}".strip() if text else ref_note
            raw_caption = str(msg_obj.get("text") or "").strip()
            mid = page_remote_id(msg_obj.get("mid"))
            if not mid or len(mid) > 128 or not text:
                continue
            is_echo = bool(msg_obj.get("is_echo"))
            sender_id = str((event.get("sender") or {}).get("id") or "").strip()
            recip_id = str((event.get("recipient") or {}).get("id") or "").strip()
            customer_psid = recip_id if is_echo else sender_id
            event_page = sender_id if is_echo else recip_id
            if not customer_psid or customer_psid == page_id or (event_page and event_page != page_id):
                continue

            ext_thread = f"meta_msg:{page_id}:{customer_psid}"
            try:
                conv = page_thread_owner(db, acc_id, ext_thread, [mid])
            except PageThreadConflict:
                continue
            new_thread = conv is None
            if conv is None:
                conv = Conversation(
                    id=f"conv_meta_{uuid.uuid4().hex[:10]}",
                    channel_type=ChannelType.FANPAGE.value,
                    account_id=acc_id,
                    external_thread_id=ext_thread,
                    customer_name=f"Khách Messenger {customer_psid[-6:]}",
                    source_tag=f"src:meta_messenger:{page_id}",
                    handoff_state=initial_handoff_state(acc.messenger_mode if acc is not None else None, is_echo=is_echo),
                    handoff_version=1,
                    context_version=1,
                    sync_state=SyncState.READY.value,
                    created_at=utcnow(),
                )
                db.add(conv)
                db.flush()
            record_page_thread(
                db, conv, ext_thread, customer_id=customer_psid, display_name=conv.customer_name or customer_psid,
            )
            reconciled_task_id: str | None = None
            if is_echo:
                echo_ts_utc: datetime | None = None
                raw_ts = event.get("timestamp")
                if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                    try:
                        echo_ts_utc = datetime.fromtimestamp(float(raw_ts) / 1000.0, tz=UTC)
                    except (OverflowError, OSError, ValueError):
                        echo_ts_utc = None
                rec = reconcile_fanpage_uncertain_task_from_echo(
                    db,
                    conv=conv,
                    page_id=page_id,
                    provider_msg_id=mid,
                    source="meta_webhook_echo",
                    is_outbound_echo=True,
                    echo_metadata=msg_obj.get("metadata"),
                    echo_page_id=event_page or page_id,
                    echo_thread_id=ext_thread,
                    echo_timestamp_utc=echo_ts_utc,
                )
                if rec.get("resolved"):
                    reconciled_task_id = str(rec.get("task_id") or "") or None
                    reconciled_uncertain += 1
                    touched_conv_ids.add(conv.id)
            exists = db.query(Message).filter_by(
                channel_type=conv.channel_type, account_id=conv.account_id, external_msg_id=mid,
            ).first()
            if is_echo and exists is None:
                exists = find_page_echo(db, conv, mid)
                if exists and exists.external_msg_id.startswith(("m_hum_ui_", "m_desk_", "m_ai_", "meta_out_")):
                    exists.external_msg_id = mid
            if exists is not None:
                latest_webhook_customer_text.pop(conv.id, None)
                if new_thread:
                    db.delete(conv)
                    db.flush()
                continue
            if is_echo and not reconciled_task_id and _is_own_meta_task_echo(
                db, conv, msg_obj.get("metadata"), provider_msg_id=mid
            ):
                latest_webhook_customer_text.pop(conv.id, None)
                if new_thread:
                    db.delete(conv)
                    db.flush()
                continue
            if not is_echo and not claim_page_inbound(db, page_id, mid, conv.id):
                latest_webhook_customer_text.pop(conv.id, None)
                if new_thread:
                    db.delete(conv)
                    db.flush()
                continue
            if is_echo:
                if not reconciled_task_id:
                    if _apply_external_meta_takeover(db, conv, source_reason="external Meta echo takeover"):
                        human_takeovers += 1
                latest_webhook_customer_text.pop(conv.id, None)

            if exists is None:
                reconciled_task = db.get(Task, reconciled_task_id) if (is_echo and reconciled_task_id) else None
                stored_origin = (
                    SenderOrigin.CUSTOMER.value
                    if not is_echo
                    else (
                        SenderOrigin.AI.value
                        if reconciled_task is not None and reconciled_task.origin == TaskOrigin.AI.value
                        else SenderOrigin.HUMAN_CHATWOOT.value
                    )
                )
                stored_message = Message(
                    id=f"msg_meta_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=ChannelType.FANPAGE.value,
                    account_id=conv.account_id,
                    external_msg_id=mid,
                    sender_origin=stored_origin,
                    content_text=text,
                    created_at=utcnow(),
                )
                db.add(stored_message)
                raw_for_store = msg_obj
                if cached_img_urls and isinstance(msg_obj.get("attachments"), list):
                    patched_atts: list[Any] = []
                    for att in msg_obj["attachments"]:
                        if (
                            isinstance(att, dict)
                            and str(att.get("type") or "").strip().lower() == "image"
                            and isinstance(att.get("payload"), dict)
                        ):
                            safe_u = sanitize_safe_https_attachment_url(att["payload"].get("url"))
                            mapped = cached_img_urls.get(safe_u) if safe_u else None
                            if mapped:
                                att = {**att, "payload": {**att["payload"], "url": mapped}}
                        patched_atts.append(att)
                    raw_for_store = {**msg_obj, "attachments": patched_atts}
                store_page_content(
                    db, stored_message, raw_for_store, conn=conn, thread=ext_thread, mid=mid, caption=raw_caption,
                    sender_id=sender_id, sender_name="", historical=is_meta_event_late(event.get("timestamp")),
                )
                conv.context_version = (conv.context_version or 1) + 1
                db.flush()
                from app.core.desk_sync import record_desk_sync_event

                record_desk_sync_event(
                    db,
                    event_type="message.created",
                    conversation_id=conv.id,
                    account_id=conv.account_id,
                    entity_id=stored_message.id,
                    source="meta_webhook",
                    payload={
                        "message_id": stored_message.id,
                        "external_msg_id": stored_message.external_msg_id,
                        "sender_origin": stored_message.sender_origin,
                        "content_text": stored_message.content_text,
                        "context_version": conv.context_version,
                    },
                    commit=False,
                    defer_broadcast=True,
                )
                ingested_messages += 1
                touched_conv_ids.add(conv.id)
                if not is_echo:
                    unread_wh = mark_conversation_unread(db, conv.id, increment=True, commit=False)
                    record_desk_sync_event(
                        db,
                        event_type="read_watermark.updated",
                        conversation_id=conv.id,
                        account_id=conv.account_id,
                        entity_id=conv.id,
                        source="meta_webhook",
                        payload={
                            "conversation_id": conv.id,
                            "is_unread": bool(unread_wh.get("is_unread", True)),
                            "unread_count": int(unread_wh.get("unread_count") or 1),
                            "unread_version": unread_wh.get("unread_version"),
                        },
                        commit=False,
                        defer_broadcast=True,
                    )
                    # Require a dated event before considering new captions on media.
                    is_late_delivery = is_meta_event_late(event.get("timestamp"))
                    stamp = event.get("timestamp")
                    dated = isinstance(stamp, (int, float)) and 0 < stamp <= (time.time() - META_CLOCK.offset() + 60) * 1000
                    if has_text_caption and (not has_attachments or dated) and not is_late_delivery:
                        latest_webhook_customer_text[conv.id] = (text, mid)
                    else:
                        latest_webhook_customer_text.pop(conv.id, None)
                    if has_text_caption:
                        capture_customer_phones_from_text(
                            db,
                            text=raw_caption,
                            conversation_id=conv.id,
                            channel_type=ChannelType.FANPAGE.value,
                            customer_name=conv.customer_name or "",
                            source_label=f"Messenger Page {page_id}",
                            account_id=conv.account_id,
                        )
                refresh_customer_profile(db, conversation_id=conv.id, on_sync=True)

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
                        handoff_state=(
                            HandoffState.HUMAN_ACTIVE.value
                            if conn.comment_mode == "inbox_only"
                            else initial_handoff_state(acc.messenger_mode if acc is not None else None)
                        ),
                        handoff_version=1,
                        context_version=1,
                        sync_state=SyncState.READY.value,
                        created_at=utcnow(),
                    )
                    db.add(conv)
                    db.flush()
                upsert_conversation_context(
                    db,
                    conversation_id=conv.id,
                    peer_kind="COMMENT",
                    thread_type="comment",
                    native_thread_id=parent_key,
                    display_name=author_name,
                    provider="meta",
                    evidence={"page_id": page_id, "post_id": post_id, "author_id": author_id},
                )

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
                    stored_message = Message(
                        id=f"msg_cmt_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=ChannelType.FANPAGE.value,
                        account_id=acc_id,
                        external_msg_id=cmt_id,
                        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if is_page_self else SenderOrigin.CUSTOMER.value,
                        content_text=cmt_text,
                        created_at=utcnow(),
                    )
                    db.add(stored_message)
                    store_page_content(
                        db, stored_message, val, conn=conn, thread=ext_thread, mid=cmt_id, caption=cmt_text,
                        sender_id=author_id, sender_name=author_name, historical=False,
                    )
                    conv.context_version = (conv.context_version or 1) + 1
                    db.flush()
                    from app.core.desk_sync import record_desk_sync_event

                    record_desk_sync_event(
                        db,
                        event_type="message.created",
                        conversation_id=conv.id,
                        account_id=acc_id,
                        entity_id=stored_message.id,
                        source="meta_webhook_comment",
                        payload={
                            "message_id": stored_message.id,
                            "external_msg_id": stored_message.external_msg_id,
                            "sender_origin": stored_message.sender_origin,
                            "content_text": stored_message.content_text,
                            "context_version": conv.context_version,
                        },
                        commit=False,
                        defer_broadcast=True,
                    )
                    ingested_comments += 1
                    touched_conv_ids.add(conv.id)
                    if not is_page_self:
                        found_phones = capture_customer_phones_from_text(
                            db,
                            text=cmt_text,
                            conversation_id=conv.id,
                            channel_type=ChannelType.FANPAGE.value,
                            customer_name=author_name,
                            source_label=f"Bình luận Fanpage {post_id[:24]}",
                            account_id=acc_id,
                        )
                        # A1: Auto-hide Fanpage comment containing customer phone to prevent competitor scraping!
                        if found_phones and _guard_meta_write(db, conn) is None:
                            creds_cmt = decrypt_credentials_dict(conn.credentials_encrypted)
                            ptok = str(creds_cmt.get("page_token") or "").strip()
                            if ptok:
                                hide_res = _graph_post(
                                    cmt_id,
                                    {"is_hidden": "true", "access_token": ptok},
                                    client=client,
                                )
                                did_hide = not bool(hide_res.get("error"))
                                if did_hide:
                                    hidden_phone_comments += 1
                                db.add(
                                    AuditLog(
                                        actor="phone_shield",
                                        account_id=acc_id,
                                        action="FANPAGE_COMMENT_PHONE_SHIELD",
                                        result="HIDDEN" if did_hide else "ATTEMPTED",
                                        details_json=json.dumps(
                                            {
                                                "comment_id": cmt_id,
                                                "conversation_id": conv.id,
                                                "phones_count": len(found_phones),
                                            },
                                            ensure_ascii=False,
                                        ),
                                        created_at=utcnow(),
                                    )
                                )

        conn.last_synced_at = datetime.now(UTC)

    db.commit()

    for cid, (cust_txt, ext_mid) in latest_webhook_customer_text.items():
        try:
            trigger_ai_for_inbound_conversation(
                db, conversation_id=cid, customer_text=cust_txt, event_id=ext_mid, commit=True
            )
        except Exception:
            db.rollback()

    if client is None and touched_conv_ids and settings.chatwoot_api_access_token.strip():
        from app.transport.chatwoot import sync_single_conversation_to_chatwoot

        for cid in touched_conv_ids:
            c_obj = db.get(Conversation, cid)
            if c_obj is not None:
                try:
                    sync_single_conversation_to_chatwoot(db, c_obj)
                except Exception:
                    pass
    if reconciled_uncertain > 0 and ingested_messages == 0 and ingested_comments == 0:
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(
            source="meta_webhook",
            imported=0,
        )
    return {
        "ok": True,
        "ingested_messages": ingested_messages,
        "ingested_comments": ingested_comments,
        "human_takeovers": human_takeovers,
        "hidden_phone_comments": hidden_phone_comments,
        "reconciled_uncertain": reconciled_uncertain,
    }
