"""Shared read-only Inbox/Desk history and authoritative delivery projection."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.desk_collab import (
    DeskPrincipal,
    ensure_principal_account_access,
    ensure_principal_permission,
)
from app.core.models import Account, AccountStatus, Conversation, Message, Task, TaskStatus, TaskType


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


