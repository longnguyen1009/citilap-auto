"""CitiLap Desk Omnichannel API (`/api/desk/v1/*`) for the ctdozlite Rust Desktop Fork.

Provides a unified, fail-closed REST + SSE contract so CitiLap Desk (Rust/egui)
can operate as a single native desktop inbox across Zalo, Fanpage Messenger,
Pancake, Personal Messenger, TikTok, and Website — while CitiLap Bridge remains
the single source of truth for Catalog pricing, Truth Guardrail, AI Director,
STOP_ALL, AccountLock fencing, and HUMAN_ACTIVE handoff.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.routes_ops import (
    change_inbox_handoff,
    check_private_reply_request_id_conflict,
    ensure_no_unresolved_transport_send,
    private_reply_request_keys,
)
from app.core.connector_contract import RelayLeaseCommand, RelayReceipt, relay_worker_prefix
from app.core.message_history import (
    _map_task_status_to_delivery,
    _sanitize_task_error_text as _safe_desk_task_error,
    fetch_message_history,
)
from app.api.state import catalog_adapter
from app.autosale.identity_links import (
    StaleIdentityLinkError,
    build_authorized_customer_360,
    create_manual_identity_link,
    is_group_conversation,
    list_identity_links,
    propose_evidence_links_for_conversation,
    update_identity_link_status,
)
from app.autosale.inbox_pro import (
    MAX_MEDIA_UPLOAD_BYTES,
    PRESET_CONVERSATION_TAGS,
    clear_conversation_ai_draft,
    compute_conversation_who_state,
    compute_inbox_filter_and_channel_counts,
    conversation_unread_version,
    default_media_folders_readonly,
    default_quick_replies_readonly,
    format_inbox_vn_timestamp,
    format_utc_iso_timestamp,
    inbox_conversation_page,
    inbox_window_metadata,
    mark_conversation_read,
    normalize_utc_datetime,
    resolve_media_asset_path,
    save_uploaded_media_asset,
    visible_crm_text,
)
from app.autosale.inbox_projection import (
    build_thread_contract as _thread_contract,
    channel_short_label as _channel_short_label,
    load_thread_window_context,
)
from app.autosale.spec_card import generate_spec_card_png, validate_persona_id
from app.catalog.adapter import CatalogStatus
from app.config import settings
from app.core import zalo_reactions
from app.connectors import ctdozlite
from app.connectors.meta_graph import (
    reconcile_fanpage_uncertain_tasks_with_recorded_receipts,
)
from app.core.desk_reads import staff_states, write_staff_read
from app.core.desk_collab import (
    ConversationAssignment,
    DeskPrincipal,
    DeskSession,
    DeskUser,
    DeskUserPolicy,
    TakeoverConflictError,
    apply_principal_capabilities_to_contract as _apply_principal_capabilities,
    authenticate_desk_principal,
    bulk_assign_conversations,
    bump_ai_cancel_token,
    capture_ai_draft_feedback_on_send,
    claim_conversation_for_principal,
    clear_saved_views_for_user,
    compute_team_kpi_report,
    sales_conversation_filters,
    create_desk_user,
    create_saved_view,
    delete_saved_view,
    ensure_can_manage_desk_target,
    ensure_principal_account_access,
    ensure_principal_permission,
    get_authorized_conversation_for_principal as _get_authorized_conversation,
    escalate_overdue_waiting_conversations,
    filter_and_sanitize_sync_event_for_principal,
    get_conversation_presence,
    guard_reply_versions,
    is_phone_like_query,
    is_unrestricted_owner,
    issue_desk_session_token,
    list_assignable_desk_users,
    list_saved_views,
    mask_phone_numbers,
    normalize_server_origin,
    record_outcome_attribution,
    require_desk_owner_or_admin,
    resolve_effective_sender_name,
    resolve_user_effective_grants,
    revalidate_desk_principal,
    revoke_all_user_sessions,
    revoke_desk_session,
    serialize_assignment,
    serialize_desk_user,
    set_conversation_presence,
    set_user_availability,
    update_desk_user_policy,
)
from app.core.desk_media import (
    MAX_DESK_FILE_UPLOAD_BYTES,
    build_attachment_descriptor,
    media_kind_for_mime,
    principal_can_access_inbound_media,
    principal_can_access_media_asset,
    resolve_desk_media_asset,
    save_durable_media_blob,
)
from app.core.desk_sync import (
    fetch_desk_sync_events,
    get_latest_sync_cursor,
    get_sync_cursor_state,
    record_desk_sync_event,
)
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    is_stop_all_enabled,
    lease_next_task,
    release_account_lock,
)
from app.core.kpi import tag_conversation_sales_outcome
from app.core.message_semantics import (
    message_content_map,
    native_group_avatar,
    native_group_count,
    native_group_crm_alias,
    native_group_title,
)
from app.autosale.inbox_media import message_media, restricted_text
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInternalNote,
    ConversationInboxState,
    ConversationTagAssignment,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    MessageContent,
    OutboundDispatch,
    QuickReplyShortcut,
    SenderOrigin,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.realtime_bus import (
    get_latest_inbox_seq,
    publish_inbox_event,
    record_sse_reconnect,
    subscribe_inbox_events,
    unsubscribe_inbox_events,
    wake_connector_outbound,
    wake_omnichannel_sync,
)
from app.core.sync import handle_chatwoot_message_webhook, resolve_conversation_inbox_type
from app.core.worker import worker_manager
from app.db import get_db

router = APIRouter(prefix="/api/desk/v1", tags=["citilap-desk"])
alias_router = APIRouter(prefix="/api/desk", tags=["citilap-desk"])

_TAG_KEY_RE = re.compile(r"^[a-z0-9_-]{2,48}$")


def require_desk_read(request: Request, db: Session = Depends(get_db)) -> DeskPrincipal:
    return authenticate_desk_principal(request, db, is_mutation=False)


def require_desk_mutation(request: Request, db: Session = Depends(get_db)) -> DeskPrincipal:
    return authenticate_desk_principal(request, db, is_mutation=True)


class DeskAvailabilityRequest(BaseModel):
    status: Literal["ONLINE", "BUSY_AT_COUNTER", "OFFLINE"]


class DeskPresenceRequest(BaseModel):
    state: Literal["viewing", "typing", "idle"] = "viewing"


class DeskAdminCreateUserRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=48)
    display_name: str = Field(..., min_length=1, max_length=80)
    role: Literal["OWNER", "ADMIN", "SALE"] = "SALE"
    persona_id: str = Field(default="sale_1", max_length=32)
    allowed_account_ids: list[str] = Field(default_factory=list, max_length=50)
    permissions: dict[str, bool] | None = None
    explicit_account_scope: bool | None = None
    device_label: str = Field(default="Desk", max_length=80)


class DeskAdminUpdatePolicyRequest(BaseModel):
    allowed_account_ids: list[str] | None = Field(default=None, max_length=50)
    explicit_account_scope: bool | None = None
    permissions: dict[str, bool] | None = None
    role: Literal["OWNER", "ADMIN", "SALE"] | None = None
    is_active: bool | None = None


class DeskClaimRequest(BaseModel):
    expected_handoff_version: int | None = Field(default=None, ge=0)


class DeskAdminIssueTokenRequest(BaseModel):
    device_label: str = Field(default="Desk", max_length=80)


class DeskAdminRevokeAllRequest(BaseModel):
    deactivate_user: bool = False


class DeskReadRequest(BaseModel):
    expected_context_version: int = Field(ge=0)
    expected_unread_version: str | None = Field(max_length=64)
    last_seen_message_id: str | None = Field(max_length=64)


class DeskSendRequest(BaseModel):
    text: str = Field(default="", max_length=16000)
    sender_name: str = Field(default="Sale", max_length=64)
    approve_draft: bool = False
    expected_handoff_version: int | None = Field(default=None, ge=0)
    expected_context_version: int | None = Field(default=None, ge=0)
    client_request_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    reply_to_id: str = Field(default="", max_length=64)
    media_asset_ids: list[str] = Field(default_factory=list, max_length=4)


class DeskOutcomeRequest(BaseModel):
    outcome: Literal["QUALIFIED", "WON", "LOST"]
    order_code: str = Field(default="", max_length=64)
    source_tag: str = Field(default="", max_length=64)


class DeskPrivateReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1900)
    comment_id: str = Field(default="", max_length=128)
    sender_name: str = Field(default="Sale", max_length=64)
    client_request_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{1,64}$")


class DeskHandoffRequest(BaseModel):
    expected_handoff_version: int = Field(ge=0)
    state: Literal["AI_AUTO", "AI_DRAFT", "HUMAN_ACTIVE", "WAITING_HUMAN"]


class DeskTagRequest(BaseModel):
    action: Literal["add", "remove"] = "add"
    tag_key: str = Field(..., min_length=2, max_length=48)
    tag_label: str = Field(default="", max_length=80)
    tag_color: str = Field(default="#f59e0b", max_length=24)


class DeskNoteRequest(BaseModel):
    note_text: str = Field(..., min_length=1, max_length=4000)
    author: str = Field(default="Sale", max_length=64)


class DeskBulkAssignItem(BaseModel):
    conversation_id: str = Field(..., min_length=1, max_length=64)
    expected_handoff_version: int = Field(ge=0)


class DeskBulkAssignRequest(BaseModel):
    items: list[DeskBulkAssignItem] = Field(..., min_length=1, max_length=50)
    target_user_id: str = Field(default="", max_length=64)
    confirmed: bool = False


class DeskSavedViewCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    filters: dict[str, Any] = Field(default_factory=dict)
    server_origin: str = Field(default="", max_length=255)


class DeskSpecCardRequest(BaseModel):
    sku: str = Field(..., min_length=1, max_length=80)
    persona_id: str = Field(default="sale_1", max_length=32)
    caption: str = Field(default="", max_length=1000)
    sender_name: str = Field(default="Sale", max_length=64)
    client_request_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    expected_price_vnd: int | None = Field(default=None, ge=1)
    expected_item_version: str | None = Field(default=None, max_length=64)


class DeskSalesCompareRequest(BaseModel):
    sku_a: str = Field(..., min_length=1, max_length=80)
    sku_b: str = Field(..., min_length=1, max_length=80)
    expected_price_a_vnd: int | None = Field(default=None, ge=1)
    expected_price_b_vnd: int | None = Field(default=None, ge=1)


class DeskSalesInstallmentRequest(BaseModel):
    sku: str = Field(..., min_length=1, max_length=80)
    down_payment_pct: int = Field(default=20)
    terms: list[int] = Field(default_factory=lambda: [3, 6, 9, 12])
    expected_price_vnd: int | None = Field(default=None, ge=1)
    expected_item_version: str | None = Field(default=None, max_length=64)


class DeskOrderDraftCreateRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    sku: str = Field(..., min_length=1, max_length=80)
    quantity: int = Field(default=1)
    deposit_vnd: int = Field(default=0)
    payment_method: str = Field(default="COD", max_length=32)
    installment_down_payment_pct: int | None = Field(default=None)
    installment_months: int | None = Field(default=None)
    delivery_mode: str = Field(default="SHOWROOM", max_length=32)
    delivery_address: str = Field(default="", max_length=400)
    customer_name: str = Field(default="", max_length=200)
    customer_phone: str = Field(default="", max_length=32)
    note: str = Field(default="", max_length=1000)
    expected_price_vnd: int | None = Field(default=None, ge=1)
    expected_item_version: str | None = Field(default=None, max_length=64)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = Field(default=None, ge=0)


class DeskOrderDraftUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    sku: str | None = Field(default=None, max_length=80)
    quantity: int | None = Field(default=None)
    deposit_vnd: int | None = Field(default=None)
    payment_method: str | None = Field(default=None, max_length=32)
    installment_down_payment_pct: int | None = Field(default=None)
    installment_months: int | None = Field(default=None)
    delivery_mode: str | None = Field(default=None, max_length=32)
    delivery_address: str | None = Field(default=None, max_length=400)
    customer_name: str | None = Field(default=None, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=1000)
    accept_updated_quote: bool = False
    expected_price_vnd: int | None = Field(default=None, ge=1)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = Field(default=None, ge=0)


class DeskOrderDraftConfirmRequest(BaseModel):
    confirm_explicit: bool = False
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    expected_version: int = Field(..., ge=1)
    expected_price_vnd: int = Field(..., ge=1)
    expected_item_version: str | None = Field(default=None, max_length=64)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = Field(default=None, ge=0)


class DeskOrderDraftCancelRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    reason: str = Field(default="", max_length=240)
    expected_account_id: str | None = Field(default=None, max_length=64)


class DeskAppointmentCreateRequest(BaseModel):
    scheduled_at: str = Field(..., min_length=1, max_length=64)
    location: str = Field(..., min_length=1, max_length=160)
    purpose: str = Field(default="TEST_MACHINE", max_length=32)
    sku: str | None = Field(default=None, max_length=64)
    note: str = Field(default="", max_length=1000)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = Field(default=None, ge=0)


class DeskAppointmentUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: str | None = Field(default=None, max_length=24)
    scheduled_at: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=160)
    note: str | None = Field(default=None, max_length=1000)
    expected_account_id: str | None = Field(default=None, max_length=64)


class DeskZaloPushMessage(BaseModel):
    senderAvatar: str | None = Field(default=None, max_length=512)
    groupAvatar: str | None = Field(default=None, max_length=512)
    memberCount: int | None = Field(default=None, strict=True, gt=0, le=2**31 - 1)
    threadId: str = Field(..., min_length=1, max_length=64)
    threadName: str | None = None
    threadType: int = 0  # 0 = PERSON, 1 = GROUP
    msgId: str = Field(..., min_length=1, max_length=128)
    cliMsgId: str | None = Field(default=None, max_length=128)
    cli_msg_id: str | None = Field(default=None, max_length=128)
    isSelf: bool = False
    ts: int | float | str | None = None
    senderId: str | None = None
    senderName: str | None = None
    msgType: str | None = "webchat"
    replyToId: str | None = Field(default=None, max_length=128)
    replyToSender: str | None = Field(default=None, max_length=120)
    reply_to_sender: str | None = Field(default=None, max_length=120)
    replyToText: str | None = Field(default=None, max_length=600)
    reply_to_text: str | None = Field(default=None, max_length=600)
    replyToPreview: dict[str, Any] | None = None
    reply_to_preview: dict[str, Any] | None = None
    imageUrl: str | None = Field(default=None, max_length=2048)
    attachments: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    mentions: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    mediaAssetIds: list[str] | None = Field(default=None, max_length=8)
    callMetadata: dict[str, Any] | None = None
    raw_json: str | dict[str, Any] | None = None
    reactions: Any = None
    is_edited: bool | None = None
    edited_at: int | float | str | None = None
    is_recalled: bool | None = None
    recalled_at: int | float | str | None = None
    is_pinned: bool | None = None
    pinned_at: int | float | str | None = None
    mediaMetadata: dict[str, Any] | None = None
    media_metadata: dict[str, Any] | None = None
    text: str = ""

    @field_validator("raw_json")
    @classmethod
    def _validate_push_raw_json(cls, v: Any) -> Any:
        if isinstance(v, str) and len(v) > 65536:
            raise ValueError("raw_json exceeds maximum length of 65536")
        return v


class DeskZaloPushRequest(BaseModel):
    uin: str = Field(..., min_length=1, max_length=32)
    history: bool = False
    messages: list[DeskZaloPushMessage] = Field(default_factory=list, max_length=500)


class DeskZaloEnsureThreadMessage(BaseModel):
    threadId: str | None = Field(default=None, max_length=64)
    thread_id: str | None = Field(default=None, max_length=64)
    threadName: str | None = Field(default=None, max_length=256)
    thread_name: str | None = Field(default=None, max_length=256)
    threadType: int | str | None = None
    thread_type: int | str | None = None
    msgId: str | None = Field(default=None, max_length=128)
    msg_id: str | None = Field(default=None, max_length=128)
    cliMsgId: str | None = Field(default=None, max_length=128)
    cli_msg_id: str | None = Field(default=None, max_length=128)
    isSelf: bool | None = None
    is_self: bool | None = None
    is_outgoing: bool | None = None
    ts: int | float | str | None = None
    senderAvatar: str | None = Field(default=None, max_length=512)
    senderId: str | None = Field(default=None, max_length=128)
    sender_id: str | None = Field(default=None, max_length=128)
    senderName: str | None = Field(default=None, max_length=256)
    sender_name: str | None = Field(default=None, max_length=256)
    msgType: str | None = Field(default=None, max_length=64)
    msg_type: str | None = Field(default=None, max_length=64)
    replyToId: str | None = Field(default=None, max_length=128)
    reply_to_id: str | None = Field(default=None, max_length=128)
    replyToSender: str | None = Field(default=None, max_length=120)
    reply_to_sender: str | None = Field(default=None, max_length=120)
    replyToText: str | None = Field(default=None, max_length=600)
    reply_to_text: str | None = Field(default=None, max_length=600)
    replyToPreview: dict[str, Any] | None = None
    reply_to_preview: dict[str, Any] | None = None
    imageUrl: str | None = Field(default=None, max_length=2048)
    image_url: str | None = Field(default=None, max_length=2048)
    attachments: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    mentions: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    mediaAssetIds: list[str] | None = Field(default=None, max_length=8)
    callMetadata: dict[str, Any] | None = None
    raw_json: str | dict[str, Any] | None = None
    reactions: Any = None
    is_edited: bool | None = None
    edited_at: int | float | str | None = None
    is_recalled: bool | None = None
    recalled_at: int | float | str | None = None
    is_pinned: bool | None = None
    pinned_at: int | float | str | None = None
    mediaMetadata: dict[str, Any] | None = None
    media_metadata: dict[str, Any] | None = None
    text: str = Field(default="", max_length=16000)

    @field_validator("threadType", "thread_type", "ts")
    @classmethod
    def _validate_short_scalar_str(cls, v: Any) -> Any:
        if isinstance(v, str) and len(v) > 64:
            raise ValueError("Field string value exceeds maximum length of 64")
        return v

    @field_validator("raw_json")
    @classmethod
    def _validate_ensure_raw_json(cls, v: Any) -> Any:
        if isinstance(v, str) and len(v) > 65536:
            raise ValueError("raw_json exceeds maximum length of 65536")
        return v


class DeskZaloEnsureThreadRequest(BaseModel):
    uin: str = Field(..., min_length=1, max_length=32)
    thread_id: str = Field(..., min_length=1, max_length=64)
    thread_name: str = Field(default="", max_length=200)
    is_group: bool = False
    messages: list[DeskZaloEnsureThreadMessage] = Field(default_factory=list, max_length=500)


class DeskIdentityLinkProposeRequest(BaseModel):
    target_conversation_id: str = Field(default="", max_length=64)
    evidence_note: str = Field(default="", max_length=1000)
    actor: str = Field(default="", max_length=64)
    verified: bool = False


class DeskIdentityLinkStatusRequest(BaseModel):
    status: Literal["PROPOSED", "VERIFIED", "REJECTED"]
    actor: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=1000)
    expected_status: Literal["PROPOSED", "VERIFIED", "REJECTED"] | None = None
    expected_updated_at: str | None = Field(default=None, max_length=64)


class DeskZaloAutoBindRequest(BaseModel):
    uin: str = Field(..., min_length=1, max_length=32)
    display_name: str = Field(default="", max_length=120)
    api_port: int = Field(default=17890, ge=17890, le=17909)
    version: str = Field(default="", max_length=64)
    relay_mode: bool = False


class DeskZaloRelayLeaseRequest(BaseModel):
    reaction_v1: bool = Field(default=False, strict=True)
    uin: str = Field(..., min_length=1, max_length=32)
    lease_seconds: int = Field(default=45, ge=15, le=180)


class DeskZaloRelayCompleteRequest(RelayReceipt):
    """Compatibility name for the v1 receipt endpoint."""

    reaction_ack: bool = Field(default=False, strict=True)



class DeskResolveUncertainRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=80)
    expected_status: Literal["UNCERTAIN", "QUARANTINED_RESTORE", "PENDING", "LEASED"] = "UNCERTAIN"
    expected_generation: int | None = Field(default=None, ge=0)
    resolution: Literal["CANCELLED_STALE", "FAILED", "SUCCEEDED"] = "CANCELLED_STALE"
    external_msg_id: str = Field(default="", max_length=128)
    actor_name: str = Field(default="Sale", max_length=64)


def _spec_card_target(conv: Conversation) -> tuple[str, str, str, int, int]:
    return conv.account_id, conv.channel_type, conv.external_thread_id, conv.context_version, conv.handoff_version


def _check_outbound_guard(
    db: Session, conv: Conversation, capability: str = "send_text",
    expected_target: tuple[str, str, str, int, int] | None = None,
) -> None:
    if expected_target is not None and _spec_card_target(conv) != expected_target:
        raise HTTPException(409, "Hội thoại đã thay đổi. Kiểm tra trước khi gửi lại.")
    if is_stop_all_enabled(db):
        raise HTTPException(423, "STOP_ALL đang bật — mọi thao tác gửi tin tạm khóa.")
    acc = db.get(Account, conv.account_id)
    if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        raise HTTPException(403, "Tài khoản đang tạm dừng hoặc không hoạt động.")
    if conv.channel_type == ChannelType.TIKTOK.value or not resolve_conversation_inbox_type(conv):
        raise HTTPException(422, "Kênh này chưa hỗ trợ gửi tin.")
    contract = _thread_contract(conv, acc, db.get(ConversationContext, conv.id), db.query(ExternalConnection).all(), False)
    if not contract["capabilities"][capability]:
        raise HTTPException(403, contract["send_block_reason"] or "Thao tác không được hỗ trợ hoặc kết nối chưa sẵn sàng.")


def _parse_task_payload(raw: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _summarize_blocking_tasks(
    conv_account_id: str,
    rows: list[Task],
    dispatches_by_task: dict[str, OutboundDispatch],
) -> tuple[bool, bool, str, dict[str, Any] | None, int]:
    """Summarize unresolved MESSENGER_SEND tasks for one conversation."""
    blocking: list[dict[str, Any]] = []
    for task in rows:
        if task.account_id != conv_account_id:
            continue
        if task.status in ("PENDING", "LEASED") and task.origin == "AI":
            continue  # Human takeover cancels unsent AI work.
        disp = dispatches_by_task.get(task.id)
        blocking.append(
            {
                "task_id": task.id,
                "status": task.status,
                "origin": task.origin,
                "account_id": task.account_id,
                "lease_generation": int(task.lease_generation or 0),
                "created_at": format_utc_iso_timestamp(task.created_at) or "",
                "created_at_vn": format_inbox_vn_timestamp(task.created_at) or "",
                "error_message": _safe_desk_task_error(task.error_message),
                "has_provider_receipt": bool(disp and (disp.external_msg_id or "").strip()),
            }
        )
    if not blocking:
        return False, False, "", None, 0
    priority = {
        TaskStatus.UNCERTAIN.value: 0,
        TaskStatus.QUARANTINED_RESTORE.value: 1,
        TaskStatus.SENDING.value: 2,
        TaskStatus.LEASED.value: 3,
        TaskStatus.PENDING.value: 4,
    }
    blocking.sort(key=lambda item: (priority.get(str(item["status"]), 9), str(item["created_at"]), str(item["task_id"])))
    primary = blocking[0]
    tid = str(primary["task_id"])
    err = str(primary["error_message"])
    err_suffix = f": {err}" if err else ""
    if primary["status"] == TaskStatus.UNCERTAIN.value:
        return (
            True,
            True,
            f"Tin chưa có xác nhận (tác vụ {tid}{err_suffix}). Kiểm tra lịch sử và đối soát trong Hệ thống của Bridge.",
            primary,
            len(blocking),
        )
    if primary["status"] in ("SENDING", "QUARANTINED_RESTORE"):
        return (
            True,
            False,
            f"Có tin đang gửi hoặc bị cách ly (tác vụ {tid}{err_suffix}). Kiểm tra trong Hệ thống của Bridge.",
            primary,
            len(blocking),
        )
    return (
        False,
        False,
        f"Tin trước vẫn trong hàng đợi (tác vụ {tid}). Kiểm tra hoặc hủy lệnh chờ trong Hệ thống của Bridge.",
        primary,
        len(blocking),
    )


def _public_unresolved_task(unresolved_task: dict[str, Any] | None) -> dict[str, Any] | None:
    if unresolved_task is None:
        return None
    return {
        "task_id": unresolved_task["task_id"],
        "status": unresolved_task["status"],
        "origin": unresolved_task["origin"],
        "lease_generation": int(unresolved_task["lease_generation"]),
        "created_at": unresolved_task["created_at"],
        "created_at_vn": unresolved_task["created_at_vn"],
        "error_message": unresolved_task["error_message"],
        "has_provider_receipt": unresolved_task["has_provider_receipt"],
    }


_UNRESOLVED_BLOCKED_SEND_CAPABILITIES = (
    "send_text",
    "send_media",
    "send_image",
    "send_file",
    "spec_card",
    "private_reply",
    "approve_draft",
    "quote",
)


def _apply_unresolved_send_capabilities(
    contract: dict[str, Any],
    *,
    has_unresolved_send: bool,
    unresolved_reason: str,
) -> dict[str, Any]:
    """Gate outbound send capabilities at the Desk route layer using already-fetched send state."""
    if not has_unresolved_send:
        return contract
    caps = dict(contract.get("capabilities") or {})
    for key in _UNRESOLVED_BLOCKED_SEND_CAPABILITIES:
        caps[key] = False
    updated = dict(contract)
    updated["capabilities"] = caps
    if not str(updated.get("send_block_reason") or "").strip() and unresolved_reason:
        updated["send_block_reason"] = unresolved_reason
    return updated


def _desk_send_states_batch(
    db: Session,
    convs: list[Conversation],
) -> dict[str, tuple[bool, bool, str, dict[str, Any] | None, int]]:
    """Load unresolved MESSENGER_SEND state for a window of conversations in two bounded queries."""
    if not convs:
        return {}
    conv_account_by_id = {c.id: c.account_id for c in convs}
    account_ids = list(set(conv_account_by_id.values()))
    raw_rows = list(
        db.scalars(
            select(Task)
            .where(
                Task.conversation_id.in_(list(conv_account_by_id)),
                Task.account_id.in_(account_ids),
                Task.type == TaskType.MESSENGER_SEND.value,
                Task.status.in_(["PENDING", "LEASED", "SENDING", "UNCERTAIN", "QUARANTINED_RESTORE"]),
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
            .execution_options(populate_existing=True)
        ).all()
    )
    rows = [t for t in raw_rows if t.conversation_id and conv_account_by_id.get(t.conversation_id) == t.account_id]
    if not rows:
        return {c.id: (False, False, "", None, 0) for c in convs}
    task_ids = [t.id for t in rows]
    dispatches_by_task: dict[str, OutboundDispatch] = {}
    for d_row in db.scalars(
        select(OutboundDispatch)
        .where(OutboundDispatch.task_id.in_(task_ids))
        .execution_options(populate_existing=True)
    ).all():
        dispatches_by_task[d_row.task_id] = d_row
    rows_by_conv: dict[str, list[Task]] = {}
    for t in rows:
        if t.conversation_id:
            rows_by_conv.setdefault(t.conversation_id, []).append(t)
    return {
        c.id: _summarize_blocking_tasks(c.account_id, rows_by_conv.get(c.id, []), dispatches_by_task)
        for c in convs
    }


def _desk_send_state(db: Session, conv: Conversation) -> tuple[bool, bool, str, dict[str, Any] | None, int]:
    """Keep unresolved provider attempts fail-closed until an echo or operator receipt resolves them."""
    return _desk_send_states_batch(db, [conv]).get(conv.id, (False, False, "", None, 0))


def _request_digest(payload: BaseModel) -> str:
    return hashlib.sha256(payload.model_dump_json().encode()).hexdigest()


def _desk_delivery(db: Session, conv: Conversation, task: Task, action: str) -> dict[str, Any]:
    body = _parse_task_payload(task.payload_json)
    safe_err = _safe_desk_task_error(task.error_message) or None
    delivery, error = _map_task_status_to_delivery(task.status, dispatch_detail=safe_err)
    receipt = db.scalar(select(OutboundDispatch.external_msg_id).where(OutboundDispatch.task_id == task.id))
    client_req_id = str(body.get("client_request_id") or "").strip()
    if not client_req_id and task.idempotency_key.startswith(f"desk:{conv.id}:"):
        client_req_id = task.idempotency_key.split(":", 2)[2]
    return {
        "ok": True, "action": action, "conversation_id": conv.id, "handoff_state": conv.handoff_state,
        "message_id": body.get("local_message_id"), "created_task_id": task.id,
        "client_request_id": client_req_id or None,
        "delivery_status": delivery, "dispatch_detail": error, "external_message_id": receipt,
    }


def _replay_desk_task(db: Session, conv: Conversation, key: str | None, digest: str) -> dict[str, Any] | None:
    if not key:
        return None
    if key.startswith("desk:") and private_reply_request_keys(db, conv, key.rsplit(":", 1)[1]):
        raise HTTPException(409, "Mã yêu cầu đã dùng cho nội dung khác.")
    task = db.query(Task).filter_by(idempotency_key=key).populate_existing().first()
    if not task:
        return None
    if (task.conversation_id != conv.id or task.account_id != conv.account_id
            or _parse_task_payload(task.payload_json).get("desk_digest") != digest):
        raise HTTPException(409, "Mã yêu cầu đã dùng cho nội dung khác.")
    return _desk_delivery(db, conv, task, "IDEMPOTENT_REPLAY")


def _desk_receipt(db: Session, conv: Conversation, request_id: str) -> dict[str, Any] | None:
    """Read one exact request after a lost HTTP response. Never submit it again."""
    key = f"desk:{conv.id}:{request_id}"
    rows = db.execute(
        select(Task, OutboundDispatch).join(OutboundDispatch, OutboundDispatch.task_id == Task.id).where(
            Task.account_id == conv.account_id, Task.conversation_id == conv.id,
            Task.type == TaskType.MESSENGER_SEND.value, Task.origin == "HUMAN",
            OutboundDispatch.account_id == conv.account_id, OutboundDispatch.channel_type == conv.channel_type,
            Task.idempotency_key.in_([key, *private_reply_request_keys(db, conv, request_id)]),
        ).limit(2).execution_options(populate_existing=True)
    ).all()
    if len(rows) != 1:
        return None
    task, dispatch = rows[0]
    try:
        body = json.loads(task.payload_json)
    except (TypeError, ValueError):
        return None
    if (not isinstance(body, dict) or (task.idempotency_key != key and body.get("desk_request_id") != request_id)
            or body.get("dispatch_id", dispatch.dispatch_id) != dispatch.dispatch_id):
        return None
    safe_err = _safe_desk_task_error(task.error_message) or None
    status, error = _map_task_status_to_delivery(task.status, dispatch_detail=safe_err)
    if status == "sent" and (dispatch.delivery_status != "sent" or not (dispatch.external_msg_id or "").strip()):
        return None
    if status in {"failed", "blocked"} and (dispatch.external_msg_id or dispatch.delivery_status in {"sending", "sent", "uncertain"}):
        return None
    if task.status == TaskStatus.QUARANTINED_RESTORE.value:
        return None
    return {"client_request_id": request_id, "created_task_id": task.id,
            "message_id": body.get("local_message_id"), "delivery_status": status,
            "delivery_error": _safe_desk_task_error(error) if error else ""}


@router.get("/health")
def desk_health_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read), db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_health import desk_health

    ensure_principal_permission(principal, "view")
    allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    return desk_health(db, allowed_account_ids=allowed)


@router.get("/observability/summary")
def desk_observability_summary_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Read-only Phase 16 observability summary strictly scoped to the Desk user's allowed accounts."""
    from app.core.observability_rollout import build_observability_snapshot

    ensure_principal_permission(principal, "view")
    allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    snap = build_observability_snapshot(
        db,
        allowed_account_ids=allowed,
        include_host_resources=False,
    )
    snap.pop("rollout", None)
    snap.pop("host_resources", None)
    return snap


