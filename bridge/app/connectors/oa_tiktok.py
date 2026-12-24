"""Zalo OA v4 (PKCE OAuth 2.0) & TikTok Business Messaging v2 OAuth + Webhook Connectors.

Option C (Hybrid 1-click Connectors Hub):
- Zalo OA: 1-click OAuth via `oauth.zaloapp.com/v4/oa/permission` -> `oauth.zaloapp.com/v4/oa/access_token`
  + realtime webhook ingestion (`user_send_text`, `user_send_image`, etc.) into CitiLap Inbox.
- TikTok Business Messaging: 1-click OAuth via `www.tiktok.com/v2/auth/authorize/`
  -> `open.tiktokapis.com/v2/oauth/token/` + realtime DM webhook ingestion into CitiLap Inbox.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors.meta_graph import sanitize_safe_https_attachment_url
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
from app.core.realtime_bus import publish_inbox_event

_STATE_TTL_SECONDS = 600
_oauth_lock = threading.Lock()
_oa_tiktok_states: dict[str, dict[str, Any]] = {}


def _sweep_expired_states() -> None:
    now = time.time()
    with _oauth_lock:
        expired = [k for k, v in _oa_tiktok_states.items() if now - float(v.get("ts") or 0) > _STATE_TTL_SECONDS]
        for k in expired:
            _oa_tiktok_states.pop(k, None)


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)[:64]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _ensure_channel_account(db: Session, *, acc_id: str, name: str, channel_type: str) -> Account:
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=name[:120],
            persona_id="sale_1",
            channel_type=channel_type,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
            created_at=utcnow(),
        )
        db.add(acc)
        db.flush()
    else:
        acc.name = name[:120]
    return acc


def _upsert_external_connection(
    db: Session,
    *,
    connector_type: str,
    external_id: str,
    label: str,
    account_id: str,
    creds: dict[str, Any],
    meta: dict[str, Any],
) -> ExternalConnection:
    now = utcnow()
    existing = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == connector_type,
            ExternalConnection.external_id == external_id,
        )
        .first()
    )
    if existing is None:
        row = ExternalConnection(
            id=f"conn_{connector_type}_{uuid.uuid4().hex[:8]}"[:32],
            connector_type=connector_type,
            label=label[:120],
            external_id=external_id[:128],
            account_id=account_id,
            perm_level="safe",
            comment_mode="off",
            enabled=True,
            status="CONNECTED",
            home_dir="",
            credentials_encrypted=encrypt_credentials_dict(creds),
            meta_json=json.dumps(meta, ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        return row
    existing.label = label[:120]
    existing.account_id = account_id
    existing.enabled = True
    existing.status = "CONNECTED"
    existing.credentials_encrypted = encrypt_credentials_dict(creds)
    existing.meta_json = json.dumps(meta, ensure_ascii=False)
    existing.updated_at = now
    db.flush()
    return existing


# ==================== Zalo OA OAuth 2.0 (v4) & Webhook ====================


def start_zalo_oa_oauth(
    *,
    app_id: str = "",
    app_secret: str = "",
    redirect_uri: str,
) -> dict[str, Any]:
    """Build 1-click Zalo OA v4 OAuth authorization URL with PKCE S256."""
    _sweep_expired_states()
    aid = (app_id or settings.zalo_oa_app_id or "").strip()
    asec = (app_secret or settings.zalo_oa_app_secret or "").strip()
    if not aid or not asec:
        return {
            "ok": False,
            "error": "Thiếu Zalo OA App ID / Secret Key. Hãy điền trực tiếp hoặc cấu hình ZALO_OA_APP_ID và ZALO_OA_APP_SECRET trong .env.",
        }
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    with _oauth_lock:
        _oa_tiktok_states[state] = {
            "provider": "zalo_oa",
            "app_id": aid,
            "app_secret": asec,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "ts": time.time(),
        }
    qs = urlencode(
        {
            "app_id": aid,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "state": state,
        }
    )
    return {"ok": True, "state": state, "url": f"https://oauth.zaloapp.com/v4/oa/permission?{qs}"}


def handle_zalo_oa_oauth_callback(
    db: Session,
    *,
    state: str,
    code: str = "",
    oa_id: str = "",
    error: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange Zalo OA OAuth code -> access/refresh token, persist encrypted `ExternalConnection`."""
    _sweep_expired_states()
    st_key = (state or "").strip()
    with _oauth_lock:
        sess = _oa_tiktok_states.pop(st_key, None) if st_key else None
    if not sess or sess.get("provider") != "zalo_oa":
        return {"ok": False, "error": "Phiên OAuth Zalo OA không tồn tại hoặc đã hết hạn."}
    if error:
        return {"ok": False, "error": f"Zalo OA từ chối cấp quyền: {error}"}
    if not code.strip():
        return {"ok": False, "error": "Thiếu authorization code từ Zalo OA."}

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(
            "https://oauth.zaloapp.com/v4/oa/access_token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "secret_key": str(sess["app_secret"]),
            },
            data={
                "code": code.strip(),
                "app_id": str(sess["app_id"]),
                "grant_type": "authorization_code",
                "code_verifier": str(sess["code_verifier"]),
            },
        )
        tok_data = resp.json() if resp.content else {}
    except Exception as exc:
        return {"ok": False, "error": f"Lỗi đổi token Zalo OA: {exc}"}
    finally:
        if owns_client:
            http.close()

    access_token = str((tok_data or {}).get("access_token") or "").strip()
    if not access_token:
        err_msg = str((tok_data or {}).get("error_description") or (tok_data or {}).get("error_name") or "Zalo OA không trả access_token")
        return {"ok": False, "error": err_msg[:240]}

    resolved_oa_id = (oa_id or str((tok_data or {}).get("oa_id") or "")).strip() or f"oa_{uuid.uuid4().hex[:8]}"
    label = f"Zalo OA {resolved_oa_id}"
    # Best-effort OA profile lookup (non-fatal)
    if client is not None or settings.ai_provider_mode != "heuristic_fallback":
        owns2 = client is None
        h2 = client or httpx.Client(timeout=10.0)
        try:
            info_res = h2.get("https://openapi.zalo.me/v2.0/oa/getoa", headers={"access_token": access_token})
            if info_res.status_code == 200:
                info_json = info_res.json()
                data_obj = info_json.get("data") if isinstance(info_json, dict) else None
                if isinstance(data_obj, dict):
                    if data_obj.get("oa_id"):
                        resolved_oa_id = str(data_obj["oa_id"]).strip()
                    if data_obj.get("name"):
                        label = str(data_obj["name"]).strip()
        except Exception:
            pass
        finally:
            if owns2:
                h2.close()

    acc = _ensure_channel_account(
        db,
        acc_id=f"acc_zalooa_{resolved_oa_id[:20]}",
        name=label,
        channel_type=ChannelType.ZALO.value,
    )
    conn = _upsert_external_connection(
        db,
        connector_type="zalo_oa",
        external_id=resolved_oa_id,
        label=label,
        account_id=acc.id,
        creds={
            "app_id": sess["app_id"],
            "app_secret": sess["app_secret"],
            "access_token": access_token,
            "refresh_token": str((tok_data or {}).get("refresh_token") or ""),
        },
        meta={"oa_id": resolved_oa_id, "provider": "zalo_oa_v4"},
    )
    db.commit()
    return {"ok": True, "connection_id": conn.id, "account_id": acc.id, "oa_id": resolved_oa_id, "label": label}


