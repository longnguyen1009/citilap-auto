"""Two-way Sync, Webhook Router, Echo Protection & Bounded Backfill (05-data-and-contracts.md §3)."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.desk_collab import DeskPrincipal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import (
    Account,
    AuditLog,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)


class InboxType(StrEnum):
    FANPAGE_NATIVE = "FANPAGE_NATIVE"
    META_API_CHANNEL = "META_API_CHANNEL"
    PERSONAL_API_CHANNEL = "PERSONAL_API_CHANNEL"
    PANCAKE_API_CHANNEL = "PANCAKE_API_CHANNEL"
    WEBSITE_WIDGET = "WEBSITE_WIDGET"
    ZALO_API_CHANNEL = "ZALO_API_CHANNEL"
    TIKTOK_API_CHANNEL = "TIKTOK_API_CHANNEL"


_INBOX_TO_CHANNEL_TYPE: dict[str, str] = {
    InboxType.FANPAGE_NATIVE.value: ChannelType.FANPAGE.value,
    InboxType.META_API_CHANNEL.value: ChannelType.FANPAGE.value,
    InboxType.PANCAKE_API_CHANNEL.value: ChannelType.FANPAGE.value,
    InboxType.WEBSITE_WIDGET.value: ChannelType.WEBSITE.value,
    InboxType.ZALO_API_CHANNEL.value: ChannelType.ZALO.value,
    InboxType.TIKTOK_API_CHANNEL.value: ChannelType.TIKTOK.value,
    InboxType.PERSONAL_API_CHANNEL.value: ChannelType.PERSONAL.value,
}

_NATIVE_DELIVERY_INBOXES: frozenset[str] = frozenset({
    InboxType.FANPAGE_NATIVE.value,
    InboxType.WEBSITE_WIDGET.value,
})

_BRIDGED_OUTGOING_INBOXES: frozenset[str] = frozenset({
    InboxType.META_API_CHANNEL.value,
    InboxType.PERSONAL_API_CHANNEL.value,
    InboxType.PANCAKE_API_CHANNEL.value,
    InboxType.ZALO_API_CHANNEL.value,
    InboxType.TIKTOK_API_CHANNEL.value,
})


def resolve_conversation_inbox_type(conv: Conversation) -> str:
    """Route by provider thread and channel. An account name is not routing evidence."""
    ext = conv.external_thread_id or ""
    if conv.channel_type == ChannelType.FANPAGE.value:
        if ext.startswith("pancake:"):
            return InboxType.PANCAKE_API_CHANNEL.value
        if ext.startswith(("meta_msg:", "meta_cmt:", "meta:")):
            return InboxType.META_API_CHANNEL.value
        return InboxType.FANPAGE_NATIVE.value
    return {
        ChannelType.PERSONAL.value: InboxType.PERSONAL_API_CHANNEL.value,
        ChannelType.ZALO.value: InboxType.ZALO_API_CHANNEL.value,
        ChannelType.WEBSITE.value: InboxType.WEBSITE_WIDGET.value,
        ChannelType.TIKTOK.value: InboxType.TIKTOK_API_CHANNEL.value,
    }.get(conv.channel_type, "")


def _default_handoff_state_for_account(acc: Account | None) -> str:
    """Resolve initial Conversation handoff_state from Account.messenger_mode."""
    if acc is not None:
        if acc.messenger_mode == MessengerMode.AI_AUTO.value:
            return HandoffState.AI_AUTO.value
        if acc.messenger_mode == MessengerMode.AI_DRAFT.value:
            return HandoffState.AI_DRAFT.value
    return HandoffState.HUMAN_ACTIVE.value


@dataclass
class WebhookRouteOutcome:
    action: str  # INGESTED_INBOUND | IGNORED_ECHO | IGNORED_PRIVATE | IGNORED_PERSONAL_INCOMING | DUPLICATE_IGNORED | HUMAN_TAKEOVER | HUMAN_DISPATCH_QUEUED
    conversation_id: str | None = None
    message_id: str | None = None
    created_task_id: str | None = None
    handoff_state: str | None = None
    handoff_version: int | None = None
    context_version: int | None = None


def handle_chatwoot_message_webhook(
    session: Session,
    *,
    inbox_type: str,
    account_id: str,
    external_thread_id: str,
    external_msg_id: str,
    message_type: str,  # "incoming" | "outgoing"
    private: bool,
    source_id: str | None,
    content_text: str,
    chatwoot_conversation_id: int | None = None,
    chatwoot_message_id: int | None = None,
    customer_name: str | None = None,
    create_ai_task_if_auto: bool = True,
    learn_customer_id: str | None = None,
    edit_reason: str = "",
    zalo_reply_to: str = "",
    idempotency_key: str | None = None,
    request_digest: str = "",
    catalog_snapshot: dict | None = None,
    policy_version: str | None = None,
    desk_media_ids: list[str] | None = None,
    desk_reply_id: str = "",
    desk_caption: str = "",
    staff_sender: DeskPrincipal | None = None,
    approved_ai_draft: bool = False,
) -> WebhookRouteOutcome:
    """
    05-data-and-contracts.md §3.1 & §3.3:
    Strict Webhook Router by inbox_type, message_type, private, and source_id.
    Executes in a single atomic transaction:
    1. Always ignore private notes (private == True).
    2. For PERSONAL_API_CHANNEL + incoming: ignore reflection of message Bridge just pushed.
    3. For outgoing with source_id starting with 'br:': ignore AI echo.
    4. For FANPAGE_NATIVE + outgoing without 'br:': human replied on Chatwoot -> HUMAN_ACTIVE, handoff_v += 1, cancel pending AI tasks.
    5. For PERSONAL_API_CHANNEL + outgoing without 'br:': human replied on Chatwoot -> HUMAN_ACTIVE, handoff_v += 1 + create task origin=HUMAN to send to Messenger.com.
    6. For FANPAGE_NATIVE + incoming: atomic ingest message (ON CONFLICT DO NOTHING), increment context_version, and if Phase 2 AI_AUTO + READY, create AI task.
    """
    now = utcnow()

    # Rule 7: Private Note -> Always ignore
    if private:
        return WebhookRouteOutcome(action="IGNORED_PRIVATE")

    # Rule 4: PERSONAL_API_CHANNEL + incoming -> Reflection of Bridge push -> Ignore
    if inbox_type == InboxType.PERSONAL_API_CHANNEL.value and message_type == "incoming":
        return WebhookRouteOutcome(action="IGNORED_PERSONAL_INCOMING")

    # Rule 2 & 5: Echo from Bridge/AI (source_id starts with 'br:') -> Ignore
    if source_id and source_id.startswith("br:"):
        return WebhookRouteOutcome(action="IGNORED_ECHO")

    channel_type = _INBOX_TO_CHANNEL_TYPE.get(inbox_type, ChannelType.PERSONAL.value)

    # Ensure conversation exists and lock row
    conv_stmt = (
        select(Conversation)
        .where(
            Conversation.channel_type == channel_type,
            Conversation.account_id == account_id,
            Conversation.external_thread_id == external_thread_id,
        )
        .with_for_update()
    )
    conv = session.execute(conv_stmt).scalar_one_or_none()
    acc = session.get(Account, account_id)

    if conv is None:
        default_ho = _default_handoff_state_for_account(acc)
        # New conversations on a connected Meta Page start in draft mode on both entry paths.
        if (channel_type == ChannelType.FANPAGE.value and default_ho == HandoffState.AI_AUTO.value
                and session.query(ExternalConnection.id).filter_by(
                    account_id=account_id, connector_type="meta_page", enabled=True,
                ).first()):
            default_ho = HandoffState.AI_DRAFT.value
        conv = Conversation(
            id=f"conv_{uuid.uuid4().hex[:12]}",
            channel_type=channel_type,
            account_id=account_id,
            external_thread_id=external_thread_id,
            customer_name=customer_name,
            chatwoot_conversation_id=chatwoot_conversation_id,
            handoff_state=default_ho,
            handoff_version=1,
            context_version=0,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        session.add(conv)
        session.flush()

    # Check duplicate message first (Atomic Dedup)
    existing_msg = (
        session.execute(
            select(Message).where(
                Message.channel_type == channel_type,
                Message.account_id == account_id,
                Message.external_msg_id == external_msg_id,
            )
        )
        .scalar_one_or_none()
    )
    if existing_msg is not None:
        session.commit()
        return WebhookRouteOutcome(
            action="DUPLICATE_IGNORED",
            conversation_id=conv.id,
            message_id=existing_msg.id,
            handoff_state=conv.handoff_state,
            handoff_version=conv.handoff_version,
            context_version=conv.context_version,
        )

    # Rule 3: Native delivery channel (FANPAGE_NATIVE, WEBSITE_WIDGET) + outgoing without 'br:' -> Human replied on Chatwoot
    if inbox_type in _NATIVE_DELIVERY_INBOXES and message_type == "outgoing":
        from app.autosale.inbox_pro import (
            clear_conversation_ai_draft,
            get_account_yield_minutes,
            mark_conversation_read,
            record_human_yield_window,
        )
        from app.autosale.response_sla import close_human_reply_sla
        from app.autosale.smart_delay import cancel_inbound_message_batch

        msg = Message(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            conversation_id=conv.id,
            channel_type=channel_type,
            account_id=account_id,
            external_msg_id=external_msg_id,
            chatwoot_message_id=chatwoot_message_id,
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            source_id=source_id,
            content_text=content_text,
            created_at=now,
        )
        session.add(msg)
        yield_min = get_account_yield_minutes(session, account_id)
        if yield_min < 0 or conv.handoff_state == HandoffState.WAITING_HUMAN.value:
            conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
            conv.takeover_acked_at = now
        elif yield_min > 0:
            record_human_yield_window(session, conv.id, minutes=yield_min, now_utc=now, commit=False)
        conv.handoff_version = (conv.handoff_version or 0) + 1
        conv.context_version = (conv.context_version or 0) + 1

        # Cancel any in-queue AI tasks for this conversation
        for t in (
            session.query(Task)
            .filter(
                Task.conversation_id == conv.id,
                Task.origin == TaskOrigin.AI.value,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .all()
        ):
            t.status = TaskStatus.CANCELLED_STALE.value

        cancel_inbound_message_batch(session, conversation_id=conv.id, commit=False)
        close_human_reply_sla(session, conversation_id=conv.id, now_utc=now, commit=False)
        read_res = mark_conversation_read(session, conv.id, commit=False)
        clear_conversation_ai_draft(session, conv.id, commit=False)
        from app.core.desk_sync import record_desk_sync_event

        record_desk_sync_event(
            session,
            event_type="message.created",
            conversation_id=conv.id,
            account_id=account_id,
            entity_id=msg.id,
            source="chatwoot",
            payload={
                "message_id": msg.id,
                "external_msg_id": msg.external_msg_id,
                "sender_origin": msg.sender_origin,
                "content_text": msg.content_text,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "context_version": conv.context_version,
            },
            commit=False,
            defer_broadcast=True,
        )
        if read_res.get("marked_read"):
            record_desk_sync_event(
                session,
                event_type="read_watermark.updated",
                conversation_id=conv.id,
                account_id=account_id,
                entity_id=conv.id,
                source="chatwoot",
                payload={
                    "conversation_id": conv.id,
                    "is_unread": False,
                    "unread_count": 0,
                    "unread_version": read_res.get("unread_version"),
                },
                commit=False,
                defer_broadcast=True,
            )

        session.commit()
        return WebhookRouteOutcome(
            action="HUMAN_TAKEOVER",
            conversation_id=conv.id,
            message_id=msg.id,
            handoff_state=conv.handoff_state,
            handoff_version=conv.handoff_version,
            context_version=conv.context_version,
        )

    # Rule 6: Bridged API channel (PERSONAL_API_CHANNEL, ZALO_API_CHANNEL, TIKTOK_API_CHANNEL) + outgoing without 'br:' -> Human replied on Chatwoot API Channel
    if inbox_type in _BRIDGED_OUTGOING_INBOXES and message_type == "outgoing":
        from app.autosale.inbox_pro import get_account_yield_minutes, record_human_yield_window

        msg = Message(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            conversation_id=conv.id,
            channel_type=channel_type,
            account_id=account_id,
            external_msg_id=external_msg_id,
            chatwoot_message_id=chatwoot_message_id,
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            source_id=source_id,
            content_text=content_text,
            created_at=now,
        )
        session.add(msg)
        yield_min = get_account_yield_minutes(session, account_id)
        prior_handoff_state = conv.handoff_state
        from app.autosale.inbox_pro import is_conversation_human_yielding

        was_yielding = is_conversation_human_yielding(session, conv.id, now_utc=now)
        entered_yield = False
        if yield_min < 0 or conv.handoff_state == HandoffState.WAITING_HUMAN.value:
            conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
            conv.takeover_acked_at = now
        elif yield_min > 0:
            record_human_yield_window(session, conv.id, minutes=yield_min, now_utc=now, commit=False)
            entered_yield = not was_yielding
        state_changed = conv.handoff_state != prior_handoff_state
        conv.context_version = (conv.context_version or 0) + 1

        # Cancel pending AI tasks
        cancelled_ai = False
        for t in (
            session.query(Task)
            .filter(
                Task.conversation_id == conv.id,
                Task.origin == TaskOrigin.AI.value,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .all()
        ):
            t.status = TaskStatus.CANCELLED_STALE.value
            cancelled_ai = True
        if state_changed or entered_yield or cancelled_ai:
            conv.handoff_version = (conv.handoff_version or 0) + 1

        # Create P0 HUMAN task + OutboundDispatch (delivery_status='queued')
        task_id = f"tsk_hum_{uuid.uuid4().hex[:10]}"
        disp_id = f"dsp_{uuid.uuid4().hex[:10]}"
        idem_key = idempotency_key or f"human_msg:{conv.id}:{external_msg_id}"
        client_req_id = ""
        if idempotency_key and idempotency_key.startswith(f"desk:{conv.id}:"):
            client_req_id = idempotency_key.split(":", 2)[2]
        # Worker authorization must see sender, handoff and media on the first committed read.
        submission = {}
        if staff_sender is not None and not staff_sender.is_master_token:
            submission = {
                "submitted_by_user_id": staff_sender.user_id,
                "submitted_by_session_id": staff_sender.session_id or "",
                "submitted_policy_version": int(staff_sender.policy_version),
                "submitted_handoff_version": int(conv.handoff_version or 0),
                "submitted_handoff_state": str(conv.handoff_state or ""),
            }
        human_task = Task(
            id=task_id,
            account_id=account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            priority=0,  # P0 absolute priority for human messages
            idempotency_key=idem_key,
            referenced_skus_json=json.dumps(list(catalog_snapshot or {})),
            catalog_snapshot_json=json.dumps(catalog_snapshot) if catalog_snapshot else None,
            expected_policy_v=policy_version,
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "text": content_text,
                    "channel_type": channel_type,
                    "external_thread_id": external_thread_id,
                    "chatwoot_message_id": chatwoot_message_id,
                    "dispatch_id": disp_id,
                    "local_message_id": msg.id,
                    **({"client_request_id": client_req_id} if client_req_id else {}),
                    **submission,
                    **({"desk_media_ids": desk_media_ids, "desk_caption": desk_caption} if desk_media_ids else {}),
                    **({"desk_digest": request_digest} if request_digest else {}),
                    **({"zalo_reply_to": zalo_reply_to} if zalo_reply_to else {}),
                    **({"desk_reply_id": desk_reply_id} if desk_reply_id else {}),
                    **({"learn_customer_id": learn_customer_id, "edit_reason": edit_reason} if learn_customer_id else {}),
                }
            ),
            created_at=now,
        )
        session.add(human_task)
        session.flush()
        if desk_media_ids or desk_reply_id:
            from app.core.desk_media import build_attachment_descriptor
            from app.core.message_semantics import upsert_message_content
            from app.core.models import MediaAsset

            att_descs: list[dict[str, object]] = []
            att_kinds: set[str] = set()
            for mid in desk_media_ids or []:
                asset_row = session.get(MediaAsset, mid)
                if asset_row is not None:
                    desc = build_attachment_descriptor(asset_row)
                    att_descs.append(desc)
                    att_kinds.add(str(desc["kind"]))
            if not att_kinds:
                c_kind = "IMAGE" if desk_media_ids else "TEXT"
            elif len(att_kinds) > 1:
                c_kind = "MIXED"
            elif att_kinds == {"IMAGE"}:
                c_kind = "IMAGE_LIST" if len(att_descs) > 1 else "IMAGE"
            else:
                c_kind = next(iter(att_kinds))
            upsert_message_content(session, message_id=msg.id, classification={
                "content_kind": c_kind,
                "media_urls": [f"/api/media/files/{mid}" for mid in desk_media_ids or []],
                "attachments": att_descs,
                "caption_text": desk_caption, "reply_to_id": desk_reply_id, "source_provider": "desk",
            })
        dispatch = OutboundDispatch(
            dispatch_id=disp_id,
            task_id=task_id,
            channel_type=channel_type,
            account_id=account_id,
            source_id=f"br:{disp_id}",
            external_msg_id=None,
            delivery_status="queued",
            created_at=now,
        )
        session.add(dispatch)
        from app.autosale.inbox_pro import clear_conversation_ai_draft, mark_conversation_read
        from app.autosale.response_sla import close_human_reply_sla
        from app.autosale.smart_delay import cancel_inbound_message_batch
        from app.core.desk_sync import record_desk_sync_event

        cancel_inbound_message_batch(session, conversation_id=conv.id, commit=False)
        close_human_reply_sla(session, conversation_id=conv.id, now_utc=now, commit=False)
        read_res = mark_conversation_read(session, conv.id, commit=False)
        clear_conversation_ai_draft(session, conv.id, commit=False)
        record_desk_sync_event(
            session,
            event_type="message.created",
            conversation_id=conv.id,
            account_id=account_id,
            entity_id=msg.id,
            source="chatwoot",
            payload={
                "message_id": msg.id,
                "external_msg_id": msg.external_msg_id,
                "sender_origin": msg.sender_origin,
                "content_text": msg.content_text,
                "delivery_status": "queued",
                "task_id": task_id,
                "client_request_id": client_req_id or None,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "context_version": conv.context_version,
            },
            commit=False,
            defer_broadcast=True,
        )
        record_desk_sync_event(
            session,
            event_type="delivery.updated",
            conversation_id=conv.id,
            account_id=account_id,
            entity_id=task_id,
            source="chatwoot",
            payload={
                "task_id": task_id,
                "dispatch_id": disp_id,
                "message_id": msg.id,
                "client_request_id": client_req_id or None,
                "delivery_status": "queued",
            },
            commit=False,
            defer_broadcast=True,
        )
        if read_res.get("marked_read"):
            record_desk_sync_event(
                session,
                event_type="read_watermark.updated",
                conversation_id=conv.id,
                account_id=account_id,
                entity_id=conv.id,
                source="chatwoot",
                payload={
                    "conversation_id": conv.id,
                    "is_unread": False,
                    "unread_count": 0,
                    "unread_version": read_res.get("unread_version"),
                },
                commit=False,
                defer_broadcast=True,
            )
        if staff_sender is not None:
            from app.core.desk_collab import record_human_send_attribution

            record_human_send_attribution(session, conv, staff_sender, approved_ai_draft=approved_ai_draft)
        session.commit()
        return WebhookRouteOutcome(
            action="HUMAN_DISPATCH_QUEUED",
            conversation_id=conv.id,
            message_id=msg.id,
            created_task_id=task_id,
            handoff_state=conv.handoff_state,
            handoff_version=conv.handoff_version,
            context_version=conv.context_version,
        )

    # Rule 1: FANPAGE_NATIVE + incoming -> Customer inbound message
    msg = Message(
        id=f"msg_{uuid.uuid4().hex[:12]}",
        conversation_id=conv.id,
        channel_type=channel_type,
        account_id=account_id,
        external_msg_id=external_msg_id,
        chatwoot_message_id=chatwoot_message_id,
        sender_origin=SenderOrigin.CUSTOMER.value,
        source_id=source_id,
        content_text=content_text,
        created_at=now,
    )
    session.add(msg)
    conv.context_version = (conv.context_version or 0) + 1
    if conv.sync_state == SyncState.READY.value:
        conv.last_seen_cursor = external_msg_id

    from app.autosale.attribution import record_customer_attribution_mentions
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.followups import cancel_followups_for_conversation
    from app.autosale.inbox_pro import mark_conversation_unread
    from app.autosale.response_sla import open_human_reply_sla
    from app.autosale.smart_delay import (
        coalesce_pending_ai_conversation_tasks,
        enqueue_inbound_message_batch,
        try_acquire_contact_circuit,
    )

    from app.core.desk_sync import record_desk_sync_event

    session.flush()
    unread_res = mark_conversation_unread(session, conv.id, increment=True, commit=False)
    capture_customer_phones_from_text(
        session,
        text=content_text,
        conversation_id=conv.id,
        channel_type=channel_type,
        customer_name=conv.customer_name or "",
        source_label=f"Chatwoot {inbox_type}",
        account_id=account_id,
        commit=False,
    )
    record_customer_attribution_mentions(
        session,
        conversation=conv,
        message_id=msg.id,
        external_msg_id=external_msg_id,
        content_text=content_text,
        commit=False,
    )
    cancel_followups_for_conversation(
        session,
        conversation_id=conv.id,
        reason="CUSTOMER_REPLIED",
        commit=False,
    )
    open_human_reply_sla(
        session,
        conversation_id=conv.id,
        account_id=account_id,
        target_seconds=settings.response_sla_target_seconds,
        now_utc=now,
        commit=False,
    )

    created_task_id = None
    if (
        create_ai_task_if_auto
        and acc
        and acc.messenger_mode == MessengerMode.AI_AUTO.value
        and conv.handoff_state == HandoffState.AI_AUTO.value
        and conv.sync_state == SyncState.READY.value
    ):
        effective_text = content_text
        should_queue_now = True
        if settings.smart_delay_seconds > 0:
            batch_res = enqueue_inbound_message_batch(
                session,
                conversation_id=conv.id,
                account_id=account_id,
                message_id=msg.id,
                content_text=content_text,
                delay_seconds=settings.smart_delay_seconds,
                now_utc=now,
                commit=False,
            )
            if batch_res.action == "IMMEDIATE":
                effective_text = batch_res.combined_text
            else:
                should_queue_now = False

        if should_queue_now:
            cb = try_acquire_contact_circuit(
                session,
                rule_key="ai_messenger_reply",
                contact_key=conv.id,
                limit=20,
                window_seconds=60,
                now_utc=now,
                commit=False,
            )
            if cb.allowed:
                effective_text = coalesce_pending_ai_conversation_tasks(
                    session,
                    conversation_id=conv.id,
                    latest_text=effective_text,
                )
                task_id = f"tsk_ai_{uuid.uuid4().hex[:10]}"
                idem_key = f"msg:{conv.id}:{conv.context_version}"
                ai_task = Task(
                    id=task_id,
                    account_id=account_id,
                    conversation_id=conv.id,
                    origin=TaskOrigin.AI.value,
                    type=TaskType.MESSENGER_SEND.value,
                    priority=5,
                    idempotency_key=idem_key,
                    status=TaskStatus.PENDING.value,
                    expected_handoff_v=conv.handoff_version,
                    expected_context_v=conv.context_version,
                    expected_policy_v=settings.current_policy_version,
                    payload_json=json.dumps({"customer_text": effective_text, "last_customer_message_id": msg.id}),
                    created_at=now,
                )
                session.add(ai_task)
                created_task_id = task_id

    record_desk_sync_event(
        session,
        event_type="message.created",
        conversation_id=conv.id,
        account_id=account_id,
        entity_id=msg.id,
        source="chatwoot_inbound",
        payload={
            "message_id": msg.id,
            "external_msg_id": msg.external_msg_id,
            "sender_origin": msg.sender_origin,
            "content_text": msg.content_text,
            "context_version": conv.context_version,
        },
        commit=False,
        defer_broadcast=True,
    )
    record_desk_sync_event(
        session,
        event_type="read_watermark.updated",
        conversation_id=conv.id,
        account_id=account_id,
        entity_id=conv.id,
        source="chatwoot_inbound",
        payload={
            "conversation_id": conv.id,
            "is_unread": bool(unread_res.get("is_unread", True)),
            "unread_count": int(unread_res.get("unread_count") or 1),
            "unread_version": unread_res.get("unread_version"),
        },
        commit=False,
        defer_broadcast=True,
    )
    session.commit()
    return WebhookRouteOutcome(
        action="INGESTED_INBOUND",
        conversation_id=conv.id,
        message_id=msg.id,
        created_task_id=created_task_id,
        handoff_state=conv.handoff_state,
        handoff_version=conv.handoff_version,
        context_version=conv.context_version,
    )


def observe_personal_messenger_event(
    session: Session,
    *,
    account_id: str,
    external_thread_id: str,
    external_msg_id: str,
    is_outgoing_on_dom: bool,
    content_text: str,
    customer_name: str | None = None,
) -> WebhookRouteOutcome:
    """
    05-data-and-contracts.md §3.2 & §3.3:
    Observer event from Messenger.com tab for a personal account.
    - Never uses ±30s text hash to guess sender origin.
    - If is_outgoing_on_dom == True:
      Matches external_msg_id against `outbound_dispatches`.
      If matched -> it's our own sent message (AI or HUMAN_CHATWOOT via Bridge) -> ignore echo.
      If NOT matched -> label `sender_origin = UNKNOWN_OUTGOING` (phone reply or delayed echo),
      fail-safe switch conversation to `HUMAN_ACTIVE`, cancel pending AI tasks, sync to Chatwoot.
    - If is_outgoing_on_dom == False (incoming from customer):
      Atomic ingest. If sync_state == BACKFILLING: do NOT advance backfill_anchor_cursor and
      create 0 AI tasks. If sync_state == READY and Phase 2 AI_AUTO: create AI task.
    """
    now = utcnow()
    channel_type = ChannelType.PERSONAL.value
    acc = session.get(Account, account_id)

    conv_stmt = (
        select(Conversation)
        .where(
            Conversation.channel_type == channel_type,
            Conversation.account_id == account_id,
            Conversation.external_thread_id == external_thread_id,
        )
        .with_for_update()
    )
    conv = session.execute(conv_stmt).scalar_one_or_none()
    if conv is None:
        default_ho = _default_handoff_state_for_account(acc)
        conv = Conversation(
            id=f"conv_{uuid.uuid4().hex[:12]}",
            channel_type=channel_type,
            account_id=account_id,
            external_thread_id=external_thread_id,
            customer_name=customer_name,
            handoff_state=default_ho,
            handoff_version=1,
            context_version=0,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        session.add(conv)
        session.flush()

    # Check duplicate
    existing_msg = (
        session.execute(
            select(Message).where(
                Message.channel_type == channel_type,
                Message.account_id == account_id,
                Message.external_msg_id == external_msg_id,
            )
        )
        .scalar_one_or_none()
    )
    if existing_msg is not None:
        session.commit()
        return WebhookRouteOutcome(
            action="DUPLICATE_IGNORED",
            conversation_id=conv.id,
            message_id=existing_msg.id,
            handoff_state=conv.handoff_state,
            handoff_version=conv.handoff_version,
            context_version=conv.context_version,
        )

    if is_outgoing_on_dom:
        # Match by external_msg_id in outbound_dispatches (NEVER by text hash)
        matched_disp = (
            session.execute(
                select(OutboundDispatch).where(
                    OutboundDispatch.channel_type == channel_type,
                    OutboundDispatch.account_id == account_id,
                    OutboundDispatch.external_msg_id == external_msg_id,
                )
            )
            .scalar_one_or_none()
        )
        if matched_disp is not None:
            session.commit()
            return WebhookRouteOutcome(
                action="IGNORED_ECHO",
                conversation_id=conv.id,
                handoff_state=conv.handoff_state,
                handoff_version=conv.handoff_version,
                context_version=conv.context_version,
            )

        # Unmatched outgoing -> UNKNOWN_OUTGOING fail-safe (05-data-and-contracts.md §3.2)
        msg = Message(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            conversation_id=conv.id,
            channel_type=channel_type,
            account_id=account_id,
            external_msg_id=external_msg_id,
            sender_origin=SenderOrigin.UNKNOWN_OUTGOING.value,
            content_text=content_text,
            created_at=now,
        )
        session.add(msg)
        conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
        conv.handoff_version = (conv.handoff_version or 0) + 1
        conv.context_version = (conv.context_version or 0) + 1
        conv.takeover_acked_at = now
        if conv.sync_state == SyncState.READY.value:
            conv.last_seen_cursor = external_msg_id

        for t in (
            session.query(Task)
            .filter(
                Task.conversation_id == conv.id,
                Task.origin == TaskOrigin.AI.value,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .all()
        ):
            t.status = TaskStatus.CANCELLED_STALE.value

        from app.core.desk_sync import record_desk_sync_event

        record_desk_sync_event(
            session,
            event_type="message.created",
            conversation_id=conv.id,
            account_id=account_id,
            entity_id=msg.id,
            source="personal_messenger_unknown_outgoing",
            payload={
                "message_id": msg.id,
                "external_msg_id": msg.external_msg_id,
                "sender_origin": msg.sender_origin,
                "content_text": msg.content_text,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "context_version": conv.context_version,
            },
            commit=False,
            defer_broadcast=True,
        )
        session.commit()
        return WebhookRouteOutcome(
            action="UNKNOWN_OUTGOING_FAILSAFE_HUMAN_ACTIVE",
            conversation_id=conv.id,
            message_id=msg.id,
            handoff_state=conv.handoff_state,
            handoff_version=conv.handoff_version,
            context_version=conv.context_version,
        )

    # Customer incoming message on Messenger.com
    msg = Message(
        id=f"msg_{uuid.uuid4().hex[:12]}",
        conversation_id=conv.id,
        channel_type=channel_type,
        account_id=account_id,
        external_msg_id=external_msg_id,
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text=content_text,
        created_at=now,
    )
    session.add(msg)
    conv.context_version = (conv.context_version or 0) + 1

    from app.autosale.attribution import record_customer_attribution_mentions
    from app.autosale.followups import cancel_followups_for_conversation
    from app.autosale.inbox_pro import mark_conversation_unread
    from app.core.desk_sync import record_desk_sync_event

    session.flush()
    pers_unread_res = mark_conversation_unread(session, conv.id, increment=True, commit=False)
    record_customer_attribution_mentions(
        session,
        conversation=conv,
        message_id=msg.id,
        external_msg_id=external_msg_id,
        content_text=content_text,
        commit=False,
    )
    cancel_followups_for_conversation(
        session,
        conversation_id=conv.id,
        reason="CUSTOMER_REPLIED",
        commit=False,
    )

    # R4-03: During BACKFILLING, live messages are ingested for humans to see,
    # but MUST NOT push backfill_anchor_cursor and MUST NOT create AI tasks!
    created_task_id = None
    if conv.sync_state == SyncState.READY.value:
        conv.last_seen_cursor = external_msg_id
        if (
            acc
            and acc.messenger_mode == MessengerMode.AI_AUTO.value
            and conv.handoff_state == HandoffState.AI_AUTO.value
        ):
            from app.autosale.smart_delay import coalesce_pending_ai_conversation_tasks

            combined = coalesce_pending_ai_conversation_tasks(session, conversation_id=conv.id, latest_text=content_text)
            task_id = f"tsk_ai_{uuid.uuid4().hex[:10]}"
            idem_key = f"msg:{conv.id}:{conv.context_version}"
            ai_task = Task(
                id=task_id,
                account_id=account_id,
                conversation_id=conv.id,
                origin=TaskOrigin.AI.value,
                type=TaskType.MESSENGER_SEND.value,
                priority=5,
                idempotency_key=idem_key,
                status=TaskStatus.PENDING.value,
                expected_handoff_v=conv.handoff_version,
                expected_context_v=conv.context_version,
                expected_policy_v=settings.current_policy_version,
                payload_json=json.dumps({"customer_text": combined, "last_customer_message_id": msg.id}),
                created_at=now,
            )
            session.add(ai_task)
            created_task_id = task_id

    record_desk_sync_event(
        session,
        event_type="message.created",
        conversation_id=conv.id,
        account_id=account_id,
        entity_id=msg.id,
        source="personal_messenger_inbound",
        payload={
            "message_id": msg.id,
            "external_msg_id": msg.external_msg_id,
            "sender_origin": msg.sender_origin,
            "content_text": msg.content_text,
            "context_version": conv.context_version,
        },
        commit=False,
        defer_broadcast=True,
    )
    record_desk_sync_event(
        session,
        event_type="read_watermark.updated",
        conversation_id=conv.id,
        account_id=account_id,
        entity_id=conv.id,
        source="personal_messenger_inbound",
        payload={
            "conversation_id": conv.id,
            "is_unread": bool(pers_unread_res.get("is_unread", True)),
            "unread_count": int(pers_unread_res.get("unread_count") or 1),
            "unread_version": pers_unread_res.get("unread_version"),
        },
        commit=False,
        defer_broadcast=True,
    )
    session.commit()
    return WebhookRouteOutcome(
        action="INGESTED_INBOUND",
        conversation_id=conv.id,
        message_id=msg.id,
        created_task_id=created_task_id,
        handoff_state=conv.handoff_state,
        handoff_version=conv.handoff_version,
        context_version=conv.context_version,
    )


def begin_reconnect_backfill(session: Session, conversation_id: str) -> Conversation:
    """
    05-data-and-contracts.md §3.3 (R4-03):
    Immediately upon reconnect, set sync_state = 'BACKFILLING' and lock
    backfill_anchor_cursor = last_seen_cursor. Cancel any pending AI tasks.
    """
    stmt = select(Conversation).where(Conversation.id == conversation_id).with_for_update()
    conv = session.execute(stmt).scalar_one_or_none()
    if not conv:
        raise ValueError(f"Conversation {conversation_id} not found")

    conv.sync_state = SyncState.BACKFILLING.value
    conv.backfill_anchor_cursor = conv.last_seen_cursor

    for t in (
        session.query(Task)
        .filter(
            Task.conversation_id == conv.id,
            Task.origin == TaskOrigin.AI.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .all()
    ):
        t.status = TaskStatus.CANCELLED_STALE.value

    session.commit()
    return conv


def run_bounded_backfill(
    session: Session,
    conversation_id: str,
    historical_batches: list[list[dict[str, str]]],
    batch_size: int = 20,
    max_batches: int = 10,
) -> tuple[str, int]:
    """
    05-data-and-contracts.md §3.3 & T-01:
    Paginate backwards in batches of 20 (up to 10 batches = 200 messages).
    - Each item in a batch has `{"external_msg_id": ..., "content_text": ..., "sender_origin": ...}`.
    - Ordered from newest to oldest.
    - While sync_state == BACKFILLING, 0 AI tasks are created.
    - Only when `backfill_anchor_cursor` is encountered in history (or anchor was None)
      does `sync_state` transition back to `READY` and `last_seen_cursor` update to the newest message.
    - If after 200 messages (max_batches * batch_size) the anchor is still not found,
      transition to `SYNC_GAP` (keeps AI locked and alerts human).
    """
    stmt = select(Conversation).where(Conversation.id == conversation_id).with_for_update()
    conv = session.execute(stmt).scalar_one_or_none()
    if not conv:
        raise ValueError(f"Conversation {conversation_id} not found")

    anchor = conv.backfill_anchor_cursor
    ingested_count = 0
    found_anchor = anchor is None
    newest_seen_id: str | None = None
    processed_messages = 0
    max_total = batch_size * max_batches

    for b_idx, batch in enumerate(historical_batches):
        if b_idx >= max_batches:
            break
        for item in batch[:batch_size]:
            ext_id = item["external_msg_id"]
            if newest_seen_id is None:
                newest_seen_id = ext_id

            if anchor is not None and ext_id == anchor:
                found_anchor = True
                break

            processed_messages += 1
            # Dedup check
            exists = (
                session.execute(
                    select(Message).where(
                        Message.channel_type == conv.channel_type,
                        Message.account_id == conv.account_id,
                        Message.external_msg_id == ext_id,
                    )
                )
                .scalar_one_or_none()
            )
            if exists is None:
                msg = Message(
                    id=f"msg_bf_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    account_id=conv.account_id,
                    external_msg_id=ext_id,
                    sender_origin=item.get("sender_origin", SenderOrigin.CUSTOMER.value),
                    content_text=item.get("content_text", ""),
                    created_at=utcnow(),
                )
                session.add(msg)
                conv.context_version = (conv.context_version or 0) + 1
                ingested_count += 1

            if processed_messages >= max_total and not found_anchor:
                break

        if found_anchor or processed_messages >= max_total:
            break

    if found_anchor:
        conv.sync_state = SyncState.READY.value
        if newest_seen_id:
            conv.last_seen_cursor = newest_seen_id
    else:
        conv.sync_state = SyncState.SYNC_GAP.value
        session.add(
            AuditLog(
                actor="backfill",
                action="SYNC_GAP_DETECTED",
                account_id=conv.account_id,
                result=SyncState.SYNC_GAP.value,
                details_json=json.dumps(
                    {
                        "conversation_id": conv.id,
                        "anchor": anchor,
                        "processed_messages": processed_messages,
                    }
                ),
                created_at=utcnow(),
            )
        )

    session.commit()
    return conv.sync_state, ingested_count
