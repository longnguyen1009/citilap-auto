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
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from sqlalchemy import inspect, or_, select
from sqlalchemy.orm import Session

from app.autosale.semantic_memory import ingest_pancake_conversations_to_kb
from app.brain import get_brain_root, run_learning_cycle
from app.brain.customer_profiles import refresh_customer_profile
from app.config import settings
from app.connectors.meta_graph import (
    PageThreadConflict,
    claim_page_inbound,
    find_page_echo,
    page_remote_id,
    page_thread_owner,
    reconcile_fanpage_uncertain_task_from_echo,
    record_page_thread,
    sanitize_graph_output,
    store_page_content,
)
from app.connectors.secrets_store import decrypt_credentials_dict, encrypt_credentials_dict
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationTagAssignment,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.core.message_semantics import initial_handoff_state, normalize_thread_kind

DEFAULT_PANCAKE_API_BASE = "https://pages.fm/api"
ALLOWED_PANCAKE_ACTIONS = ("reply_inbox", "reply_comment")

_pancake_ai_lock = threading.Lock()


def _pancake_ai_store_path() -> Path:
    base = Path(settings.connectors_state_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / "pancake_chat_ai.json"


def _read_pancake_ai_map() -> dict[str, bool]:
    fp = _pancake_ai_store_path()
    if not fp.is_file():
        return {}
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k): bool(v) for k, v in raw.items()}
    except Exception:
        return {}


def get_pancake_chat_ai_enabled(thread_key: str | None) -> bool:
    """Return True if AI auto-reply is enabled for this Pancake conversation (default True)."""
    key = str(thread_key or "").strip()
    if not key:
        return True
    with _pancake_ai_lock:
        data = _read_pancake_ai_map()
    return bool(data.get(key, True))


def set_pancake_chat_ai_enabled(thread_key: str, enabled: bool) -> dict[str, Any]:
    """Toggle per-chat AI ('A.I. ở đây') for a Pancake conversation (Javis OS v0.712.5 #2256)."""
    key = str(thread_key or "").strip()
    if not key:
        raise ValueError("MISSING_PANCAKE_THREAD_KEY")
    with _pancake_ai_lock:
        data = _read_pancake_ai_map()
        data[key] = bool(enabled)
        fp = _pancake_ai_store_path()
        fp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(fp, 0o600)
        except OSError:
            pass
    return {"ok": True, "thread_key": key, "ai_enabled": bool(enabled)}


def list_pancake_chat_ai_overrides() -> dict[str, bool]:
    with _pancake_ai_lock:
        return _read_pancake_ai_map()