def _is_host_authorized(principal: DeskPrincipal) -> bool:
    return bool(
        principal.is_master_token
        or str(principal.role or "").strip().upper() in ("OWNER", "ADMIN")
    )


def _require_host_role(principal: DeskPrincipal) -> None:
    if not _is_host_authorized(principal):
        raise HTTPException(status_code=403, detail="HOST_ROLE_REQUIRED")


@router.get("/bootstrap")
def desk_bootstrap_endpoint(
    request: Request,
    server_origin: str = Query(default="", max_length=255),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return initial configuration, channels, accounts, quick-replies, and tags for CitiLap Desk (read-only)."""
    ensure_principal_permission(principal, "view")
    accounts = db.query(Account).order_by(Account.name.asc(), Account.id.asc()).all()
    conns = db.query(ExternalConnection).order_by(ExternalConnection.updated_at.desc()).all()
    if principal.account_scope_restricted:
        accounts = [a for a in accounts if principal.can_access_account(a.id)]
        conns = [c for c in conns if principal.can_access_account(c.account_id)]
    allowed_conn_ids = {c.id for c in conns}
    raw_channel_health = worker_manager.inbox_channel_health()
    if principal.account_scope_restricted and isinstance(raw_channel_health, dict):
        scoped_channel_health: Any = {
            k: v for k, v in raw_channel_health.items() if k in allowed_conn_ids
        }
    else:
        scoped_channel_health = raw_channel_health
    qrs = (
        db.query(QuickReplyShortcut)
        .order_by(QuickReplyShortcut.usage_count.desc(), QuickReplyShortcut.shortcut.asc())
        .all()
    )
    quick_replies = (
        [
            {
                "id": q.id,
                "shortcut": q.shortcut,
                "title": q.title,
                "category": q.category,
                "body_text": q.body_text,
                "usage_count": q.usage_count,
            }
            for q in qrs
        ]
        if qrs
        else default_quick_replies_readonly()
    )
    cursor_state = get_sync_cursor_state(db)
    return {
        "ok": True,
        "app": "citilap-bridge",
        "protocol_version": "desk-v1",
        "current_user": principal.to_public_dict(),
        "cache_session": hashlib.sha256(
            f"desk-cache-v2:{principal.session_id}".encode()
        ).hexdigest() if principal.session_id else "",
        "host_authorized": _is_host_authorized(principal),
        "server_role": "OWNER" if principal.is_master_token else str(principal.role or "SALE").strip().upper(),
        "stop_all": is_stop_all_enabled(db),
        "latest_seq": get_latest_inbox_seq(),
        "latest_cursor": cursor_state.latest_cursor,
        "min_available_cursor": cursor_state.min_available_cursor,
        "pruned_through_cursor": cursor_state.pruned_through_cursor,
        "sync_retention_limit": cursor_state.retention_limit,
        "sync_retention_coverage": cursor_state.retention_coverage_dict(),
        "media_endpoints": {
            "upload_image": "/api/desk/v1/media/upload",
            "upload_file": "/api/desk/v1/media/upload-file",
            "asset_bytes": "/api/desk/v1/media/{asset_id}/bytes",
            "inbound_bytes": "/api/desk/v1/media/inbound/{file_name}",
            "legacy_file": "/api/media/files/{asset_id}",
        },
        "channel_health": scoped_channel_health,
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
        "quick_replies": quick_replies,
        "assignable_users": list_assignable_desk_users(db) if principal.has_permission("assign") else [],
        "saved_views": list_saved_views(
            db,
            user_id=principal.user_id,
            server_origin=normalize_server_origin(server_origin or str(request.base_url)),
            principal=principal,
        ),
    }


@router.get("/threads")
def desk_list_threads_endpoint(
    channel: str = "",
    peer: str = "",
    account_id: str = "",
    who: str = "",
    bucket: str = "",
    q: str = "",
    tag: str = "",
    handoff: str = "",
    outcome: str = "",
    unread_only: bool = False,
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=5000),
    cursor: str = Query(default="", max_length=128),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List unified omnichannel conversations for CitiLap Desk with filtering and pagination."""
    from app.api.templating import HANDOFF_STATE_LABELS

    ensure_principal_permission(principal, "view")
    can_view_phone = principal.has_permission("view_phone")
    can_use_ai = principal.has_permission("ai")
    scoped_allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    empty_filter_counts = {
        "all": 0,
        "mine": 0,
        "unassigned": 0,
        "unread": 0,
        "waiting_sale": 0,
        "overdue": 0,
        "ai": 0,
        "failed": 0,
        "needs_reconciliation": 0,
    }
    empty_channel_counts = {
        "ALL": 0,
        "ZALO": 0,
        "FANPAGE": 0,
        "PANCAKE": 0,
        "PERSONAL": 0,
        "TIKTOK": 0,
        "WEBSITE": 0,
    }

    accounts = db.query(Account).all()
    if principal.account_scope_restricted:
        accounts = [a for a in accounts if principal.can_access_account(a.id)]
        if account_id.strip() and not principal.can_access_account(account_id.strip()):
            return {
                "ok": True,
                "total": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "next_cursor": None,
                "sync_cursor": get_latest_sync_cursor(db),
                "stop_all": is_stop_all_enabled(db),
                "who_counts": {"you": 0, "ai": 0, "owner": 0, "log": 0, "all": 0, "unread": 0},
                "filter_counts": empty_filter_counts,
                "channel_counts": empty_channel_counts,
                "account_counts": {},
                "threads": [],
            }
    if not can_view_phone and q.strip() and is_phone_like_query(q):
        return {
            "ok": True,
            "total": 0,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "next_cursor": None,
            "sync_cursor": get_latest_sync_cursor(db),
            "stop_all": is_stop_all_enabled(db),
            "who_counts": {"you": 0, "ai": 0, "owner": 0, "log": 0, "all": 0, "unread": 0},
            "filter_counts": empty_filter_counts,
            "channel_counts": empty_channel_counts,
            "account_counts": {},
            "threads": [],
        }
    accounts_map = {a.id: (a.name or a.id) for a in accounts}
    accounts_obj_map = {a.id: a for a in accounts}
    connections = db.query(ExternalConnection).all()
    stop_all_now = is_stop_all_enabled(db)
    snapshot_sync_cursor = get_latest_sync_cursor(db)

    try:
        raw_convs, who_counts, total, next_cursor = inbox_conversation_page(
            db, channel=channel, peer=peer, account_id=account_id, q=q, handoff=handoff, outcome=outcome,
            limit=limit, offset=offset, cursor=cursor, stop_all=stop_all_now, who=who, tag=tag,
            unread_only=unread_only, bucket=bucket, viewer_user_id=principal.user_id,
            allowed_account_ids=scoped_allowed,
        )
    except (ValueError, OverflowError) as exc:
        raise HTTPException(400, "Con trỏ hoặc bộ lọc danh sách hội thoại không hợp lệ.") from exc
    filter_counts, channel_counts, account_counts = compute_inbox_filter_and_channel_counts(
        db,
        allowed_account_ids=scoped_allowed,
        viewer_user_id=principal.user_id,
        channel=channel,
        account_id=account_id,
        peer=peer,
        q=q,
        handoff=handoff,
        outcome=outcome,
        tag=tag,
    )
    if principal.account_scope_restricted:
        raw_convs = [c for c in raw_convs if principal.can_access_account(c.account_id)]
    conv_ids = [c.id for c in raw_convs]
    assignments_map: dict[str, ConversationAssignment] = {}
    if conv_ids:
        for arow in (
            db.execute(
                select(ConversationAssignment).where(ConversationAssignment.conversation_id.in_(conv_ids))
            )
            .scalars()
            .all()
        ):
            assignments_map[arow.conversation_id] = arow
    (
        contexts,
        inbox_states_map,
        sla_map,
        tags_by_conv,
        yield_map,
        last_msg_by_conv,
        msg_count_by_conv,
        ai_activity_map,
        matched_snippets,
    ) = load_thread_window_context(db, conv_ids, q)
    staff_states(db, principal.user_id, conv_ids, inbox_states_map)

    send_states = _desk_send_states_batch(db, raw_convs)
    last_meta_by_msg = message_content_map(db, [m.id for m in last_msg_by_conv.values()])
    from app.core.message_parity import default_message_sender_name, format_thread_last_preview

    rows: list[dict[str, Any]] = []
    for c in raw_convs:
        last_m = last_msg_by_conv.get(c.id)
        last_mc = last_meta_by_msg.get(last_m.id) if last_m else None
        last_m_dt = normalize_utc_datetime(last_m.created_at) if last_m else None
        last_sender_name = (
            default_message_sender_name(
                last_m,
                last_mc,
                conv=c,
                context=contexts.get(c.id),
                account_name=accounts_map.get(c.account_id, ""),
                can_view_phone=can_view_phone,
            )
            if last_m
            else ""
        )
        ist = inbox_states_map.get(c.id) or {}
        ch_short, is_pancake = _channel_short_label(c)
        hmeta = HANDOFF_STATE_LABELS.get(c.handoff_state, {"label": c.handoff_state, "badge": "neutral"})
        who_info = compute_conversation_who_state(
            c,
            account=accounts_obj_map.get(c.account_id),
            is_unread=bool(ist.get("is_unread")),
            ai_draft_text=str(ist.get("ai_draft_text") or "") if can_use_ai else "",
            stop_all=stop_all_now,
            yield_until=yield_map.get(c.id),
        )
        conv_tags = tags_by_conv.get(c.id, [])
        unresolved, previous, unresolved_reason, unresolved_task, unresolved_count = send_states.get(
            c.id, (False, False, "", None, 0)
        )
        contract = _apply_principal_capabilities(
            _apply_unresolved_send_capabilities(
                _thread_contract(c, accounts_obj_map.get(c.account_id), contexts.get(c.id), connections, stop_all_now),
                has_unresolved_send=unresolved,
                unresolved_reason=unresolved_reason,
            ),
            principal,
        )
        raw_cust_name = native_group_title(contexts.get(c.id)) or c.customer_name or c.external_thread_id
        raw_crm_alias = native_group_crm_alias(c, contexts.get(c.id))
        raw_last_text = format_thread_last_preview(
            matched_snippets.get(c.id) or ((last_m.content_text or "").strip() if last_m else ""),
            None if matched_snippets.get(c.id) else last_mc,
        )
        raw_ai_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
        if not can_view_phone:
            raw_cust_name = mask_phone_numbers(raw_cust_name)
            raw_crm_alias = mask_phone_numbers(raw_crm_alias)
            raw_last_text = mask_phone_numbers(raw_last_text)
            raw_ai_draft = mask_phone_numbers(raw_ai_draft)
        rows.append(
            {
                "id": c.id,
                "customer_name": raw_cust_name,
                "crm_alias": raw_crm_alias,
                "external_thread_id": c.external_thread_id,
                "channel_type": c.channel_type,
                "channel_short": ch_short,
                "is_pancake": is_pancake,
                **contract,
                "member_count": native_group_count(contexts.get(c.id)),
                "avatar_url": native_group_avatar(contexts.get(c.id)) if principal.has_permission("read_attachments") else "",
                "has_unresolved_send": unresolved,
                "previous_send_uncertain": previous,
                "unresolved_send_task": _public_unresolved_task(unresolved_task),
                "unresolved_send_count": unresolved_count,
                "unread_version": ist.get("unread_version"),
                "last_message_id": last_m.id if last_m else "",
                "account_id": c.account_id,
                "account_name": accounts_map.get(c.account_id, c.account_id),
                "handoff_state": c.handoff_state,
                "handoff_label": hmeta["label"],
                "lead_outcome": c.lead_outcome or "",
                "order_code": (
                    mask_phone_numbers(c.order_code or "") if not can_view_phone else (c.order_code or "")
                ),
                "last_message_text": restricted_text(raw_last_text, principal.has_permission("read_attachments")),
                "marked_unread_manually": bool(ist.get("marked_unread_manually")),
                "last_sender_origin": last_m.sender_origin if last_m else "",
                "last_sender_name": last_sender_name,
                "last_message_at": format_inbox_vn_timestamp(last_m.created_at) if last_m else "",
                "last_message_iso": format_utc_iso_timestamp(last_m.created_at) if last_m else None,
                "last_message_ts_ms": int(last_m_dt.timestamp() * 1000) if last_m_dt is not None else 0,
                "messages_count": msg_count_by_conv.get(c.id, 0),
                "is_unread": bool(ist.get("is_unread")),
                "unread_count": int(ist.get("unread_count") or 0),
                "ai_draft_text": raw_ai_draft,
                "ai_activity": ai_activity_map.get(c.id) if can_use_ai else None,
                "sla": sla_map.get(c.id),
                "tags": _mask_tags_for_acl(conv_tags, can_view_phone),
                "presence": get_conversation_presence(c.id),
                "assignment": serialize_assignment(assignments_map.get(c.id)),
                **who_info,
            }
        )

    return {
        "ok": True,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
        "sync_cursor": snapshot_sync_cursor,
        "stop_all": stop_all_now,
        "who_counts": who_counts,
        "filter_counts": filter_counts,
        "channel_counts": channel_counts,
        "account_counts": account_counts,
        "threads": rows,
    }


def _redact_attachments_in_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return restricted_text(obj, False)
    if isinstance(obj, list):
        return [_redact_attachments_in_obj(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_attachments_in_obj(v) for k, v in obj.items()}
    return obj


def _visible_note(note: ConversationInternalNote, phone: bool, attachments: bool) -> dict[str, Any]:
    return {
        "id": note.id,
        "author": visible_crm_text(note.author, phone, attachments),
        "note_text": visible_crm_text(note.note_text, phone, attachments),
        "created_at_vn": format_inbox_vn_timestamp(note.created_at),
        "created_at_iso": format_utc_iso_timestamp(note.created_at),
    }


def _mask_tags_for_acl(tags: list[dict[str, Any]], can_view_phone: bool) -> list[dict[str, Any]]:
    if can_view_phone or not tags:
        return tags
    out: list[dict[str, Any]] = []
    for tag in tags:
        if not isinstance(tag, dict):
            continue
        item = dict(tag)
        for k in ("tag_label", "tag_key", "label", "key"):
            if isinstance(item.get(k), str):
                item[k] = mask_phone_numbers(item[k])
        out.append(item)
    return out


def _format_desk_messages(
    msgs: list[Message],
    meta_by_msg: dict[str, MessageContent],
    msg_delivery_map: dict[str, tuple[str, str | None]],
    contract: dict[str, Any],
    *,
    db: Session | None = None,
    conv: Conversation | None = None,
    context: ConversationContext | None = None,
    account_name: str = "",
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
    can_send: bool = False,
) -> list[dict[str, Any]]:
    from app.core.message_history import forwardable_text, project_visible_message_content

    from app.core.message_parity import (
        build_resolved_reply_to,
        default_message_sender_name,
        extract_p1_public_fields,
        extract_reply_preview_from_info,
        extract_reply_ref_from_info,
        resolve_reply_targets_for_messages,
    )

    reactions = zalo_reactions.latest(db, conv, [m.id for m in msgs]) if db and conv else {}
    resolved_replies = (
        resolve_reply_targets_for_messages(
            db,
            conversation_id=conv.id,
            account_id=conv.account_id,
            msgs=msgs,
            meta_by_msg=meta_by_msg,
        )
        if (db is not None and conv is not None)
        else {}
    )
    is_group_ctx = (
        (context is not None and context.peer_kind in ("GROUP", "COMMENT"))
        or contract.get("peer_kind") in ("GROUP", "COMMENT")
    )
    resolved_acc_name = (account_name or "").strip()
    if not resolved_acc_name and db is not None and conv is not None:
        acc_row = db.get(Account, conv.account_id)
        if acc_row is not None and acc_row.name:
            resolved_acc_name = acc_row.name.strip()

    def _sender_name_for(msg: Message, meta: MessageContent | None) -> str:
        return default_message_sender_name(
            msg,
            meta,
            conv=conv,
            context=context,
            account_name=resolved_acc_name,
            is_group=is_group_ctx,
            can_view_phone=True,
        )

    def message_fields(msg: Message) -> dict[str, Any]:
        from app.core.message_parity import is_recalled_message_meta

        meta = meta_by_msg.get(msg.id)
        stamp = format_utc_iso_timestamp(msg.created_at)
        stamp_dt = normalize_utc_datetime(msg.created_at)
        raw_info_for_reply: dict[str, Any] = {}
        if meta is not None and meta.metadata_json:
            try:
                parsed_meta = json.loads(meta.metadata_json)
                if isinstance(parsed_meta, dict):
                    raw_info_for_reply = parsed_meta
            except (TypeError, ValueError):
                raw_info_for_reply = {}
        recalled = is_recalled_message_meta(meta, raw_info_for_reply)
        if recalled:
            urls_out: list[str] = []
            attachments_out: list[dict[str, Any]] = []
            info: dict[str, Any] = {}
            call_meta = None
            raw_caption = ""
            reply_to_val = None
        else:
            urls_out, attachments_out, info = message_media(meta, can_read_attachments)
            call_meta = (
                info.get("call")
                if (can_read_attachments and isinstance(info.get("call"), dict))
                else None
            )
            raw_caption = restricted_text(meta.caption_text if meta else "", can_read_attachments)
            if not can_view_phone:
                raw_caption = mask_phone_numbers(raw_caption)
            reply_ref = extract_reply_ref_from_info(raw_info_for_reply)
            is_zalo_msg = (
                (conv is not None and conv.channel_type == ChannelType.ZALO.value)
                or msg.channel_type == ChannelType.ZALO.value
            )
            reply_to_val = build_resolved_reply_to(
                reply_ref,
                resolved_replies.get(reply_ref) if reply_ref else None,
                sender_name_resolver=_sender_name_for,
                can_view_phone=can_view_phone,
                can_read_attachments=can_read_attachments,
                reply_preview=extract_reply_preview_from_info(raw_info_for_reply) if is_zalo_msg else None,
            )
        out: dict[str, Any] = {
            "created_at": stamp,
            "created_at_iso": stamp,
            "created_at_ms": int(stamp_dt.timestamp() * 1000) if stamp_dt else 0,
            "sender_id": meta.sender_id if meta else None,
            "caption_text": raw_caption,
            "media_urls": urls_out,
            "attachments": attachments_out,
            "call_metadata": call_meta,
            "reply_to": reply_to_val,
            "is_historical": bool(info.get("is_historical")),
            "source_provider": info.get("source_provider") or contract["source_refs"]["provider"],
            "raw_ref": {"message_id": msg.id, "external_msg_id": msg.external_msg_id},
        }
        if not recalled:
            out["reaction_action"] = zalo_reactions.state(reactions.get(msg.id))
            out["can_forward_text"] = bool(
                can_send and conv and conv.channel_type == ChannelType.ZALO.value
                and conv.external_thread_id.startswith("zalo:") and meta and meta.content_kind == "TEXT"
                and (meta.media_urls_json or "[]").strip() == "[]"
                and forwardable_text(msg, project_visible_message_content(
                    msg, meta, can_view_phone=can_view_phone, can_read_attachments=can_read_attachments,
                ), msg_delivery_map.get(msg.id, (None, None))[0])
            )
            out["can_react"] = bool(
                contract["capabilities"].get("reaction") and zalo_reactions.wire_ids(msg, meta)
                and (can_read_attachments or meta.content_kind == "TEXT")
            )
        cli_mid = raw_info_for_reply.get("cli_msg_id")
        if isinstance(cli_mid, str) and cli_mid.strip():
            out["cli_msg_id"] = cli_mid.strip()
        out.update(
            extract_p1_public_fields(
                raw_info_for_reply,
                can_view_phone=can_view_phone,
                can_read_attachments=can_read_attachments,
                content_kind=meta.content_kind if meta else None,
            )
        )
        return out

    def _is_recalled_msg(mid: str) -> bool:
        from app.core.message_parity import is_recalled_message_meta

        return is_recalled_message_meta(meta_by_msg.get(mid))

    return [
        {
            "id": m.id,
            **message_fields(m),
            "external_msg_id": m.external_msg_id,
            "can_quote": bool(
                contract["capabilities"]["quote"]
                and m.id in meta_by_msg
                and (
                    meta_by_msg[m.id].content_kind == "TEXT"
                    or (meta_by_msg[m.id].content_kind == "IMAGE" and can_read_attachments)
                )
                and not _is_recalled_msg(m.id)
                and m.external_msg_id.isdecimal()
            ),
            "sender_origin": m.sender_origin,
            "sender_name": (
                mask_phone_numbers(_sender_name_for(m, meta_by_msg.get(m.id)))
                if not can_view_phone
                else _sender_name_for(m, meta_by_msg.get(m.id))
            ),
            "content_kind": meta_by_msg[m.id].content_kind if m.id in meta_by_msg else "TEXT",
            "content_text": (
                "[Tin nhắn đã thu hồi]"
                if _is_recalled_msg(m.id)
                else restricted_text(
                    mask_phone_numbers(m.content_text or "") if not can_view_phone else (m.content_text or ""),
                    can_read_attachments,
                )
            ),
            "created_at_vn": format_inbox_vn_timestamp(m.created_at),
            "delivery_status": msg_delivery_map[m.id][0] if m.id in msg_delivery_map else None,
            "delivery_error": msg_delivery_map[m.id][1] if m.id in msg_delivery_map else None,
        }
        for m in msgs
    ]


@router.get("/threads/{conversation_id}/messages")
def desk_thread_messages_endpoint(
    conversation_id: str,
    limit: int = Query(default=100, ge=1, le=300),
    mark_read: bool = False,
    before: str | None = Query(default=None),
    after: str | None = Query(default=None),
    overlap: int = Query(default=0, ge=0, le=100),
    client_request_id: str = Query(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$"),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fetch a page of messages, AI draft, CRM tags, internal notes, and customer profile."""
    ensure_principal_permission(principal, "view")
    if mark_read:
        ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id)
    can_view_phone = principal.has_permission("view_phone")
    can_read_attachments = principal.has_permission("read_attachments")
    can_use_ai = principal.has_permission("ai")

    acc = db.get(Account, conv.account_id)
    msgs, msg_delivery_map, page = fetch_message_history(
        db, conv, principal=principal, limit=limit, before=before, after=after, overlap=overlap,
        account=acc, stop_all=is_stop_all_enabled(db),
    )
    if mark_read and principal.is_master_token and before is None and after is None and msgs:
        # Legacy clients may only acknowledge the last message returned on the initial page.
        read = mark_conversation_read(db, conv.id, expected_context_version=conv.context_version,
                                      last_seen_message_id=msgs[-1].id, commit=False)
        if read.get("stale"):
            db.rollback()
            raise HTTPException(409, "Có tin mới. Giữ trạng thái chưa đọc.")
        if read.get("marked_read"):
            record_desk_sync_event(
                db,
                event_type="read_watermark.updated",
                conversation_id=conv.id,
                account_id=conv.account_id,
                entity_id=conv.id,
                source="desk_read",
                payload={
                    "conversation_id": conv.id,
                    "is_unread": False,
                    "unread_count": 0,
                    "marked_unread_manually": False,
                    "last_seen_message_id": msgs[-1].id,
                    "unread_version": read.get("unread_version"),
                },
                commit=True,
                defer_broadcast=True,
            )
        else:
            db.commit()

    meta_by_msg = message_content_map(db, [m.id for m in msgs])
    inbox_states_map, sla_map, tags_by_conv = inbox_window_metadata(db, [conv.id])
    ist = inbox_states_map.get(conv.id) or {}
    ist_row = db.get(ConversationInboxState, conv.id)
    last_read_at_iso = format_utc_iso_timestamp(ist_row.last_read_at) if ist_row and ist_row.last_read_at else None
    if not principal.is_master_token:
        staff_states(db, principal.user_id, [conv.id], {conv.id: ist})
        last_read_at_iso = ist["last_read_at"]
    notes = (
        db.query(ConversationInternalNote)
        .filter(
            ConversationInternalNote.conversation_id == conv.id,
            ~ConversationInternalNote.id.startswith("pref_"),
        )
        .order_by(ConversationInternalNote.created_at.desc())
        .limit(30)
        .all()
    )
    profile = db.query(CustomerProfile).filter(CustomerProfile.conversation_id == conv.id).first()
    ch_short, is_pancake = _channel_short_label(conv)

    context = db.get(ConversationContext, conv.id)
    contract = _thread_contract(conv, acc, context, db.query(ExternalConnection).all(), is_stop_all_enabled(db))
    unresolved, previous, unresolved_reason, unresolved_task, unresolved_count = _desk_send_state(db, conv)
    if conv.channel_type == ChannelType.PERSONAL.value and contract["send_block_reason"]:
        for mid, (status, error) in msg_delivery_map.items():
            if status == "queued" and not error:
                msg_delivery_map[mid] = status, contract["send_block_reason"]
                if mid in page["delivery_updates"]:
                    page["delivery_updates"][mid]["delivery_error"] = contract["send_block_reason"]
    latest_comment = None
    if contract["capabilities"]["private_reply"]:
        latest_comment = db.scalar(select(Message.id).where(
            Message.conversation_id == conv.id, Message.account_id == conv.account_id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
            Message.external_msg_id.is_not(None), Message.external_msg_id != "",
        ).order_by(Message.created_at.desc(), Message.id.desc()).limit(1))
        contract["capabilities"]["private_reply"] = bool(latest_comment)
    contract = _apply_principal_capabilities(
        _apply_unresolved_send_capabilities(
            contract,
            has_unresolved_send=unresolved,
            unresolved_reason=unresolved_reason,
        ),
        principal,
    )

    conv_cust_name = native_group_title(context) or conv.customer_name or conv.external_thread_id
    conv_crm_alias = native_group_crm_alias(conv, context)
    conv_ai_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
    if not can_view_phone:
        conv_cust_name = mask_phone_numbers(conv_cust_name)
        conv_crm_alias = mask_phone_numbers(conv_crm_alias)
        conv_ai_draft = mask_phone_numbers(conv_ai_draft)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    customer_360 = build_authorized_customer_360(
        db,
        conv.id,
        allowed_account_ids=scoped_allowed,
        can_view_phone=can_view_phone,
        can_read_attachments=can_read_attachments,
    )
    if not can_read_attachments and customer_360 is not None:
        customer_360 = _redact_attachments_in_obj(customer_360)
    return {
        "ok": True,
        "sync_cursor": get_latest_sync_cursor(db),
        **page,
        "request_receipt": _desk_receipt(db, conv, client_request_id) if client_request_id else None,
        "conversation": {
            "id": conv.id,
            **contract,
            "crm_alias": conv_crm_alias,
            "member_count": native_group_count(context),
            "avatar_url": native_group_avatar(context) if can_read_attachments else "",
            "has_unresolved_send": unresolved,
            "previous_send_uncertain": previous,
            "unresolved_send_task": _public_unresolved_task(unresolved_task),
            "unresolved_send_count": unresolved_count,
            "last_message_id": msgs[-1].id if msgs and before is None and not (after and page["has_more"]) else None,
            "latest_comment_id": latest_comment,
            "unread_version": ist.get("unread_version"),
            "customer_name": conv_cust_name,
            "external_thread_id": conv.external_thread_id,
            "channel_type": conv.channel_type,
            "channel_short": ch_short,
            "is_pancake": is_pancake,
            "account_id": conv.account_id,
            "account_name": (acc.name if acc else conv.account_id),
            "handoff_state": conv.handoff_state,
            "lead_outcome": conv.lead_outcome or "",
            "order_code": (
                mask_phone_numbers(conv.order_code or "") if not can_view_phone else (conv.order_code or "")
            ),
            "ai_draft_text": conv_ai_draft,
            "is_unread": bool(ist.get("is_unread")),
            "unread_count": int(ist.get("unread_count") or 0),
            "marked_unread_manually": bool(ist.get("marked_unread_manually")),
            "last_read_at": last_read_at_iso,
            "sla": sla_map.get(conv.id),
            "presence": get_conversation_presence(conv.id),
            "assignment": serialize_assignment(db.get(ConversationAssignment, conv.id)),
        },
        "tags": _mask_tags_for_acl(tags_by_conv.get(conv.id, []), can_view_phone),
        "notes": [_visible_note(n, can_view_phone, can_read_attachments) for n in notes],
        "customer_profile": (
            {
                "customer_name": (
                    mask_phone_numbers(profile.customer_name or "") if not can_view_phone else profile.customer_name
                ),
                "profile_text": visible_crm_text(
                    restricted_text(profile.profile_text or "", True), can_view_phone, can_read_attachments,
                ),
                "version": profile.version,
                "updated_by": profile.updated_by,
            }
            if profile is not None and profile.account_id == conv.account_id and not (
                context is not None and context.peer_kind == "GROUP"
            )
            else None
        ),
        "customer_360": customer_360,
        "messages": _format_desk_messages(
            msgs,
            meta_by_msg,
            msg_delivery_map,
            contract,
            can_send=principal.has_permission("send"),
            db=db,
            conv=conv,
            context=context,
            account_name=(acc.name if acc and acc.name else ""),
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        ),
    }


@router.get("/threads/{conversation_id}/messages/{message_id}/copy")
def desk_copy_text(
    conversation_id: str, message_id: str,
    principal: DeskPrincipal = Depends(require_desk_read), db: Session = Depends(get_db),
) -> JSONResponse:
    from app.core.message_history import _build_message_delivery_map, project_visible_message_content

    ensure_principal_permission(principal, "view")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    msg = db.get(Message, message_id, populate_existing=True)
    if (not msg or msg.conversation_id != conv.id or msg.account_id != conv.account_id
            or msg.channel_type != conv.channel_type or conv.channel_type != ChannelType.ZALO.value):
        raise HTTPException(404, "Không tìm thấy tin nhắn.")
    meta = db.get(MessageContent, message_id, populate_existing=True)
    projected = project_visible_message_content(
        msg, meta, can_view_phone=principal.has_permission("view_phone"),
        can_read_attachments=principal.has_permission("read_attachments"),
    )
    info = projected["raw_meta_dict"]
    delivery = _build_message_delivery_map(
        db, conv, account=db.get(Account, conv.account_id), stop_all=False,
    ).get(msg.id, (None, None))[0]
    text = (projected["content_text"] if projected["content_kind"] == "TEXT"
            else projected["caption_text"] or projected["content_text"])
    if (not meta or projected["is_recalled"] or not text.strip()
            or delivery in ("blocked", "cancelled", "failed", "uncertain")
            or any(info.get(k) for k in ("is_deleted", "isDeleted", "deleted", "deleted_at", "deletedAt"))):
        raise HTTPException(409, "Tin không còn khả dụng.")
    return JSONResponse({"conversation_id": conv.id, "message_id": msg.id, "text": text},
                        headers={"Cache-Control": "private, no-store"})


@router.post("/threads/{conversation_id}/messages/{message_id}/reaction")
def desk_react(
    conversation_id: str, message_id: str, payload: zalo_reactions.ReactionRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
):
    return zalo_reactions.enqueue(db, principal, conversation_id, message_id, payload)


class ForwardTextRequest(BaseModel, extra="forbid"):
    target_id: str = Field(min_length=1, max_length=64)
    confirmation: str = Field(default="", max_length=160)


@router.post("/threads/{conversation_id}/messages/{message_id}/forward")
def desk_forward_text(
    conversation_id: str, message_id: str, payload: ForwardTextRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
):
    return forward_zalo_text(db, principal, conversation_id, message_id, payload.target_id, payload.confirmation)


def forward_zalo_text(
    db: Session, principal: DeskPrincipal, source_id: str, message_id: str,
    target_id: str, confirmation: str,
) -> JSONResponse:
    """Preview first. A short-lived confirmation binds the visible text and both endpoints."""
    from app.api.auth import require_admin_secret
    from app.core.message_history import _build_message_delivery_map, forwardable_text, project_visible_message_content

    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "send")
    if source_id == target_id:
        raise HTTPException(422, "Chọn một hội thoại khác.")
    headers = {"Cache-Control": "private, no-store"}
    # Lock in stable order for concurrent forwards A -> B and B -> A.
    threads = {
        cid: _get_authorized_conversation(
            db, principal, cid, with_for_update=bool(confirmation), populate_existing=True,
        )
        for cid in sorted((source_id, target_id))
    }
    source, target = threads[source_id], threads[target_id]
    if any(c.channel_type != ChannelType.ZALO.value or not c.external_thread_id.startswith("zalo:")
           for c in threads.values()):
        raise HTTPException(422, "Chỉ hỗ trợ hội thoại Zalo.")
    can_phone = principal.has_permission("view_phone")

    def visible(value: str) -> str:
        return value if can_phone else mask_phone_numbers(value)

    def fresh(model, key):
        return db.get(model, key, populate_existing=True, with_for_update=bool(confirmation))

    msg = fresh(Message, message_id)
    if (not msg or msg.conversation_id != source.id or msg.account_id != source.account_id
            or msg.channel_type != source.channel_type):
        raise HTTPException(404, "Không tìm thấy tin gốc.")
    meta = fresh(MessageContent, msg.id)
    if not meta or (meta.media_urls_json or "[]").strip() != "[]":
        raise HTTPException(422, "Chỉ chuyển tiếp tin văn bản.")
    projected = project_visible_message_content(
        msg, meta, can_view_phone=can_phone, can_read_attachments=principal.has_permission("read_attachments"),
    )
    delivery = _build_message_delivery_map(
        db, source, account=db.get(Account, source.account_id), stop_all=False,
    ).get(msg.id, (None, None))[0]
    text = forwardable_text(msg, projected, delivery)
    if not text:
        raise HTTPException(422, "Tin gốc không còn hợp lệ hoặc không phải văn bản thuần.")

    _check_outbound_guard(db, target)
    assignment = fresh(ConversationAssignment, target.id)
    assigned = assignment.assigned_user_id if assignment else None
    if (principal.role == "SALE" and not principal.is_master_token and assigned
            and assigned != principal.user_id and target.handoff_state == HandoffState.HUMAN_ACTIVE.value):
        raise HTTPException(409, "Hội thoại đích đang do đồng nghiệp khác phụ trách.")

    now = int(time.time())
    if confirmation:
        match = re.fullmatch(r"([0-9]{10})\.([0-9a-f]{32})\.([0-9a-f]{64})", confirmation)
        if not match or not 0 <= now - int(match[1]) <= 120:
            raise HTTPException(409, "Xác nhận không hợp lệ hoặc đã hết hạn.")
        issued, nonce = match[1], match[2]
    else:
        issued, nonce = str(now), uuid.uuid4().hex
    request_id = "fwd_" + nonce
    actor = [principal.user_id, principal.session_id, principal.auth_kind, principal.policy_version]
    identity = ["forward-v1", actor, source_id, message_id, target_id]
    digest = hashlib.sha256(json.dumps([identity, confirmation]).encode()).hexdigest()
    if confirmation:
        # Replay can read an existing result, never enqueue twice after a lost ACK.
        replay = _replay_desk_task(db, target, f"desk:{target.id}:{request_id}", digest)
        if replay:
            return JSONResponse(replay, headers=headers)
    ensure_no_unresolved_transport_send(db, target)

    endpoints = {}
    for conv in threads.values():
        ctx = fresh(ConversationContext, conv.id)
        account = db.get(Account, conv.account_id, populate_existing=True)
        connection = fresh(ExternalConnection, conv.external_thread_id.split(":", 2)[1])
        contract = _thread_contract(conv, account, ctx, [connection] if connection else [], False)
        refs = contract["source_refs"]
        if not refs["verified"] or not connection or not account:
            raise HTTPException(409, "Không xác minh được tài khoản Zalo.")
        name = native_group_title(ctx) or conv.customer_name or ""
        if conv.id == target_id and not name.strip():
            raise HTTPException(422, "Chưa xác định được tên người nhận.")
        endpoints[conv.id] = {
            "refs": refs, "external_id": connection.external_id, "name": name,
            "handoff_version": conv.handoff_version, "context_version": conv.context_version,
        }
    recipient = endpoints[target.id]
    refs = recipient["refs"]
    preview = {
        "target_id": target.id, "recipient": visible(recipient["name"]), "account": visible(refs["badge_text"]),
        "group": refs["thread_type"] == "GROUP", "text": text, "client_request_id": request_id,
    }
    snapshot = [identity, issued, nonce, endpoints, assigned, msg.external_msg_id, msg.content_text, preview]
    signature = hmac.new(require_admin_secret().encode(), json.dumps(snapshot).encode(), "sha256").hexdigest()
    ticket = f"{issued}.{nonce}.{signature}"
    if not confirmation:
        return JSONResponse({"preview": preview, "confirmation": ticket}, headers=headers)
    if not hmac.compare_digest(ticket, confirmation):
        raise HTTPException(409, "Tin gốc hoặc đích đã thay đổi. Hãy kiểm tra và xác nhận lại.")
    payload = DeskSendRequest(
        text=text, client_request_id=request_id, sender_name=resolve_effective_sender_name(principal, "Sale"),
        expected_context_version=target.context_version, expected_handoff_version=target.handoff_version,
    )
    result = _dispatch_desk_send(db, target.id, payload, digest, principal=principal)
    return JSONResponse(result, headers=headers)


@router.post("/threads/{conversation_id}/send")
def desk_send_message_endpoint(
    conversation_id: str,
    payload: DeskSendRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send an outbound human message (or approved AI draft) across any connected channel."""
    effective_payload = payload.model_copy(
        update={"sender_name": resolve_effective_sender_name(principal, payload.sender_name)}
    )
    return _dispatch_desk_send(
        db,
        conversation_id,
        effective_payload,
        _request_digest(effective_payload),
        principal=principal,
    )


def _dispatch_desk_send(
    db: Session, conversation_id: str, payload: DeskSendRequest, digest: str,
    catalog_snapshot: dict | None = None, policy_version: str | None = None,
    expected_target: tuple[str, str, str, int, int] | None = None,
    principal: DeskPrincipal | None = None,
) -> dict[str, Any]:
    from sqlalchemy.exc import IntegrityError

    if principal is not None:
        ensure_principal_permission(principal, "send")
        if payload.approve_draft:
            ensure_principal_permission(principal, "ai")
        conv = _get_authorized_conversation(
            db, principal, conversation_id, with_for_update=True, populate_existing=True
        )
    else:
        raw_conv = db.get(Conversation, conversation_id, with_for_update=True, populate_existing=True)
        if raw_conv is None:
            raise HTTPException(404, "Conversation not found")
        conv = raw_conv
    request_key = f"desk:{conv.id}:{payload.client_request_id}" if payload.client_request_id else None
    replay = _replay_desk_task(db, conv, request_key, digest)
    if replay:
        return replay
    if payload.expected_handoff_version is not None and payload.expected_handoff_version != conv.handoff_version:
        raise HTTPException(409, "Hội thoại đã đổi người phụ trách hoặc trạng thái. Hãy tải lại trước khi gửi.")
    if (
        principal is not None
        and not principal.is_master_token
        and principal.role == "SALE"
        and conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    ):
        asgn = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if asgn is not None and asgn.assigned_user_id and asgn.assigned_user_id != principal.user_id:
            raise HTTPException(
                409,
                "Hội thoại đang do đồng nghiệp khác phụ trách — hãy Tiếp quản trước khi gửi.",
            )
    raw_text = payload.text.strip()
    media_ids = list(dict.fromkeys([m.strip() for m in payload.media_asset_ids if m.strip()]))
    if media_ids and principal is not None:
        ensure_principal_permission(principal, "read_attachments")
        for mid in media_ids:
            if not principal_can_access_media_asset(db, principal, mid):
                raise HTTPException(403, "ACCOUNT_FORBIDDEN")
    if "[Ảnh đính kèm:" in raw_text or "[Tệp đính kèm:" in raw_text:
        raise HTTPException(422, "Chọn ảnh hoặc tệp từ thư viện để gửi.")
    if conv.external_thread_id.startswith("zalo:") and (media_ids or payload.reply_to_id):
        parts = conv.external_thread_id.split(":", 2)
        conn_id = parts[1] if len(parts) > 1 else ""
        linked = db.get(ExternalConnection, conn_id) if conn_id else None
        if linked and linked.connector_type == "zalo_ctdozlite":
            if payload.reply_to_id:
                raise HTTPException(status_code=422, detail="ctdozlite chưa hỗ trợ trích dẫn tin nhắn qua REST.")
            if media_ids and not ctdozlite.supports_v2_api(linked):
                raise HTTPException(status_code=422, detail="ctdozlite chỉ hỗ trợ gửi văn bản qua REST.")
    reply = ""
    clean_reply_to_id = ""
    if payload.reply_to_id:
        from app.core.message_parity import resolve_outbound_quote_target

        if media_ids:
            raise HTTPException(422, "Trích dẫn chỉ hỗ trợ tin văn bản.")
        _check_outbound_guard(db, conv, "quote")
        parent = resolve_outbound_quote_target(db, conv=conv, reply_to_id=payload.reply_to_id)
        if not raw_text or parent is None:
            raise HTTPException(422, "Tin được trích dẫn không hợp lệ.")
        clean_reply_to_id = parent.id
        reply = parent.external_msg_id

    attached_lines: list[str] = []
    has_image_attachment = False
    has_file_attachment = False
    for mid in media_ids:
        try:
            asset, _fp = resolve_media_asset_path(db, mid)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=422, detail=f"Tệp đính kèm không tồn tại: {mid}") from exc
        if media_kind_for_mime(asset.mime_type) == "IMAGE":
            has_image_attachment = True
            attached_lines.append(f"[Ảnh đính kèm: Ảnh](/api/media/files/{asset.id})")
        else:
            has_file_attachment = True
            safe_lbl = re.sub(r"[\]\[\r\n()]+", " ", (asset.title or "Tệp").strip())[:80] or "Tệp"
            attached_lines.append(f"[Tệp đính kèm: {safe_lbl}](/api/media/files/{asset.id})")

    text = "\n".join(part for part in (raw_text, "\n".join(attached_lines)) if part).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Nội dung tin nhắn hoặc tệp đính kèm không được trống.")

    if expected_target:
        capability = "spec_card"
    elif has_file_attachment:
        capability = "send_file"
    elif has_image_attachment:
        capability = "send_image"
    else:
        capability = "send_text"
    _check_outbound_guard(db, conv, capability, expected_target)
    if conv.channel_type == ChannelType.FANPAGE.value:
        reconciled_ids = reconcile_fanpage_uncertain_tasks_with_recorded_receipts(db, conv)
        if reconciled_ids:
            db.commit()
            reloaded_conv = db.get(Conversation, conversation_id, with_for_update=True, populate_existing=True)
            if reloaded_conv is None:
                raise HTTPException(404, "Conversation not found")
            conv = reloaded_conv
            replay = _replay_desk_task(db, conv, request_key, digest)
            if replay:
                return replay
            _check_outbound_guard(db, conv, capability, expected_target)
    guard_reply_versions(db, conv, principal, payload.expected_context_version, payload.expected_handoff_version)
    ensure_no_unresolved_transport_send(db, conv)
    prior_state = db.get(ConversationInboxState, conv.id, populate_existing=True)
    prior_ai_draft_text = (prior_state.ai_draft_text or "").strip() if prior_state else ""
    if payload.approve_draft:
        from app.autosale.inbox_control import effective_ai_policy
        from app.autosale.inbox_pro import customer_opted_out

        state = prior_state
        if (conv.handoff_state != HandoffState.AI_DRAFT.value
                or payload.expected_handoff_version != conv.handoff_version
                or payload.expected_context_version != conv.context_version
                or not state or not state.ai_draft_text or state.ai_draft_context_version != conv.context_version
                or state.ai_draft_text.strip() != raw_text or media_ids or reply):
            raise HTTPException(409, "Nháp hoặc quyền trả lời đã thay đổi.")
        ai_policy = effective_ai_policy(db, conv.account_id)
        if ai_policy.profile == "warranty" or not ai_policy.allow_draft or customer_opted_out(db, conv.id):
            raise HTTPException(409, "Hồ sơ kênh hoặc trạng thái khách đang chặn duyệt nháp AI.")
        _check_outbound_guard(db, conv, "approve_draft")

    clean_sender = re.sub(r"[:|\r\n]+", " ", (payload.sender_name or "Sale").strip())[:48] or "Sale"
    source_id = f"cw:desk:{clean_sender}:{uuid.uuid4().hex[:8]}"
    inbox_type = resolve_conversation_inbox_type(conv)

    try:
        outcome = handle_chatwoot_message_webhook(
            db, inbox_type=inbox_type, account_id=conv.account_id,
            external_thread_id=conv.external_thread_id, external_msg_id=f"m_desk_{uuid.uuid4().hex}",
            message_type="outgoing", private=False, source_id=source_id, content_text=text,
            chatwoot_conversation_id=conv.chatwoot_conversation_id, customer_name=conv.customer_name,
            idempotency_key=request_key, request_digest=digest, zalo_reply_to=reply,
            catalog_snapshot=catalog_snapshot, policy_version=policy_version,
            desk_media_ids=media_ids, desk_reply_id=clean_reply_to_id, desk_caption=raw_text,
            staff_sender=principal, approved_ai_draft=bool(payload.approve_draft),
        )
    except IntegrityError:
        db.rollback()
        replay = _replay_desk_task(db, conv, request_key, digest)
        if replay:
            return replay
        raise
    if not outcome.created_task_id:
        raise HTTPException(409, "Chưa tạo được lệnh gửi.")
    if principal is not None:
        capture_ai_draft_feedback_on_send(
            db,
            conv,
            principal,
            sent_text=raw_text,
            approved_verbatim=bool(payload.approve_draft),
            prior_ai_draft_text=prior_ai_draft_text,
        )
        db.commit()
    relay_zalo = ctdozlite.is_zalo_relay_mode_account(db, conv.account_id)
    if conv.channel_type == ChannelType.PERSONAL.value:
        if not settings.offline_test_mode:
            worker_manager.dispatch_personal_human_task(conv.account_id, outcome.created_task_id)
    elif not relay_zalo:
        if not settings.offline_test_mode:
            worker_manager.dispatch_connector_human_task(conv.account_id, outcome.created_task_id)
        else:
            wake_connector_outbound()
    task = db.get(Task, outcome.created_task_id, populate_existing=True)
    if not task:
        raise HTTPException(409, "Chưa xác định được trạng thái gửi.")
    return _desk_delivery(db, conv, task, outcome.action)


@router.post("/threads/{conversation_id}/read")
def desk_mark_read_endpoint(
    conversation_id: str, payload: DeskReadRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    if not principal.is_master_token:
        return write_staff_read(db, principal.user_id, conv, **payload.model_dump())
    row = db.get(ConversationInboxState, conv.id, with_for_update=True, populate_existing=True)
    version = conversation_unread_version(row)
    latest = db.scalar(select(Message.id).where(Message.conversation_id == conv.id)
                       .order_by(Message.created_at.desc(), Message.id.desc()).limit(1))
    if (payload.expected_context_version != conv.context_version or version != payload.expected_unread_version
            or (latest or "") != (payload.last_seen_message_id or "")):
        raise HTTPException(409, "Hội thoại đã thay đổi. Giữ trạng thái chưa đọc.")
    conv_id = conv.id
    conv_account_id = conv.account_id
    conv_channel_type = conv.channel_type
    conv_ext_thread_id = conv.external_thread_id
    result = mark_conversation_read(db, conv_id, **payload.model_dump(), commit=False)
    if result.get("stale"):
        db.rollback()
        raise HTTPException(409, "Có tin mới. Giữ trạng thái chưa đọc.")
    ev_read = record_desk_sync_event(
        db,
        event_type="read_watermark.updated",
        conversation_id=conv_id,
        account_id=conv_account_id,
        entity_id=conv_id,
        source="desk_read",
        payload={
            "conversation_id": conv_id,
            "is_unread": False,
            "unread_count": 0,
            "marked_unread_manually": False,
            "last_seen_message_id": payload.last_seen_message_id or None,
            "unread_version": result.get("unread_version"),
        },
        commit=True,
        defer_broadcast=False,
    )
    publish_inbox_event(
        conv_id=conv_id,
        source="desk_read",
        imported=0,
        event_type=ev_read["event_type"],
        cursor=ev_read["cursor"],
        sync_event=ev_read,
    )
    provider_read_synced = False
    if conv_channel_type == ChannelType.ZALO.value and conv_ext_thread_id.startswith("zalo:"):
        parts = conv_ext_thread_id.split(":", 2)
        conn_id = parts[1].strip() if len(parts) == 3 and parts[2].strip() else ""
        conv_live = db.get(Conversation, conv_id, populate_existing=True)
        acc = db.get(Account, conv_account_id, populate_existing=True)
        linked = db.get(ExternalConnection, conn_id, populate_existing=True) if conn_id else None
        if (
            conv_live is not None
            and conv_live.channel_type == ChannelType.ZALO.value
            and conv_live.account_id == conv_account_id
            and conv_live.external_thread_id == conv_ext_thread_id
            and not is_stop_all_enabled(db)
            and acc is not None
            and not acc.stop_flag
            and acc.status == AccountStatus.ACTIVE.value
            and linked is not None
            and linked.connector_type == "zalo_ctdozlite"
            and linked.account_id == conv_account_id
            and linked.enabled
            and linked.status == "CONNECTED"
            and linked.perm_level in ("safe", "full")
            and ctdozlite.supports_v2_api(linked)
        ):
            provider_msg_id = ""
            if payload.last_seen_message_id:
                last_msg = db.get(Message, payload.last_seen_message_id)
                if (
                    last_msg is not None
                    and last_msg.conversation_id == conv_id
                    and last_msg.account_id == conv_account_id
                    and last_msg.channel_type == conv_channel_type
                ):
                    provider_msg_id = str(last_msg.external_msg_id or "").strip()
            try:
                sync_res = ctdozlite.mark_read(db, linked, conv_live, msg_id=provider_msg_id)
                provider_read_synced = bool(isinstance(sync_res, dict) and sync_res.get("ok") is True)
            except Exception:
                provider_read_synced = False
    return {
        "ok": True,
        "conversation_id": conv_id,
        **result,
        "sync_cursor": ev_read["cursor"],
        "provider_read_synced": provider_read_synced,
    }


@router.post("/threads/{conversation_id}/unread")
def desk_mark_unread_endpoint(
    conversation_id: str,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "send")
    """Manually mark a conversation unread and emit an authoritative durable watermark event."""
    from app.autosale.inbox_pro import mark_conversation_unread

    conv = _get_authorized_conversation(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    if not principal.is_master_token:
        return write_staff_read(db, principal.user_id, conv, manual=True)
    st = mark_conversation_unread(db, conv.id, increment=False, manual=True, commit=False)
    ev = record_desk_sync_event(
        db,
        event_type="read_watermark.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_unread",
        payload={
            "conversation_id": conv.id,
            "is_unread": bool(st.get("is_unread", True)),
            "unread_count": int(st.get("unread_count") or 1),
            "marked_unread_manually": True,
            "unread_version": st.get("unread_version"),
        },
        commit=True,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        **st,
        "sync_cursor": ev["cursor"],
    }


@router.post("/threads/{conversation_id}/handoff")
def desk_set_handoff_endpoint(
    conversation_id: str, payload: DeskHandoffRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "assign")
    if payload.state in (HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value):
        ensure_principal_permission(principal, "ai")
    _get_authorized_conversation(db, principal, conversation_id)
    conv = change_inbox_handoff(db, conversation_id, payload.state, payload.expected_handoff_version)
    ev = record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_handoff",
        payload={
            "conversation_id": conv.id,
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
        },
        commit=True,
        defer_broadcast=True,
    )
    return {"ok": True, "conversation_id": conv.id, "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version, "sync_cursor": ev["cursor"]}


def _emit_identity_link_invalidation_events(
    db: Session,
    conversation_ids: list[str],
    *,
    kind: str,
    entity_id: str,
) -> None:
    """Emit per-account thread.updated invalidation events without exposing peer details."""
    clean_ids = sorted({str(cid).strip() for cid in conversation_ids if str(cid).strip()})
    if not clean_ids:
        return
    convs = {
        c.id: c
        for c in db.query(Conversation).filter(Conversation.id.in_(clean_ids)).all()
    }
    for cid in clean_ids:
        c_obj = convs.get(cid)
        if c_obj is None:
            continue
        record_desk_sync_event(
            db,
            event_type="thread.updated",
            conversation_id=c_obj.id,
            account_id=c_obj.account_id,
            entity_id=entity_id,
            source="desk_identity_link",
            payload={"conversation_id": c_obj.id, "kind": kind},
            commit=True,
            defer_broadcast=True,
        )


@router.get("/threads/{conversation_id}/customer-360")
def desk_customer_360_endpoint(
    conversation_id: str,
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Strictly read-only, permission-scoped Customer 360 projection (VERIFIED links only)."""
    ensure_principal_permission(principal, "view")
    _get_authorized_conversation(db, principal, conversation_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    return {
        "ok": True,
        **build_authorized_customer_360(
            db,
            conversation_id,
            allowed_account_ids=scoped_allowed,
            can_view_phone=can_view_phone,
            can_read_attachments=principal.has_permission("read_attachments"),
        ),
    }


@router.get("/threads/{conversation_id}/identity-links")
def desk_list_identity_links_endpoint(
    conversation_id: str,
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Strictly read-only listing of authorized, non-stale CustomerIdentityLink rows."""
    ensure_principal_permission(principal, "view")
    _get_authorized_conversation(db, principal, conversation_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    filtered_links = list_identity_links(
        db,
        conversation_id,
        allowed_account_ids=scoped_allowed,
        can_view_phone=can_view_phone,
    )
    return {
        "ok": True,
        "conversation_id": conversation_id,
        "links": filtered_links,
    }


def _resolve_server_identity_link_actor(principal: DeskPrincipal) -> str:
    """Strictly server-authoritative actor identity; never trust client-supplied actor fields."""
    if principal.is_master_token:
        raw = (settings.admin_username or "owner").strip()
        return re.sub(r"[:|\r\n]+", " ", raw)[:64] or "owner"
    raw = (principal.display_name or principal.username or "").strip()
    return re.sub(r"[:|\r\n]+", " ", raw)[:64] or "Sale"


@router.post("/threads/{conversation_id}/identity-links/propose")
def desk_propose_identity_links_endpoint(
    conversation_id: str,
    payload: DeskIdentityLinkProposeRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Auto-scan hard evidence or create an audited manual identity link proposal."""
    ensure_principal_permission(principal, "assign")
    _get_authorized_conversation(db, principal, conversation_id)
    target_id = payload.target_conversation_id.strip()
    if target_id:
        _get_authorized_conversation(db, principal, target_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    eff_actor = _resolve_server_identity_link_actor(principal)
    try:
        if not target_id:
            res = propose_evidence_links_for_conversation(
                db,
                conversation_id,
                actor=eff_actor,
                actor_user_id=principal.user_id,
                allowed_account_ids=scoped_allowed,
                can_view_phone=can_view_phone,
            )
            affected_ids = list(res.get("affected_conversation_ids") or [conversation_id])
        else:
            res = create_manual_identity_link(
                db,
                conversation_id,
                target_id,
                evidence_note=payload.evidence_note,
                actor=eff_actor,
                actor_user_id=principal.user_id,
                verified=payload.verified,
                allowed_account_ids=scoped_allowed,
                can_view_phone=can_view_phone,
            )
            affected_ids = list(res.get("affected_conversation_ids") or [conversation_id, target_id])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        if principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN") from exc
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleIdentityLinkError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_identity_link_invalidation_events(
        db,
        affected_ids,
        kind="identity_link_updated" if payload.verified else "identity_link_proposed",
        entity_id=str((res.get("link") or {}).get("id") or conversation_id),
    )
    return res


@router.post("/identity-links/{link_id}/status")
def desk_update_identity_link_status_endpoint(
    link_id: str,
    payload: DeskIdentityLinkStatusRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Transition an identity link to VERIFIED, REJECTED, or PROPOSED with audit log and stale guard."""
    from app.core.models import CustomerIdentityLink

    ensure_principal_permission(principal, "assign")
    link_row = db.get(CustomerIdentityLink, link_id)
    if link_row is None:
        if principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="Identity link not found")
    src_conv = db.get(Conversation, link_row.source_conversation_id)
    tgt_conv = db.get(Conversation, link_row.target_conversation_id)
    if src_conv is None or tgt_conv is None:
        if principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=409, detail="STALE_DANGLING_IDENTITY_LINK")
    ensure_principal_account_access(principal, src_conv.account_id)
    ensure_principal_account_access(principal, tgt_conv.account_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    eff_actor = _resolve_server_identity_link_actor(principal)
    try:
        res = update_identity_link_status(
            db,
            link_id,
            status=payload.status,
            actor=eff_actor,
            actor_user_id=principal.user_id,
            note=payload.note,
            expected_status=payload.expected_status,
            expected_updated_at=payload.expected_updated_at,
            allowed_account_ids=scoped_allowed,
            can_view_phone=can_view_phone,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        if principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN") from exc
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleIdentityLinkError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    affected_ids = list(
        res.get("affected_conversation_ids")
        or [link_row.source_conversation_id, link_row.target_conversation_id]
    )
    _emit_identity_link_invalidation_events(
        db,
        affected_ids,
        kind="identity_link_updated",
        entity_id=link_id,
    )
    return res


@router.post("/threads/{conversation_id}/tags")
def desk_mutate_tag_endpoint(
    conversation_id: str,
    payload: DeskTagRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "send")
    """Add or remove a Pancake-style colored CRM tag on a conversation."""
    conv = _get_authorized_conversation(db, principal, conversation_id)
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

    tags = (
        db.query(ConversationTagAssignment)
        .filter(ConversationTagAssignment.conversation_id == conv.id)
        .order_by(ConversationTagAssignment.created_at.asc())
        .all()
    )
    tags_out = [{"key": t.tag_key, "label": t.tag_label, "color": t.tag_color} for t in tags]
    ev_tag = record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_tag",
        payload={"conversation_id": conv.id, "tags": tags_out},
        commit=True,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        "tags": tags_out,
        "sync_cursor": ev_tag["cursor"],
    }


@router.post("/threads/{conversation_id}/notes")
def desk_add_note_endpoint(
    conversation_id: str,
    payload: DeskNoteRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Attach a sticky internal Sale note (never sent to the customer)."""
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id)
    clean_text = payload.note_text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="Nội dung ghi chú không được trống.")

    note = ConversationInternalNote(
        id=f"note_{uuid.uuid4().hex[:12]}",
        conversation_id=conv.id,
        author=resolve_effective_sender_name(principal, payload.author),
        note_text=clean_text,
        created_at=utcnow(),
    )
    db.add(note)
    db.flush()
    ev_note = record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=note.id,
        source="desk_note",
        payload={"conversation_id": conv.id, "note_id": note.id, "author": note.author},
        commit=True,
        defer_broadcast=True,
    )
    can_view_phone = principal.has_permission("view_phone")
    return {
        "ok": True,
        "sync_cursor": ev_note["cursor"],
        "note": _visible_note(note, can_view_phone, principal.has_permission("read_attachments")),
    }


@router.post("/threads/{conversation_id}/outcome")
def desk_set_outcome_endpoint(
    conversation_id: str,
    payload: DeskOutcomeRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Tag conversation sales outcome (QUALIFIED / WON / LOST) & order code from CitiLap Desk."""
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id)
    if is_group_conversation(db, conv.id):
        raise HTTPException(status_code=409, detail={"code": "GROUP_NOT_CUSTOMER"})
    updated = tag_conversation_sales_outcome(
        db,
        conversation_id=conv.id,
        outcome=payload.outcome,
        order_code=payload.order_code.strip() or None,
    )
    if payload.source_tag.strip():
        updated.source_tag = payload.source_tag.strip()[:64]
    record_outcome_attribution(db, updated, principal, outcome=payload.outcome)
    ev_out = record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=updated.id,
        account_id=updated.account_id,
        entity_id=updated.id,
        source="desk_outcome",
        payload={
            "conversation_id": updated.id,
            "lead_outcome": updated.lead_outcome or "",
            "order_code": updated.order_code or "",
        },
        commit=True,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "conversation_id": updated.id,
        "lead_outcome": updated.lead_outcome or "",
        "order_code": updated.order_code or "",
        "sync_cursor": ev_out["cursor"],
    }


@router.post("/threads/{conversation_id}/private-reply")
def desk_private_reply_endpoint(
    conversation_id: str,
    payload: DeskPrivateReplyRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send a 1-on-1 Messenger DM to the author of a Fanpage comment (`meta_cmt:...`) — replaces Pancake inbox-from-comment."""
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    effective_sender = resolve_effective_sender_name(principal, payload.sender_name)
    ext_tid = conv.external_thread_id or ""
    if conv.channel_type != ChannelType.FANPAGE.value or not re.fullmatch(r"meta_cmt:[^:\s]+:.+", ext_tid):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ nhắn riêng từ hội thoại bình luận Fanpage (meta_cmt:).")

    if not payload.text.strip() or not payload.comment_id.strip():
        raise HTTPException(422, "Thiếu bình luận hoặc nội dung nhắn riêng.")
    target = db.get(Message, payload.comment_id)
    if (not target or target.conversation_id != conv.id or target.account_id != conv.account_id
            or target.sender_origin != SenderOrigin.CUSTOMER.value):
        raise HTTPException(409, "Bình luận không thuộc hội thoại.")
    digest = _request_digest(payload)
    private_key = f"meta_private:{conv.account_id}:{target.external_msg_id}"
    if payload.client_request_id:
        prior = db.query(Task).filter_by(idempotency_key=private_key).populate_existing().first()
        if prior and prior.status != TaskStatus.FAILED.value:
            replay = _replay_desk_task(db, conv, private_key, digest)
            if replay:
                return replay
        check_private_reply_request_id_conflict(db, conv, private_key, payload.client_request_id)
    _check_outbound_guard(db, conv, "private_reply")
    if conv.channel_type == ChannelType.FANPAGE.value:
        reconciled_ids = reconcile_fanpage_uncertain_tasks_with_recorded_receipts(db, conv)
        if reconciled_ids:
            db.commit()
            conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
            if payload.client_request_id:
                prior = db.query(Task).filter_by(idempotency_key=private_key).populate_existing().first()
                if prior and prior.status != TaskStatus.FAILED.value:
                    replay = _replay_desk_task(db, conv, private_key, digest)
                    if replay:
                        return replay
                check_private_reply_request_id_conflict(db, conv, private_key, payload.client_request_id)
            _check_outbound_guard(db, conv, "private_reply")
    ensure_no_unresolved_transport_send(db, conv)

    from app.api.routes_ops import _send_private_comment_reply

    expected_context_version = conv.context_version
    expected_handoff_version = conv.handoff_version
    conn_id = ext_tid.split(":", 2)[1]
    extra_kwargs = (
        {"request_digest": digest, "desk_request_id": payload.client_request_id}
        if payload.client_request_id
        else {}
    )
    res = _send_private_comment_reply(
        db, conv, payload.comment_id.strip(), conn_id, payload.text.strip(), **extra_kwargs
    )
    if res.get("uncertain"):
        record_desk_sync_event(
            db,
            event_type="delivery.updated",
            conversation_id=conversation_id,
            account_id=conv.account_id,
            entity_id=str(res.get("task_id") or conversation_id),
            source="desk_private_reply",
            payload={
                "task_id": res.get("task_id"),
                "delivery_status": "uncertain",
                "delivery_error": _safe_desk_task_error(res.get("error")) or "Chưa xác nhận được kết quả từ Meta.",
            },
            commit=True,
            defer_broadcast=True,
        )
        return {
            "ok": True,
            "conversation_id": conversation_id,
            "delivery_status": "uncertain",
            "created_task_id": res.get("task_id"),
            "dispatch_detail": _safe_desk_task_error(res.get("error")) or "Chưa xác nhận được kết quả từ Meta.",
        }
    if not res.get("ok"):
        status_code = 423 if res.get("blocked_by_stop_all") else 502
        raise HTTPException(
            status_code=status_code,
            detail=_safe_desk_task_error(res.get("error")) or "PRIVATE_REPLY_FAILED",
        )

    locked_conv = db.get(Conversation, conversation_id, with_for_update=True, populate_existing=True)
    if locked_conv is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="Conversation not found")
    note_msg = Message(
        id=f"msg_privnote_{uuid.uuid4().hex[:10]}",
        conversation_id=locked_conv.id,
        channel_type=locked_conv.channel_type,
        account_id=locked_conv.account_id,
        external_msg_id=f"priv_note_{res.get('message_id') or uuid.uuid4().hex[:8]}"[:128],
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id=f"cw:desk_priv:{effective_sender[:24]}:{uuid.uuid4().hex[:6]}",
        content_text=f"[Đã nhắn riêng Messenger] {payload.text.strip()}",
        created_at=utcnow(),
    )
    db.add(note_msg)
    task = db.get(Task, res["task_id"], with_for_update=True, populate_existing=True) if res.get("task_id") else None
    if task and task.conversation_id == locked_conv.id and task.account_id == locked_conv.account_id:
        task.payload_json = json.dumps({**_parse_task_payload(task.payload_json), "local_message_id": note_msg.id})
    pre_bump_context_version = locked_conv.context_version
    locked_conv.context_version = (locked_conv.context_version or 1) + 1
    if locked_conv.handoff_version == expected_handoff_version:
        locked_conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
        locked_conv.handoff_version = (locked_conv.handoff_version or 1) + 1
    if pre_bump_context_version == expected_context_version:
        clear_conversation_ai_draft(db, locked_conv.id, commit=False)
    record_desk_sync_event(
        db,
        event_type="message.created",
        conversation_id=locked_conv.id,
        account_id=locked_conv.account_id,
        entity_id=note_msg.id,
        source="desk_private_reply",
        payload={
            "message_id": note_msg.id,
            "external_msg_id": note_msg.external_msg_id,
            "sender_origin": note_msg.sender_origin,
            "sender_id": principal.user_id if principal is not None else None,
            "sender_name": effective_sender,
            "content_kind": "TEXT",
            "content_text": note_msg.content_text,
            "caption_text": note_msg.content_text,
            "media_urls": [],
            "attachments": [],
            "reply_to": None,
            "delivery_status": "sent",
            "task_id": res.get("task_id"),
        },
        commit=False,
        defer_broadcast=True,
    )
    record_desk_sync_event(
        db,
        event_type="delivery.updated",
        conversation_id=locked_conv.id,
        account_id=locked_conv.account_id,
        entity_id=str(res.get("task_id") or note_msg.id),
        source="desk_private_reply",
        payload={
            "task_id": res.get("task_id"),
            "message_id": note_msg.id,
            "delivery_status": "sent",
            "external_msg_id": res.get("message_id"),
        },
        commit=False,
        defer_broadcast=True,
    )
    db.commit()
    return {
        "ok": True,
        "conversation_id": locked_conv.id,
        "created_task_id": res.get("task_id"),
        "message_id": note_msg.id,
        "external_message_id": res.get("message_id"),
        "delivery_status": "sent",
    }


@router.post("/media/upload")
async def desk_upload_image(
    request: Request, principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    ensure_principal_permission(principal, "send")
    ensure_principal_permission(principal, "read_attachments")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_MEDIA_UPLOAD_BYTES:
            raise HTTPException(413, "Ảnh vượt quá 20 MB.")
        data.extend(chunk)
    try:
        asset = await run_in_threadpool(save_uploaded_media_asset, db, folder_id="", raw_bytes=bytes(data),
                                        title="Ảnh đính kèm")
    except OSError as exc:
        raise HTTPException(507, "Không thể lưu ảnh trên máy chủ.") from exc
    except ValueError as exc:
        raise HTTPException(422, "Ảnh không hợp lệ. Chọn ảnh PNG, JPEG hoặc WebP.") from exc
    return {
        "id": asset.id,
        "title": asset.title,
        "url": f"/api/media/files/{asset.id}",
        "desk_url": f"/api/desk/v1/media/{asset.id}/bytes",
        "thumb_url": (
            f"/api/desk/v1/media/{asset.id}/bytes?variant=thumb"
            if media_kind_for_mime(asset.mime_type) == "IMAGE"
            else None
        ),
        "mime_type": asset.mime_type,
        "size_bytes": int(asset.size_bytes or 0),
        "sha256": asset.sha256_hex,
        "kind": media_kind_for_mime(asset.mime_type),
        "width": int(asset.width or 0),
        "height": int(asset.height or 0),
    }


@router.post("/media/upload-file")
async def desk_upload_file_endpoint(
    request: Request,
    filename: str = Query(default="", max_length=200),
    title: str = Query(default="", max_length=200),
    folder_id: str = Query(default="", max_length=64),
    sku: str = Query(default="", max_length=64),
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Upload validated image/document/audio/video bytes into durable content-addressed mini PC storage."""
    from starlette.concurrency import run_in_threadpool

    ensure_principal_permission(principal, "send")
    ensure_principal_permission(principal, "read_attachments")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_DESK_FILE_UPLOAD_BYTES:
            raise HTTPException(413, "Tệp vượt quá giới hạn 25 MB.")
        data.extend(chunk)
    raw_filename = (filename or request.headers.get("X-File-Name") or "").strip()
    raw_title = (title or request.headers.get("X-File-Title") or "").strip()
    raw_ctype = (request.headers.get("Content-Type") or "").strip()
    try:
        asset, kind, deduplicated = await run_in_threadpool(
            save_durable_media_blob,
            db,
            raw_bytes=bytes(data),
            original_filename=raw_filename,
            content_type=raw_ctype,
            title=raw_title,
            folder_id=folder_id.strip(),
            sku=sku.strip() or None,
            principal=principal,
        )
    except PermissionError as exc:
        if str(exc) == "MEDIA_FORBIDDEN":
            raise HTTPException(403, "MEDIA_FORBIDDEN") from exc
        raise HTTPException(507, "Không thể lưu tệp trên máy chủ.") from exc
    except OSError as exc:
        raise HTTPException(507, "Không thể lưu tệp trên máy chủ.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "ok": True,
        "id": asset.id,
        "deduplicated": deduplicated,
        **build_attachment_descriptor(asset),
        "kind": kind,
    }


@router.get("/media/inbound/{file_name}")
def desk_serve_inbound_media_bytes_endpoint(
    file_name: str,
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Serve cached inbound chat media bytes strictly behind Desk fail-closed authentication."""
    from app.autosale.inbox_pro import resolve_cached_inbound_image_path

    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "read_attachments")
    if not principal_can_access_inbound_media(db, principal, file_name):
        raise HTTPException(status_code=403, detail="MEDIA_FORBIDDEN")
    try:
        full_path, mime_type = resolve_cached_inbound_image_path(file_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Cached inbound media not found") from exc
    return FileResponse(
        path=str(full_path),
        media_type=mime_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/media/{asset_id}/bytes")
def desk_serve_media_bytes_endpoint(
    asset_id: str,
    variant: Literal["original", "thumb"] = Query(default="original"),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> Response:
    """Serve durable stored media/file bytes (or WebP 360px thumbnail) behind Desk fail-closed auth."""
    from app.autosale.inbox_pro import get_media_library_dir
    from app.core.desk_media import ensure_image_thumbnail, render_thumbnail

    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "read_attachments")
    if not principal_can_access_media_asset(db, principal, asset_id):
        raise HTTPException(status_code=403, detail="MEDIA_FORBIDDEN")
    try:
        asset, full_path = resolve_desk_media_asset(db, asset_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Mã tệp không hợp lệ.") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Media asset not found") from exc

    kind = media_kind_for_mime(asset.mime_type)
    clean_variant = variant if isinstance(variant, str) else "original"
    if clean_variant == "thumb" and kind == "IMAGE" and asset.sha256_hex:
        thumb_path = ensure_image_thumbnail(
            get_media_library_dir(),
            asset.sha256_hex,
            source_path=full_path,
        )
        # Snapshot the small derivative before another worker evicts it.
        try:
            preview = thumb_path.read_bytes() if thumb_path is not None else None
        except OSError:
            preview = None
        if not preview:
            try:
                preview = render_thumbnail(full_path.read_bytes())
            except OSError as exc:
                raise HTTPException(404, "Media asset not found") from exc
        if not preview:
            raise HTTPException(422, "Không thể tạo ảnh thu nhỏ.")
        return Response(
            content=preview,
            media_type="image/webp",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "ETag": f'"{asset.sha256_hex}:thumb360"',
                "Content-Disposition": f'inline; filename="thumb360_{asset.id}.webp"',
            },
        )

    disposition = "inline" if kind == "IMAGE" else "attachment"
    safe_dl_name = re.sub(r'[^A-Za-z0-9._-]+', "_", asset.file_name or "attachment")[:120] or "attachment"
    return FileResponse(
        path=str(full_path),
        media_type=asset.mime_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "ETag": f'"{asset.sha256_hex}"',
            "Content-Disposition": f'{disposition}; filename="{safe_dl_name}"',
        },
    )


@router.get("/media/folders")
def desk_media_folders_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List Pancake-style product photo folders for CitiLap Desk (read-only)."""
    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "read_attachments")
    folders = db.query(MediaFolder).order_by(MediaFolder.sort_order.asc(), MediaFolder.name.asc()).all()
    return {
        "ok": True,
        "folders": (
            [{"id": f.id, "name": f.name, "slug": f.slug, "color": f.color} for f in folders]
            if folders
            else default_media_folders_readonly()
        ),
    }


@router.get("/media/assets")
def desk_media_assets_endpoint(
    folder_id: str = "",
    q: str = "",
    limit: int = Query(default=40, ge=1, le=120),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List stored product/showroom images for quick attachment from CitiLap Desk."""
    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "read_attachments")
    query = db.query(MediaAsset)
    if folder_id.strip():
        query = query.filter(MediaAsset.folder_id == folder_id.strip())
    rows = query.order_by(MediaAsset.created_at.desc()).limit(200).all()
    needle = q.strip().lower()
    items: list[dict[str, Any]] = []
    for a in rows:
        if needle and needle not in f"{a.title} {a.sku or ''} {a.file_name}".lower():
            continue
        if principal.account_scope_restricted and not principal_can_access_media_asset(db, principal, a.id):
            continue
        kind_val = media_kind_for_mime(a.mime_type)
        items.append(
            {
                "id": a.id,
                "folder_id": a.folder_id,
                "sku": a.sku or "",
                "title": a.title,
                "file_name": a.file_name,
                "url": f"/api/media/files/{a.id}",
                "desk_url": f"/api/desk/v1/media/{a.id}/bytes",
                "thumb_url": (
                    f"/api/desk/v1/media/{a.id}/bytes?variant=thumb"
                    if kind_val == "IMAGE"
                    else None
                ),
                "mime_type": a.mime_type,
                "size_bytes": int(a.size_bytes or 0),
                "sha256": a.sha256_hex,
                "kind": kind_val,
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
    principal: DeskPrincipal = Depends(require_desk_read),
) -> dict[str, Any]:
    """Search verified laptop inventory strictly from CatalogAdapter (Truth Guardrail + SSRF-safe media)."""
    from app.autosale.sales_tools import sanitize_catalog_image_urls

    ensure_principal_permission(principal, "view")
    snap: Any = catalog_adapter.get_snapshot()
    if snap is None:
        snap = catalog_adapter.prepare_snapshot()
    is_stale = snap is None or catalog_adapter.last_refresh_error is not None
    if not is_stale and snap is not None:
        fetched_at = snap.fetched_at.replace(tzinfo=UTC) if snap.fetched_at.tzinfo is None else snap.fetched_at
        if (utcnow() - fetched_at) > timedelta(seconds=catalog_adapter.stale_seconds):
            is_stale = True
    items = list(snap.items_by_sku.values()) if snap is not None else []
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
                "image_urls": sanitize_catalog_image_urls(item.image_urls),
                "item_version": item.version,
                "snapshot_version": snap.snapshot_version if snap else "",
                "spec_card_url": f"/api/autosale/spec-card/{item.sku}?persona_id=sale_1",
            }
        )
        if len(matched) >= limit:
            break
    return {
        "ok": True,
        "catalog_stale": is_stale,
        "snapshot_version": snap.snapshot_version if snap else "",
        "count": len(matched),
        "items": matched,
    }


@router.post("/threads/{conversation_id}/send-spec-card")
def desk_send_spec_card_endpoint(
    conversation_id: str,
    payload: DeskSpecCardRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Generate a verified Spec-Card PNG from CatalogAdapter and queue outbound send."""
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    effective_sender = resolve_effective_sender_name(principal, payload.sender_name)
    target = _spec_card_target(conv)

    digest = _request_digest(payload)
    request_key = f"desk:{conv.id}:{payload.client_request_id}" if payload.client_request_id else None
    if request_key:
        replay = _replay_desk_task(db, conv, request_key, digest)
        if replay:
            return replay
    _check_outbound_guard(db, conv, "spec_card")
    if conv.channel_type == ChannelType.FANPAGE.value:
        reconciled_ids = reconcile_fanpage_uncertain_tasks_with_recorded_receipts(db, conv)
        if reconciled_ids:
            db.commit()
            conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
            if request_key:
                replay = _replay_desk_task(db, conv, request_key, digest)
                if replay:
                    return replay
            _check_outbound_guard(db, conv, "spec_card", target)
    ensure_no_unresolved_transport_send(db, conv)

    # End preflight before catalog, PNG and R2 I/O. Dispatch validates the target under lock.
    db.rollback()
    snap: Any = catalog_adapter.get_snapshot()
    if snap is None:
        snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.last_refresh_error is not None:
        raise HTTPException(
            status_code=503,
            detail={"code": "CATALOG_STALE", "message": "Kho máy đang cũ (CATALOG_STALE). Không thể gửi Spec-Card."},
        )
    fetched_at = snap.fetched_at.replace(tzinfo=UTC) if snap.fetched_at.tzinfo is None else snap.fetched_at
    if (utcnow() - fetched_at) > timedelta(seconds=catalog_adapter.stale_seconds):
        raise HTTPException(
            status_code=503,
            detail={"code": "CATALOG_STALE", "message": "Kho máy đang cũ (CATALOG_STALE). Không thể gửi Spec-Card."},
        )
    item = snap.items_by_sku.get(payload.sku.strip())
    if item is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy mã máy {payload.sku} trong kho.")
    if item.status != CatalogStatus.CON_HANG.value:
        raise HTTPException(status_code=422, detail=f"Mã {item.sku} hiện không ở trạng thái CON_HANG ({item.status}).")
    if payload.expected_price_vnd is not None and int(payload.expected_price_vnd) != int(item.price_vnd):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "QUOTE_CHANGED",
                "message": (
                    f"Giá kho của {item.sku} đã đổi từ {payload.expected_price_vnd:,}đ sang {item.price_vnd:,}đ. "
                    "Vui lòng xác nhận lại trước khi gửi Spec-Card."
                ).replace(",", "."),
                "old_price_vnd": int(payload.expected_price_vnd),
                "current_price_vnd": int(item.price_vnd),
                "current_item_version": item.version,
                "requires_reconfirmation": True,
            },
        )
    if payload.expected_item_version and payload.expected_item_version.strip() != item.version:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "QUOTE_CHANGED",
                "message": f"Thông tin kho của {item.sku} đã thay đổi. Vui lòng xác nhận lại trước khi gửi Spec-Card.",
                "old_item_version": payload.expected_item_version.strip(),
                "current_item_version": item.version,
                "current_price_vnd": int(item.price_vnd),
                "requires_reconfirmation": True,
            },
        )

    try:
        persona = validate_persona_id(payload.persona_id)
        png_path = generate_spec_card_png(item, persona_id=persona)
        asset = save_uploaded_media_asset(
            db, folder_id="", raw_bytes=png_path.read_bytes(), original_filename=png_path.name,
            title=f"Thông số {item.sku}", sku=item.sku,
        )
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

    send_res = _dispatch_desk_send(
        db, conversation_id, DeskSendRequest(text=base_caption, sender_name=effective_sender,
                                    media_asset_ids=[asset.id], client_request_id=payload.client_request_id or uuid.uuid4().hex),
        digest, {item.sku: item.commercial_fingerprint()}, snap.policy_version, expected_target=target,
        principal=principal,
    )
    return {
        **send_res,
        "sku": item.sku,
        "spec_card_path": str(png_path),
        "price_vnd": item.price_vnd,
    }


@router.post("/sync-now")
def desk_sync_now_endpoint(
    principal: DeskPrincipal = Depends(require_desk_mutation),
) -> dict[str, Any]:
    """Trigger immediate background omnichannel connector poll & outbound dispatch sweep."""
    ensure_principal_permission(principal, "view")
    wake_omnichannel_sync()
    wake_connector_outbound()
    return {"ok": True, "action": "SYNC_QUEUED"}


@router.post("/zalo/auto-bind")
def desk_zalo_auto_bind_endpoint(
    payload: DeskZaloAutoBindRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Auto-register or refresh the active CitiLap Desk Zalo connection without manual /connections clicks."""
    from app.connectors.zalo_mcp import _ensure_zalo_sale_account

    _require_host_role(principal)
    ensure_principal_permission(principal, "send")

    uin = payload.uin.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uin):
        raise HTTPException(status_code=422, detail="Zalo UIN không hợp lệ.")
    if isinstance(principal, DeskPrincipal):
        ensure_principal_account_access(principal, f"acc_zalo_{uin}")
    label = (payload.display_name or uin).strip()[:100] or uin
    ver_meta = ctdozlite._status_version_meta({"version": payload.version.strip() or "0.2.0-beta"})

    ctdozlite.lock_zalo_registry(db)
    rows = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type.in_(("zalo_ctdozlite", "zalo_personal")),
            ExternalConnection.external_id == uin,
        )
        .with_for_update()
        .limit(2)
        .all()
    )
    if len(rows) > 1:
        raise HTTPException(
            status_code=409,
            detail="Có nhiều kết nối Zalo trùng UIN — hãy kiểm tra mục Kết nối của Bridge.",
        )
    row = rows[0] if rows else None
    if row is not None and row.connector_type == "zalo_personal" and row.enabled:
        raise HTTPException(status_code=409, detail="Tắt kết nối Zalo cũ trước khi tự động chuyển sang CitiLap Desk.")
    if row is not None and not row.enabled:
        raise HTTPException(
            status_code=409,
            detail="Kết nối Zalo này đang bị tắt trên Bridge — hãy bật lại thủ công trong mục Kết nối.",
        )

    if not payload.relay_mode and not (row and ctdozlite._safe_meta_dict(row.meta_json).get("relay_mode") is True):
        try:
            ctdozlite.ensure_local_port_available(db, payload.api_port, row)
        except ctdozlite.PortConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    expected_acc_id = f"acc_zalo_{uin}"
    expected_conn_id = f"conn_ctdo_{uin}"
    existing_acc = db.get(Account, expected_acc_id, populate_existing=True)
    if existing_acc is not None and existing_acc.channel_type != ChannelType.ZALO.value:
        raise HTTPException(status_code=409, detail="Tài khoản liên kết không thuộc kênh Zalo.")

    acc: Account | None = None
    if row is None:
        if db.get(ExternalConnection, expected_conn_id, populate_existing=True) is not None:
            raise HTTPException(status_code=409, detail="Mã kết nối Zalo đã thuộc UIN khác.")
        acc = _ensure_zalo_sale_account(db, own_id=uin, label=label)
        row = ExternalConnection(
            id=expected_conn_id,
            connector_type="zalo_ctdozlite",
            label=label,
            account_id=acc.id,
            external_id=uin,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(row)
        db.flush()
    else:
        if row.account_id and row.account_id != expected_acc_id:
            raise HTTPException(status_code=409, detail="Sai liên kết tài khoản Zalo cho UIN này.")
        acc = db.get(Account, row.account_id, populate_existing=True) if row.account_id else None
        if acc is None:
            acc = _ensure_zalo_sale_account(db, own_id=uin, label=label)
        if acc.channel_type != ChannelType.ZALO.value:
            raise HTTPException(status_code=409, detail="Tài khoản liên kết không thuộc kênh Zalo.")
        row.account_id = acc.id
        if payload.display_name.strip():
            row.label = label
        row.connector_type = "zalo_ctdozlite"
        if row.perm_level not in ("readonly", "safe", "full"):
            row.perm_level = "full"
        row.status = "CONNECTED"
        row.home_dir = None

    meta = ctdozlite._safe_meta_dict(row.meta_json)
    next_meta = {**meta, "api_port": payload.api_port, **ver_meta}
    if payload.relay_mode:
        next_meta["relay_mode"] = True
    elif "relay_mode" in meta:
        next_meta["relay_mode"] = bool(meta.get("relay_mode"))
    managed = next_meta.get("managed_supervisor")
    if (
        next_meta.get("relay_mode") is True
        or meta.get("api_port") != payload.api_port
        or bool(meta.get("relay_mode")) != bool(next_meta.get("relay_mode"))
        or (
            isinstance(managed, dict)
            and (
                managed.get("connection_id") != row.id
                or managed.get("account_id") != row.account_id
                or managed.get("uin") != uin
                or managed.get("port") != payload.api_port
            )
        )
    ):
        next_meta.pop("managed_supervisor", None)
    row.meta_json = json.dumps(next_meta, ensure_ascii=False)
    row.updated_at = utcnow()
    consolidated = ctdozlite.consolidate_orphan_zalo_threads(db, row)
    record_desk_sync_event(
        db,
        event_type="system.updated",
        account_id=row.account_id,
        entity_id=row.id,
        source="desk_zalo_autobind",
        payload={"connection_id": row.id, "account_id": row.account_id, "consolidated_threads": consolidated},
        commit=True,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "connection_id": row.id,
        "account_id": row.account_id,
        "perm_level": row.perm_level,
        "relay_mode": bool(next_meta.get("relay_mode")),
        "consolidated_threads": consolidated,
    }


@router.post("/threads/{conversation_id}/resolve-uncertain")
def desk_resolve_uncertain_task_endpoint(
    conversation_id: str,
    payload: DeskResolveUncertainRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Audited in-Desk resolution of a stuck UNCERTAIN / QUARANTINED_RESTORE / stale task on a conversation."""
    require_desk_owner_or_admin(principal)
    conv = _get_authorized_conversation(db, principal, conversation_id)
    if payload.expected_status in ("PENDING", "LEASED") and payload.resolution == "SUCCEEDED":
        raise HTTPException(
            status_code=422,
            detail="Không thể đánh dấu Đã gửi cho tác vụ chưa vào trạng thái gửi.",
        )
    task_id = payload.task_id.strip()
    task = db.get(Task, task_id, populate_existing=True)
    if (
        task is None
        or task.conversation_id != conv.id
        or task.account_id != conv.account_id
        or task.type != TaskType.MESSENGER_SEND.value
    ):
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ cần mở khóa trong hội thoại này.")
    if task.status != payload.expected_status:
        raise HTTPException(status_code=409, detail=f"Trạng thái tác vụ đã đổi sang {task.status}. Hãy bấm Làm mới.")

    cur_gen = int(task.lease_generation or 0)
    if payload.expected_generation is not None and cur_gen != payload.expected_generation:
        raise HTTPException(status_code=409, detail="Tác vụ đã đổi lượt xử lý. Hãy bấm Làm mới.")
    changed = db.scalar(
        update(Task)
        .where(
            Task.id == task_id,
            Task.conversation_id == conv.id,
            Task.status == payload.expected_status,
            Task.lease_generation == cur_gen,
        )
        .values(status=payload.resolution, completed_at=utcnow(), error_message=None)
        .returning(Task.id)
    )
    if not changed:
        db.rollback()
        raise HTTPException(status_code=409, detail="Tác vụ vừa thay đổi trạng thái. Hãy tải lại hội thoại.")

    delivery = {
        TaskStatus.SUCCEEDED.value: "sent",
        TaskStatus.FAILED.value: "failed",
        TaskStatus.CANCELLED_STALE.value: "cancelled",
    }[payload.resolution]
    dispatches = db.scalars(
        select(OutboundDispatch).where(OutboundDispatch.task_id == task_id).with_for_update()
    ).all()
    if delivery == "sent" and task.type == TaskType.MESSENGER_SEND.value:
        if len(dispatches) != 1 or dispatches[0].account_id != task.account_id:
            db.rollback()
            raise HTTPException(status_code=409, detail="Không xác định được bản ghi gửi của tài khoản.")
        receipt = payload.external_msg_id.strip()
        saved = (dispatches[0].external_msg_id or "").strip()
        if saved and receipt and saved != receipt:
            db.rollback()
            raise HTTPException(status_code=409, detail="Mã tin nhắn không khớp bản ghi đã lưu.")
        receipt = saved or receipt
        if receipt.lower() in ("", "none", "null", "undefined") or any(ch.isspace() for ch in receipt):
            db.rollback()
            raise HTTPException(status_code=422, detail="Cần mã tin nhắn gốc nếu xác nhận là đã gửi thành công.")
        dispatches[0].external_msg_id = receipt

    for disp in dispatches:
        if delivery in ("failed", "cancelled") and (disp.external_msg_id or "").strip():
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Tác vụ đã có biên nhận tin nhắn trên kênh gốc — chỉ có thể đối soát là Đã gửi thành công.",
            )
        if disp.delivery_status not in ("queued", "sending", "uncertain", delivery):
            db.rollback()
            raise HTTPException(status_code=409, detail="Kết quả khác với xác nhận đã lưu trên kênh gốc.")
        disp.delivery_status = delivery

    db.add(
        AuditLog(
            actor=f"desk_ui:{(payload.actor_name or 'Sale').strip()[:40]}",
            action="RESOLVE_UNCERTAIN",
            account_id=task.account_id,
            task_id=task_id,
            result=payload.resolution,
            details_json=json.dumps(
                {
                    "conversation_id": conv.id,
                    "previous_status": payload.expected_status,
                    "generation": cur_gen,
                },
                ensure_ascii=False,
            ),
        )
    )
    ev_res = record_desk_sync_event(
        db,
        event_type="delivery.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=task_id,
        source="desk_resolve_uncertain",
        payload={
            "task_id": task_id,
            "delivery_status": delivery,
            "resolution": payload.resolution,
        },
        commit=False,
        defer_broadcast=True,
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Không thể lưu biên nhận đối soát.") from exc

    unresolved, previous, reason, unresolved_task, unresolved_count = _desk_send_state(db, conv)
    return {
        "ok": True,
        "conversation_id": conv.id,
        "resolved_task_id": task_id,
        "resolution": payload.resolution,
        "sync_cursor": ev_res["cursor"],
        "has_unresolved_send": unresolved,
        "previous_send_uncertain": previous,
        "send_block_reason": reason,
        "unresolved_send_count": unresolved_count,
        "unresolved_send_task": _public_unresolved_task(unresolved_task),
    }


def _run_deferred_profile_refreshes(engine: Engine, conv_ids: list[str]) -> None:
    """Run local-only customer profile refreshes on a fresh session after HTTP ACK."""
    if not conv_ids:
        return
    from app.brain.customer_profiles import refresh_customer_profile

    bg_session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with bg_session_factory() as bg_db:
        for cid in conv_ids:
            try:
                refresh_customer_profile(
                    bg_db,
                    conversation_id=cid,
                    on_sync=True,
                    local_only=True,
                )
            except Exception:
                bg_db.rollback()


@router.post("/zalo/events")
def desk_zalo_push_events_endpoint(
    payload: DeskZaloPushRequest,
    background_tasks: BackgroundTasks,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Receive realtime Zalo messages pushed directly from the CitiLap Desk (ctdozlite fork)."""
    t_req_start = time.perf_counter()
    received_at = utcnow()
    _require_host_role(principal)
    ensure_principal_permission(principal, "send")
    uin = payload.uin.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uin):
        raise HTTPException(status_code=422, detail="Zalo UIN không hợp lệ.")
    if isinstance(principal, DeskPrincipal):
        ensure_principal_account_access(principal, f"acc_zalo_{uin}")

    matches = db.query(ExternalConnection).filter_by(
        connector_type="zalo_ctdozlite", external_id=uin, enabled=True,
    ).limit(2).all()
    if not matches:
        raise HTTPException(404, "Không tìm thấy kết nối ctdozlite đang bật cho tài khoản này.")
    if len(matches) != 1 or not matches[0].account_id:
        raise HTTPException(409, "Chưa xác định duy nhất tài khoản nhận tin Zalo.")
    conn = matches[0]
    if isinstance(principal, DeskPrincipal):
        ensure_principal_account_access(principal, conn.account_id)

    if not payload.messages:
        return {
            "ok": True,
            "connection_id": conn.id,
            "imported_messages": 0,
            "acked_msg_ids": [],
            "rejected_items": [],
            "timing_ms": {
                "lock_wait_ms": 0.0,
                "tx_hold_ms": 0.0,
                "commit_ms": 0.0,
                "total_ms": round((time.perf_counter() - t_req_start) * 1000.0, 3),
            },
        }

    from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox

    raw_items = [m.model_dump() for m in payload.messages]
    res = sync_zalo_messages_to_inbox(
        db,
        connection_id=conn.id,
        raw_messages=raw_items,
        history=payload.history,
        allow_desk_push=True,
        defer_profile_refresh=True,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "ZALO_PUSH_INGEST_FAILED"))
    deferred_conv_ids = res.pop("profile_refresh_conv_ids", [])
    if deferred_conv_ids:
        bind = db.get_bind()
        target_engine = bind.engine if isinstance(bind, Connection) else bind
        if isinstance(target_engine, Engine):
            background_tasks.add_task(_run_deferred_profile_refreshes, target_engine, list(deferred_conv_ids))
    timing = res.get("timing_ms")
    if isinstance(timing, dict):
        timing["total_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 3)
        from app.core.mini_pc import record_push

        record_push(conn.id, received_at, timing, bool(res.get("acked_msg_ids")))
    return res


@router.post("/zalo/ensure-thread")
def desk_zalo_ensure_thread_endpoint(
    payload: DeskZaloEnsureThreadRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Ensure a canonical Zalo ctdozlite Conversation exists, import history, and return full DeskThread."""
    from app.api.templating import HANDOFF_STATE_LABELS

    _require_host_role(principal)
    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "send")
    uin = payload.uin.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uin):
        raise HTTPException(status_code=422, detail="Zalo UIN không hợp lệ.")
    if isinstance(principal, DeskPrincipal):
        ensure_principal_account_access(principal, f"acc_zalo_{uin}")
    tid = payload.thread_id.strip()
    if not ctdozlite._is_valid_native_thread_id(tid, is_group=payload.is_group):
        raise HTTPException(status_code=422, detail="Mã hội thoại Zalo không hợp lệ.")

    matches = db.query(ExternalConnection).filter_by(
        connector_type="zalo_ctdozlite", external_id=uin, enabled=True,
    ).limit(2).all()
    if not matches:
        raise HTTPException(404, "Không tìm thấy kết nối ctdozlite đang bật cho tài khoản này.")
    if len(matches) != 1 or not matches[0].account_id:
        raise HTTPException(409, "Chưa xác định duy nhất tài khoản nhận tin Zalo.")
    conn = matches[0]
    if isinstance(principal, DeskPrincipal):
        ensure_principal_account_access(principal, conn.account_id)

    raw_messages = [m.model_dump(exclude_none=True) for m in payload.messages] if payload.messages else None
    try:
        conv, imported = ctdozlite.ensure_thread_conversation(
            db,
            conn,
            thread_id=tid,
            thread_name=payload.thread_name,
            is_group=payload.is_group,
            messages=raw_messages,
        )
    except ctdozlite.NativeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    db.refresh(conv)

    stop_all_now = is_stop_all_enabled(db)
    acc = db.get(Account, conv.account_id)
    connections = db.query(ExternalConnection).all()
    (
        contexts,
        inbox_states_map,
        sla_map,
        tags_by_conv,
        yield_map,
        last_msg_by_conv,
        msg_count_by_conv,
        ai_activity_map,
        _matched_snippets,
    ) = load_thread_window_context(db, [conv.id])
    context = contexts.get(conv.id) or db.get(ConversationContext, conv.id)
    unresolved, previous, unresolved_reason, unresolved_task, unresolved_count = _desk_send_state(db, conv)
    contract = _apply_principal_capabilities(
        _apply_unresolved_send_capabilities(
            _thread_contract(conv, acc, context, connections, stop_all_now),
            has_unresolved_send=unresolved,
            unresolved_reason=unresolved_reason,
        ),
        principal,
    )

    can_view_phone = principal.has_permission("view_phone")
    can_read_attachments = principal.has_permission("read_attachments")
    can_use_ai = principal.has_permission("ai")

    from app.core.message_parity import default_message_sender_name, format_thread_last_preview

    last_m = last_msg_by_conv.get(conv.id)
    last_mc = message_content_map(db, [last_m.id]).get(last_m.id) if last_m else None
    last_sender_name = (
        default_message_sender_name(
            last_m,
            last_mc,
            conv=conv,
            context=context,
            account_name=(acc.name if acc and acc.name else ""),
            can_view_phone=can_view_phone,
        )
        if last_m
        else ""
    )
    last_m_dt = normalize_utc_datetime(last_m.created_at) if last_m else None
    ist = inbox_states_map.get(conv.id) or {}
    ch_short, is_pancake = _channel_short_label(conv)
    hmeta = HANDOFF_STATE_LABELS.get(conv.handoff_state, {"label": conv.handoff_state, "badge": "neutral"})
    who_info = compute_conversation_who_state(
        conv,
        account=acc,
        is_unread=bool(ist.get("is_unread")),
        ai_draft_text=str(ist.get("ai_draft_text") or "") if can_use_ai else "",
        stop_all=stop_all_now,
        yield_until=yield_map.get(conv.id),
    )
    conv_tags = tags_by_conv.get(conv.id, [])
    raw_cust_name = native_group_title(context) or conv.customer_name or conv.external_thread_id
    raw_crm_alias = native_group_crm_alias(conv, context)
    raw_last_text = format_thread_last_preview(
        (last_m.content_text or "").strip() if last_m else "",
        last_mc,
    )
    raw_ai_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
    if not can_view_phone:
        raw_cust_name = mask_phone_numbers(raw_cust_name)
        raw_crm_alias = mask_phone_numbers(raw_crm_alias)
        raw_last_text = mask_phone_numbers(raw_last_text)
        raw_ai_draft = mask_phone_numbers(raw_ai_draft)
    thread_row: dict[str, Any] = {
        "id": conv.id,
        "customer_name": raw_cust_name,
        "crm_alias": raw_crm_alias,
        "external_thread_id": conv.external_thread_id,
        "channel_type": conv.channel_type,
        "channel_short": ch_short,
        "is_pancake": is_pancake,
        **contract,
        "member_count": native_group_count(context),
        "avatar_url": native_group_avatar(context) if principal.has_permission("read_attachments") else "",
        "has_unresolved_send": unresolved,
        "previous_send_uncertain": previous,
        "unresolved_send_task": _public_unresolved_task(unresolved_task),
        "unresolved_send_count": unresolved_count,
        "unread_version": ist.get("unread_version"),
        "last_message_id": last_m.id if last_m else "",
        "account_id": conv.account_id,
        "account_name": (acc.name if acc and acc.name else conv.account_id),
        "handoff_state": conv.handoff_state,
        "handoff_label": hmeta["label"],
        "lead_outcome": conv.lead_outcome or "",
        "order_code": conv.order_code or "",
        "last_message_text": restricted_text(raw_last_text, can_read_attachments),
        "last_sender_origin": last_m.sender_origin if last_m else "",
        "last_sender_name": last_sender_name,
        "last_message_at": format_inbox_vn_timestamp(last_m.created_at) if last_m else "",
        "last_message_iso": format_utc_iso_timestamp(last_m.created_at) if last_m else None,
        "last_message_ts_ms": int(last_m_dt.timestamp() * 1000) if last_m_dt is not None else 0,
        "messages_count": msg_count_by_conv.get(conv.id, 0),
        "is_unread": bool(ist.get("is_unread")),
        "unread_count": int(ist.get("unread_count") or 0),
        "ai_draft_text": raw_ai_draft,
        "ai_activity": ai_activity_map.get(conv.id) if can_use_ai else None,
        "sla": sla_map.get(conv.id),
        "tags": _mask_tags_for_acl(conv_tags, can_view_phone),
        **who_info,
    }

    msgs, msg_delivery_map, page = fetch_message_history(
        db, conv, principal=principal, limit=60, before=None, after=None, overlap=0,
        account=acc, stop_all=stop_all_now,
    )
    meta_by_msg = message_content_map(db, [m.id for m in msgs])
    notes = (
        db.query(ConversationInternalNote)
        .filter(
            ConversationInternalNote.conversation_id == conv.id,
            ~ConversationInternalNote.id.startswith("pref_"),
        )
        .order_by(ConversationInternalNote.created_at.desc())
        .limit(30)
        .all()
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        "imported_messages": imported,
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        "latest_cursor": page["latest_cursor"],
        "delivery_updates": page["delivery_updates"],
        "thread": thread_row,
        "messages": _format_desk_messages(
            msgs,
            meta_by_msg,
            msg_delivery_map,
            contract,
            can_send=principal.has_permission("send"),
            db=db,
            conv=conv,
            context=context,
            account_name=(acc.name if acc and acc.name else ""),
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        ),
        "tags": _mask_tags_for_acl(conv_tags, can_view_phone),
        "notes": [_visible_note(n, can_view_phone, can_read_attachments) for n in notes],
    }


@router.get("/sync")
@router.get("/events")
@alias_router.get("/sync")
@alias_router.get("/events")
def desk_sync_events_endpoint(
    after_cursor: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    conversation_id: str = Query(default="", max_length=64),
    account_id: str = Query(default="", max_length=64),
    event_types: str = Query(default="", max_length=256),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return ordered durable sync delta events after `after_cursor` (fail-closed auth, read-only)."""
    ensure_principal_permission(principal, "view")
    if account_id.strip():
        ensure_principal_account_access(principal, account_id.strip())
    if conversation_id.strip():
        conv_acc = db.scalar(select(Conversation.account_id).where(Conversation.id == conversation_id.strip()))
        if conv_acc is not None:
            ensure_principal_account_access(principal, conv_acc)
        elif principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
    types_list = [tok.strip() for tok in (event_types or "").split(",") if tok.strip()] or None
    try:
        res = fetch_desk_sync_events(
            db,
            after_cursor=after_cursor,
            limit=limit,
            conversation_id=conversation_id,
            account_id=account_id,
            event_types=types_list,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filtered_events: list[dict[str, Any]] = []
    for ev in res.get("events", []):
        safe_ev = filter_and_sanitize_sync_event_for_principal(db, ev, principal)
        if safe_ev is not None:
            filtered_events.append(safe_ev)
    res["events"] = filtered_events
    return res


@router.get("/stream")
@alias_router.get("/stream")
def desk_sse_stream_endpoint(
    once: bool = Query(False),
    after_cursor: int | None = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    last_event_id: int | None = Header(default=None, ge=0),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Realtime SSE stream with durable cursor replay, `Last-Event-ID` catch-up, live re-auth, and `resync_required`."""
    clean_once = once if isinstance(once, bool) else False
    clean_after = after_cursor if isinstance(after_cursor, int) and not isinstance(after_cursor, bool) else None
    clean_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else 200
    clean_last_id = last_event_id if isinstance(last_event_id, int) and not isinstance(last_event_id, bool) else None
    effective_db = db if isinstance(db, Session) else None
    effective_principal = principal if isinstance(principal, DeskPrincipal) else None
    if effective_principal is not None:
        ensure_principal_permission(effective_principal, "view")
    stream_bind = effective_db.get_bind() if effective_db is not None else None

    # Subscribe BEFORE reading DB replay so events committed between replay and wait are never lost.
    sub_id, q = subscribe_inbox_events()
    try:
        cursor_state = get_sync_cursor_state(effective_db) if effective_db is not None else None
        use_durable = bool(
            effective_db is not None
            and cursor_state is not None
            and (
                clean_after is not None
                or cursor_state.latest_cursor > 0
                or cursor_state.pruned_through_cursor > 0
            )
        )
        client_cursor = clean_after if clean_after is not None else clean_last_id
        replayed_events: list[dict[str, Any]] = []
        replay_meta: dict[str, Any] = {}
        fallback_seq = 0
        if use_durable and effective_db is not None and cursor_state is not None:
            if client_cursor is not None:
                replay_meta = fetch_desk_sync_events(
                    effective_db,
                    after_cursor=client_cursor,
                    limit=clean_limit,
                )
                raw_replayed = list(replay_meta.get("events") or [])
                if effective_principal is not None:
                    replayed_events = [
                        safe_rev
                        for rev in raw_replayed
                        if (safe_rev := filter_and_sanitize_sync_event_for_principal(effective_db, rev, effective_principal))
                        is not None
                    ]
                else:
                    replayed_events = raw_replayed
                record_sse_reconnect(resynced=bool(replay_meta.get("resync_required")))
            else:
                replay_meta = {
                    "latest_cursor": cursor_state.latest_cursor,
                    "min_available_cursor": cursor_state.min_available_cursor,
                    "pruned_through_cursor": cursor_state.pruned_through_cursor,
                    "has_more": False,
                    "resync_required": False,
                    "resync_reason": None,
                }
        else:
            fallback_seq = get_latest_inbox_seq()
            if clean_last_id is not None:
                record_sse_reconnect(resynced=clean_last_id != fallback_seq)
        # Only plain values survive the snapshot. Release the request connection before streaming.
        if effective_db is not None and not (effective_db.new or effective_db.dirty or effective_db.deleted):
            effective_db.rollback()
    except Exception:
        unsubscribe_inbox_events(sub_id)
        raise

    def _recheck_stream_principal(
        current: DeskPrincipal | None,
    ) -> tuple[DeskPrincipal | None, bool, Session | None]:
        """Re-authenticate principal on live DB before delivering any event."""
        if current is None or stream_bind is None:
            return current, False, None
        check_db = Session(bind=stream_bind)
        try:
            fresh = revalidate_desk_principal(check_db, current)
            if fresh is None or not fresh.has_permission("view"):
                check_db.close()
                return None, False, None
            changed = fresh.grants_fingerprint != current.grants_fingerprint
            return fresh, changed, check_db
        except Exception:
            check_db.close()
            return None, False, None

    def _stream_stop_frame(fresh: DeskPrincipal | None, changed: bool, cursor: int) -> str | None:
        if fresh is None:
            return 'event: auth_revoked\ndata: {"type": "auth_revoked", "reason": "SESSION_REVOKED"}\n\n'
        if changed:
            event = {
                "type": "resync",
                "resync_required": True,
                "resync_reason": "PERMISSIONS_CHANGED",
                "cursor": cursor,
                "latest_cursor": cursor,
            }
            return f"data: {json.dumps(event)}\n\n"
        return None

    def _sync_frame(rev: dict[str, Any]) -> str:
        rcur = int(rev["cursor"])
        sse_payload = {
            "type": "sync_event",
            "event_type": rev["event_type"],
            "cursor": rcur,
            "seq": rcur,
            "conv_id": rev["conversation_id"],
            "conversation_id": rev["conversation_id"],
            "account_id": rev["account_id"],
            "entity_id": rev["entity_id"],
            "source": rev["source"],
            "created_at": rev["created_at"],
            "created_at_ms": rev["created_at_ms"],
            "data": rev["data"],
        }
        return f"id: {rcur}\ndata: {json.dumps(sse_payload, ensure_ascii=False)}\n\n"

    def _read_live_page(after: int) -> dict[str, Any]:
        with Session(bind=stream_bind) as page_db:
            return fetch_desk_sync_events(page_db, after_cursor=after, limit=clean_limit)

    async def _event_gen():
        live_principal = effective_principal
        try:
            if use_durable:
                latest_cur = int(replay_meta.get("latest_cursor") or 0)
                replay_next_cur = int(
                    replay_meta.get("next_cursor")
                    if replay_meta.get("next_cursor") is not None
                    else latest_cur
                )
                resync_req = bool(replay_meta.get("resync_required"))
                init_evt = {
                    "type": "resync" if resync_req else "connected",
                    "app": "citilap-bridge",
                    "cursor": latest_cur,
                    "latest_cursor": latest_cur,
                    "next_cursor": replay_next_cur,
                    "seq": latest_cur,
                    "resync_required": resync_req,
                    "resync_reason": replay_meta.get("resync_reason"),
                    "min_available_cursor": replay_meta.get("min_available_cursor"),
                    "pruned_through_cursor": int(replay_meta.get("pruned_through_cursor") or 0),
                    "replay_count": len(replayed_events),
                    "has_more": bool(replay_meta.get("has_more")),
                    "conv_id": "",
                    "source": "desk_sse_init",
                    "imported": 0,
                }
                if resync_req or client_cursor is None:
                    init_id = latest_cur
                elif replayed_events:
                    init_id = int(client_cursor)
                else:
                    init_id = replay_next_cur
                yield f"id: {init_id}\ndata: {json.dumps(init_evt, ensure_ascii=False)}\n\n"
                max_seen_cursor = int(client_cursor or 0)
                if resync_req:
                    max_seen_cursor = latest_cur
                else:
                    for rev in replayed_events:
                        # The client may pause between frames while its grants change.
                        if live_principal is not None and not live_principal.is_master_token:
                            fresh, changed, replay_db = _recheck_stream_principal(live_principal)
                            if replay_db is not None:
                                replay_db.close()
                            if stop := _stream_stop_frame(fresh, changed, max_seen_cursor):
                                yield stop
                                return
                        rcur = int(rev["cursor"])
                        if rcur > max_seen_cursor:
                            max_seen_cursor = rcur
                        yield _sync_frame(rev)
                    if replay_next_cur > max_seen_cursor:
                        max_seen_cursor = replay_next_cur
            else:
                max_seen_cursor = 0
                is_fallback_resync = clean_last_id is not None and clean_last_id != fallback_seq
                init_evt = {
                    "type": "resync" if is_fallback_resync else "connected",
                    "app": "citilap-bridge",
                    "seq": fallback_seq,
                    "cursor": 0,
                    "latest_cursor": 0,
                    "resync_required": is_fallback_resync,
                    "conv_id": "",
                    "source": "desk_sse_init",
                    "imported": 0,
                }
                yield f"id: 0\ndata: {json.dumps(init_evt, ensure_ascii=False)}\n\n"

            if clean_once:
                return
            # Events already committed before subscription have no future bus
            # hint. Drain the rest of the replay before waiting for a heartbeat.
            catch_up = bool(replay_meta.get("has_more"))
            while True:
                if catch_up:
                    catch_up = False
                    evt = None
                else:
                    try:
                        async with asyncio.timeout(15):
                            evt = await q.receive()
                    except TimeoutError:
                        evt = None
                # Bus delivery can be reordered, coalesced or dropped. Only the durable
                # log can advance the client cursor. Heartbeats recover a lost final hint.
                hint = evt.get("cursor") if evt is not None else None
                if stream_bind is not None and (evt is None or (type(hint) is int and hint > max_seen_cursor)):
                    while True:
                        page = await asyncio.to_thread(_read_live_page, max_seen_cursor)
                        if page["resync_required"]:
                            latest = page["latest_cursor"]
                            reset = {
                                "type": "resync", "resync_required": True,
                                "resync_reason": page["resync_reason"], "latest_cursor": latest,
                                "cursor": latest,
                            }
                            yield f"data: {json.dumps(reset)}\n\n"
                            return
                        for row in page["events"]:
                            check_db = None
                            safe_row = row
                            stop = None
                            try:
                                if live_principal is not None and not live_principal.is_master_token:
                                    fresh, changed, check_db = _recheck_stream_principal(live_principal)
                                    stop = _stream_stop_frame(fresh, changed, max_seen_cursor)
                                if live_principal is not None and not stop:
                                    safe_row = filter_and_sanitize_sync_event_for_principal(
                                        check_db, row, live_principal,
                                    )
                            finally:
                                if check_db is not None:
                                    check_db.close()
                            if stop:
                                yield stop
                                return
                            max_seen_cursor = int(row["cursor"])
                            if safe_row is not None:
                                yield _sync_frame(safe_row)
                        if not page["has_more"] or not page["events"]:
                            break
                check_db = None
                stop = None
                try:
                    if live_principal is not None and not live_principal.is_master_token:
                        fresh, changed, check_db = _recheck_stream_principal(live_principal)
                        stop = _stream_stop_frame(fresh, changed, max_seen_cursor)
                    if live_principal is not None and not stop and evt is not None and evt.get("cursor") is None:
                        evt = filter_and_sanitize_sync_event_for_principal(check_db, evt, live_principal)
                finally:
                    if check_db is not None:
                        check_db.close()
                if stop:
                    yield stop
                    return
                if evt is None:
                    yield ": keepalive\n\n"
                elif evt.get("cursor") is None and evt.get("source") != "desk_auth_change":
                    # A process-local sequence is never a durable Last-Event-ID.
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


# --- Phase 2 & Phase 3: Per-Sale RBAC, Live Presence, Typing Yield, Smart Routing & Team KPI ---


@router.get("/me")
def desk_me_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read),
) -> dict[str, Any]:
    return {"ok": True, "user": principal.to_public_dict()}


@router.post("/me/availability")
def desk_set_my_availability_endpoint(
    payload: DeskAvailabilityRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if principal.is_master_token:
        return {"ok": True, "user": principal.to_public_dict()}
    updated = set_user_availability(db, principal.user_id, payload.status)
    if updated is None:
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND")
    if updated.availability_status == "ONLINE":
        escalate_overdue_waiting_conversations(db)
    return {"ok": True, "user": serialize_desk_user(updated)}


@router.get("/admin/users")
def desk_admin_list_users_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    users = db.execute(select(DeskUser).order_by(DeskUser.username.asc())).scalars().all()
    all_sessions = (
        db.execute(select(DeskSession).order_by(DeskSession.created_at.desc())).scalars().all()
    )
    all_policies = db.execute(select(DeskUserPolicy)).scalars().all()
    policy_by_user = {p.user_id: p for p in all_policies}
    sess_by_user: dict[str, list[DeskSession]] = {}
    for s in all_sessions:
        sess_by_user.setdefault(s.user_id, []).append(s)
    unrestricted = is_unrestricted_owner(principal)
    actor_allowed = set(principal.allowed_account_ids)
    visible_users: list[DeskUser] = []
    for u in users:
        if unrestricted:
            visible_users.append(u)
            continue
        if (u.role or "").strip().upper() == "OWNER":
            continue
        if principal.account_scope_restricted:
            t_allowed, t_restricted, _, _ = resolve_user_effective_grants(u, policy_by_user.get(u.id))
            if not t_restricted or not set(t_allowed).issubset(actor_allowed):
                continue
        visible_users.append(u)
    return {
        "ok": True,
        "users": [
            serialize_desk_user(u, sessions=sess_by_user.get(u.id, []), policy=policy_by_user.get(u.id))
            for u in visible_users
        ],
    }


@router.post("/admin/users")
def desk_admin_create_user_endpoint(
    payload: DeskAdminCreateUserRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_can_manage_desk_target(
        principal,
        target_role=payload.role,
        requested_allowed_accounts=payload.allowed_account_ids,
        requested_explicit_scope=payload.explicit_account_scope,
        requested_permissions=payload.permissions,
    )
    try:
        user, sess, raw_token = create_desk_user(
            db,
            username=payload.username,
            display_name=payload.display_name,
            role=payload.role,
            persona_id=payload.persona_id,
            allowed_account_ids=payload.allowed_account_ids,
            permissions=payload.permissions,
            explicit_account_scope=payload.explicit_account_scope,
            issue_initial_token=True,
            device_label=payload.device_label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    policy = db.get(DeskUserPolicy, user.id)
    return {
        "ok": True,
        "user": serialize_desk_user(user, sessions=[sess] if sess else [], policy=policy),
        "session_id": sess.id if sess else None,
        "token": raw_token,
    }


@router.patch("/admin/users/{user_id}/policy")
def desk_admin_update_user_policy_endpoint(
    user_id: str,
    payload: DeskAdminUpdatePolicyRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    target_user = db.get(DeskUser, user_id)
    if target_user is None:
        if not is_unrestricted_owner(principal):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")
    target_policy = db.get(DeskUserPolicy, target_user.id)
    ensure_can_manage_desk_target(
        principal,
        target_user=target_user,
        target_policy=target_policy,
        target_role=payload.role,
        requested_allowed_accounts=payload.allowed_account_ids,
        requested_explicit_scope=payload.explicit_account_scope,
        requested_permissions=payload.permissions,
        is_self_policy_mutation=(target_user.id == principal.user_id),
    )
    try:
        user, policy = update_desk_user_policy(
            db,
            user_id,
            allowed_account_ids=payload.allowed_account_ids,
            explicit_account_scope=payload.explicit_account_scope,
            permissions=payload.permissions,
            role=payload.role,
            is_active=payload.is_active,
        )
    except ValueError as exc:
        detail = str(exc)
        status = 404 if "Không tìm thấy" in detail else 422
        raise HTTPException(status_code=status, detail=detail) from exc
    sessions = (
        db.execute(select(DeskSession).where(DeskSession.user_id == user.id).order_by(DeskSession.created_at.desc()))
        .scalars()
        .all()
    )
    return {
        "ok": True,
        "user": serialize_desk_user(user, sessions=list(sessions), policy=policy),
    }


@router.post("/admin/users/{user_id}/tokens")
def desk_admin_issue_token_endpoint(
    user_id: str,
    payload: DeskAdminIssueTokenRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    target_user = db.get(DeskUser, user_id)
    if target_user is None:
        if not is_unrestricted_owner(principal):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")
    ensure_can_manage_desk_target(
        principal,
        target_user=target_user,
        target_policy=db.get(DeskUserPolicy, target_user.id),
    )
    try:
        sess, raw_token = issue_desk_session_token(
            db, user_id=user_id, device_label=payload.device_label
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "session_id": sess.id, "token": raw_token}


@router.post("/admin/sessions/{session_id}/revoke")
def desk_admin_revoke_session_endpoint(
    session_id: str,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    target_sess = db.get(DeskSession, session_id)
    if target_sess is None:
        if not is_unrestricted_owner(principal):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")
    target_user = db.get(DeskUser, target_sess.user_id)
    ensure_can_manage_desk_target(
        principal,
        target_user=target_user,
        target_policy=db.get(DeskUserPolicy, target_user.id) if target_user else None,
    )
    sess = revoke_desk_session(db, session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="SESSION_NOT_FOUND")
    return {"ok": True, "session_id": sess.id, "revoked": True}


@router.post("/admin/users/{user_id}/revoke-all")
def desk_admin_revoke_all_endpoint(
    user_id: str,
    payload: DeskAdminRevokeAllRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    target_user = db.get(DeskUser, user_id)
    if target_user is None:
        if not is_unrestricted_owner(principal):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng.")
    ensure_can_manage_desk_target(
        principal,
        target_user=target_user,
        target_policy=db.get(DeskUserPolicy, target_user.id),
    )
    try:
        count = revoke_all_user_sessions(
            db, user_id, deactivate_user=payload.deactivate_user
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "ok": True,
        "user_id": user_id,
        "revoked_count": count,
        "deactivated": bool(payload.deactivate_user),
    }


@router.post("/threads/{conversation_id}/presence")
def desk_thread_presence_endpoint(
    conversation_id: str,
    payload: DeskPresenceRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import record_human_yield_window

    ensure_principal_permission(principal, "view")
    if payload.state == "typing":
        ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id)

    active = set_conversation_presence(
        conv.id,
        user_id=principal.user_id,
        display_name=principal.display_name,
        state=payload.state,
        client_id=principal.session_id or "",
    )
    ai_yield_triggered = False
    if payload.state == "typing":
        record_human_yield_window(db, conv.id, minutes=2, commit=True)
        bump_ai_cancel_token(conv.id)
        ai_yield_triggered = True

    publish_inbox_event(
        conv_id=conv.id,
        source="desk_presence",
        event_type="presence.updated",
        imported=0,
        sync_event={
            "event_type": "presence.updated",
            "conversation_id": conv.id,
            "account_id": conv.account_id,
            "data": {"conversation_id": conv.id, "active_presence": active},
        },
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        "active_presence": active,
        "ai_yield_triggered": ai_yield_triggered,
    }


@router.post("/threads/{conversation_id}/claim")
def desk_claim_thread_endpoint(
    conversation_id: str,
    payload: DeskClaimRequest | None = None,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "assign")
    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    expected_v = payload.expected_handoff_version if payload is not None else None
    try:
        assignment = claim_conversation_for_principal(
            db,
            conv,
            principal,
            expected_handoff_version=expected_v,
        )
    except TakeoverConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "ok": True,
        "conversation_id": conv.id,
        "handoff_state": conv.handoff_state,
        "handoff_version": conv.handoff_version,
        "assignment": serialize_assignment(assignment),
    }


@router.post("/threads/bulk-assign")
def desk_bulk_assign_threads_endpoint(
    payload: DeskBulkAssignRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Permission-checked multi-select assignment with per-row optimistic concurrency (never sends customer messages)."""
    ensure_principal_permission(principal, "assign")
    try:
        result = bulk_assign_conversations(
            db,
            actor=principal,
            items=[
                {
                    "conversation_id": item.conversation_id,
                    "expected_handoff_version": item.expected_handoff_version,
                }
                for item in payload.items
            ],
            target_user_id=payload.target_user_id,
            confirmed=payload.confirmed,
        )
    except ValueError as exc:
        code = str(exc)
        if code == "CONFIRMATION_REQUIRED":
            raise HTTPException(
                status_code=400,
                detail="Cần xác nhận trước khi giao hàng loạt hội thoại.",
            ) from exc
        raise HTTPException(status_code=400, detail="Danh sách hội thoại giao hàng loạt không hợp lệ.") from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail="Không đủ quyền giao hội thoại cho người nhận này.",
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy tài khoản Sale được chọn hoặc tài khoản đã bị vô hiệu hóa.",
        ) from exc
    return {
        **result,
        "sync_cursor": get_latest_sync_cursor(db),
    }


@router.get("/saved-views")
def desk_list_saved_views_endpoint(
    request: Request,
    server_origin: str = Query(default="", max_length=255),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "view")
    norm_origin = normalize_server_origin(server_origin or str(request.base_url))
    return {
        "ok": True,
        "user_id": principal.user_id,
        "server_origin": norm_origin,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=norm_origin, principal=principal),
    }


@router.post("/saved-views")
def desk_create_saved_view_endpoint(
    request: Request,
    payload: DeskSavedViewCreateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "view")
    norm_origin = normalize_server_origin(payload.server_origin or str(request.base_url))
    try:
        view = create_saved_view(
            db,
            user_id=principal.user_id,
            server_origin=norm_origin,
            name=payload.name,
            filters=payload.filters,
            principal=principal,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "view": view,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=norm_origin, principal=principal),
    }


@router.delete("/saved-views/{view_id}")
def desk_delete_saved_view_endpoint(
    request: Request,
    view_id: str,
    server_origin: str = Query(default="", max_length=255),
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "view")
    norm_origin = normalize_server_origin(server_origin or str(request.base_url))
    deleted = delete_saved_view(
        db,
        user_id=principal.user_id,
        server_origin=norm_origin,
        view_id=view_id,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ lọc đã lưu.")
    return {
        "ok": True,
        "deleted_id": view_id,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=norm_origin, principal=principal),
    }


@router.delete("/saved-views")
def desk_clear_saved_views_endpoint(
    request: Request,
    server_origin: str = Query(default="", max_length=255),
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ensure_principal_permission(principal, "view")
    norm_origin = normalize_server_origin(server_origin or str(request.base_url))
    cleared = clear_saved_views_for_user(
        db,
        user_id=principal.user_id,
        server_origin=norm_origin,
    )
    return {"ok": True, "cleared": cleared, "views": []}


def _sales_report_scope(
    principal: DeskPrincipal, account_id: str, created_from: datetime | None, created_before: datetime | None,
) -> tuple[tuple[str, ...] | None, datetime | None, datetime | None]:
    allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    if account_id.strip():
        ensure_principal_account_access(principal, account_id.strip())
        allowed = (account_id.strip(),)
    if any(t is not None and t.utcoffset() is None for t in (created_from, created_before)):
        raise HTTPException(status_code=422, detail="Mốc thời gian phải kèm múi giờ.")
    if created_from and created_before and created_from >= created_before:
        raise HTTPException(status_code=422, detail="Mốc kết thúc phải sau mốc bắt đầu.")
    return (
        allowed,
        created_from.astimezone(UTC) if created_from else None,
        created_before.astimezone(UTC) if created_before else None,
    )


@router.get("/export/threads")
def desk_export_threads_endpoint(
    account_id: str = "",
    before_id: str = "",
    created_from: datetime | None = None,
    created_before: datetime | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Export scoped conversation summaries; requires explicit `export` permission."""
    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "export")
    scope = _sales_report_scope(principal, account_id, created_from, created_before)
    can_view_phone = principal.has_permission("view_phone")
    stmt = select(Conversation).where(*sales_conversation_filters(*scope)).order_by(
        Conversation.created_at.desc(), Conversation.id.desc(),
    )
    if before_id.strip():
        anchor = db.scalar(stmt.where(Conversation.id == before_id.strip()))
        if anchor is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy mốc xuất dữ liệu.")
        stmt = stmt.where(or_(
            Conversation.created_at < anchor.created_at,
            and_(Conversation.created_at == anchor.created_at, Conversation.id < anchor.id),
        ))
    page = db.scalars(stmt.limit(limit + 1)).all()
    convs = page[:limit]
    rows = [
        {
            "id": c.id,
            "account_id": c.account_id,
            "channel_type": c.channel_type,
            "customer_name": (
                mask_phone_numbers(c.customer_name or "") if not can_view_phone else (c.customer_name or "")
            ),
            "handoff_state": c.handoff_state,
            "lead_outcome": c.lead_outcome or "",
            "order_code": (c.order_code or "") if can_view_phone else mask_phone_numbers(c.order_code or ""),
        }
        for c in convs
    ]
    return {"ok": True, "count": len(rows), "rows": rows,
            "next_before_id": convs[-1].id if len(page) > limit else None}


@router.post("/routing/escalate-now")
def desk_routing_escalate_now_endpoint(
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    rotated = escalate_overdue_waiting_conversations(db, allowed_account_ids=allowed)
    return {"ok": True, "rotated_count": len(rotated), "conversation_ids": rotated}


@router.get("/kpi/team")
def desk_team_kpi_endpoint(
    account_id: str = "",
    created_from: datetime | None = None,
    created_before: datetime | None = None,
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_desk_owner_or_admin(principal)
    ensure_principal_permission(principal, "view")
    allowed, start, end = _sales_report_scope(principal, account_id, created_from, created_before)
    report = compute_team_kpi_report(db, allowed_account_ids=allowed, created_from=start, created_before=end)
    if not principal.has_permission("view_phone"):
        for sale in report["sales"]:
            sale["display_name"] = mask_phone_numbers(sale["display_name"])
    return report


def _resolve_unique_zalo_conn_for_relay(
    db: Session,
    uin_raw: str,
    principal: DeskPrincipal,
) -> tuple[str, ExternalConnection, Account]:
    _require_host_role(principal)
    ensure_principal_permission(principal, "send")
    uin = uin_raw.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uin):
        raise HTTPException(status_code=422, detail="Zalo UIN không hợp lệ.")
    ensure_principal_account_access(principal, f"acc_zalo_{uin}")
    matches = (
        db.query(ExternalConnection)
        .filter_by(connector_type="zalo_ctdozlite", external_id=uin, enabled=True)
        .limit(2)
        .all()
    )
    if not matches:
        raise HTTPException(404, "Không tìm thấy kết nối ctdozlite đang bật cho tài khoản này.")
    if len(matches) != 1 or not matches[0].account_id:
        raise HTTPException(409, "Chưa xác định duy nhất tài khoản nhận tin Zalo.")
    conn = matches[0]
    ensure_principal_account_access(principal, conn.account_id)
    acc = db.get(Account, conn.account_id, populate_existing=True)
    if acc is None:
        raise HTTPException(404, "Không tìm thấy tài khoản Zalo liên kết.")
    return uin, conn, acc


def _relay_task_has_payload(task: Task) -> bool:
    try:
        parsed = json.loads(task.payload_json or "{}")
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    if str(parsed.get("text") or "").strip():
        return True
    media_ids = parsed.get("desk_media_ids")
    return isinstance(media_ids, list) and any(str(x).strip() for x in media_ids)


def _relay_task_matches_connection(
    db: Session, task: Task, conn: ExternalConnection, account_id: str,
) -> bool:
    if task.account_id != account_id or task.type not in (TaskType.MESSENGER_SEND.value, TaskType.ZALO_REACTION.value):
        return False
    try:
        parsed = json.loads(task.payload_json or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    conv = db.get(Conversation, task.conversation_id) if task.conversation_id else None
    if conv is None or conv.account_id != account_id or conv.channel_type != ChannelType.ZALO.value:
        return False
    if task.type == TaskType.ZALO_REACTION.value:
        parsed = parsed.get("target")
        if not isinstance(parsed, dict) or parsed.get("uin") != conn.external_id or not parsed.get("external_thread_id"):
            return False
    target = str(parsed.get("external_thread_id") or conv.external_thread_id or "").strip()
    parts = target.split(":", 2)
    return bool(
        conv.external_thread_id == target
        and len(parts) == 3 and parts[0] == "zalo" and parts[1] == conn.id and parts[2].strip()
    )


@router.post("/zalo/outbound-lease")
def desk_zalo_outbound_lease_endpoint(
    payload: DeskZaloRelayLeaseRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Lease a pending outbound Zalo message for remote CitiLap Desk relay under AccountLock fencing."""
    uin, _conn, acc = _resolve_unique_zalo_conn_for_relay(db, payload.uin, principal)
    # The Bridge worker owns non-relay accounts. A relay request must never
    # seize its queue simply because it knows a valid UIN.
    if ctdozlite._safe_meta_dict(_conn.meta_json).get("relay_mode") is not True:
        return {"ok": True, "leased": None, "reason": "RELAY_DISABLED"}
    account_connections = db.query(ExternalConnection.id).filter_by(
        connector_type="zalo_ctdozlite", account_id=acc.id, enabled=True,
    ).limit(2).all()
    if acc.id != f"acc_zalo_{uin}" or len(account_connections) != 1:
        return {"ok": True, "leased": None, "reason": "RELAY_ACCOUNT_AMBIGUOUS"}
    from app.connectors.zalo_ownership import classify_zalo_session_owner

    ownership = classify_zalo_session_owner(db, _conn)
    if not ownership.allows_relay_lease or ownership.uin != uin or ownership.account_id != acc.id:
        block_reason = (
            ownership.reason
            if ownership.reason and ownership.reason != "OK"
            else "RELAY_OWNERSHIP_BLOCKED"
        )
        return {"ok": True, "leased": None, "reason": block_reason}
    if is_stop_all_enabled(db):
        return {"ok": True, "leased": None, "reason": "STOP_ALL"}
    if acc.status != AccountStatus.ACTIVE.value or acc.stop_flag:
        return {"ok": True, "leased": None, "reason": "ACCOUNT_PAUSED"}

    types = [TaskType.MESSENGER_SEND.value]
    if payload.reaction_v1:
        zalo_reactions.observe_relay(db, _conn)
        types.append(TaskType.ZALO_REACTION.value)
    acc_id = acc.id
    # One fresh owner per lease prevents same-device concurrent polling from
    # renewing an active dispatch's fence and issuing another task.
    worker_id = relay_worker_prefix(principal.user_id, principal.session_id, uin) + uuid.uuid4().hex
    acc_lock = acquire_account_lock(
        db,
        acc_id,
        worker_id,
        ttl_seconds=payload.lease_seconds,
        # A remote connection cannot prove the prior process has stopped.
        # Refuse replacement without a verified fence/reconciliation.
        fence_callback=None,
    )
    if acc_lock is None:
        return {"ok": True, "leased": None, "reason": "ACCOUNT_BUSY_OR_STOPPED"}

    def _relay_task_matches_conn(task: Task) -> bool:
        return (
            (task.type == TaskType.ZALO_REACTION.value or _relay_task_has_payload(task))
            and _relay_task_matches_connection(db, task, _conn, acc_id)
        )

    leased = lease_next_task(
        db,
        acc_id,
        worker_id,
        lease_seconds=payload.lease_seconds,
        allowed_types=types,
        can_lease=_relay_task_matches_conn,
        candidate_limit=32,
    )
    if leased is None:
        release_account_lock(
            db, acc_id, worker_id, acc_lock.lock_generation, fence_callback=lambda *_: True
        )
        return {"ok": True, "leased": None}

    auth_ok, auth_reason = authorize_dispatch(
        db,
        leased.task_id,
        worker_id,
        leased.lease_generation,
        acc_lock.lock_generation,
    )
    if not auth_ok:
        release_account_lock(
            db, acc_id, worker_id, acc_lock.lock_generation, fence_callback=lambda *_: True
        )
        return {"ok": True, "leased": None, "reason": auth_reason}

    task = db.get(Task, leased.task_id, populate_existing=True)
    if task is None:
        release_account_lock(
            db, acc_id, worker_id, acc_lock.lock_generation, fence_callback=lambda *_: True
        )
        return {"ok": True, "leased": None, "reason": "TASK_NOT_FOUND"}

    try:
        t_payload = json.loads(task.payload_json or "{}")
    except Exception:
        t_payload = {}
    if not isinstance(t_payload, dict):
        t_payload = {}

    conv = db.get(Conversation, task.conversation_id) if task.conversation_id else None
    ext_tid = str(t_payload.get("external_thread_id") or (conv.external_thread_id if conv else "") or "")
    parts = ext_tid.split(":", 2)
    raw_tid = parts[2] if len(parts) == 3 and parts[0] == "zalo" else ext_tid
    is_group = False
    if conv is not None:
        sem = db.get(ConversationContext, conv.id)
        is_group = bool(sem is not None and sem.peer_kind == "GROUP")

    reaction = None
    if task.type == TaskType.ZALO_REACTION.value:
        # Use the exact snapshot checked under the dispatch fence, never a subsequently rebound peer.
        target = t_payload["target"]
        raw_tid = target["external_thread_id"].split(":", 2)[2]
        is_group = target["is_group"]
        reaction = {**target["ids"], "icon": t_payload["icon"]}
        t_payload = {}

    raw_text = str(t_payload.get("text") or "")
    clean_text = re.sub(r"\n?\[Ảnh đính kèm:[^\]]*\]", "", raw_text).strip()
    attachments: list[dict[str, Any]] = []
    media_ids = t_payload.get("desk_media_ids")
    if media_ids and isinstance(t_payload.get("desk_caption"), str):
        clean_text = t_payload["desk_caption"].strip()
    if isinstance(media_ids, list):
        for raw_mid in media_ids:
            mid = str(raw_mid or "").strip()
            try:
                asset, _full_path = resolve_desk_media_asset(db, mid)
                attachments.append(build_attachment_descriptor(asset))
            except (ValueError, FileNotFoundError):
                # Nothing reached the Host. Never send just the caption or a partial album.
                try:
                    complete_task_dispatch(
                        db, task.id, TaskStatus.FAILED, error_message="RELAY_MEDIA_UNAVAILABLE",
                        worker_id=worker_id, task_lease_generation=leased.lease_generation,
                        account_lock_generation=acc_lock.lock_generation,
                    )
                finally:
                    release_account_lock(
                        db, acc_id, worker_id, acc_lock.lock_generation, fence_callback=lambda *_: True
                    )
                return {"ok": True, "leased": None, "reason": "RELAY_MEDIA_UNAVAILABLE"}

    try:
        command = RelayLeaseCommand(
            reaction=reaction,
            task_id=task.id,
            conversation_id=task.conversation_id or "",
            account_id=acc_id,
            uin=uin,
            raw_thread_id=raw_tid,
            is_group=is_group,
            text=clean_text,
            attachments=attachments,
            worker_id=worker_id,
            task_lease_generation=leased.lease_generation,
            account_lock_generation=acc_lock.lock_generation,
        )
    except ValidationError:
        # No command reached the connector. Record deterministic pre-send
        # failure rather than guessing a destination or sending partial data.
        complete_task_dispatch(
            db, task.id, TaskStatus.FAILED, error_message="RELAY_CONTRACT_INVALID",
            worker_id=worker_id, task_lease_generation=leased.lease_generation,
            account_lock_generation=acc_lock.lock_generation,
        )
        release_account_lock(
            db, acc_id, worker_id, acc_lock.lock_generation, fence_callback=lambda *_: True
        )
        return {"ok": True, "leased": None, "reason": "RELAY_CONTRACT_INVALID"}
    return {"ok": True, "leased": command.model_dump(exclude_none=True)}



@router.post("/zalo/outbound-complete")
def desk_zalo_outbound_complete_endpoint(
    payload: DeskZaloRelayCompleteRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Commit receipt or UNCERTAIN/FAILED outcome for a relayed Zalo task and release AccountLock."""
    uin, _conn, acc = _resolve_unique_zalo_conn_for_relay(db, payload.uin, principal)
    receipt = payload.external_msg_id.strip()
    if payload.outcome == "SUCCEEDED" and not receipt and not payload.reaction_ack:
        raise HTTPException(
            status_code=422,
            detail="Cần mã tin nhắn Zalo gốc khi xác nhận gửi thành công.",
        )

    task = db.get(Task, payload.task_id.strip(), populate_existing=True)
    prefix = relay_worker_prefix(principal.user_id, principal.session_id, uin)
    if (
        task is None
        or not _relay_task_matches_connection(db, task, _conn, acc.id)
        or not task.lease_owner
        or not task.lease_owner.startswith(prefix)
        or task.lease_generation != payload.task_lease_generation
    ):
        raise HTTPException(409, "RELAY_RECEIPT_MISMATCH")
    is_reaction = task.type == TaskType.ZALO_REACTION.value
    if payload.reaction_ack != (is_reaction and payload.outcome == "SUCCEEDED") or (is_reaction and receipt):
        raise HTTPException(409, "RELAY_RECEIPT_MISMATCH")
    worker_id = task.lease_owner
    try:
        done_task = complete_task_dispatch(
            db,
            task_id=payload.task_id.strip(),
            outcome=TaskStatus(payload.outcome),
            external_msg_id=receipt or None,
            error_message=payload.error_message.strip()[:240] or None,
            worker_id=worker_id,
            task_lease_generation=payload.task_lease_generation,
            account_lock_generation=payload.account_lock_generation,
        )
    except ValueError as exc:
        # Never release an in-flight lock on a rejected receipt.
        raise HTTPException(status_code=409, detail="RELAY_RECEIPT_MISMATCH") from exc
    release_account_lock(
        db,
        acc.id,
        worker_id,
        payload.account_lock_generation,
        fence_callback=lambda *_: True,
    )

    if is_reaction:
        mid = _parse_task_payload(done_task.payload_json)["mid"]
        record_desk_sync_event(
            db, event_type="reaction.updated", conversation_id=done_task.conversation_id, account_id=acc.id,
            entity_id=mid, source="desk_zalo_relay", payload={"message_id": mid, "refresh_required": True}, commit=True,
        )
        return {"ok": True, "task_id": done_task.id, "status": done_task.status}

    record_desk_sync_event(
        db,
        event_type="delivery.updated",
        conversation_id=done_task.conversation_id or "",
        account_id=acc.id,
        entity_id=done_task.id,
        source="desk_zalo_relay",
        payload={
            "task_id": done_task.id,
            "status": done_task.status,
            "external_msg_id": receipt or None,
        },
        commit=True,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "task_id": done_task.id,
        "status": done_task.status,
    }


class DeskAIPolicyUpdateRequest(BaseModel):
    account_id: str | None = Field(default=None, max_length=64)
    connection_id: str | None = Field(default=None, max_length=64)
    mode: str = Field(default="inherit", max_length=32)
    profile: str | None = Field(default=None, max_length=32)
    expected: str = Field(default="default", max_length=128)


@router.get("/ai-policy")
def desk_get_ai_policy_endpoint(
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return per-account & per-connector AI policies for authorized admins."""
    from app.autosale.inbox_control import panel

    ensure_principal_permission(principal, "admin")
    data = panel(db)
    rows_out: list[dict[str, Any]] = []
    for row in data["rows"]:
        acc = row["account"]
        if not principal.can_access_account(acc.id):
            continue
        eff = row["effective"]
        rows_out.append(
            {
                "account_id": acc.id,
                "account_name": acc.name,
                "channel_type": acc.channel_type,
                "messenger_mode": acc.messenger_mode,
                "mode": row["mode"],
                "profile": row["profile"],
                "expected": row["expected"],
                "effective": {
                    "mode": eff.mode,
                    "profile": eff.profile,
                    "allow_auto_send": eff.allow_auto_send,
                    "allow_draft": eff.allow_draft,
                    "block_reason": eff.block_reason,
                    "version": eff.version,
                },
                "connectors": row["connectors"],
            }
        )
    return {
        "ok": True,
        "stopped": data["stopped"],
        "modes": data["modes"],
        "profiles": data["profiles"],
        "rows": rows_out,
    }


@router.post("/ai-policy")
def desk_update_ai_policy_endpoint(
    payload: DeskAIPolicyUpdateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Authenticated, version-checked, audited update of account or connector AI policy."""
    from app.autosale.inbox_control import configure, configure_connector_policy, effective_ai_policy

    ensure_principal_permission(principal, "admin")
    conn_id = (payload.connection_id or "").strip()
    acc_id = (payload.account_id or "").strip()
    if bool(conn_id) == bool(acc_id):
        raise HTTPException(
            status_code=400,
            detail="Cần truyền đúng một trong hai trường account_id hoặc connection_id.",
        )

    if conn_id:
        conn = db.get(ExternalConnection, conn_id)
        if conn is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy kết nối kênh.")
        if conn.account_id:
            ensure_principal_account_access(principal, conn.account_id)
        try:
            out = configure_connector_policy(
                db,
                conn_id,
                mode=payload.mode,
                profile=payload.profile or "inherit",
                expected=payload.expected,
                actor=principal.user_id,
            )
            db.commit()
        except LookupError as exc:
            db.rollback()
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            db.rollback()
            msg = str(exc)
            code = 409 if "vừa thay đổi" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc
        eff = effective_ai_policy(db, conn.account_id, connection_id=conn_id) if conn.account_id else None
        return {
            "ok": True,
            **out,
            "effective": (
                {
                    "mode": eff.mode,
                    "profile": eff.profile,
                    "allow_auto_send": eff.allow_auto_send,
                    "allow_draft": eff.allow_draft,
                    "block_reason": eff.block_reason,
                    "version": eff.version,
                }
                if eff is not None
                else None
            ),
        }

    ensure_principal_account_access(principal, acc_id)
    try:
        changed = configure(
            db,
            acc_id,
            payload.mode,
            payload.expected,
            profile=payload.profile,
            actor=principal.user_id,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        msg = str(exc)
        if "Không tìm thấy" in msg:
            raise HTTPException(status_code=404, detail=msg) from exc
        code = 409 if "vừa thay đổi" in msg else 400
        raise HTTPException(status_code=code, detail=msg) from exc
    eff = effective_ai_policy(db, acc_id)
    return {
        "ok": True,
        "changed": changed,
        "account_id": acc_id,
        "mode": eff.mode,
        "profile": eff.profile,
        "version": eff.version,
        "effective": {
            "mode": eff.mode,
            "profile": eff.profile,
            "allow_auto_send": eff.allow_auto_send,
            "allow_draft": eff.allow_draft,
            "block_reason": eff.block_reason,
            "version": eff.version,
        },
    }


# ==================== Phase 15: In-Context Sales Tools (Catalog, Order Drafts, Warranty & Appointments) ====================


@router.post("/sales/compare")
def desk_sales_compare_endpoint(
    payload: DeskSalesCompareRequest,
    principal: DeskPrincipal = Depends(require_desk_read),
) -> dict[str, Any]:
    """Compare two CON_HANG SKUs strictly from CatalogAdapter with price revalidation."""
    from app.autosale.sales_tools import SalesToolError, compute_verified_comparison

    ensure_principal_permission(principal, "view")
    try:
        return compute_verified_comparison(
            catalog_adapter,
            sku_a=payload.sku_a,
            sku_b=payload.sku_b,
            expected_price_a_vnd=payload.expected_price_a_vnd,
            expected_price_b_vnd=payload.expected_price_b_vnd,
        )
    except SalesToolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc


@router.post("/sales/installment")
def desk_sales_installment_endpoint(
    payload: DeskSalesInstallmentRequest,
    principal: DeskPrincipal = Depends(require_desk_read),
) -> dict[str, Any]:
    """Deterministic Python installment calculation strictly from CatalogAdapter."""
    from app.autosale.sales_tools import SalesToolError, compute_verified_installment

    ensure_principal_permission(principal, "view")
    try:
        return compute_verified_installment(
            catalog_adapter,
            sku=payload.sku,
            down_payment_pct=payload.down_payment_pct,
            terms=tuple(payload.terms),
            expected_price_vnd=payload.expected_price_vnd,
            expected_item_version=payload.expected_item_version,
        )
    except SalesToolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc


@router.get("/threads/{conversation_id}/sales-context")
def desk_thread_sales_context_endpoint(
    conversation_id: str,
    response: Response,
    principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Authorized in-context order drafts, verified warranty info, and internal appointments."""
    from app.autosale.sales_tools import get_authorized_sales_context

    response.headers["Cache-Control"] = "no-store, private"
    ensure_principal_permission(principal, "view")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    ctx = get_authorized_sales_context(
        db,
        conv=conv,
        principal=principal,
        catalog_adapter=catalog_adapter,
    )
    return {"ok": True, **ctx}


@router.post("/threads/{conversation_id}/order-drafts")
def desk_create_order_draft_endpoint(
    conversation_id: str,
    payload: DeskOrderDraftCreateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a local editable order draft tied to an authorized conversation and revalidated SKU."""
    from app.autosale.sales_tools import SalesToolError, create_sales_order_draft

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        draft = create_sales_order_draft(
            db,
            conv=conv,
            principal=principal,
            catalog_adapter=catalog_adapter,
            idempotency_key=payload.idempotency_key,
            sku=payload.sku,
            quantity=payload.quantity,
            deposit_vnd=payload.deposit_vnd,
            payment_method=payload.payment_method,
            installment_down_payment_pct=payload.installment_down_payment_pct,
            installment_months=payload.installment_months,
            delivery_mode=payload.delivery_mode,
            delivery_address=payload.delivery_address,
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
            note=payload.note,
            expected_price_vnd=payload.expected_price_vnd,
            expected_item_version=payload.expected_item_version,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


@router.patch("/threads/{conversation_id}/order-drafts/{draft_id}")
def desk_update_order_draft_endpoint(
    conversation_id: str,
    draft_id: str,
    payload: DeskOrderDraftUpdateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Edit an unconfirmed local order draft with optimistic version lock & catalog revalidation."""
    from app.autosale.sales_tools import SalesToolError, update_sales_order_draft

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        draft = update_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            catalog_adapter=catalog_adapter,
            expected_version=payload.expected_version,
            sku=payload.sku,
            quantity=payload.quantity,
            deposit_vnd=payload.deposit_vnd,
            payment_method=payload.payment_method,
            installment_down_payment_pct=payload.installment_down_payment_pct,
            installment_months=payload.installment_months,
            delivery_mode=payload.delivery_mode,
            delivery_address=payload.delivery_address,
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
            note=payload.note,
            accept_updated_quote=payload.accept_updated_quote,
            expected_price_vnd=payload.expected_price_vnd,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


@router.post("/threads/{conversation_id}/order-drafts/{draft_id}/confirm")
def desk_confirm_order_draft_endpoint(
    conversation_id: str,
    draft_id: str,
    payload: DeskOrderDraftConfirmRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Explicitly confirm a local order draft (idempotent, live catalog revalidated, local-only)."""
    from app.autosale.sales_tools import SalesToolError, confirm_sales_order_draft

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        draft, replayed = confirm_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            catalog_adapter=catalog_adapter,
            confirm_explicit=payload.confirm_explicit,
            idempotency_key=payload.idempotency_key,
            expected_version=payload.expected_version,
            expected_price_vnd=payload.expected_price_vnd,
            expected_item_version=payload.expected_item_version,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "draft": draft}


@router.post("/threads/{conversation_id}/order-drafts/{draft_id}/cancel")
def desk_cancel_order_draft_endpoint(
    conversation_id: str,
    draft_id: str,
    payload: DeskOrderDraftCancelRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cancel a local order draft with optimistic version check."""
    from app.autosale.sales_tools import SalesToolError, cancel_sales_order_draft

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        draft = cancel_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            expected_version=payload.expected_version,
            reason=payload.reason,
            expected_account_id=payload.expected_account_id,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


class DeskSerialReservationCreateRequest(BaseModel):
    serial_no: str = Field(..., min_length=3, max_length=64)
    sku: str = Field(..., min_length=1, max_length=64)
    order_draft_id: str | None = Field(default=None, max_length=64)
    ttl_minutes: int = Field(default=30, ge=5, le=1440)
    note: str = Field(default="", max_length=500)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = None


class DeskSerialReservationReleaseRequest(BaseModel):
    reason: str = Field(default="MANUAL_RELEASE", max_length=240)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = None


@router.post("/threads/{conversation_id}/serial-reservations")
def desk_reserve_serial_endpoint(
    conversation_id: str,
    payload: DeskSerialReservationCreateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Soft-reserve a laptop serial with TTL exclusivity (P1.1)."""
    from app.autosale.sales_tools import SalesToolError, reserve_serial_for_conversation

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        res = reserve_serial_for_conversation(
            db,
            conv=conv,
            principal=principal,
            catalog_adapter=catalog_adapter,
            serial_no=payload.serial_no,
            sku=payload.sku,
            order_draft_id=payload.order_draft_id,
            ttl_minutes=payload.ttl_minutes,
            note=payload.note,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "reservation": res}


@router.post("/threads/{conversation_id}/serial-reservations/{reservation_id}/release")
def desk_release_serial_endpoint(
    conversation_id: str,
    reservation_id: str,
    payload: DeskSerialReservationReleaseRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Release an active serial soft reservation (P1.1)."""
    from app.autosale.sales_tools import SalesToolError, release_serial_reservation

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        res = release_serial_reservation(
            db,
            conv=conv,
            reservation_id=reservation_id,
            principal=principal,
            reason=payload.reason,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "reservation": res}


class DeskShipmentCreateRequest(BaseModel):
    order_draft_id: str = Field(..., min_length=1, max_length=64)
    carrier: str = Field(default="GHTK", max_length=32)
    tracking_code: str = Field(default="", max_length=96)
    shipping_fee_vnd: int = Field(default=0, ge=0)
    note: str = Field(default="", max_length=1000)
    idempotency_key: str = Field(default="", max_length=128)
    expected_account_id: str | None = Field(default=None, max_length=64)
    expected_assignment_version: int | None = None


@router.post("/threads/{conversation_id}/shipments")
def desk_create_shipment_endpoint(
    conversation_id: str,
    payload: DeskShipmentCreateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a local shipment with deterministic COD = declared - CONFIRMED deposits (P1.3)."""
    from app.autosale.sales_tools import SalesToolError, create_sales_shipment

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        shipment, replayed = create_sales_shipment(
            db,
            conv=conv,
            principal=principal,
            order_draft_id=payload.order_draft_id,
            carrier=payload.carrier,
            tracking_code=payload.tracking_code,
            shipping_fee_vnd=payload.shipping_fee_vnd,
            note=payload.note,
            idempotency_key=payload.idempotency_key,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "shipment": shipment}


@router.post("/threads/{conversation_id}/appointments")
def desk_create_appointment_endpoint(
    conversation_id: str,
    payload: DeskAppointmentCreateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Schedule an internal showroom/warranty appointment tied to an authorized thread."""
    from app.autosale.sales_tools import SalesToolError, create_internal_appointment

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        appt = create_internal_appointment(
            db,
            conv=conv,
            principal=principal,
            scheduled_at=payload.scheduled_at,
            location=payload.location,
            purpose=payload.purpose,
            sku=payload.sku,
            note=payload.note,
            expected_account_id=payload.expected_account_id,
            expected_assignment_version=payload.expected_assignment_version,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "appointment": appt}


@router.patch("/threads/{conversation_id}/appointments/{appointment_id}")
def desk_update_appointment_endpoint(
    conversation_id: str,
    appointment_id: str,
    payload: DeskAppointmentUpdateRequest,
    principal: DeskPrincipal = Depends(require_desk_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update status/time/location of an internal appointment with optimistic concurrency."""
    from app.autosale.sales_tools import SalesToolError, update_internal_appointment

    ensure_principal_permission(principal, "send")
    conv = _get_authorized_conversation(db, principal, conversation_id, populate_existing=True)
    try:
        appt = update_internal_appointment(
            db,
            conv=conv,
            appointment_id=appointment_id,
            principal=principal,
            expected_version=payload.expected_version,
            status=payload.status,
            scheduled_at=payload.scheduled_at,
            location=payload.location,
            note=payload.note,
            expected_account_id=payload.expected_account_id,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "appointment": appt}
