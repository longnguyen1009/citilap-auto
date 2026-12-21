"""CitiLap Desk Omnichannel API (`/api/desk/v1/*`) for the ctdozlite Rust Desktop Fork.

Provides a unified, fail-closed REST + SSE contract so CitiLap Desk (Rust/egui)
can operate as a single native desktop inbox across Zalo, Fanpage Messenger,
Pancake, Personal Messenger, TikTok, and Website — while CitiLap Bridge remains
the single source of truth for Catalog pricing, Truth Guardrail, AI Director,
STOP_ALL, AccountLock fencing, and HUMAN_ACTIVE handoff.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.auth import require_admin_json_mutation, require_admin_read
from app.api.state import catalog_adapter
from app.autosale.inbox_pro import (
    PRESET_CONVERSATION_TAGS,
    clear_conversation_ai_draft,
    compute_conversation_who_state,
    ensure_inbox_pro_defaults,
    fetch_latest_messages_and_counts,
    find_matched_message_snippets_by_conv,
    format_inbox_vn_timestamp,
    format_utc_iso_timestamp,
    get_conversation_yield_map,
    get_effective_ai_activities_map,
    inbox_window_metadata,
    mark_conversation_read,
    normalize_utc_datetime,
    query_inbox_conversations_window,
    resolve_media_asset_path,
    summarize_who_counts,
)
from app.autosale.spec_card import generate_spec_card_png, validate_persona_id
from app.catalog.adapter import CatalogStatus
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.kpi import tag_conversation_sales_outcome
from app.core.message_semantics import conversation_context_map
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInternalNote,
    ConversationTagAssignment,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    MessageContent,
    QuickReplyShortcut,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    utcnow,
)
from app.core.realtime_bus import (
    get_latest_inbox_seq,
    publish_inbox_event,
    subscribe_inbox_events,
    unsubscribe_inbox_events,
    wake_connector_outbound,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.core.worker import worker_manager
from app.db import get_db

router = APIRouter(prefix="/api/desk/v1", tags=["citilap-desk"])

_TAG_KEY_RE = re.compile(r"^[a-z0-9_-]{2,48}$")
_VALID_HANDOFF_STATES = {
    HandoffState.AI_AUTO.value,
    HandoffState.AI_DRAFT.value,
    HandoffState.HUMAN_ACTIVE.value,
    HandoffState.WAITING_HUMAN.value,
}


class DeskSendRequest(BaseModel):
    text: str = Field(default="", max_length=16000)
    sender_name: str = Field(default="Sale", max_length=64)
    approve_draft: bool = False
    media_asset_ids: list[str] = Field(default_factory=list)


class DeskOutcomeRequest(BaseModel):
    outcome: Literal["QUALIFIED", "WON", "LOST"]
    order_code: str = Field(default="", max_length=64)
    source_tag: str = Field(default="", max_length=64)


class DeskPrivateReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1900)
    comment_id: str = Field(default="", max_length=128)
    sender_name: str = Field(default="Sale", max_length=64)


class DeskHandoffRequest(BaseModel):
    state: Literal["AI_AUTO", "AI_DRAFT", "HUMAN_ACTIVE", "WAITING_HUMAN"]


class DeskTagRequest(BaseModel):
    action: Literal["add", "remove"] = "add"
    tag_key: str = Field(..., min_length=2, max_length=48)
    tag_label: str = Field(default="", max_length=80)
    tag_color: str = Field(default="#f59e0b", max_length=24)


class DeskNoteRequest(BaseModel):
    note_text: str = Field(..., min_length=1, max_length=4000)
    author: str = Field(default="Sale", max_length=64)


class DeskSpecCardRequest(BaseModel):
    sku: str = Field(..., min_length=1, max_length=80)
    persona_id: str = Field(default="sale_1", max_length=32)
    caption: str = Field(default="", max_length=1000)
    sender_name: str = Field(default="Sale", max_length=64)


class DeskZaloPushMessage(BaseModel):
    threadId: str = Field(..., min_length=1, max_length=64)
    threadName: str | None = None
    threadType: int = 0  # 0 = PERSON, 1 = GROUP
    msgId: str = Field(..., min_length=1, max_length=128)
    isSelf: bool = False
    ts: int | float | str | None = None
    senderId: str | None = None
    senderName: str | None = None
    msgType: str | None = "webchat"
    imageUrl: str | None = None
    text: str = ""


class DeskZaloPushRequest(BaseModel):
    uin: str = Field(..., min_length=1, max_length=32)
    messages: list[DeskZaloPushMessage] = Field(default_factory=list)


def _resolve_desk_inbox_type(conv: Conversation) -> str:
    ext = str(conv.external_thread_id or "")
    acc_id = str(conv.account_id or "")
    if conv.channel_type == ChannelType.ZALO.value or ext.startswith("zalo:"):
        return InboxType.ZALO_API_CHANNEL.value
    if conv.channel_type == ChannelType.TIKTOK.value or ext.startswith("tiktok:"):
        return InboxType.TIKTOK_API_CHANNEL.value
    if conv.channel_type == ChannelType.WEBSITE.value:
        return InboxType.WEBSITE_WIDGET.value
    if acc_id.startswith("acc_pancake_") or ext.startswith("pancake:"):
        return InboxType.PANCAKE_API_CHANNEL.value
    if conv.channel_type == ChannelType.FANPAGE.value:
        if ext.startswith("meta:") or ext.startswith("meta_cmt:") or acc_id.startswith("acc_meta_"):
            return InboxType.META_API_CHANNEL.value
        return InboxType.FANPAGE_NATIVE.value
    return InboxType.PERSONAL_API_CHANNEL.value


def _channel_short_label(conv: Conversation) -> tuple[str, bool]:
    is_pancake = str(conv.account_id or "").startswith("acc_pancake_") or str(conv.external_thread_id or "").startswith("pancake:")
    if is_pancake:
        return "Pancake", True
    if conv.channel_type == ChannelType.PERSONAL.value:
        return "Messenger", False
    if conv.channel_type == ChannelType.FANPAGE.value:
        return "Fanpage", False
    if conv.channel_type == ChannelType.ZALO.value:
        return "Zalo", False
    if conv.channel_type == ChannelType.TIKTOK.value:
        return "TikTok", False
    if conv.channel_type == ChannelType.WEBSITE.value:
        return "Website", False
    return str(conv.channel_type or "OTHER"), False


def _is_outbound_connector_conv(conv: Conversation) -> bool:
    ext = str(conv.external_thread_id or "")
    return (
        conv.channel_type in (ChannelType.ZALO.value, ChannelType.TIKTOK.value, ChannelType.PERSONAL.value)
        or ext.startswith(("zalo:", "pancake:", "meta:", "meta_cmt:", "tiktok:"))
    )


def _check_outbound_guard(db: Session, conv: Conversation) -> None:
    if is_stop_all_enabled(db):
        raise HTTPException(status_code=423, detail="STOP_ALL đang bật — mọi thao tác gửi tin tạm khóa.")
    acc = db.get(Account, conv.account_id)
    if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
        raise HTTPException(status_code=403, detail=f"Tài khoản {acc.id} đang tạm dừng hoặc không hoạt động.")
    if conv.external_thread_id.startswith("zalo:"):
        parts = conv.external_thread_id.split(":")
        conn_id = parts[1] if len(parts) > 1 else ""
        linked = db.get(ExternalConnection, conn_id) if conn_id else None
        if linked and linked.connector_type == "zalo_ctdozlite":
            ctx = db.get(ConversationContext, conv.id)
            if (
                linked.perm_level not in ("safe", "full")
                or not linked.enabled
                or linked.account_id != conv.account_id
                or not ctx
                or ctx.provider != "ctdozlite"
            ):
                raise HTTPException(status_code=403, detail="Kết nối ctdozlite đang tắt hoặc chỉ đọc.")


@router.get("/bootstrap")
def desk_bootstrap_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return initial configuration, channels, accounts, quick-replies, and tags for CitiLap Desk."""
    ensure_inbox_pro_defaults(db)
    accounts = db.query(Account).order_by(Account.name.asc(), Account.id.asc()).all()
    conns = db.query(ExternalConnection).order_by(ExternalConnection.updated_at.desc()).all()
    qrs = (
        db.query(QuickReplyShortcut)
        .order_by(QuickReplyShortcut.usage_count.desc(), QuickReplyShortcut.shortcut.asc())
        .all()
    )
    return {
        "ok": True,
        "app": "citilap-bridge",
        "protocol_version": "desk-v1",
        "stop_all": is_stop_all_enabled(db),
        "latest_seq": get_latest_inbox_seq(),
        "channel_health": worker_manager.inbox_channel_health(),
        "accounts": [
            {
                "id": a.id,
                "name": a.name or a.id,
                "status": a.status,
                "stop_flag": bool(a.stop_flag),
                "messenger_mode": a.messenger_mode,
            }
            for a in accounts
        ],
        "connections": [
            {
                "id": c.id,
                "connector_type": c.connector_type,
                "label": c.label,
                "account_id": c.account_id,
                "external_id": c.external_id,
                "perm_level": c.perm_level,
                "enabled": bool(c.enabled),
                "status": c.status,
            }
            for c in conns
        ],
        "preset_tags": list(PRESET_CONVERSATION_TAGS),
        "quick_replies": [
            {
                "id": q.id,
                "shortcut": q.shortcut,
                "title": q.title,
                "category": q.category,
                "body_text": q.body_text,
                "usage_count": q.usage_count,
            }
            for q in qrs
        ],
    }