def verify_zalo_oa_webhook_signature(raw_body: bytes, signature_header: str | None, secret_key: str) -> bool:
    """
    Verify `X-ZEvent-Signature` (`mac=<hex>`):
    - Official Zalo OA v3/v4 formula: sha256(appId + raw_body_str + timestamp + oaSecretKey)
    - HMAC-SHA256 of raw_body keyed by oaSecretKey
    - Legacy sha256(raw_body + oaSecretKey)
    """
    sig = (signature_header or "").strip()
    if not sig or not secret_key:
        return False
    clean_sig = (sig[4:] if sig.startswith("mac=") else sig).strip().lower()
    candidates: list[str] = [
        hashlib.sha256(raw_body + secret_key.encode("utf-8")).hexdigest().lower(),
        hmac.new(secret_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower(),
    ]
    try:
        raw_str = raw_body.decode("utf-8")
        obj = json.loads(raw_str)
        if isinstance(obj, dict):
            app_id = str(obj.get("app_id") or "")
            ts = str(obj.get("timestamp") or "")
            if app_id or ts:
                official = hashlib.sha256(f"{app_id}{raw_str}{ts}{secret_key}".encode("utf-8")).hexdigest().lower()
                candidates.append(official)
    except Exception:
        pass
    return any(hmac.compare_digest(clean_sig, cand) for cand in candidates)


# ==================== Zalo OA Atomic Token Rotation & 2-Way Send (Javis OS zalo_oa_bot.py) ====================

_ZALO_OA_MSG_LIMIT = 1950
_ZALO_OA_REFRESH_MARGIN_S = 1800
_ZALO_OA_ERROR_HINTS: dict[int, str] = {
    -201: "Tham số gửi tin Zalo OA không hợp lệ.",
    -213: "Người nhận chưa quan tâm (follow) Zalo OA nên OA chưa thể chủ động gửi tin.",
    -216: "Access token Zalo OA đã hết hạn hoặc bị thu hồi.",
    -124: "Access token Zalo OA không hợp lệ.",
    -230: "Đã quá cửa sổ tương tác cho phép của Zalo OA (khách cần nhắn lại hoặc dùng tin ZNS/giao dịch).",
    -32: "Đã vượt giới hạn số lần gọi API Zalo OA.",
}


class ZaloOATokenKeeper:
    """Per-connection lock ensuring single-use Zalo OA v4 refresh tokens are never rotated twice concurrently."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._conn_locks: dict[str, threading.Lock] = {}

    def lock_for(self, conn_id: str) -> threading.Lock:
        with self._guard:
            lk = self._conn_locks.get(conn_id)
            if lk is None:
                lk = threading.Lock()
                self._conn_locks[conn_id] = lk
            return lk


_OA_TOKEN_KEEPER = ZaloOATokenKeeper()


def _explain_zalo_oa_error(data: dict[str, Any], fallback: str = "Zalo OA API error") -> str:
    err_code = data.get("error")
    msg = str(data.get("message") or fallback)
    try:
        code_int = int(err_code) if err_code is not None else None
    except (TypeError, ValueError):
        code_int = None
    if code_int is not None and code_int in _ZALO_OA_ERROR_HINTS:
        return f"{_ZALO_OA_ERROR_HINTS[code_int]} ({code_int}): {msg}"
    return f"Zalo OA ({err_code}): {msg}" if err_code is not None else msg


def _chunk_zalo_oa_text(text: str, limit: int = _ZALO_OA_MSG_LIMIT) -> list[str]:
    clean = str(text or "").strip()
    if not clean:
        return []
    if len(clean) <= limit:
        return [clean]
    chunks: list[str] = []
    rest = clean
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return [c for c in chunks if c]


def _resolve_zalo_oa_conn(
    db: Session,
    *,
    oa_id: str | None = None,
    connection_id: str | None = None,
) -> tuple[ExternalConnection | None, dict[str, Any], str]:
    q = db.query(ExternalConnection).filter(ExternalConnection.connector_type == "zalo_oa")
    conn: ExternalConnection | None = None
    if connection_id:
        conn = q.filter(ExternalConnection.id == connection_id).first()
    elif oa_id:
        conn = q.filter(ExternalConnection.external_id == oa_id).first()
    if conn is None:
        conn = q.filter(ExternalConnection.enabled.is_(True)).order_by(ExternalConnection.created_at.asc()).first()
    if conn is None:
        return None, {}, "Chưa kết nối Zalo OA. Vào trang Kết nối (/connections?tab=zalo) để cấp quyền Zalo OA."
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    if not creds.get("access_token") and not creds.get("refresh_token"):
        return None, {}, "Kết nối Zalo OA thiếu access_token/refresh_token."
    return conn, creds, ""


def _guard_zalo_oa_write(db: Session, conn: ExternalConnection) -> str | None:
    if is_stop_all_enabled(db):
        return "STOP_ALL_ACTIVE"
    if not conn.enabled:
        return "ZALO_OA_CONNECTION_DISABLED"
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return "ACCOUNT_STOPPED_OR_INACTIVE"
    return None


def refresh_zalo_oa_access_token(
    db: Session,
    conn: ExternalConnection,
    *,
    client: httpx.Client | None = None,
) -> tuple[bool, str, str]:
    """
    Atomically rotate Zalo OA v4 single-use refresh_token -> new access_token + refresh_token
    and persist immediately to `ExternalConnection.credentials_encrypted`.
    """
    with _OA_TOKEN_KEEPER.lock_for(conn.id):
        db.refresh(conn)
        creds = decrypt_credentials_dict(conn.credentials_encrypted)
        refresh_tok = str(creds.get("refresh_token") or "").strip()
        app_id = str(creds.get("app_id") or settings.zalo_oa_app_id or "").strip()
        app_secret = str(creds.get("app_secret") or settings.zalo_oa_app_secret or "").strip()
        if not refresh_tok or not app_id or not app_secret:
            return False, str(creds.get("access_token") or ""), "Thiếu refresh_token / app_id / app_secret để làm mới token Zalo OA."

        owns = client is None
        http = client or httpx.Client(timeout=15.0)
        try:
            resp = http.post(
                "https://oauth.zaloapp.com/v4/oa/access_token",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "secret_key": app_secret,
                },
                data={
                    "refresh_token": refresh_tok,
                    "app_id": app_id,
                    "grant_type": "refresh_token",
                },
            )
            data = resp.json() if resp.content else {}
        except Exception as exc:
            return False, str(creds.get("access_token") or ""), f"Lỗi làm mới token Zalo OA: {type(exc).__name__}"
        finally:
            if owns:
                http.close()

        new_access = str((data or {}).get("access_token") or "").strip()
        if not new_access:
            err = str((data or {}).get("error_description") or (data or {}).get("error_name") or "Zalo OA từ chối refresh_token")
            return False, "", err[:240]

        creds["access_token"] = new_access
        new_refresh = str((data or {}).get("refresh_token") or "").strip()
        if new_refresh:
            creds["refresh_token"] = new_refresh
        try:
            expires_in = int((data or {}).get("expires_in") or 90000)
        except (TypeError, ValueError):
            expires_in = 90000
        creds["expires_at"] = int(time.time()) + max(60, expires_in)

        conn.credentials_encrypted = encrypt_credentials_dict(creds)
        conn.updated_at = utcnow()
        db.commit()
        return True, new_access, ""


def _post_zalo_oa_cs(
    db: Session,
    conn: ExternalConnection,
    creds: dict[str, Any],
    msg_payload: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    access_token = str(creds.get("access_token") or "").strip()
    expires_at = creds.get("expires_at")
    if (
        (not access_token or (isinstance(expires_at, (int, float)) and time.time() >= float(expires_at) - _ZALO_OA_REFRESH_MARGIN_S))
        and creds.get("refresh_token")
    ):
        ok_ref, new_tok, _err = refresh_zalo_oa_access_token(db, conn, client=client)
        if ok_ref and new_tok:
            access_token = new_tok

    if not access_token:
        return {"ok": False, "error": "Thiếu access_token Zalo OA."}

    owns = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        for attempt in range(2):
            try:
                resp = http.post(
                    "https://openapi.zalo.me/v3.0/oa/message/cs",
                    headers={"access_token": access_token, "Content-Type": "application/json"},
                    json=msg_payload,
                )
            except Exception as exc:
                return {"ok": False, "uncertain": True, "error": f"ZALO_OA_TRANSPORT_UNCERTAIN:{type(exc).__name__}"}

            try:
                data = resp.json() if resp.content else {}
            except Exception:
                return {"ok": False, "uncertain": resp.status_code >= 500, "error": f"Zalo OA HTTP {resp.status_code}"}

            err_code = data.get("error") if isinstance(data, dict) else None
            if err_code in (0, None) and resp.status_code < 400:
                d_obj = data.get("data") if isinstance(data.get("data"), dict) else {}
                mid = str((d_obj or {}).get("message_id") or data.get("message_id") or f"zoa_out_{uuid.uuid4().hex[:10]}")
                return {"ok": True, "message_id": mid, "result": data}

            if attempt == 0 and err_code in (-216, -124) and creds.get("refresh_token"):
                ok_ref, new_tok, _ = refresh_zalo_oa_access_token(db, conn, client=http)
                if ok_ref and new_tok:
                    access_token = new_tok
                    continue

            return {
                "ok": False,
                "uncertain": resp.status_code >= 500,
                "error": _explain_zalo_oa_error(data if isinstance(data, dict) else {}),
            }
        return {"ok": False, "error": "Zalo OA send failed after token refresh"}
    finally:
        if owns:
            http.close()


def zalo_oa_send_message(
    db: Session,
    *,
    recipient_user_id: str,
    message: str,
    oa_id: str | None = None,
    connection_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a Zalo OA v3 consultation text message (`/v3.0/oa/message/cs`), honoring STOP_ALL & rotating tokens."""
    uid = str(recipient_user_id or "").strip()
    if not uid:
        return {"ok": False, "error": "Thiếu recipient user_id Zalo OA."}
    conn, creds, err = _resolve_zalo_oa_conn(db, oa_id=oa_id, connection_id=connection_id)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_zalo_oa_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}

    chunks = _chunk_zalo_oa_text(message)
    if not chunks:
        return {"ok": False, "error": "Nội dung tin nhắn Zalo OA trống."}

    sent_ids: list[str] = []
    for chunk in chunks:
        res = _post_zalo_oa_cs(
            db,
            conn,
            creds,
            {
                "recipient": {"user_id": uid},
                "message": {"text": chunk},
            },
            client=client,
        )
        if not res.get("ok"):
            return res
        sent_ids.append(str(res["message_id"]))
    return {"ok": True, "connection_id": conn.id, "message_id": sent_ids[0], "message_ids": sent_ids}


