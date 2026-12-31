"""Feature #3: Smart Follow-up Cadence (24h / 72h drip for silent qualified conversations)."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.autosale.brand_policy import CITILAP_BRAND
from app.catalog.adapter import CatalogAdapter
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    FollowUpSchedule,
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

CANCELLABLE_FOLLOWUP_STATUSES: tuple[str, ...] = (
    "SCHEDULED",
    "DRAFT_CREATED",
    "QUEUED",
)


def _cancel_queued_task_for_followup(db: Session, *, followup_id: str, reason: str) -> int:
    """
    Conditionally cancel PENDING/LEASED outbound task created for a follow-up schedule
    directly at DB write time. Never overwrites SENDING / UNCERTAIN / SUCCEEDED tasks.
    """
    idem_key = f"followup:{followup_id}"
    upd = cast(
        CursorResult[Any],
        db.execute(
            update(Task)
            .where(
                Task.idempotency_key == idem_key,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .values(
                status=TaskStatus.CANCELLED_STALE.value,
                error_message=f"FollowUp cancelled: {reason}",
            )
            .execution_options(synchronize_session=False)
        ),
    )
    cancelled_tasks = int(upd.rowcount or 0)
    if cancelled_tasks > 0:
        cancelled_task_ids = select(Task.id).where(
            Task.idempotency_key == idem_key,
            Task.status == TaskStatus.CANCELLED_STALE.value,
        )
        db.execute(
            update(OutboundDispatch)
            .where(
                OutboundDispatch.task_id.in_(cancelled_task_ids),
                OutboundDispatch.delivery_status == "queued",
            )
            .values(delivery_status="cancelled")
            .execution_options(synchronize_session=False)
        )
    return cancelled_tasks


def schedule_followups_for_conversation(
    db: Session,
    *,
    conversation_id: str,
    step1_hours: int = 24,
    step2_hours: int = 72,
) -> list[FollowUpSchedule]:
    """
    Create 24h (step 1) and 72h (step 2) follow-up schedules for a non-closed conversation.
    Acquires a native DB write lock on the Conversation row (no-op UPDATE preserving
    context_version/handoff_version) as the first statement so concurrent callers on both
    SQLite and PostgreSQL are serialized before reading existing steps.
    """
    lock_res = cast(
        CursorResult[Any],
        db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(id=Conversation.id)
            .execution_options(synchronize_session=False)
        ),
    )
    if (lock_res.rowcount or 0) != 1:
        db.rollback()
        raise ValueError(f"Conversation {conversation_id} not found")

    conv = (
        db.execute(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one()
    )
    if conv.lead_outcome in ("WON", "LOST"):
        db.rollback()
        return []
    from app.autosale.inbox_pro import customer_opted_out, customer_sales_facts

    if customer_opted_out(db, conv.id) or customer_sales_facts(db, conv.id).get("opt_out"):
        db.rollback()
        return []
    if (conv.external_thread_id or "").startswith(("draft_post:", "proactive_")):
        db.rollback()
        return []

    # Single cadence per conversation: any step that has ever existed (active, queued, sent,
    # or cancelled by reply/outcome/manual) is treated as already handled and never recreated.
    existing_steps = {
        row.step_number
        for row in db.query(FollowUpSchedule)
        .filter(FollowUpSchedule.conversation_id == conv.id)
        .all()
    }
    from app.autosale.schedule import calculate_next_valid_send_time

    now = utcnow()
    created: list[FollowUpSchedule] = []
    for step_num, hours in ((1, step1_hours), (2, step2_hours)):
        if step_num in existing_steps:
            continue
        raw_due = now + timedelta(hours=hours)
        valid_due = calculate_next_valid_send_time(
            db, account_id=conv.account_id, base_utc=raw_due
        )
        if created and valid_due <= created[0].due_at:
            # Both reminders can shift to the same opening hour after a break.
            valid_due = calculate_next_valid_send_time(
                db, account_id=conv.account_id,
                base_utc=created[0].due_at + timedelta(hours=step2_hours - step1_hours),
            )
        item = FollowUpSchedule(
            id=f"fup_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            account_id=conv.account_id,
            step_number=step_num,
            due_at=valid_due,
            status="SCHEDULED",
            created_at=now,
            updated_at=now,
        )
        db.add(item)
        created.append(item)
    if created:
        db.commit()
    else:
        db.rollback()
    return created


def cancel_followup_schedule(
    db: Session,
    *,
    followup_id: str,
    reason: str = "OWNER_CANCELLED",
    commit: bool = True,
) -> tuple[FollowUpSchedule | None, bool]:
    """
    Conditionally cancel a single follow-up schedule at DB write time if it is in a
    cancellable state (SCHEDULED/DRAFT_CREATED/QUEUED), and conditionally cancel any
    PENDING/LEASED outbound task associated with it (never overwriting SENDING/UNCERTAIN).
    Returns (row, cancelled_bool).
    """
    now = utcnow()
    target_status = (
        "CANCELLED_CUSTOMER_REPLIED"
        if reason == "CUSTOMER_REPLIED"
        else "CANCELLED_OUTCOME"
        if reason in ("WON", "LOST")
        else "CANCELLED_MANUAL"
    )
    upd = cast(
        CursorResult[Any],
        db.execute(
            update(FollowUpSchedule)
            .where(
                FollowUpSchedule.id == followup_id,
                FollowUpSchedule.status.in_(CANCELLABLE_FOLLOWUP_STATUSES),
            )
            .values(
                status=target_status,
                cancel_reason=reason,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ),
    )
    did_cancel = (upd.rowcount or 0) == 1
    if did_cancel:
        _cancel_queued_task_for_followup(db, followup_id=followup_id, reason=reason)
        if commit:
            db.commit()

    row = (
        db.execute(
            select(FollowUpSchedule)
            .where(FollowUpSchedule.id == followup_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    return row, did_cancel


def cancel_followups_for_conversation(
    db: Session,
    *,
    conversation_id: str,
    reason: str = "CUSTOMER_REPLIED",
    commit: bool = True,
) -> int:
    """Conditionally cancel all pending/draft/queued follow-ups when customer replies or deal closes."""
    candidate_ids = [
        r[0]
        for r in db.execute(
            select(FollowUpSchedule.id).where(
                FollowUpSchedule.conversation_id == conversation_id,
                FollowUpSchedule.status.in_(CANCELLABLE_FOLLOWUP_STATUSES),
            )
        ).all()
    ]
    if not candidate_ids:
        return 0

    now = utcnow()
    target_status = (
        "CANCELLED_CUSTOMER_REPLIED"
        if reason == "CUSTOMER_REPLIED"
        else "CANCELLED_OUTCOME"
        if reason in ("WON", "LOST")
        else "CANCELLED_MANUAL"
    )
    cancelled_count = 0
    for fup_id in candidate_ids:
        upd = cast(
            CursorResult[Any],
            db.execute(
                update(FollowUpSchedule)
                .where(
                    FollowUpSchedule.id == fup_id,
                    FollowUpSchedule.status.in_(CANCELLABLE_FOLLOWUP_STATUSES),
                )
                .values(
                    status=target_status,
                    cancel_reason=reason,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            ),
        )
        if (upd.rowcount or 0) == 1:
            cancelled_count += 1
            _cancel_queued_task_for_followup(db, followup_id=fup_id, reason=reason)
    if cancelled_count > 0 and commit:
        db.commit()
    return cancelled_count


def _compose_followup_message(
    conv: Conversation,
    step_number: int,
    catalog_adapter: CatalogAdapter,
    *,
    sellable_items: list[Any] | None = None,
    policy_version: str | None = None,
) -> tuple[str, list[str], dict[str, dict[str, Any]] | None, str]:
    """
    Compose a Truth-Guardrail grounded follow-up message using ONLY CatalogAdapter
    CON_HANG items and canonical CITILAP_BRAND policies. Never fabricates stock counts,
    weekdays, or unverified prior messages.
    """
    if sellable_items is None or policy_version is None:
        snap = catalog_adapter.prepare_snapshot()
        eff_policy_v = snap.policy_version if snap is not None else catalog_adapter.policy_version
        sellable = catalog_adapter.get_sellable_items(limit=5)
    else:
        eff_policy_v = policy_version
        sellable = sellable_items
    cust = conv.customer_name or "anh/chị"
    brand_name = str(CITILAP_BRAND["brand_name"])
    website = str(CITILAP_BRAND["website"]).replace("https://", "")
    hn_addr = str(CITILAP_BRAND["locations"][0]["address"])
    return_days = int(CITILAP_BRAND["warranty"]["return_days"])

    if sellable:
        top = sellable[0]
        price_str = f"{int(top.price_vnd):,}đ".replace(",", ".")
        snapshot_map = {top.sku: top.commercial_fingerprint()}
        if step_number == 1:
            txt = (
                f"Chào {cust}, bên {brand_name} hiện đang sẵn hàng mẫu "
                f"{top.model_name} ({top.specs_summary}) giá {price_str}. "
                f"Anh/chị cần em gửi thêm thông tin chi tiết hoặc hỗ trợ chọn máy phù hợp cứ nhắn em nhé!"
            )
        else:
            txt = (
                f"Chào {cust}, anh/chị đã chọn được mẫu laptop phù hợp chưa ạ? "
                f"Bên {brand_name} ({hn_addr} · {website}) áp dụng đổi trả {return_days} ngày lỗi kỹ thuật NSX "
                f"và hỗ trợ ship COD đồng kiểm toàn quốc — hiện mẫu {top.model_name} ({price_str}) đang sẵn hàng. "
                f"Cần tư vấn thêm cứ nhắn em nhé!"
            )
        return txt, [top.sku], snapshot_map, eff_policy_v

    txt = (
        f"Chào {cust}, anh/chị đã chọn được mẫu laptop phù hợp chưa ạ? "
        f"Nếu cần bên {brand_name} tư vấn thêm cấu hình theo nhu cầu thì cứ nhắn em nhé!"
    )
    return txt, [], None, eff_policy_v


def process_due_followups(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    autonomous_send: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """
    Process due `SCHEDULED` follow-ups in a single atomic transaction per schedule:
    - Prepares catalog snapshot BEFORE acquiring any DB row locks.
    - Locks `Conversation` (`FOR UPDATE`) BEFORE claiming `FollowUpSchedule` (`SCHEDULED -> ...`)
      to match inbound/dispatcher lock order and eliminate any gap for customer replies.
    - Cancels automatically if conversation is `WON` / `LOST`.
    - Blocks commercial outbound & stale price drafts when catalog snapshot is stale/unavailable.
    - If `autonomous_send=True`, `STOP_ALL=FALSE`, Account is `ACTIVE` without `stop_flag` in
      `AI_AUTO` mode, and conversation is `READY` + `AI_AUTO`, queues a guarded `MESSENGER_SEND`
      task with full `catalog_snapshot_json` fingerprint and marks schedule `QUEUED` (not `SENT`).
    """
    # Prepare catalog snapshot & sellable items BEFORE acquiring any DB row locks
    snap = catalog_adapter.prepare_snapshot()
    catalog_stale = snap is None or catalog_adapter.is_stale()
    policy_version = snap.policy_version if snap is not None else catalog_adapter.policy_version
    sellable_items = [] if catalog_stale else catalog_adapter.get_sellable_items(limit=500)

    now = utcnow()
    candidates = db.execute(
        select(FollowUpSchedule.id, FollowUpSchedule.conversation_id)
        .where(
            FollowUpSchedule.status == "SCHEDULED",
            FollowUpSchedule.due_at <= now,
        )
        .order_by(FollowUpSchedule.due_at.asc())
        .limit(limit)
    ).all()

    processed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for fup_id, conv_id in candidates:
        try:
            # Lock Conversation first (same lock order as sync.py inbound & engine.py dispatcher)
            conv = (
                db.execute(
                    select(Conversation)
                    .where(Conversation.id == conv_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            from app.autosale.inbox_pro import customer_opted_out, customer_sales_facts

            facts = customer_sales_facts(db, conv.id) if conv is not None else {}
            if customer_opted_out(db, conv_id) or facts.get("opt_out"):
                cancel_followups_for_conversation(db, conversation_id=conv_id, reason="CUSTOMER_OPT_OUT")
                continue
            if catalog_stale and conv is not None and conv.lead_outcome not in ("WON", "LOST"):
                db.rollback()
                blocked.append(
                    {
                        "id": fup_id,
                        "conversation_id": conv.id,
                        "action": "BLOCKED_CATALOG_STALE",
                    }
                )
                continue

            from app.autosale.inbox_control import (
                effective_ai_policy,
                evaluate_verified_customer_ai_ownership,
                is_anyone_typing_on_conversation,
            )
            from app.autosale.inbox_pro import is_conversation_human_yielding
            from app.core.models import ChannelType, ConversationContext

            ai_policy = effective_ai_policy(db, conv.account_id) if conv is not None else None
            if conv is not None and conv.lead_outcome not in ("WON", "LOST"):
                if ai_policy is not None and (ai_policy.profile == "warranty" or not ai_policy.allow_draft):
                    db.rollback()
                    blocked.append(
                        {
                            "id": fup_id,
                            "conversation_id": conv.id,
                            "action": "BLOCKED_WARRANTY_POLICY",
                        }
                    )
                    continue
                if conv.channel_type == ChannelType.TIKTOK.value:
                    db.rollback()
                    blocked.append(
                        {
                            "id": fup_id,
                            "conversation_id": conv.id,
                            "action": "BLOCKED_UNSUPPORTED_CHANNEL",
                        }
                    )
                    continue
                conv_ctx = db.get(ConversationContext, conv.id, populate_existing=True)
                if conv_ctx is not None and conv_ctx.peer_kind == "GROUP":
                    db.rollback()
                    blocked.append(
                        {
                            "id": fup_id,
                            "conversation_id": conv.id,
                            "action": "BLOCKED_GROUP_THREAD",
                        }
                    )
                    continue

            # Atomic conditional claim INSIDE the same transaction (never commits intermediate PROCESSING)
            claim = cast(
                CursorResult[Any],
                db.execute(
                    update(FollowUpSchedule)
                    .where(
                        FollowUpSchedule.id == fup_id,
                        FollowUpSchedule.status == "SCHEDULED",
                        FollowUpSchedule.due_at <= now,
                    )
                    .values(status="PROCESSING", updated_at=now)
                    .execution_options(synchronize_session=False)
                ),
            )
            if (claim.rowcount or 0) != 1:
                db.rollback()
                continue

            row = (
                db.execute(
                    select(FollowUpSchedule)
                    .where(FollowUpSchedule.id == fup_id)
                    .execution_options(populate_existing=True)
                )
                .scalar_one()
            )
            if conv is None or conv.lead_outcome in ("WON", "LOST"):
                row.status = "CANCELLED_OUTCOME"
                row.cancel_reason = conv.lead_outcome if conv else "CONVERSATION_MISSING"
                row.updated_at = utcnow()
                db.commit()
                processed.append({"id": row.id, "action": "CANCELLED"})
                continue

            from app.autosale.sales_coach import latest_question
            from app.brain.sales_coach import followup_copy, ranked

            latest = latest_question(db, conv.id)
            guidance, choices = ranked(facts, latest, sellable_items)
            copy = followup_copy(guidance, row.step_number)
            if not copy:
                row.status = "CANCELLED_MANUAL"
                row.cancel_reason = "CONTEXT_" + guidance["intent_hint"].upper()
                row.updated_at = utcnow()
                db.commit()
                processed.append({"id": row.id, "action": "CANCELLED"})
                continue

            # Preserve legacy imported schedules without any customer history.
            legacy = not latest and not facts
            review_only = not legacy and (
                not choices or guidance["intent_hint"] in ("trust", "finance", "price_objection")
                or bool(facts.get("target") and choices[0].price_vnd > facts["target"])
            )
            draft_text, skus, snapshot_map, eff_policy_v = _compose_followup_message(
                conv,
                row.step_number,
                catalog_adapter,
                sellable_items=sellable_items if legacy else ([] if review_only else choices),
                policy_version=policy_version,
            )

            if not legacy:
                if review_only:
                    draft_text = copy
                else:
                    item = choices[0]
                    price = f"{item.price_vnd:,}đ".replace(",", ".")
                    draft_text = f"Bên CitiLap đang có {item.model_name} ({item.specs_summary}) giá {price}. {copy}"

            stop_all = is_stop_all_enabled(db, for_share=True)
            acc = (
                db.execute(
                    select(Account)
                    .where(Account.id == conv.account_id)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            ai_policy_live = effective_ai_policy(db, conv.account_id)
            if ai_policy_live.profile == "warranty" or not ai_policy_live.allow_draft:
                db.rollback()
                blocked.append({"id": row.id, "conversation_id": conv.id, "action": "BLOCKED_WARRANTY_POLICY"})
                continue

            peer_owner_block, _peer_cid = evaluate_verified_customer_ai_ownership(
                db, conv, read_only=True
            )

            can_auto_queue = (
                autonomous_send
                and ai_policy_live.mode == "inherit"
                and ai_policy_live.allow_auto_send
                and ai_policy_live.block_reason is None
                and not review_only
                and not stop_all
                and not is_anyone_typing_on_conversation(conv.id)
                and not is_conversation_human_yielding(db, conv.id, cleanup_expired=False)
                and peer_owner_block is None
                and acc is not None
                and acc.status == AccountStatus.ACTIVE.value
                and not acc.stop_flag
                and acc.messenger_mode == MessengerMode.AI_AUTO.value
                and conv.sync_state == SyncState.READY.value
                and conv.handoff_state == HandoffState.AI_AUTO.value
            )

            ts_now = utcnow()
            row.draft_text = draft_text
            row.recommended_skus_json = json.dumps(skus)
            row.updated_at = ts_now

            if can_auto_queue:
                from app.autosale.smart_delay import try_acquire_contact_circuit

                cb = try_acquire_contact_circuit(
                    db,
                    rule_key="followup_send",
                    contact_key=conv.id,
                    limit=3,
                    window_seconds=3600,
                    now_utc=ts_now,
                    commit=False,
                )
                if not cb.allowed:
                    can_auto_queue = False

            if can_auto_queue:
                task_id = f"tsk_fup_{uuid.uuid4().hex[:10]}"
                disp_id = f"dsp_fup_{uuid.uuid4().hex[:10]}"
                task = Task(
                    id=task_id,
                    account_id=conv.account_id,
                    conversation_id=conv.id,
                    origin=TaskOrigin.AI.value,
                    type=TaskType.MESSENGER_SEND.value,
                    priority=8,
                    idempotency_key=f"followup:{row.id}",
                    status=TaskStatus.PENDING.value,
                    payload_json=json.dumps(
                        {
                            "text": draft_text,
                            "external_thread_id": conv.external_thread_id,
                            "dispatch_id": disp_id,
                        },
                        ensure_ascii=False,
                    ),
                    referenced_skus_json=json.dumps(skus) if skus else None,
                    catalog_snapshot_json=(
                        json.dumps(snapshot_map, ensure_ascii=False) if snapshot_map else None
                    ),
                    expected_handoff_v=conv.handoff_version,
                    expected_context_v=conv.context_version,
                    expected_policy_v=eff_policy_v,
                    created_at=ts_now,
                )
                db.add(task)
                db.flush()
                db.add(
                    OutboundDispatch(
                        dispatch_id=disp_id,
                        task_id=task_id,
                        channel_type=conv.channel_type,
                        account_id=conv.account_id,
                        source_id=f"br:{disp_id}",
                        delivery_status="queued",
                        created_at=ts_now,
                    )
                )
                row.status = "QUEUED"
                action_label = "QUEUED_AUTO_SEND"
            else:
                row.status = "DRAFT_CREATED"
                action_label = "DRAFT_CREATED"

            db.add(
                Message(
                    id=f"msg_fup_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    account_id=conv.account_id,
                    external_msg_id=f"m_fup_{row.id}",
                    sender_origin=SenderOrigin.AI.value,
                    source_id=f"br:followup:{row.id}",
                    content_text=f"[AI FOLLOW-UP BƯỚC {row.step_number} — {action_label}]\n{draft_text}",
                    created_at=ts_now,
                )
            )
            db.commit()
            processed.append({"id": row.id, "conversation_id": conv.id, "action": action_label})
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            errors.append({"id": fup_id, "conversation_id": conv_id, "action": f"FAILED:{type(exc).__name__}"})

    has_failures = bool(errors) or (catalog_stale and bool(blocked))
    return {
        "ok": not has_failures,
        "processed_count": len(processed),
        "blocked_count": len(blocked),
        "error_count": len(errors),
        "items": processed + blocked + errors,
    }