@router.get("/threads")
def desk_list_threads_endpoint(
    channel: str = "",
    peer: str = "",
    account_id: str = "",
    who: str = "",
    q: str = "",
    tag: str = "",
    handoff: str = "",
    outcome: str = "",
    unread_only: bool = False,
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=5000),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List unified omnichannel conversations for CitiLap Desk with filtering and pagination."""
    from app.api.templating import HANDOFF_STATE_LABELS

    accounts = db.query(Account).all()
    accounts_map = {a.id: (a.name or a.id) for a in accounts}
    accounts_obj_map = {a.id: a for a in accounts}
    stop_all_now = is_stop_all_enabled(db)

    fetch_cap = min(500, offset + limit + 60)
    raw_convs = query_inbox_conversations_window(
        db,
        channel=channel,
        peer=peer,
        account_id=account_id,
        q=q,
        handoff=handoff,
        outcome=outcome,
        limit=fetch_cap,
    )
    conv_ids = [c.id for c in raw_convs]
    contexts = conversation_context_map(db, conv_ids)
    inbox_states_map, sla_map, tags_by_conv = inbox_window_metadata(db, conv_ids)
    yield_map = get_conversation_yield_map(db, conv_ids)
    last_msg_by_conv, msg_count_by_conv = fetch_latest_messages_and_counts(db, conv_ids)
    ai_activity_map = get_effective_ai_activities_map(db, conv_ids, last_msg_by_conv)
    clean_q = q.strip()
    matched_snippets = find_matched_message_snippets_by_conv(db, conv_ids, clean_q) if clean_q else {}

    rows: list[dict[str, Any]] = []
    for c in raw_convs:
        last_m = last_msg_by_conv.get(c.id)
        ist = inbox_states_map.get(c.id) or {}
        ch_short, is_pancake = _channel_short_label(c)
        hmeta = HANDOFF_STATE_LABELS.get(c.handoff_state, {"label": c.handoff_state, "badge": "neutral"})
        sort_dt = normalize_utc_datetime(last_m.created_at if (last_m and last_m.created_at) else c.created_at)
        sort_ts = sort_dt.timestamp() if sort_dt is not None else 0.0
        conv_created_dt = normalize_utc_datetime(c.created_at)
        conv_created_ts = conv_created_dt.timestamp() if conv_created_dt is not None else 0.0
        who_info = compute_conversation_who_state(
            c,
            account=accounts_obj_map.get(c.account_id),
            is_unread=bool(ist.get("is_unread")),
            ai_draft_text=str(ist.get("ai_draft_text") or ""),
            stop_all=stop_all_now,
            yield_until=yield_map.get(c.id),
        )
        conv_tags = tags_by_conv.get(c.id, [])
        rows.append(
            {
                "id": c.id,
                "customer_name": c.customer_name or c.external_thread_id,
                "external_thread_id": c.external_thread_id,
                "channel_type": c.channel_type,
                "channel_short": ch_short,
                "is_pancake": is_pancake,
                "peer_kind": contexts[c.id].peer_kind if c.id in contexts else "PERSON",
                "account_id": c.account_id,
                "account_name": accounts_map.get(c.account_id, c.account_id),
                "handoff_state": c.handoff_state,
                "handoff_label": hmeta["label"],
                "lead_outcome": c.lead_outcome or "",
                "order_code": c.order_code or "",
                "last_message_text": matched_snippets.get(c.id) or ((last_m.content_text or "").strip() if last_m else ""),
                "last_sender_origin": last_m.sender_origin if last_m else "",
                "last_message_at": format_inbox_vn_timestamp(last_m.created_at) if last_m else "",
                "last_message_iso": format_utc_iso_timestamp(last_m.created_at) if last_m else None,
                "messages_count": msg_count_by_conv.get(c.id, 0),
                "is_unread": bool(ist.get("is_unread")),
                "unread_count": int(ist.get("unread_count") or 0),
                "ai_draft_text": str(ist.get("ai_draft_text") or ""),
                "ai_activity": ai_activity_map.get(c.id),
                "sla": sla_map.get(c.id),
                "tags": conv_tags,
                **who_info,
                "_sort_ts": sort_ts,
                "_conv_created_ts": conv_created_ts,
            }
        )

    rows.sort(
        key=lambda r: (
            1 if r["is_unread"] else 0,
            r["_sort_ts"],
            r["_conv_created_ts"],
            r["id"],
        ),
        reverse=True,
    )
    for r in rows:
        r.pop("_sort_ts", None)
        r.pop("_conv_created_ts", None)

    who_counts = summarize_who_counts(rows)
    clean_who = who.strip().lower()
    if clean_who in ("you", "ai", "owner", "log"):
        rows = [r for r in rows if r.get("who") == clean_who]
    clean_tag = tag.strip().lower()
    if clean_tag:
        rows = [r for r in rows if any(str(t.get("key") or "").lower() == clean_tag for t in r.get("tags") or [])]
    if unread_only:
        rows = [r for r in rows if r.get("is_unread")]

    total = len(rows)
    page = rows[offset : offset + limit]
    return {
        "ok": True,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": (offset + len(page)) < total,
        "who_counts": who_counts,
        "threads": page,
    }


@router.get("/threads/{conversation_id}/messages")
def desk_thread_messages_endpoint(
    conversation_id: str,
    limit: int = Query(default=100, ge=1, le=300),
    mark_read: bool = False,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fetch full thread messages, AI draft, CRM tags, internal notes, and customer profile."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    if mark_read:
        mark_conversation_read(db, conv.id, commit=True)

    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
        .all()
    )
    msgs.reverse()

    msg_ids = [m.id for m in msgs]
    meta_rows = (
        db.query(MessageContent).filter(MessageContent.message_id.in_(msg_ids)).all()
        if msg_ids
        else []
    )
    meta_by_msg = {mc.message_id: mc for mc in meta_rows}

    inbox_states_map, sla_map, tags_by_conv = inbox_window_metadata(db, [conv.id])
    ist = inbox_states_map.get(conv.id) or {}
    notes = (
        db.query(ConversationInternalNote)
        .filter(ConversationInternalNote.conversation_id == conv.id)
        .order_by(ConversationInternalNote.created_at.desc())
        .limit(30)
        .all()
    )
    profile = db.query(CustomerProfile).filter(CustomerProfile.conversation_id == conv.id).first()
    ch_short, is_pancake = _channel_short_label(conv)
    acc = db.get(Account, conv.account_id)

    return {
        "ok": True,
        "conversation": {
            "id": conv.id,
            "customer_name": conv.customer_name or conv.external_thread_id,
            "external_thread_id": conv.external_thread_id,
            "channel_type": conv.channel_type,
            "channel_short": ch_short,
            "is_pancake": is_pancake,
            "account_id": conv.account_id,
            "account_name": (acc.name if acc else conv.account_id),
            "handoff_state": conv.handoff_state,
            "lead_outcome": conv.lead_outcome or "",
            "order_code": conv.order_code or "",
            "ai_draft_text": str(ist.get("ai_draft_text") or ""),
            "is_unread": bool(ist.get("is_unread")),
            "unread_count": int(ist.get("unread_count") or 0),
            "sla": sla_map.get(conv.id),
        },
        "tags": tags_by_conv.get(conv.id, []),
        "notes": [
            {
                "id": n.id,
                "author": n.author,
                "note_text": n.note_text,
                "created_at_vn": format_inbox_vn_timestamp(n.created_at),
                "created_at_iso": format_utc_iso_timestamp(n.created_at),
            }
            for n in notes
        ],
        "customer_profile": (
            {
                "customer_name": profile.customer_name,
                "profile_text": profile.profile_text,
                "version": profile.version,
                "updated_by": profile.updated_by,
            }
            if profile is not None
            else None
        ),
        "messages": [
            {
                "id": m.id,
                "external_msg_id": m.external_msg_id,
                "sender_origin": m.sender_origin,
                "sender_name": (
                    meta_by_msg[m.id].sender_name
                    if m.id in meta_by_msg and meta_by_msg[m.id].sender_name
                    else ("Khách" if m.sender_origin == "CUSTOMER" else "CitiLap")
                ),
                "content_kind": meta_by_msg[m.id].content_kind if m.id in meta_by_msg else "TEXT",
                "content_text": m.content_text or "",
                "created_at_vn": format_inbox_vn_timestamp(m.created_at),
                "created_at_iso": format_utc_iso_timestamp(m.created_at),
            }
            for m in msgs
        ],
    }


@router.post("/threads/{conversation_id}/send")
def desk_send_message_endpoint(
    conversation_id: str,
    payload: DeskSendRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send an outbound human message (or approved AI draft) across any connected channel."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    raw_text = payload.text.strip()
    media_ids = list(dict.fromkeys([m.strip() for m in payload.media_asset_ids if m.strip()]))
    if len(media_ids) > 4:
        raise HTTPException(status_code=400, detail="Tối đa 4 ảnh đính kèm mỗi lần gửi.")
    if media_ids and conv.external_thread_id.startswith("zalo:"):
        parts = conv.external_thread_id.split(":")
        conn_id = parts[1] if len(parts) > 1 else ""
        linked = db.get(ExternalConnection, conn_id) if conn_id else None
        if linked and linked.connector_type == "zalo_ctdozlite":
            raise HTTPException(status_code=422, detail="ctdozlite chỉ hỗ trợ gửi văn bản qua REST.")

    attached_lines: list[str] = []
    for mid in media_ids:
        try:
            asset, _fp = resolve_media_asset_path(db, mid)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=422, detail=f"Ảnh đính kèm không tồn tại: {mid}") from exc
        attached_lines.append(f"[Ảnh đính kèm: {asset.title}](/api/media/files/{asset.id})")

    text = "\n".join(part for part in (raw_text, "\n".join(attached_lines)) if part).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Nội dung tin nhắn hoặc ảnh đính kèm không được trống.")

    _check_outbound_guard(db, conv)

    clean_sender = re.sub(r"[:|\r\n]+", " ", (payload.sender_name or "Sale").strip())[:48] or "Sale"
    source_id = f"cw:desk:{clean_sender}:{uuid.uuid4().hex[:8]}"
    inbox_type = _resolve_desk_inbox_type(conv)

    outcome = handle_chatwoot_message_webhook(
        db,
        inbox_type=inbox_type,
        account_id=conv.account_id,
        external_thread_id=conv.external_thread_id,
        external_msg_id=f"m_desk_{uuid.uuid4().hex[:10]}",
        message_type="outgoing",
        private=False,
        source_id=source_id,
        content_text=text,
        chatwoot_conversation_id=conv.chatwoot_conversation_id,
        customer_name=conv.customer_name,
    )

    if payload.approve_draft:
        clear_conversation_ai_draft(db, conv.id, commit=True)

    delivery_status = "queued" if outcome.created_task_id else "recorded_only"
    dispatch_detail: str | None = None
    if (
        outcome.created_task_id
        and settings.ai_provider_mode != "heuristic_fallback"
        and _is_outbound_connector_conv(conv)
    ):
        try:
            tick_res = worker_manager.orchestrator.run_account_tick(db, account_id=conv.account_id)
            task_obj = db.get(Task, outcome.created_task_id)
            if task_obj is not None:
                db.refresh(task_obj)
                if task_obj.status == TaskStatus.SUCCEEDED.value:
                    delivery_status = "sent"
                elif task_obj.status == TaskStatus.UNCERTAIN.value:
                    delivery_status = "uncertain"
                elif task_obj.status in (TaskStatus.FAILED.value, TaskStatus.EXPIRED.value):
                    delivery_status = "failed"
                dispatch_detail = task_obj.error_message or (str(tick_res.get("detail") or "") if isinstance(tick_res, dict) else None)
        except Exception as exc:
            dispatch_detail = str(exc)[:240]

    publish_inbox_event(conv_id=conv.id, source="desk_send", imported=1)
    if outcome.created_task_id:
        wake_connector_outbound()

    return {
        "ok": True,
        "action": outcome.action,
        "conversation_id": conv.id,
        "message_id": outcome.message_id,
        "created_task_id": outcome.created_task_id,
        "handoff_state": outcome.handoff_state,
        "delivery_status": delivery_status,
        "dispatch_detail": dispatch_detail,
    }


@router.post("/threads/{conversation_id}/handoff")
def desk_set_handoff_endpoint(
    conversation_id: str,
    payload: DeskHandoffRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Switch conversation between AI_AUTO, AI_DRAFT, HUMAN_ACTIVE, or WAITING_HUMAN."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if payload.state not in _VALID_HANDOFF_STATES:
        raise HTTPException(status_code=400, detail="Invalid handoff state")

    conv.handoff_state = payload.state
    conv.handoff_version = (conv.handoff_version or 0) + 1
    if payload.state == HandoffState.HUMAN_ACTIVE.value:
        conv.takeover_acked_at = utcnow()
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
    db.commit()
    publish_inbox_event(conv_id=conv.id, source="desk_handoff", imported=0)
    return {
        "ok": True,
        "conversation_id": conv.id,
        "handoff_state": conv.handoff_state,
        "handoff_version": conv.handoff_version,
    }


@router.post("/threads/{conversation_id}/tags")
def desk_mutate_tag_endpoint(
    conversation_id: str,
    payload: DeskTagRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Add or remove a Pancake-style colored CRM tag on a conversation."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    tag_key = payload.tag_key.strip().lower()
    if not _TAG_KEY_RE.fullmatch(tag_key):
        raise HTTPException(status_code=422, detail="Mã tag không hợp lệ (chỉ dùng a-z, 0-9, -, _).")

    existing = (
        db.query(ConversationTagAssignment)
        .filter(
            ConversationTagAssignment.conversation_id == conv.id,
            ConversationTagAssignment.tag_key == tag_key,
        )
        .first()
    )
    if payload.action == "remove":
        if existing is not None:
            db.delete(existing)
            db.commit()
    else:
        preset = next((p for p in PRESET_CONVERSATION_TAGS if p["key"] == tag_key), None)
        label = payload.tag_label.strip() or (preset["label"] if preset else tag_key)
        color = payload.tag_color.strip() or (preset["color"] if preset else "#f59e0b")
        if existing is None:
            db.add(
                ConversationTagAssignment(
                    id=f"tag_{uuid.uuid4().hex[:12]}",
                    conversation_id=conv.id,
                    tag_key=tag_key,
                    tag_label=label,
                    tag_color=color,
                    created_at=utcnow(),
                )
            )
        else:
            existing.tag_label = label
            existing.tag_color = color
        db.commit()

    publish_inbox_event(conv_id=conv.id, source="desk_tag", imported=0)
    tags = (
        db.query(ConversationTagAssignment)
        .filter(ConversationTagAssignment.conversation_id == conv.id)
        .order_by(ConversationTagAssignment.created_at.asc())
        .all()
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        "tags": [{"key": t.tag_key, "label": t.tag_label, "color": t.tag_color} for t in tags],
    }


@router.post("/threads/{conversation_id}/notes")
def desk_add_note_endpoint(
    conversation_id: str,
    payload: DeskNoteRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Attach a sticky internal Sale note (never sent to the customer)."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    clean_text = payload.note_text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="Nội dung ghi chú không được trống.")

    note = ConversationInternalNote(
        id=f"note_{uuid.uuid4().hex[:12]}",
        conversation_id=conv.id,
        author=(payload.author or "Sale").strip()[:64] or "Sale",
        note_text=clean_text,
        created_at=utcnow(),
    )
    db.add(note)
    db.commit()
    publish_inbox_event(conv_id=conv.id, source="desk_note", imported=0)
    return {
        "ok": True,
        "note": {
            "id": note.id,
            "author": note.author,
            "note_text": note.note_text,
            "created_at_vn": format_inbox_vn_timestamp(note.created_at),
            "created_at_iso": format_utc_iso_timestamp(note.created_at),
        },
    }


@router.post("/threads/{conversation_id}/outcome")
def desk_set_outcome_endpoint(
    conversation_id: str,
    payload: DeskOutcomeRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Tag conversation sales outcome (QUALIFIED / WON / LOST) & order code from CitiLap Desk."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    updated = tag_conversation_sales_outcome(
        db,
        conversation_id=conv.id,
        outcome=payload.outcome,
        order_code=payload.order_code.strip() or None,
    )
    if payload.source_tag.strip():
        updated.source_tag = payload.source_tag.strip()[:64]
        db.commit()
    publish_inbox_event(conv_id=conv.id, source="desk_outcome", imported=0)
    return {
        "ok": True,
        "conversation_id": updated.id,
        "lead_outcome": updated.lead_outcome or "",
        "order_code": updated.order_code or "",
    }


@router.post("/threads/{conversation_id}/private-reply")
def desk_private_reply_endpoint(
    conversation_id: str,
    payload: DeskPrivateReplyRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send a 1-on-1 Messenger DM to the author of a Fanpage comment (`meta_cmt:...`) — replaces Pancake inbox-from-comment."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    ext_tid = conv.external_thread_id or ""
    if conv.channel_type != ChannelType.FANPAGE.value or not re.fullmatch(r"meta_cmt:[^:\s]+:.+", ext_tid):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ nhắn riêng từ hội thoại bình luận Fanpage (meta_cmt:).")

    _check_outbound_guard(db, conv)

    from app.api.routes_ops import _send_private_comment_reply

    conn_id = ext_tid.split(":", 2)[1]
    res = _send_private_comment_reply(db, conv, payload.comment_id.strip(), conn_id, payload.text.strip())
    if not res.get("ok"):
        status_code = 423 if res.get("blocked_by_stop_all") else 502
        raise HTTPException(status_code=status_code, detail=str(res.get("error") or "PRIVATE_REPLY_FAILED"))

    note_msg = Message(
        id=f"msg_privnote_{uuid.uuid4().hex[:10]}",
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        account_id=conv.account_id,
        external_msg_id=f"priv_note_{res.get('message_id') or uuid.uuid4().hex[:8]}"[:128],
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id=f"cw:desk_priv:{(payload.sender_name or 'Sale').strip()[:24]}:{uuid.uuid4().hex[:6]}",
        content_text=f"[Đã nhắn riêng Messenger] {payload.text.strip()}",
        created_at=utcnow(),
    )
    db.add(note_msg)
    conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
    conv.handoff_version = (conv.handoff_version or 1) + 1
    conv.context_version = (conv.context_version or 1) + 1
    clear_conversation_ai_draft(db, conv.id, commit=False)
    db.commit()
    publish_inbox_event(conv_id=conv.id, source="desk_private_reply", imported=1)
    return {
        "ok": True,
        "conversation_id": conv.id,
        "message_id": note_msg.id,
        "external_message_id": res.get("message_id"),
        "delivery_status": "sent",
    }


@router.get("/media/folders")
def desk_media_folders_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List Pancake-style product photo folders for CitiLap Desk."""
    ensure_inbox_pro_defaults(db)
    folders = db.query(MediaFolder).order_by(MediaFolder.sort_order.asc(), MediaFolder.name.asc()).all()
    return {
        "ok": True,
        "folders": [
            {"id": f.id, "name": f.name, "slug": f.slug, "color": f.color}
            for f in folders
        ],
    }


