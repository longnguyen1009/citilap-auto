"""
Pancake Hội thoại (Pages.fm Public API v1/v2) Connector for CitiLap Auto.

Adapted from Javis OS connector hub architecture (MIT License) and tailored to
CitiLap Auto's safety invariants:
- Fernet-encrypted credentials at rest (`page_access_token`, optional `user_access_token`, `webhook_secret`).
- Output sanitization via `sanitize_graph_output` so tokens never leak in API responses, URLs, or logs.
- Default permission is `readonly` (view conversations, messages, tags & sync Inbox/KB).
  Outbound replies require `perm_level == "full"`, `enabled == True`, `STOP_ALL == False`,
  active linked `Account` (`stop_flag == False`), and respect `HUMAN_ACTIVE` lock for AI sends.
- Direct bridge into CitiLap Unified Inbox (`Conversation`/`Message`/`CustomerProfile`),
  Pancake Semantic KB (`ingest_pancake_conversations_to_kb` with PII + price scrubbing),
  and Second Brain (`run_learning_cycle`).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app.autosale.semantic_memory import ingest_pancake_conversations_to_kb
from app.brain import get_brain_root, run_learning_cycle
from app.brain.customer_profiles import refresh_customer_profile
from app.config import settings
from app.connectors.meta_graph import sanitize_graph_output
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

DEFAULT_PANCAKE_API_BASE = "https://pages.fm/api"
ALLOWED_PANCAKE_ACTIONS = ("reply_inbox", "reply_comment")


def _validate_pancake_base_url(raw_url: str | None) -> str:
    candidate = (raw_url or settings.pancake_api_base_url or DEFAULT_PANCAKE_API_BASE).strip().rstrip("/")
    if not candidate:
        return DEFAULT_PANCAKE_API_BASE
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return candidate
    if parsed.scheme == "http" and host in ("localhost", "127.0.0.1"):
        return candidate
    raise ValueError("INVALID_PANCAKE_API_BASE_URL:must_be_https_or_localhost")


def _explain_pancake_error(data: dict[str, Any], status_code: int = 0, fallback: str = "Pancake API error") -> str:
    if isinstance(data, dict):
        for key in ("message", "error", "error_message", "detail"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return str(sanitize_graph_output(val.strip()))
            if isinstance(val, dict):
                sub = val.get("message") or val.get("detail")
                if isinstance(sub, str) and sub.strip():
                    return str(sanitize_graph_output(sub.strip()))
    if status_code:
        return f"Pancake API HTTP {status_code}: {fallback}"
    return fallback


def _pancake_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
) -> tuple[bool, int, dict[str, Any]]:
    own = client is None
    cli = client or httpx.Client(timeout=25.0)
    try:
        resp = cli.request(method.upper(), url, params=params, json=json_body)
        status = int(resp.status_code)
        try:
            raw = resp.json()
            data: dict[str, Any] = raw if isinstance(raw, dict) else {"data": raw}
        except Exception:
            data = {"message": f"HTTP {status}: {resp.text[:240]}"}
        ok = 200 <= status < 300 and data.get("success") is not False and not data.get("error")
        return ok, status, data
    except Exception as exc:
        return False, 0, {"message": f"{type(exc).__name__}: {exc}"}
    finally:
        if own:
            cli.close()


def _ensure_pancake_account(db: Session, *, page_id: str, label: str) -> Account:
    acc_id = f"acc_pancake_{page_id}"
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Pancake — {label[:60]}",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.AI_DRAFT.value,
            stop_flag=False,
        )
        db.add(acc)
        db.flush()
    else:
        desired = f"Pancake — {label[:60]}"
        if acc.name != desired:
            acc.name = desired
    return acc


def _resolve_pancake_connection(db: Session, connection_id: str | None = None) -> ExternalConnection | None:
    if connection_id:
        row = db.get(ExternalConnection, connection_id)
        if row is not None and row.connector_type == "pancake_chat":
            return row
        # Fallback match by external_id (page_id)
        return (
            db.query(ExternalConnection)
            .filter(
                ExternalConnection.connector_type == "pancake_chat",
                ExternalConnection.external_id == connection_id,
            )
            .first()
        )
    return (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "pancake_chat",
            ExternalConnection.enabled.is_(True),
        )
        .order_by(ExternalConnection.created_at.desc())
        .first()
    )


def discover_pancake_pages(
    user_access_token: str,
    *,
    api_base_url: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """List Pancake pages accessible to a Pancake User Access Token (`GET /v1/pages`)."""
    token = (user_access_token or "").strip()
    if not token:
        return {"ok": False, "error": "Thiếu Pancake User Access Token."}
    try:
        base = _validate_pancake_base_url(api_base_url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    ok, status, data = _pancake_request(
        "GET",
        f"{base}/v1/pages",
        params={"access_token": token},
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Không lấy được danh sách trang Pancake")}

    raw_pages: list[Any] = []
    if isinstance(data.get("categorized"), dict):
        for key in ("activated", "inactivated"):
            vals = data["categorized"].get(key)
            if isinstance(vals, list):
                raw_pages.extend(vals)
    if not raw_pages:
        for key in ("pages", "data"):
            vals = data.get(key)
            if isinstance(vals, list):
                raw_pages.extend(vals)
                break

    pages: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in raw_pages:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("page_id") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        pages.append(
            {
                "id": pid,
                "name": str(p.get("name") or pid),
                "platform": str(p.get("platform") or p.get("type") or "facebook"),
                "username": str(p.get("username") or ""),
            }
        )
    return sanitize_graph_output({"ok": True, "pages_count": len(pages), "pages": pages})


def generate_pancake_page_token(
    page_id: str,
    user_access_token: str,
    *,
    api_base_url: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Generate a non-expiring `page_access_token` via `POST /v1/pages/{page_id}/generate_page_access_token`."""
    clean_pid = (page_id or "").strip()
    token = (user_access_token or "").strip()
    if not clean_pid or not token:
        return {"ok": False, "error": "Thiếu Page ID hoặc User Access Token."}
    try:
        base = _validate_pancake_base_url(api_base_url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    ok, status, data = _pancake_request(
        "POST",
        f"{base}/v1/pages/{clean_pid}/generate_page_access_token",
        params={"access_token": token},
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Không tạo được Page Access Token")}
    page_tok = str(
        data.get("page_access_token")
        or (data.get("data") or {}).get("page_access_token")
        if isinstance(data.get("data"), dict)
        else data.get("page_access_token") or ""
    ).strip()
    if not page_tok:
        return {"ok": False, "error": "Pancake không trả về page_access_token hợp lệ."}
    return {"ok": True, "page_id": clean_pid, "page_access_token": page_tok}


def connect_pancake_chat(
    db: Session,
    *,
    page_id: str,
    page_access_token: str = "",
    user_access_token: str = "",
    label: str = "",
    perm_level: str = "readonly",
    webhook_secret: str = "",
    api_base_url: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Connect/upsert a Pancake Hội thoại Page connection.
    Accepts either a direct `page_access_token` (recommended, non-expiring) or a `user_access_token`
    (auto-generates `page_access_token`). Validates live connectivity before saving encrypted secrets.
    """
    clean_pid = (page_id or "").strip()
    clean_ptok = (page_access_token or "").strip()
    clean_utok = (user_access_token or "").strip()
    if not clean_pid:
        return {"ok": False, "error": "Thiếu Pancake Page ID."}
    try:
        base = _validate_pancake_base_url(api_base_url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if not clean_ptok:
        if not clean_utok:
            return {"ok": False, "error": "Cần nhập Page Access Token (hoặc User Access Token để tự sinh)."}
        gen = generate_pancake_page_token(clean_pid, clean_utok, api_base_url=base, client=client)
        if not gen.get("ok"):
            return gen
        clean_ptok = str(gen["page_access_token"])

    # Verify token with a lightweight read-only request (tags first, fallback to conversations)
    ok_tags, st_tags, tags_data = _pancake_request(
        "GET",
        f"{base}/public_api/v1/pages/{clean_pid}/tags",
        params={"page_access_token": clean_ptok},
        client=client,
    )
    tags_list: list[Any] = []
    if ok_tags:
        raw_t = tags_data.get("tags") or tags_data.get("data") or []
        if isinstance(raw_t, list):
            tags_list = raw_t
    else:
        ok_conv, st_conv, conv_data = _pancake_request(
            "GET",
            f"{base}/public_api/v2/pages/{clean_pid}/conversations",
            params={"page_access_token": clean_ptok, "page_size": 1},
            client=client,
        )
        if not ok_conv:
            err_msg = _explain_pancake_error(
                conv_data if st_conv else tags_data,
                st_conv or st_tags,
                "Token Pancake không hợp lệ hoặc sai Page ID",
            )
            return {"ok": False, "error": err_msg}

    clean_label = (label or "").strip() or f"Pancake Page {clean_pid}"
    clean_perm = perm_level if perm_level in ("readonly", "safe", "full") else "readonly"
    clean_wh_secret = (webhook_secret or "").strip()

    acc = _ensure_pancake_account(db, page_id=clean_pid, label=clean_label)
    existing = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "pancake_chat",
            ExternalConnection.external_id == clean_pid,
        )
        .first()
    )

    creds_payload: dict[str, Any] = {
        "page_id": clean_pid,
        "page_access_token": clean_ptok,
        "api_base_url": base,
    }
    if clean_wh_secret:
        creds_payload["webhook_secret"] = clean_wh_secret
    enc = encrypt_credentials_dict(creds_payload)

    meta_dict = {
        "page_id": clean_pid,
        "api_base_url": base,
        "tags_count": len(tags_list),
        "has_webhook_secret": bool(clean_wh_secret),
    }
    health_dict = {
        "ok": True,
        "healthy": True,
        "checked_at": utcnow().isoformat(),
        "tags_count": len(tags_list),
    }

    now = utcnow()
    if existing is None:
        conn = ExternalConnection(
            id=f"conn_pk_{uuid.uuid4().hex[:10]}",
            connector_type="pancake_chat",
            label=clean_label,
            external_id=clean_pid,
            account_id=acc.id,
            perm_level=clean_perm,
            comment_mode="inbox_only",
            enabled=True,
            status="CONNECTED",
            credentials_encrypted=enc,
            meta_json=json.dumps(meta_dict, ensure_ascii=False),
            health_json=json.dumps(health_dict, ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        db.add(conn)
    else:
        conn = existing
        conn.label = clean_label
        conn.account_id = acc.id
        conn.perm_level = clean_perm
        conn.enabled = True
        conn.status = "CONNECTED"
        conn.credentials_encrypted = enc
        conn.meta_json = json.dumps(meta_dict, ensure_ascii=False)
        conn.health_json = json.dumps(health_dict, ensure_ascii=False)
        conn.updated_at = now
    db.commit()

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "account_id": acc.id,
            "page_id": clean_pid,
            "label": clean_label,
            "perm_level": clean_perm,
            "tags_count": len(tags_list),
        }
    )


def list_pancake_connections(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "pancake_chat")
        .order_by(ExternalConnection.created_at.desc())
        .all()
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            meta = json.loads(r.meta_json or "{}")
        except Exception:
            meta = {}
        out.append(
            {
                "id": r.id,
                "label": r.label,
                "page_id": r.external_id,
                "account_id": r.account_id,
                "perm_level": r.perm_level,
                "enabled": r.enabled,
                "status": r.status,
                "tags_count": meta.get("tags_count", 0),
                "last_synced_at": r.last_synced_at.isoformat() if r.last_synced_at else None,
            }
        )
    return out


def _get_pancake_creds(conn: ExternalConnection) -> tuple[str, str, str]:
    creds = decrypt_credentials_dict(conn.credentials_encrypted)
    page_id = str(creds.get("page_id") or conn.external_id or "").strip()
    page_token = str(creds.get("page_access_token") or "").strip()
    base = _validate_pancake_base_url(str(creds.get("api_base_url") or ""))
    return page_id, page_token, base


def pancake_list_tags(
    db: Session,
    *,
    connection_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    conn = _resolve_pancake_connection(db, connection_id)
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    page_id, page_token, base = _get_pancake_creds(conn)
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu thông tin xác thực Pancake."}
    ok, status, data = _pancake_request(
        "GET",
        f"{base}/public_api/v1/pages/{page_id}/tags",
        params={"page_access_token": page_token},
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Không đọc được danh sách thẻ Pancake")}
    raw_tags = data.get("tags") or data.get("data") or []
    tags = [
        {
            "id": str(t.get("id") or ""),
            "text": str(t.get("text") or t.get("name") or ""),
            "color": str(t.get("color") or ""),
        }
        for t in (raw_tags if isinstance(raw_tags, list) else [])
        if isinstance(t, dict)
    ]
    return sanitize_graph_output({"ok": True, "page_id": page_id, "tags": tags})


def _extract_customer_from_conv(item: dict[str, Any]) -> tuple[str, str]:
    customer_id = str(item.get("customer_id") or "").strip()
    customer_name = ""
    customers = item.get("customers")
    if isinstance(customers, list) and customers:
        first = customers[0]
        if isinstance(first, dict):
            customer_id = customer_id or str(first.get("id") or first.get("fb_id") or "").strip()
            customer_name = str(first.get("name") or "").strip()
    if not customer_name:
        frm = item.get("from")
        if isinstance(frm, dict):
            customer_name = str(frm.get("name") or "").strip()
            customer_id = customer_id or str(frm.get("id") or "").strip()
    if not customer_name:
        customer_name = str(item.get("customer_name") or item.get("name") or "").strip()
    return customer_id, customer_name or "Khách Pancake"


def pancake_list_conversations(
    db: Session,
    *,
    connection_id: str | None = None,
    search: str | None = None,
    unread_first: bool = False,
    tags: str | None = None,
    limit: int = 20,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Read-only list of conversations from Pancake Public API v2."""
    conn = _resolve_pancake_connection(db, connection_id)
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    page_id, page_token, base = _get_pancake_creds(conn)
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu thông tin xác thực Pancake."}

    safe_limit = max(1, min(50, int(limit)))
    params: dict[str, Any] = {
        "page_access_token": page_token,
        "page_size": safe_limit,
    }
    if search and search.strip():
        params["search"] = search.strip()
    if unread_first:
        params["unread_first"] = "true"
    if tags and tags.strip():
        params["tags"] = tags.strip()

    ok, status, data = _pancake_request(
        "GET",
        f"{base}/public_api/v2/pages/{page_id}/conversations",
        params=params,
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Không đọc được hội thoại Pancake")}

    raw_convs = data.get("conversations") or data.get("data") or []
    convs: list[dict[str, Any]] = []
    for item in (raw_convs if isinstance(raw_convs, list) else [])[:safe_limit]:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        cust_id, cust_name = _extract_customer_from_conv(item)
        raw_tags = item.get("tags") or []
        tag_names = []
        if isinstance(raw_tags, list):
            for t in raw_tags:
                if isinstance(t, dict):
                    tag_names.append(str(t.get("text") or t.get("name") or t.get("id") or ""))
                elif t is not None:
                    tag_names.append(str(t))
        convs.append(
            {
                "id": cid,
                "customer_id": cust_id,
                "customer_name": cust_name,
                "snippet": str(item.get("snippet") or item.get("last_message") or "")[:300],
                "type": str(item.get("type") or "INBOX"),
                "unread_count": int(item.get("unread_count") or 0),
                "tags": [t for t in tag_names if t],
                "updated_at": str(item.get("updated_at") or item.get("inserted_at") or ""),
                "has_phone": bool(item.get("has_phone") or item.get("recent_phone_numbers")),
            }
        )

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "page_id": page_id,
            "label": conn.label,
            "count": len(convs),
            "conversations": convs,
        }
    )


def _normalize_pancake_message(raw_msg: dict[str, Any], *, page_id: str) -> dict[str, Any] | None:
    mid = str(raw_msg.get("id") or "").strip()
    text = str(raw_msg.get("original_message") or raw_msg.get("message") or raw_msg.get("text") or "").strip()
    attachments = raw_msg.get("attachments") or []
    att_count = len(attachments) if isinstance(attachments, list) else 0
    if not text and att_count == 0:
        return None
    if not text and att_count > 0:
        text = f"[Đính kèm {att_count} tệp/ảnh]"

    frm = raw_msg.get("from")
    from_id = ""
    from_name = ""
    is_page = bool(raw_msg.get("is_page") or raw_msg.get("sender_type") == "page")
    if isinstance(frm, dict):
        from_id = str(frm.get("id") or "").strip()
        from_name = str(frm.get("name") or "").strip()
        if frm.get("admin_id") or (page_id and from_id == page_id):
            is_page = True
    elif isinstance(raw_msg.get("sender"), str):
        s_low = str(raw_msg.get("sender")).lower()
        if s_low in ("sale", "page", "staff", "shop", "admin"):
            is_page = True

    if raw_msg.get("admin_id") or raw_msg.get("is_from_page"):
        is_page = True

    role = "sale" if is_page else "customer"
    if not mid:
        digest = hashlib.sha256(f"{role}|{from_id}|{text}|{raw_msg.get('inserted_at', '')}".encode("utf-8")).hexdigest()[:16]
        mid = f"pkmsg_{digest}"

    return {
        "id": mid,
        "sender_role": role,
        "sender_name": from_name or ("Sale CitiLap" if role == "sale" else "Khách hàng"),
        "text": text,
        "inserted_at": str(raw_msg.get("inserted_at") or raw_msg.get("created_at") or ""),
        "attachments_count": att_count,
    }


def pancake_get_messages(
    db: Session,
    *,
    conversation_id: str,
    customer_id: str | None = None,
    connection_id: str | None = None,
    current_count: int = 0,
    limit: int = 30,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Read-only fetch of messages in a Pancake conversation (`GET /public_api/v1/pages/{page_id}/conversations/{conv_id}/messages`)."""
    conn = _resolve_pancake_connection(db, connection_id)
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    clean_cid = (conversation_id or "").strip()
    if not clean_cid:
        return {"ok": False, "error": "Thiếu conversation_id."}
    page_id, page_token, base = _get_pancake_creds(conn)
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu thông tin xác thực Pancake."}

    params: dict[str, Any] = {"page_access_token": page_token}
    if customer_id and customer_id.strip():
        params["customer_id"] = customer_id.strip()
    if current_count > 0:
        params["current_count"] = int(current_count)

    ok, status, data = _pancake_request(
        "GET",
        f"{base}/public_api/v1/pages/{page_id}/conversations/{clean_cid}/messages",
        params=params,
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Không đọc được tin nhắn Pancake")}

    raw_msgs = data.get("messages") or data.get("data") or []
    safe_limit = max(1, min(100, int(limit)))
    normalized: list[dict[str, Any]] = []
    for m in (raw_msgs if isinstance(raw_msgs, list) else [])[:safe_limit]:
        if isinstance(m, dict):
            norm = _normalize_pancake_message(m, page_id=page_id)
            if norm is not None:
                normalized.append(norm)

    # Sort chronologically if timestamps exist (oldest first for natural reading & KB Q&A pairing)
    normalized.sort(key=lambda x: str(x.get("inserted_at") or ""))

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "page_id": page_id,
            "conversation_id": clean_cid,
            "count": len(normalized),
            "messages": normalized,
        }
    )


def pancake_reply_conversation(
    db: Session,
    *,
    conversation_id: str,
    message: str,
    action: str = "reply_inbox",
    comment_id: str | None = None,
    connection_id: str | None = None,
    allow_human_active: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Send an inbox or comment reply via Pancake Public API v2.
    Enforces CitiLap Hard Safety Invariants:
    - Blocked when global `STOP_ALL` is active
    - Blocked when connection is disabled or `perm_level != "full"`
    - Blocked when linked `Account.stop_flag` is True or inactive
    - Blocked when local conversation is `HUMAN_ACTIVE` (unless explicitly sent by human operator UI)
    """
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}

    conn = _resolve_pancake_connection(db, connection_id)
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    if not conn.enabled:
        return {"ok": False, "error": "Kết nối Pancake đang tạm tắt."}
    if conn.perm_level != "full":
        return {
            "ok": False,
            "error": f"PERMISSION_DENIED_READONLY: Kết nối Pancake '{conn.label}' đang ở mức '{conn.perm_level}'. Hãy nâng lên Toàn quyền (full) để gửi tin.",
        }

    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_STOPPED:{acc.id}"}

    clean_cid = (conversation_id or "").strip()
    clean_msg = (message or "").strip()
    clean_action = (action or "reply_inbox").strip().lower()
    if not clean_cid or not clean_msg:
        return {"ok": False, "error": "Thiếu conversation_id hoặc nội dung tin nhắn."}
    if clean_action not in ALLOWED_PANCAKE_ACTIONS:
        return {"ok": False, "error": f"INVALID_ACTION:{clean_action}"}

    page_id, page_token, base = _get_pancake_creds(conn)
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu thông tin xác thực Pancake."}

    ext_thread = f"pancake:{page_id}:{clean_cid}"
    local_conv = (
        db.query(Conversation)
        .filter(Conversation.external_thread_id == ext_thread)
        .first()
    )
    if (
        not allow_human_active
        and local_conv is not None
        and local_conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    ):
        return {"ok": False, "error": "CONVERSATION_HUMAN_ACTIVE"}

    payload: dict[str, Any] = {
        "action": clean_action,
        "message": clean_msg,
    }
    if clean_action == "reply_comment" and comment_id and comment_id.strip():
        payload["parent_id"] = comment_id.strip()

    ok, status, data = _pancake_request(
        "POST",
        f"{base}/public_api/v2/pages/{page_id}/conversations/{clean_cid}/messages",
        params={"page_access_token": page_token},
        json_body=payload,
        client=client,
    )
    if not ok:
        return {"ok": False, "error": _explain_pancake_error(data, status, "Gửi tin qua Pancake thất bại")}

    sent_id = str(
        data.get("id")
        or (data.get("data") or {}).get("id")
        if isinstance(data.get("data"), dict)
        else data.get("id") or f"sent_{uuid.uuid4().hex[:10]}"
    )

    if local_conv is not None:
        ext_msg_id = f"pk_sent_{page_id}_{sent_id}"[:128]
        src_id = f"br:pancake_sent:{page_id}:{sent_id}"[:128]
        exists = db.query(Message).filter(Message.source_id == src_id).first()
        if exists is None:
            db.add(
                Message(
                    id=f"msg_{uuid.uuid4().hex[:10]}",
                    conversation_id=local_conv.id,
                    channel_type=local_conv.channel_type,
                    account_id=local_conv.account_id,
                    external_msg_id=ext_msg_id,
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if allow_human_active else SenderOrigin.AI.value,
                    content_text=clean_msg,
                    source_id=src_id,
                    created_at=utcnow(),
                )
            )
            db.commit()

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "page_id": page_id,
            "conversation_id": clean_cid,
            "action": clean_action,
            "message_id": sent_id,
        }
    )


