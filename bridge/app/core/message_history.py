"""Shared read-only Inbox/Desk history, scoped search, around-ID retrieval, and delivery projection."""
from __future__ import annotations

import base64
import json
import re
import unicodedata
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.desk_collab import (
    DeskPrincipal,
    ensure_principal_account_access,
    ensure_principal_permission,
    mask_phone_numbers,
)
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    Message,
    MessageContent,
    Task,
    TaskStatus,
    TaskType,
)

_SEARCH_MAX_QUERY_LEN = 200
_SEARCH_MAX_LIMIT = 50
_SEARCH_MAX_SCAN_LIMIT = 1000
_SEARCH_BATCH_SIZE = 100
_AROUND_MAX_SIDE_LIMIT = 100
_PHONE_MASK_PLACEHOLDER = "[SĐT đã ẩn]"
_ATTACHMENT_DENIED_PLACEHOLDER = "[Tệp đính kèm bị giới hạn quyền]"
_RECALLED_PLACEHOLDER = "[Tin nhắn đã thu hồi]"


def fold_vietnamese_text(text: str | None) -> str:
    """Fold Vietnamese text to accent-insensitive, case-folded, whitespace-collapsed form."""
    if not text:
        return ""
    raw = str(text).replace("đ", "d").replace("Đ", "d")
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.casefold().split())