@router.get("/media/assets")
def desk_media_assets_endpoint(
    folder_id: str = "",
    q: str = "",
    limit: int = Query(default=40, ge=1, le=120),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List stored product/showroom images for quick attachment from CitiLap Desk."""
    query = db.query(MediaAsset)
    if folder_id.strip():
        query = query.filter(MediaAsset.folder_id == folder_id.strip())
    rows = query.order_by(MediaAsset.created_at.desc()).limit(200).all()
    needle = q.strip().lower()
    items: list[dict[str, Any]] = []
    for a in rows:
        if needle and needle not in f"{a.title} {a.sku or ''} {a.file_name}".lower():
            continue
        items.append(
            {
                "id": a.id,
                "folder_id": a.folder_id,
                "sku": a.sku or "",
                "title": a.title,
                "file_name": a.file_name,
                "url": f"/api/media/files/{a.id}",
                "width": a.width,
                "height": a.height,
            }
        )
        if len(items) >= limit:
            break
    return {"ok": True, "count": len(items), "assets": items}


@router.get("/catalog/search")
def desk_catalog_search_endpoint(
    q: str = "",
    only_in_stock: bool = True,
    limit: int = Query(default=12, ge=1, le=50),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    """Search verified laptop inventory strictly from CatalogAdapter (Truth Guardrail)."""
    snap = catalog_adapter.get_snapshot()
    items = list(snap.items_by_sku.values())
    needle = q.strip().lower()
    matched: list[dict[str, Any]] = []
    for item in items:
        if only_in_stock and item.status != CatalogStatus.CON_HANG.value:
            continue
        haystack = " ".join(
            [
                item.sku or "",
                item.model_name or "",
                item.specs_summary or "",
                item.warranty_note or "",
            ]
        ).lower()
        if needle and not all(tok in haystack for tok in needle.split()):
            continue
        matched.append(
            {
                "sku": item.sku,
                "model_name": item.model_name,
                "status": item.status,
                "price_vnd": item.price_vnd,
                "price_display": f"{item.price_vnd:,}đ".replace(",", ".") if item.price_vnd else "",
                "specs_summary": item.specs_summary,
                "warranty_note": item.warranty_note,
                "battery_test": item.battery_test or "",
            }
        )
        if len(matched) >= limit:
            break
    return {"ok": True, "count": len(matched), "items": matched}


@router.post("/threads/{conversation_id}/send-spec-card")
def desk_send_spec_card_endpoint(
    conversation_id: str,
    payload: DeskSpecCardRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Generate a verified Spec-Card PNG from CatalogAdapter and queue outbound send."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    _check_outbound_guard(db, conv)

    snap = catalog_adapter.get_snapshot()
    item = snap.items_by_sku.get(payload.sku.strip())
    if item is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy mã máy {payload.sku} trong kho.")
    if item.status != CatalogStatus.CON_HANG.value:
        raise HTTPException(status_code=422, detail=f"Mã {item.sku} hiện không ở trạng thái CON_HANG ({item.status}).")

    try:
        persona = validate_persona_id(payload.persona_id)
        png_path = generate_spec_card_png(item, persona_id=persona)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    price_fmt = f"{item.price_vnd:,}đ".replace(",", ".")
    specs = item.specs_summary or ""
    base_caption = (payload.caption or "").strip() or (
        f"Dạ em gửi thông số mẫu {item.model_name} ({item.sku}):\n"
        f"• Cấu hình: {specs}\n"
        f"• Giá niêm yết CitiLap: {price_fmt}\n"
        f"Anh/chị xem ưng ý em giữ máy test kỹ gửi video thực tế luôn ạ!"
    )

    send_res = desk_send_message_endpoint(
        conversation_id=conv.id,
        payload=DeskSendRequest(text=base_caption, sender_name=payload.sender_name, approve_draft=True),
        _auth=_auth,
        db=db,
    )
    return {
        **send_res,
        "sku": item.sku,
        "spec_card_path": str(png_path),
        "price_vnd": item.price_vnd,
    }


@router.post("/zalo/events")
def desk_zalo_push_events_endpoint(
    payload: DeskZaloPushRequest,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Receive realtime Zalo messages pushed directly from the CitiLap Desk (ctdozlite fork)."""
    uin = payload.uin.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uin):
        raise HTTPException(status_code=422, detail="Zalo UIN không hợp lệ.")

    conn = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "zalo_ctdozlite",
            ExternalConnection.external_id == uin,
        )
        .first()
    )
    if conn is None or not conn.enabled:
        raise HTTPException(status_code=404, detail="Không tìm thấy kết nối ctdozlite đang bật cho tài khoản này.")

    if not payload.messages:
        return {"ok": True, "connection_id": conn.id, "imported_messages": 0}

    from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox

    raw_items = [m.model_dump() for m in payload.messages]
    res = sync_zalo_messages_to_inbox(
        db,
        connection_id=conn.id,
        raw_messages=raw_items,
        allow_desk_push=True,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "ZALO_PUSH_INGEST_FAILED"))
    return res


@router.get("/stream")
def desk_sse_stream_endpoint(
    once: bool = Query(False),
    _auth: str = Depends(require_admin_read),
) -> StreamingResponse:
    """Realtime SSE stream for CitiLap Desk (<300ms push on any channel message/tag/handoff)."""

    async def _event_gen():
        sub_id, q = subscribe_inbox_events()
        try:
            init_evt = {
                "type": "connected",
                "app": "citilap-bridge",
                "seq": get_latest_inbox_seq(),
                "conv_id": "",
                "source": "desk_sse_init",
                "imported": 0,
            }
            yield f"data: {json.dumps(init_evt, ensure_ascii=False)}\n\n"
            if once:
                return
            while True:
                try:
                    async with asyncio.timeout(15):
                        evt = await q.receive()
                except TimeoutError:
                    yield ": keepalive\n\n"
                else:
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
        finally:
            unsubscribe_inbox_events(sub_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