def sync_pancake_to_inbox_and_kb(
    db: Session,
    *,
    connection_id: str | None = None,
    limit_conversations: int = 15,
    limit_messages_per_conv: int = 30,
    also_ingest_kb: bool = True,
    also_learn_brain: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Pull live conversations & messages from Pancake Hội thoại into:
    1. CitiLap Unified Inbox (`Conversation` + `Message`) & `CustomerProfile`
    2. Pancake Semantic Vector KB (`ingest_pancake_conversations_to_kb` with PII + price scrubbing)
    3. Optionally Second Brain (`run_learning_cycle`)
    """
    conn = _resolve_pancake_connection(db, connection_id)
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    if not conn.enabled:
        return {"ok": False, "error": "Kết nối Pancake đang tạm tắt."}

    page_id, _tok, _base = _get_pancake_creds(conn)
    acc = _ensure_pancake_account(db, page_id=page_id, label=conn.label)
    if conn.account_id != acc.id:
        conn.account_id = acc.id
        db.flush()

    conv_res = pancake_list_conversations(
        db,
        connection_id=conn.id,
        limit=max(1, min(30, int(limit_conversations))),
        client=client,
    )
    if not conv_res.get("ok"):
        return conv_res

    conversations = conv_res.get("conversations") or []
    convs_synced = 0
    msgs_imported = 0
    kb_batch: list[dict[str, Any]] = []
    touched_conv_ids: list[str] = []

    for c_item in conversations:
        p_cid = str(c_item["id"])
        cust_id = str(c_item.get("customer_id") or "")
        cust_name = str(c_item.get("customer_name") or "Khách Pancake")
        ext_thread = f"pancake:{page_id}:{p_cid}"

        msg_res = pancake_get_messages(
            db,
            conversation_id=p_cid,
            customer_id=cust_id or None,
            connection_id=conn.id,
            limit=max(1, min(50, int(limit_messages_per_conv))),
            client=client,
        )
        if not msg_res.get("ok"):
            continue
        p_msgs = msg_res.get("messages") or []
        if not p_msgs:
            continue

        local_conv = (
            db.query(Conversation)
            .filter(Conversation.external_thread_id == ext_thread)
            .first()
        )
        now = utcnow()
        if local_conv is None:
            local_conv = Conversation(
                id=f"conv_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_thread_id=ext_thread,
                customer_name=cust_name,
                source_tag=f"src:pancake:{page_id}",
                handoff_state=HandoffState.AI_DRAFT.value,
                sync_state=SyncState.READY.value,
                created_at=now,
            )
            db.add(local_conv)
            db.flush()
        else:
            if cust_name and cust_name != "Khách Pancake":
                local_conv.customer_name = cust_name

        kb_turns: list[dict[str, str]] = []
        last_role = ""
        for pm in p_msgs:
            role = str(pm["sender_role"])
            text = str(pm["text"])
            mid = str(pm["id"])
            last_role = role
            kb_turns.append({"sender": role, "text": text})

            ext_msg_id = f"pk_{page_id}_{mid}"[:128]
            src_id = f"pancake:{page_id}:{mid}"[:128]
            if db.query(Message).filter(Message.source_id == src_id).first() is None:
                db.add(
                    Message(
                        id=f"msg_{uuid.uuid4().hex[:10]}",
                        conversation_id=local_conv.id,
                        channel_type=local_conv.channel_type,
                        account_id=acc.id,
                        external_msg_id=ext_msg_id,
                        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if role == "sale" else SenderOrigin.CUSTOMER.value,
                        content_text=text,
                        source_id=src_id,
                        created_at=now,
                    )
                )
                msgs_imported += 1

        # Respect human Sale takeover: if latest Pancake message is from human Sale, lock AI auto-reply
        if last_role == "sale":
            local_conv.handoff_state = HandoffState.HUMAN_ACTIVE.value

        convs_synced += 1
        touched_conv_ids.append(local_conv.id)
        if kb_turns:
            kb_batch.append({"conversation_id": f"pk_{page_id}_{p_cid}", "messages": kb_turns})

    conn.last_synced_at = utcnow()
    conn.updated_at = utcnow()
    db.commit()

    # Refresh Second Brain Customer Profiles for touched conversations
    for cid in touched_conv_ids:
        try:
            refresh_customer_profile(db, conversation_id=cid)
        except Exception:
            pass

    kb_summary: dict[str, Any] = {"kb_examples_added": 0, "skipped_duplicates": 0}
    if also_ingest_kb and kb_batch:
        kb_summary = ingest_pancake_conversations_to_kb(
            db,
            conversations=kb_batch,
            persona_id="ALL",
            approved_by=f"pancake_sync:{page_id}",
        )

    brain_summary: dict[str, Any] | None = None
    if also_learn_brain and msgs_imported > 0:
        try:
            b_root = get_brain_root(None, auto_init=True)
            brain_summary = run_learning_cycle(db, b_root, reason="pancake_sync")
        except Exception as exc:
            brain_summary = {"ok": False, "error": str(exc)}

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "page_id": page_id,
            "conversations_synced": convs_synced,
            "messages_imported": msgs_imported,
            "kb_examples_added": int(kb_summary.get("kb_examples_added", 0)),
            "kb_skipped_duplicates": int(kb_summary.get("skipped_duplicates", 0)),
            "brain_learned": brain_summary,
        }
    )


def verify_pancake_webhook_secret(db: Session, provided_secret: str | None) -> tuple[bool, int, str]:
    """Fail-closed shared secret check for `POST /api/webhooks/pancake`."""
    candidates: list[str] = []
    if settings.pancake_webhook_secret.strip():
        candidates.append(settings.pancake_webhook_secret.strip())
    for row in db.query(ExternalConnection).filter(ExternalConnection.connector_type == "pancake_chat").all():
        sec = str(decrypt_credentials_dict(row.credentials_encrypted).get("webhook_secret") or "").strip()
        if sec and sec not in candidates:
            candidates.append(sec)
    if not candidates:
        return False, 503, "PANCAKE_WEBHOOK_SECRET_NOT_CONFIGURED"
    provided = (provided_secret or "").strip()
    if not provided:
        return False, 401, "PANCAKE_WEBHOOK_SECRET_MISSING"
    if not any(hmac.compare_digest(provided, c) for c in candidates):
        return False, 401, "PANCAKE_WEBHOOK_SECRET_INVALID"
    return True, 200, "OK"


def ingest_pancake_webhook_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Ingest real-time Pancake conversation/message webhook event into CitiLap Inbox."""
    page_id = str(payload.get("page_id") or (payload.get("page") or {}).get("id") or "").strip()
    conv_id = str(
        payload.get("conversation_id")
        or (payload.get("conversation") or {}).get("id")
        or ""
    ).strip()
    if not page_id or not conv_id:
        return {"ok": True, "ingested": 0, "skipped": "missing_page_or_conversation_id"}

    conn = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "pancake_chat",
            ExternalConnection.external_id == page_id,
        )
        .first()
    )
    label = conn.label if conn is not None else f"Pancake Page {page_id}"
    acc = _ensure_pancake_account(db, page_id=page_id, label=label)

    raw_msg_field = payload.get("message")
    msg_obj: dict[str, Any] = raw_msg_field if isinstance(raw_msg_field, dict) else payload
    norm = _normalize_pancake_message(msg_obj, page_id=page_id)
    if norm is None:
        return {"ok": True, "ingested": 0, "skipped": "empty_message"}

    cust_name = str(
        payload.get("customer_name")
        or (payload.get("customer") or {}).get("name")
        or norm["sender_name"]
        or "Khách Pancake"
    )
    ext_thread = f"pancake:{page_id}:{conv_id}"
    now = utcnow()
    local_conv = db.query(Conversation).filter(Conversation.external_thread_id == ext_thread).first()
    if local_conv is None:
        local_conv = Conversation(
            id=f"conv_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_thread_id=ext_thread,
            customer_name=cust_name,
            source_tag=f"src:pancake:{page_id}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value if norm["sender_role"] == "sale" else HandoffState.AI_DRAFT.value,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        db.add(local_conv)
        db.flush()
    elif norm["sender_role"] == "sale":
        local_conv.handoff_state = HandoffState.HUMAN_ACTIVE.value

    ext_msg_id = f"pk_{page_id}_{norm['id']}"[:128]
    src_id = f"pancake:{page_id}:{norm['id']}"[:128]
    if db.query(Message).filter(Message.source_id == src_id).first() is not None:
        return {"ok": True, "ingested": 0, "duplicate": True, "conversation_id": local_conv.id}

    db.add(
        Message(
            id=f"msg_{uuid.uuid4().hex[:10]}",
            conversation_id=local_conv.id,
            channel_type=local_conv.channel_type,
            account_id=acc.id,
            external_msg_id=ext_msg_id,
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if norm["sender_role"] == "sale" else SenderOrigin.CUSTOMER.value,
            content_text=norm["text"],
            source_id=src_id,
            created_at=now,
        )
    )
    if conn is not None:
        conn.last_synced_at = now
    db.commit()

    try:
        refresh_customer_profile(db, conversation_id=local_conv.id)
    except Exception:
        pass

    return {
        "ok": True,
        "ingested": 1,
        "conversation_id": local_conv.id,
        "handoff_state": local_conv.handoff_state,
    }