def parse_message_metadata_dict(meta: MessageContent | None) -> dict[str, Any]:
    if meta is None or not meta.metadata_json:
        return {}
    try:
        parsed = json.loads(meta.metadata_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def is_recalled_message(
    meta: MessageContent | None,
    raw_meta_dict: dict[str, Any] | None = None,
) -> bool:
    from app.core.message_parity import is_recalled_message_meta

    return is_recalled_message_meta(meta, raw_meta_dict)


def _mask_attachment_phones(attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    masked: list[dict[str, Any]] = []
    for att in attachments:
        item = dict(att)
        for key in ("file_name", "name", "title"):
            val = item.get(key)
            if isinstance(val, str) and val:
                item[key] = mask_phone_numbers(val)
        masked.append(item)
    return masked


def forwardable_text(
    msg: Message, projected: dict[str, Any], delivery: str | None,
) -> str:
    """Only standalone text. Never relay private attachments, links or uncertain local sends."""
    if delivery not in (None, "sent") or (msg.sender_origin != "CUSTOMER" and delivery != "sent"):
        return ""
    info = projected["raw_meta_dict"]
    if (
        projected["content_kind"] != "TEXT" or projected["is_recalled"]
        or projected["attachments"] or projected["media_urls"]
        or any(info.get(key) for key in (
            "is_deleted", "isDeleted", "deleted", "deleted_at", "deletedAt",
            "attachments", "media_urls", "media_metadata", "call",
        ))
    ):
        return ""
    text = projected["content_text"].strip()
    if len(text) > 16000 or re.search(
        r"(?i)://|//|/api/|www\.|(?:data|blob|file):|\[(?:ảnh|tệp) đính kèm|"
        r"(?:token|signature|sig|authorization|api_key)\s*[:=]", text,
    ):
        return ""
    return text


def project_visible_message_content(
    msg: Message,
    meta: MessageContent | None,
    *,
    can_view_phone: bool,
    can_read_attachments: bool,
) -> dict[str, Any]:
    """Compute ACL-filtered visible text, media, and P1 fields shared by history, around-ID, and search."""
    from app.autosale.inbox_media import message_media, restricted_text
    from app.core.message_parity import extract_p1_public_fields

    raw_meta_dict = parse_message_metadata_dict(meta)
    recalled = is_recalled_message(meta, raw_meta_dict)
    p1_fields = extract_p1_public_fields(
        raw_meta_dict,
        can_view_phone=can_view_phone,
        can_read_attachments=can_read_attachments,
        content_kind=meta.content_kind if meta else None,
    )
    if recalled:
        p1_fields["is_recalled"] = True
        return {
            "content_text": _RECALLED_PLACEHOLDER,
            "caption_text": "",
            "content_kind": meta.content_kind if meta else "RECALLED",
            "media_urls": [],
            "attachments": [],
            "call_metadata": None,
            "raw_meta_dict": raw_meta_dict,
            "p1_fields": p1_fields,
            "is_recalled": True,
        }

    m_urls, m_atts, m_info = message_media(meta, can_read_attachments)
    if not can_view_phone and m_atts:
        m_atts = _mask_attachment_phones(m_atts)

    raw_content = msg.content_text or ""
    raw_caption = meta.caption_text if meta else raw_content
    if not can_view_phone:
        raw_content = mask_phone_numbers(raw_content)
        raw_caption = mask_phone_numbers(raw_caption)
    raw_content = restricted_text(raw_content, can_read_attachments)
    raw_caption = restricted_text(raw_caption, can_read_attachments)
    call_meta = (
        m_info.get("call")
        if (can_read_attachments and isinstance(m_info.get("call"), dict))
        else None
    )
    return {
        "content_text": raw_content,
        "caption_text": raw_caption,
        "content_kind": meta.content_kind if meta else "TEXT",
        "media_urls": m_urls,
        "attachments": m_atts,
        "call_metadata": call_meta,
        "raw_meta_dict": raw_meta_dict,
        "p1_fields": p1_fields,
        "is_recalled": False,
    }


def _strip_redaction_placeholders(
    text: str,
    *,
    can_view_phone: bool,
    can_read_attachments: bool,
) -> str:
    cleaned = text or ""
    if not can_view_phone:
        cleaned = cleaned.replace(_PHONE_MASK_PLACEHOLDER, " ")
    if not can_read_attachments:
        cleaned = cleaned.replace(_ATTACHMENT_DENIED_PLACEHOLDER, " ")
    return cleaned


def message_matches_visible_query(
    msg: Message,
    meta: MessageContent | None,
    *,
    folded_query: str,
    can_view_phone: bool,
    can_read_attachments: bool,
    sender_name: str = "",
) -> bool:
    """Match only visible, ACL-permitted text, caption, filenames, and sender name."""
    if not folded_query:
        return False
    projected = project_visible_message_content(
        msg,
        meta,
        can_view_phone=can_view_phone,
        can_read_attachments=can_read_attachments,
    )
    if projected["is_recalled"]:
        return False

    candidates: list[str] = [
        _strip_redaction_placeholders(
            projected["content_text"],
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        ),
        _strip_redaction_placeholders(
            projected["caption_text"],
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        ),
    ]
    if sender_name:
        candidates.append(
            _strip_redaction_placeholders(
                sender_name,
                can_view_phone=can_view_phone,
                can_read_attachments=can_read_attachments,
            )
        )
    if can_read_attachments:
        for att in projected["attachments"]:
            if not isinstance(att, dict):
                continue
            if att.get("access_denied") or att.get("kind") == "MEDIA_STATUS":
                continue
            for key in ("file_name", "name"):
                val = att.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(
                        _strip_redaction_placeholders(
                            val,
                            can_view_phone=can_view_phone,
                            can_read_attachments=True,
                        )
                    )
        media_meta = projected["p1_fields"].get("media_metadata")
        if isinstance(media_meta, dict):
            fn = media_meta.get("file_name")
            if isinstance(fn, str) and fn.strip():
                candidates.append(
                    _strip_redaction_placeholders(
                        fn,
                        can_view_phone=can_view_phone,
                        can_read_attachments=True,
                    )
                )

    return any(folded_query in fold_vietnamese_text(part) for part in candidates if part)


def _resolve_account_inactive_reason(acc: Account | None) -> str | None:
    if acc is None:
        return "ACCOUNT_NOT_FOUND"
    if acc.stop_flag:
        return "ACCOUNT_STOPPED"
    if acc.status != AccountStatus.ACTIVE.value:
        return f"ACCOUNT_{acc.status}"
    return None


def _map_task_status_to_delivery(
    task_status: str | None,
    *,
    dispatch_action: str | None = None,
    dispatch_detail: str | None = None,
    tick_ok: bool | None = None,
    tick_same_task: bool = False,
    stop_all_enabled: bool = False,
    account_inactive_reason: str | None = None,
    tick_error: str | None = None,
) -> tuple[str, str | None]:
    """Map authoritative Task / dispatcher outcome to honest delivery_status without guessing."""
    if task_status == TaskStatus.SENDING.value:
        return "sending", None
    if task_status == TaskStatus.SUCCEEDED.value:
        return "sent", None
    if task_status == TaskStatus.UNCERTAIN.value:
        return "uncertain", dispatch_detail or "UNCERTAIN"
    if task_status == TaskStatus.FAILED.value:
        return "failed", dispatch_detail or "DISPATCH_FAILED"
    if task_status in (
        TaskStatus.BLOCKED_CATALOG_CHANGED.value,
        TaskStatus.CANCELLED_STALE.value,
        TaskStatus.EXPIRED.value,
        TaskStatus.QUARANTINED_RESTORE.value,
    ):
        return "blocked", dispatch_detail or task_status
    if tick_same_task and tick_ok is False:
        return "blocked", dispatch_detail or dispatch_action or "DISPATCH_REJECTED"
    if dispatch_action in ("SKIPPED_STOP_ALL", "SKIPPED_ACCOUNT_INACTIVE", "SKIPPED_OUTSIDE_SCHEDULE"):
        return "blocked", dispatch_detail or dispatch_action
    if stop_all_enabled:
        return "blocked", dispatch_detail or "STOP_ALL"
    if account_inactive_reason:
        return "blocked", dispatch_detail or account_inactive_reason
    if tick_error:
        return "failed", tick_error
    return "queued", dispatch_detail


def _sanitize_task_error_text(raw_error: str | None) -> str:
    if not raw_error:
        return ""
    from app.connectors.meta_graph import sanitize_graph_output

    cleaned = str(sanitize_graph_output(str(raw_error))).strip()
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    return cleaned[:180]


def _encode_message_cursor(conversation_id: str, created_at: datetime | None, message_id: str) -> str | None:
    from app.autosale.inbox_pro import format_utc_iso_timestamp

    ts_iso = format_utc_iso_timestamp(created_at)
    if not ts_iso or not message_id:
        return None
    raw = json.dumps({"c": conversation_id, "t": ts_iso, "id": message_id}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_message_cursor(cursor: str, expected_conversation_id: str) -> tuple[datetime, str]:
    from app.autosale.inbox_pro import normalize_utc_datetime

    clean = (cursor or "").strip()
    if not clean or len(clean) > 512:
        raise HTTPException(status_code=400, detail="Invalid message cursor")
    try:
        padded = clean + "=" * (-len(clean) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid message cursor") from exc
    if not isinstance(obj, dict):
        raise HTTPException(status_code=400, detail="Invalid message cursor")
    cur_conv = obj.get("c")
    cur_ts = obj.get("t")
    cur_id = obj.get("id")
    if (
        not isinstance(cur_conv, str)
        or not isinstance(cur_ts, str)
        or not isinstance(cur_id, str)
        or not cur_conv.strip()
        or not cur_ts.strip()
        or not cur_id.strip()
        or len(cur_id) > 128
    ):
        raise HTTPException(status_code=400, detail="Invalid message cursor")
    if cur_conv != expected_conversation_id:
        raise HTTPException(status_code=400, detail="Cursor does not belong to this conversation")
    try:
        parsed_dt = datetime.fromisoformat(cur_ts.replace("Z", "+00:00"))
        norm_dt = normalize_utc_datetime(parsed_dt)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor timestamp") from exc
    if norm_dt is None:
        raise HTTPException(status_code=400, detail="Invalid cursor timestamp")
    return norm_dt, cur_id


def fetch_message_history(
    db: Session,
    conv: Conversation,
    *,
    principal: DeskPrincipal,
    limit: int,
    before: str | None,
    after: str | None,
    overlap: int,
    account: Account | None,
    stop_all: bool,
) -> tuple[list[Message], dict[str, tuple[str, str | None]], dict[str, Any]]:
    """Return authorized raw history and delivery state for server-side serializers.

    The caller must still apply phone/media/AI field-level policy, and must
    separately authorize any read-watermark mutation. This service never writes.
    """
    from sqlalchemy import and_, or_

    from app.autosale.inbox_pro import normalize_utc_datetime

    ensure_principal_permission(principal, "view")
    ensure_principal_account_access(principal, conv.account_id)
    if account is not None and account.id != conv.account_id:
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
    if not 1 <= limit <= 300 or not 0 <= overlap <= 100:
        raise HTTPException(status_code=400, detail="Invalid history page bounds")
    if before is not None and after is not None:
        raise HTTPException(status_code=400, detail="Cannot combine 'before' and 'after' cursors")

    is_delta = False
    msg_query = db.query(Message).filter(
        Message.conversation_id == conv.id,
        Message.account_id == conv.account_id,
    )
    if after is not None:
        is_delta = True
        clean_after = after.strip()
        if not clean_after:
            raise HTTPException(status_code=400, detail="Invalid after cursor")
        ref_msg = db.get(Message, clean_after) if len(clean_after) <= 64 else None
        if ref_msg is not None and ref_msg.conversation_id == conv.id and ref_msg.account_id == conv.account_id:
            after_dt = normalize_utc_datetime(ref_msg.created_at) or ref_msg.created_at
            after_id = ref_msg.id
        else:
            after_dt, after_id = _decode_message_cursor(clean_after, conv.id)
        # Recheck a bounded tail for delayed imports and same-time lower IDs.
        prior = []
        if overlap:
            prior = (
                msg_query.filter(or_(
                    Message.created_at < after_dt,
                    and_(Message.created_at == after_dt, Message.id <= after_id),
                ))
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(overlap)
                .all()
            )
        msg_query = msg_query.filter(
            or_(
                Message.created_at > after_dt,
                and_(Message.created_at == after_dt, Message.id > after_id),
            )
        )
        newer = (
            msg_query
            .order_by(Message.created_at.asc(), Message.id.asc())
            .limit(limit + 1)
            .all()
        )
        has_more = len(newer) > limit
        msgs = [*reversed(prior), *newer[:limit]]
        next_cursor = None
    else:
        if before is not None:
            cursor_dt, cursor_id = _decode_message_cursor(before, conv.id)
            msg_query = msg_query.filter(
                or_(
                    Message.created_at < cursor_dt,
                    and_(Message.created_at == cursor_dt, Message.id < cursor_id),
                )
            )
        rows_desc = (
            msg_query
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit + 1)
            .all()
        )
        has_more = len(rows_desc) > limit
        msgs = list(reversed(rows_desc[:limit]))
        next_cursor = (
            _encode_message_cursor(conv.id, msgs[0].created_at, msgs[0].id)
            if (has_more and msgs)
            else None
        )

    msg_delivery_map = _build_message_delivery_map(db, conv, account=account, stop_all=stop_all)

    latest_cursor = _encode_message_cursor(conv.id, msgs[-1].created_at, msgs[-1].id) if msgs else None
    return msgs, msg_delivery_map, {
        "delta": is_delta,
        "delivery_updates": {
            mid: {"delivery_status": st[0], "delivery_error": st[1]}
            for mid, st in list(msg_delivery_map.items())[:30]
        },
        "latest_cursor": latest_cursor,
        "has_more": has_more,
        "next_cursor": latest_cursor if is_delta and has_more else next_cursor,
    }


def _build_message_delivery_map(
    db: Session,
    conv: Conversation,
    *,
    account: Account | None,
    stop_all: bool,
) -> dict[str, tuple[str, str | None]]:
    conv_acc_inactive_reason = _resolve_account_inactive_reason(account)
    msg_delivery_map: dict[str, tuple[str, str | None]] = {}
    conv_tasks = (
        db.query(Task.payload_json, Task.status, Task.error_message)
        .filter(
            Task.conversation_id == conv.id,
            Task.account_id == conv.account_id,
            Task.type == TaskType.MESSENGER_SEND.value,
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(150)
        .all()
    )
    for t in conv_tasks:
        try:
            tp = json.loads(t.payload_json or "{}")
        except Exception:
            tp = {}
        local_mid = tp.get("local_message_id") if isinstance(tp, dict) else None
        if isinstance(local_mid, str) and local_mid and local_mid not in msg_delivery_map:
            msg_delivery_map[local_mid] = _map_task_status_to_delivery(
                t.status,
                dispatch_detail=_sanitize_task_error_text(t.error_message) or None,
                stop_all_enabled=stop_all,
                account_inactive_reason=conv_acc_inactive_reason,
            )
    return msg_delivery_map


def search_message_history(
    db: Session,
    conv: Conversation,
    *,
    principal: DeskPrincipal,
    query: str,
    cursor: str | None,
    limit: int,
    scan_limit: int,
    account: Account | None,
    stop_all: bool,
) -> tuple[list[Message], dict[str, tuple[str, str | None]], dict[str, Any]]:
    """Bounded, read-only, ACL-aware in-conversation history search with continuation cursor.

    Scans strictly in (created_at DESC, id DESC) order scoped to (conv.id, conv.account_id).
    Never writes to the database and never matches hidden phones, denied attachments,
    recalled content, or out-of-scope rows.
    """
    from sqlalchemy import and_, or_

    from app.autosale.inbox_pro import normalize_utc_datetime
    from app.core.message_parity import default_message_sender_name
    from app.core.message_semantics import conversation_context_map, message_content_map

    ensure_principal_permission(principal, "view")
    ensure_principal_account_access(principal, conv.account_id)
    if account is not None and account.id != conv.account_id:
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")

    raw_query = (query or "").strip()
    if not raw_query or len(raw_query) > _SEARCH_MAX_QUERY_LEN:
        raise HTTPException(status_code=400, detail="Invalid search query")
    folded_query = fold_vietnamese_text(raw_query)
    if not folded_query:
        raise HTTPException(status_code=400, detail="Invalid search query")
    if not 1 <= limit <= _SEARCH_MAX_LIMIT or not 1 <= scan_limit <= _SEARCH_MAX_SCAN_LIMIT:
        raise HTTPException(status_code=400, detail="Invalid search bounds")

    cur_dt: datetime | None = None
    cur_id: str | None = None
    if cursor is not None:
        cur_dt, cur_id = _decode_message_cursor(cursor, conv.id)

    can_view_phone = principal.has_permission("view_phone")
    can_read_attachments = principal.has_permission("read_attachments")
    context = conversation_context_map(db, [conv.id]).get(conv.id)
    conv_acc_name = (account.name or account.id) if account is not None else conv.account_id

    matches: list[Message] = []
    scanned_count = 0
    last_scanned_msg: Message | None = None
    exhausted = False

    while len(matches) < limit and scanned_count < scan_limit:
        remaining_budget = scan_limit - scanned_count
        batch_size = min(_SEARCH_BATCH_SIZE, remaining_budget)
        batch_query = db.query(Message).filter(
            Message.conversation_id == conv.id,
            Message.account_id == conv.account_id,
        )
        if cur_dt is not None and cur_id is not None:
            batch_query = batch_query.filter(
                or_(
                    Message.created_at < cur_dt,
                    and_(Message.created_at == cur_dt, Message.id < cur_id),
                )
            )
        rows = (
            batch_query
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(batch_size + 1)
            .all()
        )
        has_more_in_db = len(rows) > batch_size
        page_rows = rows[:batch_size]
        if not page_rows:
            exhausted = True
            break

        meta_map = message_content_map(db, [m.id for m in page_rows])
        hit_limit = False
        for idx, msg in enumerate(page_rows):
            scanned_count += 1
            last_scanned_msg = msg
            msg_meta = meta_map.get(msg.id)
            visible_sender = default_message_sender_name(
                msg,
                msg_meta,
                conv=conv,
                context=context,
                account_name=conv_acc_name,
                can_view_phone=can_view_phone,
            )
            if message_matches_visible_query(
                msg,
                msg_meta,
                folded_query=folded_query,
                can_view_phone=can_view_phone,
                can_read_attachments=can_read_attachments,
                sender_name=visible_sender,
            ):
                matches.append(msg)
                if len(matches) >= limit:
                    hit_limit = True
                    if idx + 1 >= len(page_rows) and not has_more_in_db:
                        exhausted = True
                    break
        if hit_limit:
            break
        if not has_more_in_db:
            exhausted = True
            break
        assert last_scanned_msg is not None
        cur_dt = normalize_utc_datetime(last_scanned_msg.created_at) or last_scanned_msg.created_at
        cur_id = last_scanned_msg.id

    has_more = (not exhausted) and (last_scanned_msg is not None)
    next_cursor = (
        _encode_message_cursor(conv.id, last_scanned_msg.created_at, last_scanned_msg.id)
        if (has_more and last_scanned_msg is not None)
        else None
    )
    msg_delivery_map = (
        _build_message_delivery_map(db, conv, account=account, stop_all=stop_all)
        if matches
        else {}
    )
    return matches, msg_delivery_map, {
        "query": raw_query,
        "match_count": len(matches),
        "scanned_count": scanned_count,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "delivery_updates": {
            mid: {"delivery_status": st[0], "delivery_error": st[1]}
            for mid, st in list(msg_delivery_map.items())[:30]
        },
    }


def fetch_message_history_around(
    db: Session,
    conv: Conversation,
    *,
    principal: DeskPrincipal,
    message_id: str,
    before_limit: int,
    after_limit: int,
    account: Account | None,
    stop_all: bool,
) -> tuple[list[Message], dict[str, tuple[str, str | None]], dict[str, Any]]:
    """Return bounded chronological context around an authorized message ID with history-compatible cursors.

    Never writes to the database and enforces strict (conv.id, conv.account_id) target membership.
    """
    from sqlalchemy import and_, or_

    from app.autosale.inbox_pro import normalize_utc_datetime

    ensure_principal_permission(principal, "view")
    ensure_principal_account_access(principal, conv.account_id)
    if account is not None and account.id != conv.account_id:
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")

    clean_mid = (message_id or "").strip()
    if not clean_mid or len(clean_mid) > 64:
        raise HTTPException(status_code=400, detail="Invalid message_id")
    if not 0 <= before_limit <= _AROUND_MAX_SIDE_LIMIT or not 0 <= after_limit <= _AROUND_MAX_SIDE_LIMIT:
        raise HTTPException(status_code=400, detail="Invalid around window bounds")

    target = (
        db.query(Message)
        .filter(
            Message.id == clean_mid,
            Message.conversation_id == conv.id,
            Message.account_id == conv.account_id,
        )
        .first()
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Message not found in conversation")

    target_dt = normalize_utc_datetime(target.created_at) or target.created_at
    target_id = target.id
    base_query = db.query(Message).filter(
        Message.conversation_id == conv.id,
        Message.account_id == conv.account_id,
    )

    older_desc = (
        base_query.filter(
            or_(
                Message.created_at < target_dt,
                and_(Message.created_at == target_dt, Message.id < target_id),
            )
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(before_limit + 1)
        .all()
    )
    has_older = len(older_desc) > before_limit
    older_msgs = list(reversed(older_desc[:before_limit]))

    newer_asc = (
        base_query.filter(
            or_(
                Message.created_at > target_dt,
                and_(Message.created_at == target_dt, Message.id > target_id),
            )
        )
        .order_by(Message.created_at.asc(), Message.id.asc())
        .limit(after_limit + 1)
        .all()
    )
    has_newer = len(newer_asc) > after_limit
    newer_msgs = newer_asc[:after_limit]

    msgs = [*older_msgs, target, *newer_msgs]
    msg_delivery_map = _build_message_delivery_map(db, conv, account=account, stop_all=stop_all)
    older_cursor = (
        _encode_message_cursor(conv.id, msgs[0].created_at, msgs[0].id)
        if (has_older and msgs)
        else None
    )
    latest_cursor = (
        _encode_message_cursor(conv.id, msgs[-1].created_at, msgs[-1].id)
        if msgs
        else None
    )
    newer_cursor = latest_cursor if has_newer else None
    return msgs, msg_delivery_map, {
        "delta": False,
        "around_message_id": target.id,
        "delivery_updates": {
            mid: {"delivery_status": st[0], "delivery_error": st[1]}
            for mid, st in list(msg_delivery_map.items())[:30]
        },
        "latest_cursor": latest_cursor,
        "has_more": has_older,
        "next_cursor": older_cursor,
        "has_older": has_older,
        "has_newer": has_newer,
        "older_cursor": older_cursor,
        "newer_cursor": newer_cursor,
    }