def _parse_pancake_timestamp(raw_ts: Any) -> datetime | None:
    """Parse Pancake ISO-8601 or unix (sec/ms) timestamp into UTC datetime."""
    if raw_ts is None or raw_ts == "":
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e12:
            val /= 1000.0
        if val > 946684800:
            try:
                return datetime.fromtimestamp(val, tz=UTC)
            except (OverflowError, OSError, ValueError):
                return None
        return None
    s = str(raw_ts).strip()
    if not s:
        return None
    try:
        num = float(s)
        if num > 1e12:
            num /= 1000.0
        if num > 946684800:
            return datetime.fromtimestamp(num, tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _extract_pancake_ad_context(item: dict[str, Any]) -> tuple[str, str]:
    """
    Extract Click-to-Messenger Ad / Post referral context from a Pancake conversation or webhook payload.
    Inspired by Javis OS `ad_card_of` / `post_card`. Returns `(human_note, ad_or_post_id)`.
    """
    if not isinstance(item, dict):
        return "", ""
    raw_pc = item.get("page_customer")
    page_cust: dict[str, Any] = raw_pc if isinstance(raw_pc, dict) else {}
    raw_ref = item.get("referral")
    ref: dict[str, Any] = raw_ref if isinstance(raw_ref, dict) else {}
    raw_ctx = item.get("ads_context_data")
    ctx: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else {}
    raw_ref_ctx = ref.get("ads_context_data")
    if not ctx and isinstance(raw_ref_ctx, dict):
        ctx = raw_ref_ctx

    ad_ids = item.get("ad_ids")
    first_ad = str(ad_ids[0]).strip() if isinstance(ad_ids, list) and ad_ids else ""
    ad_id = str(
        item.get("ad_id")
        or ref.get("ad_id")
        or page_cust.get("ad_id")
        or first_ad
        or ""
    ).strip()[:64]
    post_id = str(
        item.get("post_id")
        or ctx.get("post_id")
        or page_cust.get("post_id")
        or ""
    ).strip()[:64]
    ad_title = str(
        ctx.get("ad_title")
        or item.get("ad_title")
        or item.get("post_title")
        or ""
    ).strip()[:120]
    ref_tag = str(ref.get("ref") or item.get("ref") or "").strip()[:64]

    if not ad_id and not post_id and not ad_title and not ref_tag:
        return "", ""
    parts: list[str] = []
    if ad_title:
        parts.append(ad_title)
    if ad_id:
        parts.append(f"ad_id={ad_id}")
    if post_id:
        parts.append(f"post_id={post_id}")
    if ref_tag:
        parts.append(f"ref={ref_tag}")
    note = f"[Khách từ quảng cáo/bài viết Pancake: {', '.join(parts)}]"
    return note, (ad_id or post_id or ref_tag)


def _sync_pancake_tags_to_conversation(
    db: Session,
    *,
    conversation_id: str,
    tag_names: list[str],
    tag_colors: dict[str, str] | None = None,
) -> int:
    """Idempotently mirror Pancake conversation tags into `ConversationTagAssignment`."""
    if not tag_names:
        return 0
    try:
        if not inspect(db.connection()).has_table(ConversationTagAssignment.__tablename__):
            return 0
    except Exception:
        return 0

    existing_keys = {
        row.tag_key
        for row in db.query(ConversationTagAssignment)
        .filter(ConversationTagAssignment.conversation_id == conversation_id)
        .all()
    }
    added = 0
    palette = tag_colors or {}
    for raw_tag in tag_names[:12]:
        label = re.sub(r"\s+", " ", str(raw_tag or "")).strip()[:80]
        if not label:
            continue
        slug = re.sub(r"[^a-z0-9_]+", "_", label.lower()).strip("_")
        if not slug:
            slug = f"pk_{hashlib.sha256(label.encode('utf-8')).hexdigest()[:10]}"
        tag_key = slug[:48]
        if tag_key in existing_keys:
            continue
        existing_keys.add(tag_key)
        color = str(palette.get(label) or "#f59e0b").strip()[:24]
        if not color.startswith("#"):
            color = "#f59e0b"
        db.add(
            ConversationTagAssignment(
                id=f"ctag_{uuid.uuid4().hex[:10]}",
                conversation_id=conversation_id,
                tag_key=tag_key,
                tag_label=label,
                tag_color=color,
            )
        )
        added += 1
    return added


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
    verb = method.upper()
    is_write = verb in ("POST", "PUT", "PATCH", "DELETE")
    try:
        resp = cli.request(verb, url, params=params, json=json_body)
        status = int(resp.status_code)
        try:
            raw = resp.json()
            if isinstance(raw, dict):
                data: dict[str, Any] = raw
                json_valid = True
            elif isinstance(raw, list):
                data = {"data": raw}
                json_valid = True
            else:
                data = {"error": f"INVALID_JSON_RESPONSE:{status}"}
                json_valid = False
        except Exception:
            data = {"error": f"NON_JSON_RESPONSE:{status}"}
            json_valid = False
        if not json_valid:
            if is_write and (200 <= status < 300 or status >= 500):
                data["_transport_uncertain"] = True
            return False, status, data
        ok = 200 <= status < 300 and data.get("success") is not False and not data.get("error")
        if not ok and is_write and status >= 500:
            data["_transport_uncertain"] = True
        return ok, status, data
    except Exception as exc:
        err_data: dict[str, Any] = {"error": f"TRANSPORT_ERROR:{type(exc).__name__}"}
        if is_write:
            err_data["_transport_uncertain"] = True
        return False, 0, err_data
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


def _resolve_pancake_connection(
    db: Session,
    connection_id: str | None = None,
    *,
    account_id: str | None = None,
) -> ExternalConnection | None:
    if account_id is not None:
        if not connection_id:
            return None
        rows = (
            db.query(ExternalConnection)
            .filter(
                ExternalConnection.connector_type == "pancake_chat",
                ExternalConnection.account_id == account_id,
                or_(
                    ExternalConnection.id == connection_id,
                    ExternalConnection.external_id == connection_id,
                ),
            )
            .all()
        )
        exact_id = [r for r in rows if r.id == connection_id]
        if exact_id:
            return exact_id[0] if len(exact_id) == 1 else None
        return rows[0] if len(rows) == 1 else None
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
    perm_level: str = "full",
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
    del perm_level  # Read-only mode removed for Sale chat connectors; safety is enforced by STOP_ALL & Account status.
    clean_perm = "full"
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


def check_pancake_connection_health(
    db: Session,
    *,
    connection_id: str | None = None,
    page_id: str = "",
    page_access_token: str = "",
    api_base_url: str = "",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Ported from Javis OS #2037 ("redesign the Pancake page check"):
    Probe both `/public_api/v1/pages/{page_id}/tags` and `/public_api/v2/pages/{page_id}/conversations?page_size=1`
    for either an already-saved Pancake connection OR raw pre-connect credentials.
    Updates `conn.health_json` and `conn.status` when `connection_id` is given.
    """
    conn: ExternalConnection | None = None
    has_webhook_secret = False
    if connection_id:
        conn = _resolve_pancake_connection(db, connection_id)
        if conn is None:
            return {"ok": False, "healthy": False, "error": f"PANCAKE_CONNECTION_NOT_FOUND:{connection_id}"}
        pid, ptok, base = _get_pancake_creds(conn)
        creds = decrypt_credentials_dict(conn.credentials_encrypted)
        has_webhook_secret = bool(str(creds.get("webhook_secret") or "").strip())
    else:
        pid = (page_id or "").strip()
        ptok = (page_access_token or "").strip()
        try:
            base = _validate_pancake_base_url(api_base_url)
        except ValueError as exc:
            return {"ok": False, "healthy": False, "error": str(exc)}

    if not pid or not ptok:
        return {"ok": False, "healthy": False, "page_id": pid, "error": "Thiếu Page ID hoặc Page Access Token."}

    ok_tags, st_tags, tags_data = _pancake_request(
        "GET",
        f"{base}/public_api/v1/pages/{pid}/tags",
        params={"page_access_token": ptok},
        client=client,
    )
    ok_convs, st_convs, convs_data = _pancake_request(
        "GET",
        f"{base}/public_api/v2/pages/{pid}/conversations",
        params={"page_access_token": ptok, "page_size": 1},
        client=client,
    )

    tags_list = (tags_data.get("tags") or tags_data.get("data") or []) if ok_tags else []
    convs_list = (convs_data.get("conversations") or convs_data.get("data") or []) if ok_convs else []
    healthy = bool(ok_tags or ok_convs)
    err_msg = ""
    if not healthy:
        err_msg = _explain_pancake_error(
            convs_data if st_convs else tags_data,
            st_convs or st_tags,
            "Không thể kết nối tới Pancake Page",
        )

    checked_at = utcnow().isoformat()
    health_payload: dict[str, Any] = {
        "ok": healthy,
        "healthy": healthy,
        "connection_id": conn.id if conn is not None else "",
        "page_id": pid,
        "tags_ok": bool(ok_tags),
        "conversations_ok": bool(ok_convs),
        "tags_count": len(tags_list) if isinstance(tags_list, list) else 0,
        "sample_conversations": len(convs_list) if isinstance(convs_list, list) else 0,
        "has_webhook_secret": has_webhook_secret,
        "checked_at": checked_at,
        "error": err_msg,
    }
    if conn is not None:
        conn.health_json = json.dumps(health_payload, ensure_ascii=False)
        if healthy:
            conn.status = "CONNECTED"
        elif (st_convs in (401, 403)) or (st_tags in (401, 403)):
            conn.status = "NEEDS_AUTH"
        else:
            conn.status = "ERROR"
        conn.updated_at = utcnow()
        db.commit()
    return sanitize_graph_output(health_payload)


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



def _pancake_peer_kind(item: dict[str, Any]) -> str:
    """Use explicit Pancake participant/type fields. Customer name never decides group status."""
    explicit = normalize_thread_kind(item.get("is_group")) or normalize_thread_kind(
        item.get("conversation_type") or item.get("thread_type") or item.get("chat_type")
    )
    if explicit:
        return explicit
    members = item.get("participants") or item.get("members") or item.get("customers")
    if isinstance(members, list) and len(members) > 1:
        return "GROUP"
    return "PERSON"


def _verified_meta_thread(item: dict[str, Any], page_id: str) -> str:
    """A provider-qualified thread or explicit Page-scoped ID identifies a Facebook DM."""
    if (str(item.get("platform") or item.get("page_platform") or "facebook").lower() != "facebook"
            or str(item.get("type") or "INBOX").upper() != "INBOX" or _pancake_peer_kind(item) != "PERSON"):
        return ""
    for key in ("meta_thread_id", "facebook_thread_id", "facebook_conversation_id"):
        value = page_remote_id(item.get(key))
        if value.startswith(f"meta_msg:{page_id}:") and page_remote_id(value.split(":", 2)[2]):
            return value
    customer = item.get("customer")
    if not isinstance(customer, dict):
        customers = item.get("customers")
        customer = customers[0] if isinstance(customers, list) and len(customers) == 1 else {}
    psid = page_remote_id(item.get("psid") or item.get("customer_psid") or item.get("page_scoped_id")
                          or (customer.get("psid") if isinstance(customer, dict) else None))
    return f"meta_msg:{page_id}:{psid}" if psid and psid != page_id else ""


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

    safe_limit = max(1, min(200, int(limit)))
    per_page = min(50, safe_limit)
    max_pages = max(1, (safe_limit + per_page - 1) // per_page)

    partial_read = False
    raw_convs: list[Any] = []
    seen_conv_ids: set[str] = set()
    for page_num in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "page_access_token": page_token,
            "page_size": per_page,
        }
        if page_num > 1:
            params["page_number"] = page_num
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
            if page_num == 1:
                return {"ok": False, "error": _explain_pancake_error(data, status, "Không đọc được hội thoại Pancake")}
            partial_read = True
            break

        page_items = data.get("conversations", data.get("data"))
        if not isinstance(page_items, list):
            partial_read = True
            break
        if not page_items:
            break
        added_this_page = 0
        for it in page_items:
            if isinstance(it, dict):
                cid_str = str(it.get("id") or "").strip()
                if cid_str and cid_str not in seen_conv_ids:
                    seen_conv_ids.add(cid_str)
                    raw_convs.append(it)
                    added_this_page += 1
        if added_this_page == 0 or len(page_items) < per_page or len(raw_convs) >= safe_limit:
            break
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
        tag_colors: dict[str, str] = {}
        if isinstance(raw_tags, list):
            for t in raw_tags:
                if isinstance(t, dict):
                    t_lbl = str(t.get("text") or t.get("name") or t.get("id") or "").strip()
                    if t_lbl:
                        tag_names.append(t_lbl)
                        if t.get("color"):
                            tag_colors[t_lbl] = str(t["color"])
                elif t is not None:
                    t_lbl = str(t).strip()
                    if t_lbl:
                        tag_names.append(t_lbl)
        ad_note, ad_ref_id = _extract_pancake_ad_context(item)
        convs.append(
            {
                "id": cid,
                "customer_id": cust_id,
                "meta_thread_id": _verified_meta_thread(item, page_id),
                "customer_name": cust_name,
                "snippet": str(item.get("snippet") or item.get("last_message") or "")[:300],
                "type": str(item.get("type") or "INBOX"),
                "peer_kind": _pancake_peer_kind(item),
                "platform": str(item.get("platform") or item.get("page_platform") or "facebook"),
                "unread_count": int(item.get("unread_count") or 0),
                "tags": [t for t in tag_names if t],
                "tag_colors": tag_colors,
                "ad_context": ad_note,
                "ad_ref_id": ad_ref_id,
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
            "partial_read": partial_read,
        }
    )


def _normalize_pancake_message(raw_msg: dict[str, Any], *, page_id: str) -> dict[str, Any] | None:
    from app.connectors.meta_graph import sanitize_safe_https_attachment_url

    if page_remote_id(raw_msg.get("page_id", page_id)) != page_id:
        return None
    mid = page_remote_id(raw_msg.get("id"))
    raw_caption = str(raw_msg.get("original_message") or raw_msg.get("message") or raw_msg.get("text") or "").strip()
    attachments_raw = raw_msg.get("attachments")
    attachments = attachments_raw if isinstance(attachments_raw, list) else []
    att_lines: list[str] = []
    for att in attachments[:10]:
        if not isinstance(att, dict):
            continue
        att_type = str(att.get("type") or att.get("mime_type") or "").strip().lower()
        raw_url = (
            att.get("url")
            or att.get("orig_url")
            or att.get("file_url")
            or att.get("preview_url")
            or ((att.get("image_data") or {}).get("url") if isinstance(att.get("image_data"), dict) else None)
            or ""
        )
        safe_url = sanitize_safe_https_attachment_url(str(raw_url or "").strip())
        if att.get("sticker_id") or att_type == "sticker":
            att_lines.append("[Sticker từ Pancake]")
        elif att_type in ("photo", "image") or att_type.startswith("image/") or (
            not att_type and safe_url and safe_url.lower().split("?", 1)[0].endswith((".jpg", ".jpeg", ".png", ".webp", ".gif"))
        ):
            if safe_url:
                att_lines.append(f"[Ảnh đính kèm: Ảnh Pancake]({safe_url})")
            else:
                att_lines.append("[Ảnh đính kèm từ Pancake (URL không hợp lệ hoặc bị ẩn)]")
        elif att_type == "video" or att_type.startswith("video/"):
            att_lines.append(f"[Video đính kèm]({safe_url})" if safe_url else "[Video đính kèm từ Pancake]")
        elif att_type == "audio" or att_type.startswith("audio/"):
            att_lines.append(f"[Âm thanh đính kèm]({safe_url})" if safe_url else "[Âm thanh đính kèm từ Pancake]")
        else:
            att_lines.append(f"[Tệp đính kèm]({safe_url})" if safe_url else "[Tệp đính kèm từ Pancake]")

    att_count = len(att_lines)
    if not raw_caption and att_count == 0:
        return None
    parts = ([raw_caption] if raw_caption else []) + att_lines
    text = "\n".join(parts).strip()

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
    native_mid = page_remote_id(raw_msg.get("facebook_message_id") or raw_msg.get("mid"))
    if not native_mid and mid.startswith(("m_", "mid.")):
        native_mid = mid
    mid = mid or native_mid
    if not mid or len(mid) > 128 or len(native_mid) > 128:
        return None

    return {
        "id": mid,
        "native_mid": native_mid,
        "reply_to_id": raw_msg.get("reply_to_id") or raw_msg.get("reply_to"),
        "sender_role": role,
        "sender_name": from_name or ("Sale CitiLap" if role == "sale" else "Khách hàng"),
        "text": text,
        "raw_caption": raw_caption,
        "inserted_at": str(raw_msg.get("inserted_at") or raw_msg.get("created_at") or ""),
        "attachments_count": att_count,
        "msgType": ",".join(str(a.get("type") or a.get("mime_type") or "") for a in attachments if isinstance(a, dict))[:120],
        "attachments": attachments[:10],
        "sender_id": from_id,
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

    raw_msgs = data.get("messages", data.get("data"))
    if not isinstance(raw_msgs, list):
        return {"ok": False, "error": "PANCAKE_INVALID_MESSAGES"}
    safe_limit = max(1, min(100, int(limit)))
    normalized: list[dict[str, Any]] = []
    for m in raw_msgs[:safe_limit]:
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
    account_id: str | None = None,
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

    conn = (
        _resolve_pancake_connection(db, connection_id, account_id=account_id)
        if account_id is not None
        else _resolve_pancake_connection(db, connection_id)
    )
    if conn is None:
        return {"ok": False, "error": "Chưa kết nối Pancake Hội thoại nào."}
    if account_id is not None and conn.account_id != account_id:
        return {"ok": False, "error": f"PANCAKE_CONNECTION_ACCOUNT_MISMATCH:{account_id}"}
    if not conn.enabled:
        return {"ok": False, "error": "Kết nối Pancake đang tạm tắt."}
    if account_id is not None and conn.status != "CONNECTED":
        return {"ok": False, "error": f"PANCAKE_CONNECTION_NOT_CONNECTED:{conn.id}"}

    target_acc_id = account_id or conn.account_id
    if target_acc_id:
        acc = (
            db.execute(
                select(Account)
                .where(Account.id == target_acc_id)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        if account_id is not None and acc is None:
            return {"ok": False, "error": f"ACCOUNT_STOPPED:{account_id}"}
        if account_id is not None and acc is not None and acc.channel_type != ChannelType.FANPAGE.value:
            return {"ok": False, "error": "PANCAKE_CHANNEL_MISMATCH"}
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_STOPPED:{acc.id}"}

    clean_cid = (conversation_id or "").strip()
    raw_msg_text = (message or "").strip()
    clean_action = (action or "reply_inbox").strip().lower()
    if not clean_cid or not raw_msg_text:
        return {"ok": False, "error": "Thiếu conversation_id hoặc nội dung tin nhắn."}
    if clean_action not in ALLOWED_PANCAKE_ACTIONS:
        return {"ok": False, "error": f"INVALID_ACTION:{clean_action}"}

    # Strip internal `[Ảnh đính kèm: ...](/api/media/files/<id>)` tags so raw server paths never leak to Pancake customers,
    # and resolve public R2 / HTTPS image URLs (`content_urls`) when attached!
    import re as _re

    from app.catalog.r2_storage import build_r2_public_url
    from app.connectors.meta_graph import sanitize_safe_https_attachment_url
    from app.core.models import MediaAsset

    img_pat = _re.compile(r"\[Ảnh đính kèm:[^\]]*\]\(/api/media/files/([A-Za-z0-9_-]+)\)")
    media_ids = img_pat.findall(raw_msg_text)[:4]
    clean_msg = img_pat.sub("", raw_msg_text).strip()
    content_urls: list[str] = []
    pub_base = (settings.meta_oauth_public_base_url or "").strip().rstrip("/")
    for mid_asset in media_ids:
        asset_row = db.get(MediaAsset, mid_asset)
        if asset_row is None:
            return {"ok": False, "error": f"MISSING_MEDIA_ASSET:{mid_asset}"}
        pub_img_url = build_r2_public_url(asset_row.file_name)
        if not pub_img_url and pub_base.startswith("https://"):
            pub_img_url = f"{pub_base}/api/media/files/{asset_row.id}"
        safe_pub_url = sanitize_safe_https_attachment_url(pub_img_url)
        if not safe_pub_url:
            return {"ok": False, "error": f"MISSING_PUBLIC_IMAGE_URL:{mid_asset} (cấu hình R2 hoặc HTTPS Tunnel để gửi ảnh qua Pancake)"}
        content_urls.append(safe_pub_url)

    if not clean_msg and not content_urls:
        return {"ok": False, "error": "Thiếu nội dung chữ hoặc URL ảnh công khai để gửi qua Pancake."}

    page_id, page_token, base = _get_pancake_creds(conn)
    if not page_id or not page_token:
        return {"ok": False, "error": "Thiếu thông tin xác thực Pancake."}

    ext_thread = f"pancake:{page_id}:{clean_cid}"
    conv_stmt = select(Conversation).where(Conversation.external_thread_id == ext_thread)
    if account_id is not None:
        conv_stmt = conv_stmt.where(Conversation.account_id == account_id)
    local_conv = (
        db.execute(conv_stmt.execution_options(populate_existing=True))
        .scalars()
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
    if content_urls:
        payload["content_urls"] = content_urls
    if clean_action == "reply_comment" and comment_id and comment_id.strip():
        payload["parent_id"] = comment_id.strip()

    ok, status, data = _pancake_request(
        "POST",
        f"{base}/public_api/v2/pages/{page_id}/conversations/{clean_cid}/messages",
        params={"page_access_token": page_token},
        json_body=payload,
        client=client,
    )
    sub = data.get("data") if isinstance(data, dict) else None
    explicit_uncertain = isinstance(data, dict) and (
        data.get("_transport_uncertain") is True
        or data.get("uncertain") is True
        or (isinstance(sub, dict) and sub.get("uncertain") is True)
    )
    if explicit_uncertain:
        return {
            "ok": False,
            "uncertain": True,
            "error": "PANCAKE_SEND_UNCERTAIN",
        }
    if not ok:
        return {
            "ok": False,
            "uncertain": False,
            "error": _explain_pancake_error(data, status, "Gửi tin qua Pancake thất bại"),
        }

    receipt_ambiguous = (
        not isinstance(data, dict)
        or data.get("ok") is False
        or (
            isinstance(sub, dict)
            and (
                sub.get("ok") is False
                or sub.get("success") is False
                or bool(sub.get("error"))
            )
        )
    )
    sent_id = ""
    if not receipt_ambiguous:
        id_candidates = [data.get("id")]
        if isinstance(sub, dict):
            id_candidates.append(sub.get("id"))
        for val in id_candidates:
            if isinstance(val, bool):
                continue
            if isinstance(val, int):
                sent_id = str(val)
                break
            if isinstance(val, str) and val.strip():
                sent_id = val.strip()
                break
    if not sent_id:
        return {
            "ok": False,
            "uncertain": True,
            "error": "PANCAKE_SEND_UNCERTAIN" if receipt_ambiguous else "PANCAKE_SEND_UNCONFIRMED",
        }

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


def _pancake_message_refs(
    db: Session, conv: Conversation, page: str, message: dict[str, Any],
) -> tuple[str, str, Message | None]:
    mid = message["id"]
    suffix = mid if len(f"pancake:{page}:{mid}") <= 128 else hashlib.sha256(mid.encode()).hexdigest()
    external_id = f"pk_{page}_{suffix}"
    source_id = f"pancake:{page}:{suffix}"
    matches = (Message.source_id == source_id) | (Message.external_msg_id == external_id)
    if conv.external_thread_id.startswith("meta_msg:") and message["native_mid"]:
        matches |= (Message.conversation_id == conv.id) & (Message.external_msg_id == message["native_mid"])
    existing = db.query(Message).filter(
        Message.channel_type == conv.channel_type, Message.account_id == conv.account_id,
        matches,
    ).first()
    if existing is None and message["sender_role"] == "sale":
        local = conv.external_thread_id.startswith("pancake:")
        echo_id = mid if local else message.get("native_mid")
        existing = find_page_echo(db, conv, echo_id) if echo_id else None
        if existing and local:
            existing.source_id = source_id
            if existing.external_msg_id.startswith(("m_hum_ui_", "m_desk_", "m_ai_", "pk_out_")):
                existing.external_msg_id = external_id
    if existing and existing.conversation_id == conv.id and message["native_mid"]:
        # A later delivery may be the first one carrying both provider IDs.
        claim_page_inbound(db, page, message["native_mid"], conv.id)
    return external_id, source_id, existing


def sync_pancake_to_inbox_and_kb(
    db: Session,
    *,
    connection_id: str | None = None,
    limit_conversations: int = 15,
    limit_messages_per_conv: int = 30,
    also_ingest_kb: bool = True,
    also_learn_brain: bool = False,
    since_utc: datetime | None = None,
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
    if not page_id or ":" in page_id or (conn.external_id and conn.external_id != page_id):
        return {"ok": False, "error": "PANCAKE_PAGE_MISMATCH"}
    acc = db.get(Account, conn.account_id) if conn.account_id else None
    if acc is None:
        acc = _ensure_pancake_account(db, page_id=page_id, label=conn.label)
        conn.account_id = acc.id
        db.flush()

    cutoff_utc: datetime | None = None
    if since_utc is not None:
        cutoff_utc = since_utc.replace(tzinfo=UTC) if since_utc.tzinfo is None else since_utc.astimezone(UTC)

    effective_conv_limit = max(1, min(200, int(limit_conversations)))
    if cutoff_utc is not None and effective_conv_limit < 100:
        effective_conv_limit = 100

    conv_res = pancake_list_conversations(
        db,
        connection_id=conn.id,
        limit=effective_conv_limit,
        client=client,
    )
    if not conv_res.get("ok"):
        return conv_res

    conversations = conv_res.get("conversations") or []
    partial_read = bool(conv_res.get("partial_read"))
    # Expand the next poll when every slot could have been filled since the previous scan.
    oldest = _parse_pancake_timestamp(conversations[-1].get("updated_at")) if conversations else None
    last = conn.last_synced_at
    widen = bool(len(conversations) >= effective_conv_limit and effective_conv_limit < 100
                 and oldest and (not last or oldest >= last.replace(tzinfo=UTC)))
    convs_synced = 0
    msgs_imported = 0
    msgs_deduped = 0
    reconciled_uncertain = 0
    kb_batch: list[dict[str, Any]] = []
    touched_conv_ids: list[str] = []
    latest_customer_text_by_conv: dict[str, tuple[str, datetime | None, str | None]] = {}

    from app.autosale.inbox_pro import (
        mark_conversation_unread,
        can_reply_to_import,
        trigger_ai_for_inbound_conversation,
    )

    for c_item in conversations:
        if cutoff_utc is not None and c_item.get("updated_at"):
            conv_upd_ts = _parse_pancake_timestamp(c_item.get("updated_at"))
            if conv_upd_ts is not None and conv_upd_ts < cutoff_utc:
                continue
        p_cid = str(c_item["id"])
        cust_id = str(c_item.get("customer_id") or "")
        cust_name = str(c_item.get("customer_name") or "Khách Pancake")
        ext_thread = f"pancake:{page_id}:{p_cid}"

        msg_res = pancake_get_messages(
            db,
            conversation_id=p_cid,
            customer_id=cust_id or None,
            connection_id=conn.id,
            limit=max(1, min(100, int(limit_messages_per_conv))),
            client=client,
        )
        if not msg_res.get("ok"):
            partial_read = True
            continue
        p_msgs = msg_res.get("messages") or []
        if not p_msgs:
            continue
        if len(p_msgs) >= limit_messages_per_conv and limit_messages_per_conv < 100:
            first = _parse_pancake_timestamp(p_msgs[0].get("inserted_at"))
            if first and (not last or first >= last.replace(tzinfo=UTC)):
                widen = True

        peer_kind = str(c_item.get("peer_kind") or "PERSON")
        meta_thread = _verified_meta_thread(c_item, page_id)
        try:
            local_conv = page_thread_owner(
                db, acc.id, ext_thread, [pm["native_mid"] for pm in p_msgs], meta_thread=meta_thread,
            )
        except PageThreadConflict:
            partial_read = True
            continue
        ad_ref_id = str(c_item.get("ad_ref_id") or "").strip()
        src_tag = f"src:pancake:{page_id}|ad:{ad_ref_id}"[:128] if ad_ref_id else f"src:pancake:{page_id}"
        now = utcnow()
        new_thread = local_conv is None
        before = msgs_imported
        if local_conv is None:
            local_conv = Conversation(
                id=f"conv_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_thread_id=ext_thread,
                customer_name=cust_name,
                source_tag=src_tag,
                handoff_state=initial_handoff_state(acc.messenger_mode),
                sync_state=SyncState.READY.value,
                created_at=now,
            )
            db.add(local_conv)
            db.flush()
        elif local_conv.external_thread_id == ext_thread and cust_name and cust_name != "Khách Pancake":
            local_conv.customer_name = cust_name

        record_page_thread(
            db, local_conv, ext_thread, peer_kind=peer_kind, customer_id=cust_id,
            display_name=cust_name, meta_thread=meta_thread,
        )

        kb_turns: list[dict[str, str]] = []
        last_role = ""
        last_sale_was_ai_echo = False
        for pm in p_msgs:
            role = str(pm["sender_role"])
            text = str(pm["text"])
            mid = str(pm["id"])
            latest_customer_text_by_conv.pop(local_conv.id, None)
            last_role = role
            last_sale_was_ai_echo = False
            sent_at = _parse_pancake_timestamp(pm.get("inserted_at"))
            msg_ts = sent_at or utcnow()
            if cutoff_utc is not None and pm.get("inserted_at") and msg_ts < cutoff_utc:
                continue
            # Coalesce consecutive bubbles from the same speaker so multi-message chats pair cleanly for KB learning
            if kb_turns and kb_turns[-1]["sender"] == role:
                kb_turns[-1]["text"] = f"{kb_turns[-1]['text']}\n{text}".strip()[:3500]
            else:
                kb_turns.append({"sender": role, "text": text[:3500]})

            if role == "sale":
                echo_id = mid if local_conv.external_thread_id.startswith("pancake:") else str(pm.get("native_mid") or "")
                if echo_id:
                    rec = reconcile_fanpage_uncertain_task_from_echo(
                        db,
                        conv=local_conv,
                        page_id=page_id,
                        provider_msg_id=echo_id,
                        source="pancake_poll_echo",
                        is_outbound_echo=True,
                        echo_page_id=page_id,
                        echo_thread_id=ext_thread,
                        echo_timestamp_utc=sent_at,
                    )
                    if rec.get("resolved"):
                        reconciled_uncertain += 1
            ext_msg_id, src_id, existing_pk = _pancake_message_refs(db, local_conv, page_id, pm)
            if existing_pk is not None and role == "sale" and existing_pk.sender_origin == SenderOrigin.AI.value:
                last_sale_was_ai_echo = True
            if existing_pk is not None:
                msgs_deduped += 1
            if existing_pk is None and pm.get("native_mid"):
                if not claim_page_inbound(db, page_id, pm["native_mid"], local_conv.id):
                    msgs_deduped += 1
                    continue
            if existing_pk is None:
                stored_message = Message(
                    id=f"msg_{uuid.uuid4().hex[:10]}",
                    conversation_id=local_conv.id,
                    channel_type=local_conv.channel_type,
                    account_id=local_conv.account_id,
                    external_msg_id=ext_msg_id,
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if role == "sale" else SenderOrigin.CUSTOMER.value,
                    content_text=text,
                    source_id=src_id,
                    created_at=msg_ts,
                )
                db.add(stored_message)
                store_page_content(
                    db, stored_message, pm, conn=conn, thread=ext_thread, mid=mid,
                    caption=pm["raw_caption"], sender_id=pm["sender_id"], sender_name=pm["sender_name"],
                    historical=sent_at is None or (now - sent_at).total_seconds() > 3600,
                )
                db.flush()
                local_conv.context_version = (local_conv.context_version or 1) + 1
                if role != "sale":
                    from app.autosale.closing_suite import capture_customer_phones_from_text

                    mark_conversation_unread(db, local_conv.id, increment=True, commit=False)
                    latest_customer_text_by_conv[local_conv.id] = (text, sent_at, ext_msg_id)
                    capture_customer_phones_from_text(
                        db,
                        text=text,
                        conversation_id=local_conv.id,
                        channel_type=local_conv.channel_type,
                        customer_name=cust_name,
                        source_label=f"Pancake {conn.label}",
                        account_id=local_conv.account_id,
                        commit=False,
                    )
                msgs_imported += 1

        if new_thread and msgs_imported == before:
            db.delete(local_conv)
            db.flush()
            continue

        c_tags = [str(t) for t in (c_item.get("tags") or []) if str(t).strip()]
        if c_tags:
            _sync_pancake_tags_to_conversation(
                db,
                conversation_id=local_conv.id,
                tag_names=c_tags,
                tag_colors=c_item.get("tag_colors") if isinstance(c_item.get("tag_colors"), dict) else None,
            )

        # Respect human Sale takeover only when the latest sale reply was NOT an AI-origin echo
        if last_role == "sale" and not last_sale_was_ai_echo:
            local_conv.handoff_state = HandoffState.HUMAN_ACTIVE.value

        convs_synced += 1
        touched_conv_ids.append(local_conv.id)
        if kb_turns:
            kb_batch.append({"conversation_id": f"pk_{page_id}_{p_cid}", "messages": kb_turns[:200]})

    if not partial_read:
        conn.last_synced_at = utcnow()
    conn.updated_at = utcnow()
    db.commit()

    if msgs_imported > 0 or reconciled_uncertain > 0:
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(source="pancake_poll", imported=msgs_imported)

    for cid, (cust_txt, sent_at, ext_mid) in latest_customer_text_by_conv.items():
        if partial_read or not can_reply_to_import(db, cid, sent_at):
            continue
        conv_chk = db.get(Conversation, cid)
        if conv_chk is not None and not get_pancake_chat_ai_enabled(conv_chk.external_thread_id):
            continue
        try:
            trigger_ai_for_inbound_conversation(
                db, conversation_id=cid, customer_text=cust_txt, event_id=ext_mid, commit=True
            )
        except Exception:
            pass

    # Refresh Second Brain Customer Profiles & mirror to Chatwoot (when live Chatwoot token configured)
    from app.transport.chatwoot import sync_single_conversation_to_chatwoot

    cw_mirrored = 0
    for cid in touched_conv_ids:
        try:
            refresh_customer_profile(db, conversation_id=cid, on_sync=True)
        except Exception:
            pass
        if client is None and settings.chatwoot_api_access_token.strip():
            conv_row = db.get(Conversation, cid)
            if conv_row is not None:
                cw_res = sync_single_conversation_to_chatwoot(db, conv_row)
                if cw_res.get("ok"):
                    cw_mirrored += 1

    kb_summary: dict[str, Any] = {"kb_examples_added": 0, "skipped_duplicates": 0}
    if also_ingest_kb and kb_batch:
        kb_summary = ingest_pancake_conversations_to_kb(
            db,
            conversations=kb_batch[:200],
            persona_id="ALL",
            approved_by=f"pancake_sync:{page_id}",
            train_ratio=1.0,
        )

    brain_summary: dict[str, Any] | None = None
    if also_learn_brain and (msgs_imported > 0 or kb_batch):
        try:
            from app.brain.learner import mine_golden_sales_exemplars

            b_root = get_brain_root(None, auto_init=True)
            golden_res = mine_golden_sales_exemplars(db, b_root, limit_conversations=100, distill_to_brain=True)
            learn_res = run_learning_cycle(db, b_root, reason="pancake_sync")
            brain_summary = {"golden_exemplars": golden_res, "cycle": learn_res}
        except Exception as exc:
            brain_summary = {"ok": False, "error": str(exc)}

    return sanitize_graph_output(
        {
            "ok": True,
            "connection_id": conn.id,
            "page_id": page_id,
            "conversations_synced": convs_synced,
            "messages_imported": msgs_imported,
            "deduped_messages": msgs_deduped,
            "reconciled_uncertain": int(reconciled_uncertain),
            "partial_read": partial_read,
            "widen": widen,
            "chatwoot_conversations_mirrored": cw_mirrored,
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
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.inbox_pro import (
        clear_conversation_ai_draft,
        get_account_yield_minutes,
        is_likely_channel_auto_greeting,
        mark_conversation_read,
        mark_conversation_unread,
        record_human_yield_window,
        can_reply_to_import,
        trigger_ai_for_inbound_conversation,
    )
    from app.core.models import Task, TaskOrigin, TaskStatus

    raw_page: Any = payload.get("page")
    raw_conversation: Any = payload.get("conversation")
    page: dict[str, Any] = cast(dict[str, Any], raw_page) if isinstance(raw_page, dict) else {}
    conversation: dict[str, Any] = cast(dict[str, Any], raw_conversation) if isinstance(raw_conversation, dict) else {}
    page_id = page_remote_id(payload.get("page_id") or page.get("id"))
    conv_id = page_remote_id(payload.get("conversation_id") or conversation.get("id"))
    if not page_id or ":" in page_id or not conv_id:
        return {"ok": True, "ingested": 0, "skipped": "missing_page_or_conversation_id"}
    if (page_remote_id(page.get("id", page_id)) != page_id
            or page_remote_id(conversation.get("page_id", page_id)) != page_id
            or page_remote_id(conversation.get("id", conv_id)) != conv_id):
        return {"ok": True, "ingested": 0, "skipped": "conflicting_page_thread"}

    conn = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "pancake_chat",
            ExternalConnection.external_id == page_id,
        )
        .first()
    )
    label = conn.label if conn is not None else f"Pancake Page {page_id}"
    acc = db.get(Account, conn.account_id) if conn and conn.account_id else None
    if acc is None:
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
    sent_at = _parse_pancake_timestamp(norm.get("inserted_at"))
    msg_ts = sent_at or utcnow()
    _ad_note, ad_ref_id = _extract_pancake_ad_context(payload)
    wh_source_tag = f"src:pancake:{page_id}|ad:{ad_ref_id}"[:128] if ad_ref_id else f"src:pancake:{page_id}"
    info = {**payload, **conversation}
    peer_kind = _pancake_peer_kind(info)
    meta_thread = _verified_meta_thread(info, page_id)
    try:
        local_conv = page_thread_owner(db, acc.id, ext_thread, [norm["native_mid"]], meta_thread=meta_thread)
    except PageThreadConflict:
        return {"ok": True, "ingested": 0, "skipped": "conflicting_page_thread"}
    new_thread = local_conv is None
    if local_conv is None:
        local_conv = Conversation(
            id=f"conv_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_thread_id=ext_thread,
            customer_name=cust_name,
            source_tag=wh_source_tag,
            handoff_state=initial_handoff_state(acc.messenger_mode, is_echo=norm["sender_role"] == "sale"),
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        db.add(local_conv)
        db.flush()

    record_page_thread(
        db, local_conv, ext_thread, peer_kind=peer_kind, display_name=cust_name,
        customer_id=str(info.get("customer_id") or ""), meta_thread=meta_thread,
    )
    reconciled_wh = False
    if norm["sender_role"] == "sale":
        echo_id = norm["id"] if local_conv.external_thread_id.startswith("pancake:") else str(norm.get("native_mid") or "")
        if echo_id:
            rec = reconcile_fanpage_uncertain_task_from_echo(
                db,
                conv=local_conv,
                page_id=page_id,
                provider_msg_id=echo_id,
                source="pancake_webhook_echo",
                is_outbound_echo=True,
                echo_page_id=page_id,
                echo_thread_id=ext_thread,
                echo_timestamp_utc=sent_at,
            )
            reconciled_wh = bool(rec.get("resolved"))
    ext_msg_id, src_id, existing_msg = _pancake_message_refs(db, local_conv, page_id, norm)
    if existing_msg is not None or (norm["native_mid"] and not claim_page_inbound(db, page_id, norm["native_mid"], local_conv.id)):
        if new_thread:
            db.delete(local_conv)
        db.commit()
        if reconciled_wh:
            from app.core.realtime_bus import publish_inbox_event

            publish_inbox_event(conv_id=local_conv.id, source="pancake_webhook", imported=0)
        return {"ok": True, "ingested": 0, "duplicate": True, "reconciled_uncertain": int(reconciled_wh),
                "conversation_id": existing_msg.conversation_id if existing_msg else local_conv.id}

    if norm["sender_role"] == "sale":
        from app.autosale.smart_delay import cancel_inbound_message_batch

        cancel_inbound_message_batch(db, conversation_id=local_conv.id)
        yield_min = get_account_yield_minutes(db, local_conv.account_id)
        if yield_min < 0:
            local_conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
            local_conv.takeover_acked_at = now
        elif yield_min > 0 and not is_likely_channel_auto_greeting(db, local_conv.id, echo_timestamp=now):
            record_human_yield_window(db, local_conv.id, minutes=yield_min, now_utc=now, commit=False)
        local_conv.handoff_version = (local_conv.handoff_version or 1) + 1
        for pending_ai in (
            db.query(Task)
            .filter(
                Task.conversation_id == local_conv.id,
                Task.origin == TaskOrigin.AI.value,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .all()
        ):
            pending_ai.status = TaskStatus.CANCELLED_STALE.value
            pending_ai.error_message = "Cancelled by Pancake Sale reply"
        clear_conversation_ai_draft(db, local_conv.id, commit=False)
        mark_conversation_read(db, local_conv.id, commit=False)

    stored_message = Message(
        id=f"msg_{uuid.uuid4().hex[:10]}",
        conversation_id=local_conv.id,
        channel_type=local_conv.channel_type,
        account_id=local_conv.account_id,
        external_msg_id=ext_msg_id,
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if norm["sender_role"] == "sale" else SenderOrigin.CUSTOMER.value,
        content_text=norm["text"],
        source_id=src_id,
        created_at=msg_ts,
    )
    db.add(stored_message)
    store_page_content(
        db, stored_message, norm, conn=conn, thread=ext_thread, mid=norm["id"], caption=norm["raw_caption"],
        sender_id=norm["sender_id"], sender_name=norm["sender_name"],
        historical=sent_at is not None and (now - sent_at).total_seconds() > 3600,
    )
    local_conv.context_version = (local_conv.context_version or 1) + 1
    if norm["sender_role"] != "sale":
        mark_conversation_unread(db, local_conv.id, increment=True, commit=False)
        raw_cap = str(norm.get("raw_caption") or "").strip()
        if raw_cap:
            capture_customer_phones_from_text(
                db,
                text=raw_cap,
                conversation_id=local_conv.id,
                channel_type=local_conv.channel_type,
                customer_name=cust_name,
                source_label=f"Pancake {label}",
                account_id=local_conv.account_id,
                commit=False,
            )
    if conn is not None:
        conn.last_synced_at = now
    db.commit()

    if (
        norm["sender_role"] != "sale"
        and int(norm.get("attachments_count") or 0) == 0
        and get_pancake_chat_ai_enabled(local_conv.external_thread_id)
        and can_reply_to_import(db, local_conv.id, sent_at)
    ):
        raw_cap = str(norm.get("raw_caption") or norm["text"]).strip()
        if raw_cap:
            try:
                trigger_ai_for_inbound_conversation(
                    db,
                    conversation_id=local_conv.id,
                    customer_text=raw_cap,
                    event_id=ext_msg_id or stored_message.id,
                    commit=True,
                )
            except Exception:
                pass

    try:
        refresh_customer_profile(db, conversation_id=local_conv.id, on_sync=True)
    except Exception:
        pass

    if settings.chatwoot_api_access_token.strip():
        try:
            from app.transport.chatwoot import sync_single_conversation_to_chatwoot

            sync_single_conversation_to_chatwoot(db, local_conv)
        except Exception:
            pass

    from app.core.realtime_bus import publish_inbox_event

    publish_inbox_event(conv_id=local_conv.id, source="pancake_webhook", imported=1)

    return {
        "ok": True,
        "ingested": 1,
        "reconciled_uncertain": int(reconciled_wh),
        "conversation_id": local_conv.id,
        "handoff_state": local_conv.handoff_state,
    }