def zalo_oa_send_image(
    db: Session,
    *,
    recipient_user_id: str,
    image_url: str,
    caption: str = "",
    oa_id: str | None = None,
    connection_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a public HTTPS image via Zalo OA v3 consultation media message."""
    uid = str(recipient_user_id or "").strip()
    clean_url = sanitize_safe_https_attachment_url(image_url)
    if not uid or not clean_url:
        return {"ok": False, "error": "Thiếu user_id hoặc URL ảnh HTTPS hợp lệ để gửi qua Zalo OA."}
    conn, creds, err = _resolve_zalo_oa_conn(db, oa_id=oa_id, connection_id=connection_id)
    if err or conn is None:
        return {"ok": False, "error": err}
    blocked = _guard_zalo_oa_write(db, conn)
    if blocked:
        return {"ok": False, "error": blocked, "blocked_by_stop_all": blocked == "STOP_ALL_ACTIVE"}

    msg_body: dict[str, Any] = {
        "attachment": {
            "type": "template",
            "payload": {
                "template_type": "media",
                "elements": [{"media_type": "image", "url": clean_url}],
            },
        }
    }
    if caption.strip():
        msg_body["text"] = caption.strip()[:_ZALO_OA_MSG_LIMIT]
    return _post_zalo_oa_cs(db, conn, creds, {"recipient": {"user_id": uid}, "message": msg_body}, client=client)


def ingest_zalo_oa_webhook_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Ingest Zalo OA Official webhook event (`user_send_text` / `user_send_image` / `oa_send_*`)."""
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.inbox_pro import mark_conversation_unread

    ev_name = str(payload.get("event_name") or "").strip().lower()
    oa_id = str(payload.get("app_id") or (payload.get("recipient") or {}).get("id") or (payload.get("oa_id") or "")).strip()
    sender_id = str((payload.get("sender") or {}).get("id") or "").strip()
    recipient_id = str((payload.get("recipient") or {}).get("id") or "").strip()
    is_oa_echo = ev_name.startswith("oa_send")
    customer_id = recipient_id if is_oa_echo else sender_id
    if not customer_id:
        return {"ok": True, "ingested": 0, "skipped": "missing_customer_id"}

    conn = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "zalo_oa")
        .order_by(ExternalConnection.created_at.asc())
        .first()
    )
    acc_id = conn.account_id if conn and conn.account_id else _ensure_channel_account(
        db,
        acc_id=f"acc_zalooa_{(oa_id or 'default')[:20]}",
        name=f"Zalo OA {oa_id or 'CitiLap'}",
        channel_type=ChannelType.ZALO.value,
    ).id

    raw_msg = payload.get("message")
    msg_obj: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
    mid = str(msg_obj.get("msg_id") or payload.get("msg_id") or f"zoa_{uuid.uuid4().hex[:10]}")[:128]
    raw_text = str(msg_obj.get("text") or "").strip()
    raw_atts = msg_obj.get("attachments")
    atts: list[Any] = raw_atts if isinstance(raw_atts, list) else []
    att_lines: list[str] = []
    for att in atts:
        if not isinstance(att, dict):
            continue
        raw_p = att.get("payload")
        p_obj: dict[str, Any] = raw_p if isinstance(raw_p, dict) else {}
        safe_url = sanitize_safe_https_attachment_url(str(p_obj.get("url") or p_obj.get("thumbnail") or "").strip())
        if safe_url:
            att_lines.append(f"[Ảnh đính kèm: Ảnh Zalo OA]({safe_url})")
    full_text = "\n".join(([raw_text] if raw_text else []) + att_lines).strip()
    if not full_text:
        return {"ok": True, "ingested": 0, "skipped": "empty_message"}

    ext_thread = f"zalo_oa:{oa_id or (conn.external_id if conn else 'oa')}:{customer_id}"
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.ZALO.value,
            Conversation.external_thread_id == ext_thread,
        )
        .first()
    )
    now = utcnow()
    if conv is None:
        conv = Conversation(
            id=f"conv_zoa_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_thread_id=ext_thread,
            customer_name=f"Khách Zalo OA {customer_id[-6:]}",
            source_tag=f"src:zalo_oa:{oa_id or 'oa'}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value if is_oa_echo else HandoffState.AI_DRAFT.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        db.add(conv)
        db.flush()

    exists = (
        db.query(Message)
        .filter(
            Message.channel_type == ChannelType.ZALO.value,
            Message.account_id == acc_id,
            Message.external_msg_id == mid,
        )
        .first()
    )
    if exists is not None:
        return {"ok": True, "ingested": 0, "duplicate": True, "conversation_id": conv.id}

    db.add(
        Message(
            id=f"msg_zoa_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_msg_id=mid,
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if is_oa_echo else SenderOrigin.CUSTOMER.value,
            content_text=full_text,
            created_at=now,
        )
    )
    conv.context_version = (conv.context_version or 1) + 1
    if not is_oa_echo:
        mark_conversation_unread(db, conv.id, increment=True, commit=False)
        if raw_text:
            capture_customer_phones_from_text(
                db,
                text=raw_text,
                conversation_id=conv.id,
                channel_type=ChannelType.ZALO.value,
                customer_name=conv.customer_name or "",
                source_label="Zalo OA Webhook",
                account_id=acc_id,
                commit=False,
            )
    if conn is not None:
        conn.last_synced_at = now
    db.commit()
    publish_inbox_event(conv_id=conv.id, source="zalo_oa", imported=1)
    return {"ok": True, "ingested": 1, "conversation_id": conv.id}


# ==================== TikTok Business Messaging OAuth 2.0 & Webhook ====================


def start_tiktok_oauth(
    *,
    client_key: str = "",
    client_secret: str = "",
    redirect_uri: str,
) -> dict[str, Any]:
    """Build 1-click TikTok v2 OAuth authorization URL."""
    _sweep_expired_states()
    ck = (client_key or settings.tiktok_client_key or "").strip()
    cs = (client_secret or settings.tiktok_client_secret or "").strip()
    if not ck or not cs:
        return {
            "ok": False,
            "error": "Thiếu TikTok Client Key / Client Secret. Điền trực tiếp hoặc cấu hình TIKTOK_CLIENT_KEY và TIKTOK_CLIENT_SECRET trong .env (hoặc dùng Pancake Bridge).",
        }
    state = secrets.token_urlsafe(24)
    with _oauth_lock:
        _oa_tiktok_states[state] = {
            "provider": "tiktok_business",
            "client_key": ck,
            "client_secret": cs,
            "redirect_uri": redirect_uri,
            "ts": time.time(),
        }
    qs = urlencode(
        {
            "client_key": ck,
            "response_type": "code",
            "scope": "user.info.basic,biz.message.read,biz.message.send",
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return {"ok": True, "state": state, "url": f"https://www.tiktok.com/v2/auth/authorize/?{qs}"}


def handle_tiktok_oauth_callback(
    db: Session,
    *,
    state: str,
    code: str = "",
    error: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange TikTok v2 OAuth code -> access token, persist encrypted `ExternalConnection`."""
    _sweep_expired_states()
    st_key = (state or "").strip()
    with _oauth_lock:
        sess = _oa_tiktok_states.pop(st_key, None) if st_key else None
    if not sess or sess.get("provider") != "tiktok_business":
        return {"ok": False, "error": "Phiên OAuth TikTok không tồn tại hoặc đã hết hạn."}
    if error:
        return {"ok": False, "error": f"TikTok từ chối cấp quyền: {error}"}
    if not code.strip():
        return {"ok": False, "error": "Thiếu authorization code từ TikTok."}

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(
            "https://open.tiktokapis.com/v2/oauth/token/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": str(sess["client_key"]),
                "client_secret": str(sess["client_secret"]),
                "code": code.strip(),
                "grant_type": "authorization_code",
                "redirect_uri": str(sess["redirect_uri"]),
            },
        )
        tok_data = resp.json() if resp.content else {}
    except Exception as exc:
        return {"ok": False, "error": f"Lỗi đổi token TikTok: {exc}"}
    finally:
        if owns_client:
            http.close()

    access_token = str((tok_data or {}).get("access_token") or "").strip()
    if not access_token:
        err_msg = str((tok_data or {}).get("error_description") or (tok_data or {}).get("error") or "TikTok không trả access_token")
        return {"ok": False, "error": err_msg[:240]}

    open_id = str((tok_data or {}).get("open_id") or f"tt_{uuid.uuid4().hex[:8]}").strip()
    label = f"TikTok Shop {open_id[-8:]}"
    acc = _ensure_channel_account(
        db,
        acc_id=f"acc_tiktok_{open_id[:20]}",
        name=label,
        channel_type=ChannelType.TIKTOK.value,
    )
    conn = _upsert_external_connection(
        db,
        connector_type="tiktok_business",
        external_id=open_id,
        label=label,
        account_id=acc.id,
        creds={
            "client_key": sess["client_key"],
            "client_secret": sess["client_secret"],
            "access_token": access_token,
            "refresh_token": str((tok_data or {}).get("refresh_token") or ""),
        },
        meta={"open_id": open_id, "scope": str((tok_data or {}).get("scope") or "")},
    )
    db.commit()
    return {"ok": True, "connection_id": conn.id, "account_id": acc.id, "open_id": open_id, "label": label}


def ingest_tiktok_webhook_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Ingest TikTok Business Messaging webhook event into CitiLap Inbox."""
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.inbox_pro import mark_conversation_unread
    from app.core.message_semantics import classify_message_content, upsert_message_content

    content_obj = payload.get("content")
    if isinstance(content_obj, str):
        try:
            content_obj = json.loads(content_obj)
        except ValueError:
            content_obj = {"text": content_obj}
    if not isinstance(content_obj, dict):
        content_obj = payload

    sender_id = str(content_obj.get("from_user_id") or content_obj.get("sender_id") or payload.get("user_openid") or "").strip()
    conv_key = str(content_obj.get("conversation_id") or sender_id).strip()
    text = str(content_obj.get("text") or content_obj.get("body") or payload.get("text") or "").strip()
    mid = str(content_obj.get("message_id") or payload.get("event_id") or "").strip()
    if not conv_key or not text or not mid or len(mid) > 128:
        return {"ok": True, "ingested": 0, "skipped": "empty_tiktok_payload"}

    conn = _tiktok_connection(db, payload, content_obj)
    if conn is None:
        return {"ok": True, "ingested": 0, "skipped": "ambiguous_or_unmapped_tiktok_account"}
    acc_id = str(conn.account_id or "").strip()
    acc = db.get(Account, acc_id) if acc_id else None
    if acc is None or acc.channel_type != ChannelType.TIKTOK.value:
        return {"ok": True, "ingested": 0, "skipped": "tiktok_account_not_configured"}

    ext_thread = f"tiktok:{conn.external_id}:{conv_key}"
    if len(ext_thread) > 128:
        return {"ok": True, "ingested": 0, "skipped": "invalid_tiktok_thread"}
    existing = db.query(Message).filter_by(
        channel_type=ChannelType.TIKTOK.value, account_id=acc_id, external_msg_id=mid,
    ).first()
    if existing is not None:
        return {"ok": True, "ingested": 0, "duplicate": True, "conversation_id": existing.conversation_id}
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.TIKTOK.value,
            Conversation.account_id == acc_id,
            Conversation.external_thread_id == ext_thread,
        )
        .first()
    )
    now = utcnow()
    if conv is None:
        conv = Conversation(
            id=f"conv_tt_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.TIKTOK.value,
            account_id=acc_id,
            external_thread_id=ext_thread,
            customer_name=str(content_obj.get("sender_name") or f"Khách TikTok {conv_key[-6:]}")[:200],
            source_tag="src:tiktok_business",
            handoff_state=HandoffState.AI_DRAFT.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        db.add(conv)
        db.flush()

    stored_message = Message(
        id=f"msg_tt_{uuid.uuid4().hex[:10]}",
        conversation_id=conv.id,
        channel_type=ChannelType.TIKTOK.value,
        account_id=acc_id,
        external_msg_id=mid,
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text=text,
        created_at=now,
    )
    db.add(stored_message)
    classification = classify_message_content(content_obj, text)
    classification.update(
        {
            "source_provider": "tiktok_business",
            "connection_id": conn.id,
            "external_thread_id": ext_thread,
            "remote_message_id": mid,
            "is_historical": False,
        }
    )
    upsert_message_content(
        db,
        message_id=stored_message.id,
        classification=classification,
        sender_id=sender_id,
        sender_name=str(content_obj.get("sender_name") or ""),
    )
    conv.context_version = (conv.context_version or 1) + 1
    mark_conversation_unread(db, conv.id, increment=True, commit=False)
    capture_customer_phones_from_text(
        db,
        text=text,
        conversation_id=conv.id,
        channel_type=ChannelType.TIKTOK.value,
        customer_name=conv.customer_name or "",
        source_label="TikTok Business Webhook",
        account_id=acc_id,
        commit=False,
    )
    conn.last_synced_at = now
    db.commit()
    publish_inbox_event(conv_id=conv.id, source="tiktok_business", imported=1)
    return {"ok": True, "ingested": 1, "conversation_id": conv.id}


def _tiktok_connection(db: Session, payload: dict[str, Any], content: dict[str, Any]) -> ExternalConnection | None:
    """Legacy events without a recipient require exactly one configured TikTok connection."""
    matches = db.query(ExternalConnection).filter_by(connector_type="tiktok_business")
    for obj in (payload, content):
        for key in ("connection_id", "business_id", "business_account_id", "business_open_id", "open_id",
                    "recipient_id", "to_open_id", "to_user_id", "recipient"):
            if key not in obj:
                continue
            value = obj[key]
            if key == "recipient" and isinstance(value, dict):
                value = value.get("open_id") or value.get("id")
            if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
                return None
            field = ExternalConnection.id if key == "connection_id" else ExternalConnection.external_id
            matches = matches.filter(field == str(value).strip())
    rows = matches.limit(2).all()
    if len(rows) != 1:
        return None
    conn = rows[0]
    return conn if conn.enabled and conn.status == "CONNECTED" and conn.external_id else None


def check_oa_tiktok_secret(raw_body: bytes, sig_header: str | None, secret: str) -> bool:
    """Verify the provider's timestamped TikTok-Signature, rejecting stale requests."""
    if not secret or not sig_header or len(sig_header) > 1024:
        return False
    parts = [part.strip().partition("=") for part in sig_header.split(",")]
    stamps = [value for key, sep, value in parts if sep and key == "t"]
    signatures = [value for key, sep, value in parts if sep and key == "s"]
    if len(stamps) != 1 or not re.fullmatch(r"[0-9]{1,12}", stamps[0]):
        return False
    timestamp = stamps[0]
    if abs(time.time() - int(timestamp)) > 300:
        return False
    payload = timestamp.encode("ascii") + b"." + raw_body
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return any(
        re.fullmatch(r"[0-9a-fA-F]{64}", signature) is not None
        and hmac.compare_digest(signature.lower(), expected)
        for signature in signatures
    )


def get_decrypted_oa_token(conn: ExternalConnection) -> str:
    """Helper to read access token without exposing raw secrets in callers."""
    return str(decrypt_credentials_dict(conn.credentials_encrypted).get("access_token") or "")
