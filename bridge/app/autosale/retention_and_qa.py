"""
Phase 3 (v2.3 Roadmap Implementation):
- B3: Post-Purchase Retention Care (`DAY_3_CHECKIN` after 3 days & `MONTH_6_MAINTENANCE` after 180 days)
  automatically scheduled when an order reaches `WON`, grounded in `CITILAP_BRAND` warranty & showroom perks.
- B5: AI Sales Quality Assurance Coach (`SaleQaAuditReport`) auditing response SLA, showroom/COD invitation,
  installment/trade-in objection handling, real photo/Spec-Card sharing, and warranty reassurance, with
  5-line Executive Telegram Summary for the shop owner.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import inspect, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.autosale.brand_policy import CITILAP_BRAND
from app.autosale.schedule import calculate_next_valid_send_time
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    Conversation,
    ConversationSlaState,
    DealPipelineItem,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    PostPurchaseCareSchedule,
    SaleQaAuditReport,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.notify import TelegramNotifier
from app.notify import notifier as default_notifier

MILESTONE_DAY_3 = "DAY_3_CHECKIN"
MILESTONE_MONTH_6 = "MONTH_6_MAINTENANCE"

_SKU_RE = re.compile(r"\bCL-[A-Z0-9-]{4,24}\b")


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _infer_won_sku(db: Session, conversation_id: str, explicit_sku: str | None = None) -> str | None:
    if explicit_sku and explicit_sku.strip():
        return explicit_sku.strip()[:64]
    if inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
        deal = (
            db.query(DealPipelineItem)
            .filter(DealPipelineItem.conversation_id == conversation_id, DealPipelineItem.sku.isnot(None))
            .order_by(DealPipelineItem.updated_at.desc())
            .first()
        )
        if deal and deal.sku:
            return deal.sku
    recent_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(20)
        .all()
    )
    for m in recent_msgs:
        found = _SKU_RE.findall(m.content_text or "")
        if found:
            return found[0]
    return None


def build_post_purchase_care_message(
    *,
    milestone_type: str,
    customer_name: str,
    sku: str | None = None,
    order_code: str | None = None,
) -> str:
    """Build policy-verified Vietnamese post-purchase care copy (zero invented prices)."""
    cust = (customer_name or "anh/chị").strip() or "anh/chị"
    sku_part = f" mẫu {sku}" if sku else " chiếc laptop mới mua tại CitiLap"
    ord_part = f" (Mã đơn: {order_code})" if order_code else ""
    hn_addr = CITILAP_BRAND["locations"][0]["address"]
    bn_addr = CITILAP_BRAND["locations"][1]["address"]
    hotline = CITILAP_BRAND["hotline_hn"]

    if milestone_type == MILESTONE_DAY_3:
        return (
            f"Dạ chào {cust}, em bên chăm sóc khách hàng CitiLap xin phép hỏi thăm sau 3 ngày mình nhận{sku_part}{ord_part} ạ!\n"
            f"• Máy chạy các phần mềm công việc, bàn phím và thời lượng pin đều ổn định chứ ạ? (Bên em vẫn đang trong hạn {CITILAP_BRAND['warranty']['return_note'].lower()}).\n"
            f"• Nếu mình ưng ý máy, lúc rảnh {cust} cho em xin 1 tấm ảnh góc bàn làm việc cùng máy để lưu kỷ niệm Feedback khách hàng CitiLap nhé. Cần cài thêm phần mềm gì mình cứ nhắn em hỗ trợ từ xa miễn phí ạ!"
        )

    return (
        f"Dạ chào {cust}, thấm thoắt đã tròn 6 tháng từ ngày mình rước{sku_part} tại CitiLap rồi ạ!\n"
        f"• Để máy luôn mát êm và bền linh kiện, CitiLap mời {cust} rảnh ghé qua cửa hàng ({hn_addr} hoặc {bn_addr}) để kỹ thuật viên **vệ sinh bụi tản nhiệt, tra keo tản nhiệt mới & kiểm tra sức khỏe SSD/Pin hoàn toàn MIỄN PHÍ** ạ.\n"
        f"• Trước khi ghé mình nhắn trước trên khung chat này hoặc gọi {hotline} để bên em xếp kỹ thuật làm lấy ngay trong 20 phút không phải chờ nhé ạ!"
    )


def schedule_post_purchase_care_for_won_order(
    db: Session,
    *,
    conversation_id: str,
    order_code: str | None = None,
    sku: str | None = None,
    day3_days: int = 3,
    month6_days: int = 180,
    now_utc: datetime | None = None,
    commit: bool = True,
) -> list[PostPurchaseCareSchedule]:
    """
    Idempotently schedule both the 3-day check-in/feedback request and 6-month free maintenance
    reminder when a conversation or deal reaches `WON`.
    """
    if not inspect(db.connection()).has_table(PostPurchaseCareSchedule.__tablename__):
        return []
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return []

    now = _ensure_utc(now_utc)
    resolved_sku = _infer_won_sku(db, conversation_id, explicit_sku=sku)
    resolved_order = (order_code or conv.order_code or "").strip()[:64] or None
    cust_name = (conv.customer_name or conv.external_thread_id or "Khách CitiLap").strip()[:200]

    existing = {
        r.milestone_type: r
        for r in db.query(PostPurchaseCareSchedule)
        .filter(PostPurchaseCareSchedule.conversation_id == conv.id)
        .all()
    }

    created: list[PostPurchaseCareSchedule] = []
    for m_type, offset_days in (
        (MILESTONE_DAY_3, max(1, int(day3_days))),
        (MILESTONE_MONTH_6, max(30, int(month6_days))),
    ):
        if m_type in existing:
            continue
        raw_due = now + timedelta(days=offset_days)
        valid_due = calculate_next_valid_send_time(db, account_id=conv.account_id, base_utc=raw_due)
        draft = build_post_purchase_care_message(
            milestone_type=m_type,
            customer_name=cust_name,
            sku=resolved_sku,
            order_code=resolved_order,
        )
        row = PostPurchaseCareSchedule(
            id=f"care_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            account_id=conv.account_id,
            customer_name=cust_name,
            order_code=resolved_order,
            sku=resolved_sku,
            milestone_type=m_type,
            due_at=valid_due,
            status="SCHEDULED",
            draft_text=draft,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        created.append(row)

    if created:
        if commit:
            db.commit()
        else:
            db.flush()
    return created


def bootstrap_retention_for_existing_won_orders(db: Session) -> int:
    """Ensure every existing `WON` conversation in DB has its 3-day & 6-month care schedules."""
    if not inspect(db.connection()).has_table(PostPurchaseCareSchedule.__tablename__):
        return 0
    won_convs = db.query(Conversation).filter(Conversation.lead_outcome == "WON").all()
    total_created = 0
    for c in won_convs:
        rows = schedule_post_purchase_care_for_won_order(db, conversation_id=c.id, commit=False)
        total_created += len(rows)
    if total_created:
        db.commit()
    return total_created


def trigger_or_process_due_care_schedules(
    db: Session,
    *,
    autonomous_send: bool = False,
    force_schedule_id: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Process due post-purchase care schedules (or force-trigger a specific schedule into Inbox draft/queue):
    - Strictly honors `STOP_ALL`, `Account.stop_flag`, `Account.status == ACTIVE`,
      `Account.messenger_mode == AI_AUTO`, `Conversation.handoff_state == AI_AUTO`,
      and `Conversation.sync_state == READY` using fresh DB reads.
    - By default (`autonomous_send=False`) creates a `[NHÁP CHĂM SÓC SAU BÁN]` message in the conversation,
      or queues an idempotent `Task(PENDING)` (`care:<id>`) and marks schedule `QUEUED` (never `SENT`).
    """
    if not inspect(db.connection()).has_table(PostPurchaseCareSchedule.__tablename__):
        return {"ok": True, "processed_count": 0, "items": []}

    stop_all = is_stop_all_enabled(db)
    if stop_all and autonomous_send:
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True, "processed_count": 0}

    now = _ensure_utc(now_utc)
    if force_schedule_id:
        probe = (
            db.execute(
                select(PostPurchaseCareSchedule.id, PostPurchaseCareSchedule.conversation_id)
                .where(PostPurchaseCareSchedule.id == force_schedule_id)
            )
            .one_or_none()
        )
        if probe is None:
            raise ValueError(f"Care schedule {force_schedule_id} not found")
        candidates = [(str(probe[0]), str(probe[1]))]
    else:
        rows_due = (
            db.execute(
                select(PostPurchaseCareSchedule.id, PostPurchaseCareSchedule.conversation_id)
                .where(
                    PostPurchaseCareSchedule.status == "SCHEDULED",
                    PostPurchaseCareSchedule.due_at <= now,
                )
                .order_by(PostPurchaseCareSchedule.due_at.asc())
                .limit(30)
            )
            .all()
        )
        candidates = [(str(r[0]), str(r[1])) for r in rows_due]

    items_out: list[dict[str, Any]] = []
    blocked_out: list[dict[str, Any]] = []
    for sched_id, conv_id in candidates:
        # Native DB write lock on Conversation first (matches sync.py, engine.py, and
        # followups.py lock order) to serialize concurrent SQLite & PostgreSQL callers
        # before reading fresh Conversation, schedule, Task, or Message rows.
        db.execute(
            update(Conversation)
            .where(Conversation.id == conv_id)
            .values(id=Conversation.id)
            .execution_options(synchronize_session=False)
        )
        conv = (
            db.execute(
                select(Conversation)
                .where(Conversation.id == conv_id)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        row = (
            db.execute(
                select(PostPurchaseCareSchedule)
                .where(PostPurchaseCareSchedule.id == sched_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        if row is None:
            db.commit()
            continue
        allowed_statuses = ("SCHEDULED", "DRAFT_CREATED") if force_schedule_id else ("SCHEDULED",)
        if row.status not in allowed_statuses:
            db.commit()
            continue
        from app.autosale.inbox_pro import customer_opted_out, customer_sales_facts

        if (conv is None or row.account_id != conv.account_id or customer_opted_out(db, conv.id)
                or customer_sales_facts(db, conv.id).get("opt_out")):
            row.status = "CANCELLED"
            row.updated_at = now
            db.commit()
            continue

        acc = (
            db.execute(
                select(Account)
                .where(Account.id == conv.account_id)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        text_body = (row.draft_text or "").strip() or build_post_purchase_care_message(
            milestone_type=row.milestone_type,
            customer_name=row.customer_name or conv.customer_name or "anh/chị",
            sku=row.sku,
            order_code=row.order_code,
        )

        from app.autosale.inbox_control import (
            effective_ai_policy,
            evaluate_verified_customer_ai_ownership,
            is_anyone_typing_on_conversation,
        )
        from app.autosale.inbox_pro import is_conversation_human_yielding
        from app.core.models import ChannelType, ConversationContext

        ai_policy = effective_ai_policy(db, conv.account_id)
        if ai_policy.profile == "warranty" or not ai_policy.allow_draft:
            db.rollback()
            blocked_out.append(
                {
                    "id": row.id,
                    "conversation_id": conv.id,
                    "milestone_type": row.milestone_type,
                    "status": "BLOCKED_WARRANTY_POLICY",
                    "action": "BLOCKED_WARRANTY_POLICY",
                }
            )
            continue

        if conv.channel_type == ChannelType.TIKTOK.value:
            db.rollback()
            blocked_out.append(
                {
                    "id": row.id,
                    "conversation_id": conv.id,
                    "milestone_type": row.milestone_type,
                    "status": "BLOCKED_UNSUPPORTED_CHANNEL",
                    "action": "BLOCKED_UNSUPPORTED_CHANNEL",
                }
            )
            continue

        conv_ctx = db.get(ConversationContext, conv.id, populate_existing=True)
        if conv_ctx is not None and conv_ctx.peer_kind == "GROUP":
            db.rollback()
            blocked_out.append(
                {
                    "id": row.id,
                    "conversation_id": conv.id,
                    "milestone_type": row.milestone_type,
                    "status": "BLOCKED_GROUP_THREAD",
                    "action": "BLOCKED_GROUP_THREAD",
                }
            )
            continue

        peer_owner_block, _peer_cid = evaluate_verified_customer_ai_ownership(
            db, conv, read_only=True
        )

        stop_all_now = is_stop_all_enabled(db, for_share=True)
        can_auto_queue = (
            autonomous_send
            and ai_policy.mode == "inherit"
            and ai_policy.allow_auto_send
            and ai_policy.block_reason is None
            and not stop_all_now
            and not is_anyone_typing_on_conversation(conv.id)
            and not is_conversation_human_yielding(db, conv.id, cleanup_expired=False)
            and peer_owner_block is None
            and acc is not None
            and acc.status == AccountStatus.ACTIVE.value
            and not acc.stop_flag
            and acc.messenger_mode == MessengerMode.AI_AUTO.value
            and conv.handoff_state == HandoffState.AI_AUTO.value
            and conv.sync_state == SyncState.READY.value
        )

        label_vi = "Hỏi thăm 3 ngày & Xin Feedback" if row.milestone_type == MILESTONE_DAY_3 else "Nhắc vệ sinh & Tra keo 6 tháng"
        src_key = f"br:care:{row.id}"

        if can_auto_queue:
            idem_key = f"care:{row.id}"
            existing_task = (
                db.execute(
                    select(Task)
                    .where(Task.idempotency_key == idem_key)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            if existing_task is not None:
                if existing_task.status == TaskStatus.PENDING.value and row.status in ("SCHEDULED", "DRAFT_CREATED"):
                    row.status = "QUEUED"
                    row.updated_at = now
                    db.commit()
                else:
                    db.commit()
                continue
            task_id = f"tsk_care_{uuid.uuid4().hex[:10]}"
            disp_id = f"dsp_care_{uuid.uuid4().hex[:10]}"
            db.add(
                Task(
                    id=task_id,
                    account_id=conv.account_id,
                    conversation_id=conv.id,
                    origin=TaskOrigin.AI.value,
                    type=TaskType.MESSENGER_SEND.value,
                    priority=8,
                    idempotency_key=idem_key,
                    status=TaskStatus.PENDING.value,
                    expected_handoff_v=conv.handoff_version,
                    expected_context_v=conv.context_version,
                    payload_json=json.dumps(
                        {
                            "text": text_body,
                            "external_thread_id": conv.external_thread_id,
                            "dispatch_id": disp_id,
                        },
                        ensure_ascii=False,
                    ),
                    created_at=now,
                )
            )
            db.flush()
            db.add(
                OutboundDispatch(
                    dispatch_id=disp_id,
                    task_id=task_id,
                    channel_type=conv.channel_type,
                    account_id=conv.account_id,
                    source_id=src_key,
                    delivery_status="queued",
                    created_at=now,
                )
            )
            row.draft_text = text_body
            row.status = "QUEUED"
            row.updated_at = now
        else:
            existing_msg = (
                db.execute(
                    select(Message)
                    .where(Message.source_id == src_key)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            row.draft_text = text_body
            if existing_msg is None:
                db.add(
                    Message(
                        id=f"msg_care_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=conv.channel_type,
                        account_id=conv.account_id,
                        external_msg_id=f"m_care_{row.id}",
                        sender_origin=SenderOrigin.AI.value,
                        source_id=src_key,
                        content_text=f"[NHÁP CHĂM SÓC SAU BÁN — {label_vi.upper()}]\n{text_body}",
                        created_at=now,
                    )
                )
            row.status = "DRAFT_CREATED"
            row.updated_at = now

        item_summary = {
            "id": row.id,
            "conversation_id": conv.id,
            "customer_name": row.customer_name,
            "milestone_type": row.milestone_type,
            "status": row.status,
        }
        db.commit()
        items_out.append(item_summary)

    return {
        "ok": True,
        "processed_count": len(items_out),
        "blocked_count": len(blocked_out),
        "items": items_out + blocked_out,
    }


def cancel_post_purchase_care(db: Session, *, schedule_id: str) -> PostPurchaseCareSchedule:
    probe = (
        db.execute(
            select(PostPurchaseCareSchedule.id, PostPurchaseCareSchedule.conversation_id)
            .where(PostPurchaseCareSchedule.id == schedule_id)
        )
        .one_or_none()
    )
    if probe is None:
        raise ValueError(f"Care schedule {schedule_id} not found")
    conv_id = str(probe[1])

    # Serialize with trigger_or_process_due_care_schedules in identical lock order:
    # Conversation (native no-op UPDATE for SQLite & PostgreSQL) -> PostPurchaseCareSchedule.
    db.execute(
        update(Conversation)
        .where(Conversation.id == conv_id)
        .values(id=Conversation.id)
        .execution_options(synchronize_session=False)
    )
    row = (
        db.execute(
            select(PostPurchaseCareSchedule)
            .where(PostPurchaseCareSchedule.id == schedule_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if row is None:
        raise ValueError(f"Care schedule {schedule_id} not found")

    now = utcnow()
    idem_key = f"care:{row.id}"
    upd = cast(
        CursorResult[Any],
        db.execute(
            update(Task)
            .where(
                Task.idempotency_key == idem_key,
                Task.account_id == row.account_id,
                Task.conversation_id == row.conversation_id,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .values(
                status=TaskStatus.CANCELLED_STALE.value,
                error_message="Post-purchase care cancelled",
            )
            .execution_options(synchronize_session=False)
        ),
    )
    if (upd.rowcount or 0) > 0:
        cancelled_task_ids = select(Task.id).where(
            Task.idempotency_key == idem_key,
            Task.account_id == row.account_id,
            Task.conversation_id == row.conversation_id,
            Task.status == TaskStatus.CANCELLED_STALE.value,
        )
        db.execute(
            update(OutboundDispatch)
            .where(
                OutboundDispatch.task_id.in_(cancelled_task_ids),
                OutboundDispatch.account_id == row.account_id,
                OutboundDispatch.delivery_status == "queued",
            )
            .values(delivery_status="cancelled")
            .execution_options(synchronize_session=False)
        )

    if row.status in ("SCHEDULED", "DRAFT_CREATED", "QUEUED"):
        row.status = "CANCELLED"
        row.updated_at = now
    db.commit()
    return row


def _has_valid_care_receipt(dispatch: OutboundDispatch | None) -> bool:
    if dispatch is None or not isinstance(dispatch.external_msg_id, str):
        return False
    cleaned = dispatch.external_msg_id.strip()
    return bool(cleaned) and cleaned.lower() not in ("none", "null")


def project_care_status(
    stored_status: str,
    task: Task | None,
    dispatch: OutboundDispatch | None,
) -> str:
    if task is None:
        if stored_status in ("SCHEDULED", "DRAFT_CREATED", "CANCELLED"):
            return stored_status
        if stored_status in ("SENT", "QUEUED"):
            return "UNCONFIRMED"
        return stored_status

    t_st = (task.status or "").strip().upper()
    d_st = (dispatch.delivery_status or "").strip().lower() if dispatch is not None else None

    if t_st == TaskStatus.UNCERTAIN.value or d_st == "uncertain":
        return "UNCERTAIN"
    if t_st == TaskStatus.SENDING.value:
        return "SENDING" if d_st in (None, "sending", "queued") else "UNCONFIRMED"
    if d_st == "sending":
        return "SENDING" if t_st in (TaskStatus.PENDING.value, TaskStatus.LEASED.value) else "UNCONFIRMED"
    if t_st == TaskStatus.SUCCEEDED.value:
        if dispatch is not None and d_st == "sent" and _has_valid_care_receipt(dispatch):
            return "SENT"
        return "UNCONFIRMED"
    if d_st == "sent":
        return "UNCONFIRMED"
    if t_st == TaskStatus.FAILED.value:
        return "FAILED" if d_st in (None, "failed", "queued") else "UNCONFIRMED"
    if t_st == TaskStatus.CANCELLED_STALE.value:
        return "CANCELLED" if d_st in (None, "cancelled") else "UNCONFIRMED"
    if t_st in (TaskStatus.PENDING.value, TaskStatus.LEASED.value):
        return "QUEUED" if (dispatch is not None and d_st == "queued") else "UNCONFIRMED"
    return "UNCONFIRMED"


def list_post_purchase_care_schedules(
    db: Session,
    *,
    conversation_id: str | None = None,
    limit: int = 60,
) -> list[dict[str, Any]]:
    if not inspect(db.connection()).has_table(PostPurchaseCareSchedule.__tablename__):
        return []
    stmt = select(PostPurchaseCareSchedule)
    if conversation_id:
        stmt = stmt.where(PostPurchaseCareSchedule.conversation_id == conversation_id)
    rows = (
        db.execute(
            stmt.order_by(PostPurchaseCareSchedule.due_at.asc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    if not rows:
        return []

    idem_keys = [f"care:{r.id}" for r in rows]
    task_rows = (
        db.execute(
            select(Task)
            .where(Task.idempotency_key.in_(idem_keys))
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    tasks_by_key: dict[str, Task] = {t.idempotency_key: t for t in task_rows}

    dispatches_by_task: dict[str, list[OutboundDispatch]] = {}
    if task_rows:
        task_ids = [t.id for t in task_rows]
        disp_rows = (
            db.execute(
                select(OutboundDispatch)
                .where(OutboundDispatch.task_id.in_(task_ids))
                .order_by(OutboundDispatch.created_at.desc())
                .execution_options(populate_existing=True)
            )
            .scalars()
            .all()
        )
        for d in disp_rows:
            dispatches_by_task.setdefault(d.task_id, []).append(d)

    out: list[dict[str, Any]] = []
    for r in rows:
        raw_task = tasks_by_key.get(f"care:{r.id}")
        matched_task = (
            raw_task
            if (
                raw_task is not None
                and raw_task.account_id == r.account_id
                and raw_task.conversation_id == r.conversation_id
            )
            else None
        )
        expected_src = f"br:care:{r.id}"
        matched_dispatch: OutboundDispatch | None = None
        if matched_task is not None:
            for d in dispatches_by_task.get(matched_task.id, ()):
                if d.account_id == r.account_id and d.source_id == expected_src:
                    matched_dispatch = d
                    break

        projected_status = project_care_status(r.status, matched_task, matched_dispatch)
        out.append(
            {
                "id": r.id,
                "conversation_id": r.conversation_id,
                "account_id": r.account_id,
                "customer_name": r.customer_name,
                "order_code": r.order_code or "",
                "sku": r.sku or "",
                "milestone_type": r.milestone_type,
                "milestone_label": (
                    "Sau 3 ngày: Hỏi thăm & Xin ảnh Feedback"
                    if r.milestone_type == MILESTONE_DAY_3
                    else "Sau 6 tháng: Vệ sinh & Tra keo Miễn phí"
                ),
                "due_at": r.due_at.strftime("%H:%M %d/%m/%Y") if r.due_at else "",
                "status": projected_status,
                "draft_text": r.draft_text or "",
            }
        )
    return out


# ==================== B5: AI Sales Quality Assurance (QA Coach) ====================

_PRICE_OBJECTION_KWS = ("đắt", "cao quá", "bớt", "fix", "giảm", "thiếu tiền", "cố quá", "góp", "trả góp", "đổi máy", "thu cũ", "phân vân")
_SHOWROOM_OR_COD_KWS = ("tạ quang bửu", "trần hưng đạo", "showroom", "cửa hàng", "qua shop", "ghé shop", "test trực tiếp", "ship cod", "đồng kiểm", "kiểm tra máy", "mở hộp")
_FINANCE_OPTION_KWS = ("trả góp", "thẻ tín dụng", "cccd", "thu cũ", "lên đời", "trợ giá", "đặt cọc", "giữ máy")
_VISUAL_PROOF_KWS = ("[ảnh đính kèm:", "spec-card", "cấu hình", "pin:", "health", "4 góc", "video test", "cl-")
_WARRANTY_KWS = ("bảo hành", "1 đổi 1", "bao test", "7 ngày", "12 bước", "vệ sinh")


def evaluate_conversation_qa(db: Session, *, conversation_id: str, commit: bool = True) -> dict[str, Any] | None:
    """
    Deterministic 100-point Sales Quality Assurance evaluator for a conversation:
    1. Speed / SLA (25 pts)
    2. Visual / Spec clarity (20 pts)
    3. Showroom / COD Inspection invitation (20 pts)
    4. Financial solution on price hesitation (20 pts)
    5. Warranty & 7-day 1-for-1 reassurance (15 pts)
    """
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return None
    if (conv.external_thread_id or "").startswith(("draft_post:", "proactive_")):
        return None

    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at.asc())
        .all()
    )
    cust_msgs = [m for m in msgs if m.sender_origin == SenderOrigin.CUSTOMER.value]
    sale_msgs = [
        m
        for m in msgs
        if m.sender_origin != SenderOrigin.CUSTOMER.value
        and not (m.content_text or "").startswith(("[AI NHÁP", "[GỢI Ý CHÀO", "[NHÁP CHĂM SÓC"))
    ]
    if not cust_msgs:
        return None

    cust_text_low = " ".join((m.content_text or "").lower() for m in cust_msgs)
    sale_text_low = " ".join((m.content_text or "").lower() for m in sale_msgs)

    # 1. Response latency (25 pts)
    resp_secs: int | None = None
    if inspect(db.connection()).has_table(ConversationSlaState.__tablename__):
        sla_row = db.get(ConversationSlaState, conv.id)
        if sla_row and sla_row.last_response_seconds is not None:
            resp_secs = int(sla_row.last_response_seconds)
    if resp_secs is None and sale_msgs and cust_msgs[0].created_at and sale_msgs[0].created_at:
        c_ts = _ensure_utc(cust_msgs[0].created_at)
        # Find first reply after first customer message
        first_after = next((sm for sm in sale_msgs if sm.created_at and _ensure_utc(sm.created_at) >= c_ts), None)
        if first_after and first_after.created_at:
            resp_secs = max(0, int((_ensure_utc(first_after.created_at) - c_ts).total_seconds()))

    missed: list[str] = []
    if not sale_msgs:
        pts_speed = 0
        missed.append("Chưa có phản hồi thực tế gửi cho khách")
    elif resp_secs is not None and resp_secs <= 300:
        pts_speed = 25
    elif resp_secs is not None and resp_secs <= 900:
        pts_speed = 18
    elif resp_secs is not None:
        pts_speed = 8
        missed.append(f"Phản hồi đầu tiên chậm ({resp_secs // 60} phút > SLA 15p)")
    else:
        pts_speed = 20

    # 2. Visual / Spec Proof (20 pts)
    has_visual_or_spec = any(k in sale_text_low for k in _VISUAL_PROOF_KWS)
    pts_visual = 20 if has_visual_or_spec else 5
    if not has_visual_or_spec:
        missed.append("Chưa gửi ảnh thật (/anh SKU), Spec-Card hoặc cấu hình chi tiết")

    # 3. Showroom / Ship COD đồng kiểm (20 pts)
    has_showroom_cod = any(k in sale_text_low for k in _SHOWROOM_OR_COD_KWS)
    pts_showroom = 20 if has_showroom_cod else 4
    if not has_showroom_cod:
        missed.append("Quên mời khách ghé Showroom test máy hoặc báo Ship COD đồng kiểm (/diachi, /shipcod)")

    # 4. Financial Option when customer hesitates on price (20 pts)
    customer_hesitated_price = any(k in cust_text_low for k in _PRICE_OBJECTION_KWS)
    has_finance_offer = any(k in sale_text_low for k in _FINANCE_OPTION_KWS)
    if not customer_hesitated_price:
        pts_finance = 20
    elif has_finance_offer:
        pts_finance = 20
    else:
        pts_finance = 0
        missed.append("Khách băn khoăn giá nhưng chưa đề xuất Trả góp (/tragop) hoặc Thu cũ lên đời (/thucu)")

    # 5. Warranty & 1-for-1 Return reassurance (15 pts)
    has_warranty = any(k in sale_text_low for k in _WARRANTY_KWS)
    pts_warranty = 15 if has_warranty else 3
    if not has_warranty:
        missed.append("Chưa nhấn mạnh cam kết Lỗi 1 đổi 1 trong 7 ngày & Bảo hành CitiLap (/baohanh)")

    total_score = min(100, pts_speed + pts_visual + pts_showroom + pts_finance + pts_warranty)
    checklist = {
        "fast_reply": pts_speed >= 18,
        "visual_or_specs": has_visual_or_spec,
        "showroom_or_cod": has_showroom_cod,
        "finance_handled": pts_finance == 20,
        "warranty_reassured": has_warranty,
    }

    if not missed:
        tip = "Tư vấn xuất sắc đủ 5 chuẩn CitiLap! Có thể lưu vào mẫu Vàng (Second Brain)."
    else:
        tip = f"Cần khắc phục ngay: {missed[0]}."
        if len(missed) > 1:
            tip += f" Bổ sung thêm: {missed[1]}."

    now = utcnow()
    outcome_str = conv.lead_outcome or "QUALIFIED"
    if inspect(db.connection()).has_table(SaleQaAuditReport.__tablename__):
        row = (
            db.query(SaleQaAuditReport)
            .filter(SaleQaAuditReport.conversation_id == conv.id)
            .first()
        )
        if row is None:
            row = SaleQaAuditReport(
                id=f"qa_{uuid.uuid4().hex[:10]}",
                conversation_id=conv.id,
                account_id=conv.account_id,
                channel_type=conv.channel_type,
                customer_name=(conv.customer_name or conv.external_thread_id or "")[:200],
                lead_outcome=outcome_str,
                overall_score=total_score,
                first_response_seconds=resp_secs,
                checklist_json=json.dumps(checklist, ensure_ascii=False),
                missed_opportunities_json=json.dumps(missed, ensure_ascii=False),
                coaching_tip=tip,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
        else:
            row.account_id = conv.account_id
            row.channel_type = conv.channel_type
            row.customer_name = (conv.customer_name or conv.external_thread_id or "")[:200]
            row.lead_outcome = outcome_str
            row.overall_score = total_score
            row.first_response_seconds = resp_secs
            row.checklist_json = json.dumps(checklist, ensure_ascii=False)
            row.missed_opportunities_json = json.dumps(missed, ensure_ascii=False)
            row.coaching_tip = tip
            row.updated_at = now
        if commit:
            db.commit()
        else:
            db.flush()

    return {
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "channel_type": conv.channel_type,
        "customer_name": conv.customer_name or conv.external_thread_id,
        "lead_outcome": outcome_str,
        "overall_score": total_score,
        "first_response_seconds": resp_secs,
        "checklist": checklist,
        "missed_opportunities": missed,
        "coaching_tip": tip,
    }


def run_daily_qa_coach_audit(
    db: Session,
    *,
    limit_conversations: int = 40,
    send_telegram: bool = False,
    telegram_notifier: TelegramNotifier | None = None,
) -> dict[str, Any]:
    """
    Audit recent customer conversations, rank per-Sale quality & top missed closing steps,
    and optionally send a concise 5-line Executive Summary to Telegram (guarded by `STOP_ALL`).
    """
    if send_telegram and is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}

    convs = (
        db.query(Conversation)
        .order_by(Conversation.created_at.desc())
        .limit(max(1, min(200, int(limit_conversations))))
        .all()
    )
    evaluated: list[dict[str, Any]] = []
    missed_counter: dict[str, int] = {}
    by_sale: dict[str, list[int]] = {}

    for c in convs:
        res = evaluate_conversation_qa(db, conversation_id=c.id, commit=False)
        if res is None:
            continue
        evaluated.append(res)
        by_sale.setdefault(res["account_id"], []).append(int(res["overall_score"]))
        for m_item in res["missed_opportunities"]:
            short_key = m_item.split("(")[0].strip()
            missed_counter[short_key] = missed_counter.get(short_key, 0) + 1

    db.commit()

    avg_score = round(sum(r["overall_score"] for r in evaluated) / len(evaluated), 1) if evaluated else 0.0
    low_score_convs = [r for r in evaluated if r["overall_score"] < 65]
    top_missed = sorted(missed_counter.items(), key=lambda kv: kv[1], reverse=True)[:3]

    sale_leaderboard = [
        {
            "account_id": acc_id,
            "conversations_audited": len(scores),
            "avg_score": round(sum(scores) / len(scores), 1),
        }
        for acc_id, scores in sorted(by_sale.items(), key=lambda kv: sum(kv[1]) / max(1, len(kv[1])), reverse=True)
    ]

    top_issue_str = (
        "; ".join(f"{k} ({v} ca)" for k, v in top_missed[:2])
        if top_missed
        else "Đội Sale tuân thủ tốt quy trình tư vấn!"
    )
    five_line_summary = (
        f"1️⃣ Đã chấm điểm: {len(evaluated)} hội thoại · Điểm TB toàn đội: {avg_score}/100\n"
        f"2️⃣ Ca cần uốn nắn (<65đ): {len(low_score_convs)} hội thoại (LOST / khách im lặng)\n"
        f"3️⃣ Lỗi hụt đơn nhiều nhất: {top_issue_str}\n"
        f"4️⃣ Sale dẫn đầu chất lượng: {sale_leaderboard[0]['account_id']} ({sale_leaderboard[0]['avg_score']}đ)"
        if sale_leaderboard
        else "1️⃣ Đã chấm điểm: 0 hội thoại\n2️⃣ Chưa có dữ liệu chat khách\n3️⃣ Hệ thống QA sẵn sàng\n4️⃣ Chưa xếp hạng Sale"
    )
    five_line_summary += "\n5️⃣ Hành động: Mở /ai-hub?tab=qa để xem từng ca & nhắc Sale dùng /anh, /diachi, /tragop!"

    telegram_sent = False
    if send_telegram:
        ntf = telegram_notifier or default_notifier
        telegram_sent = ntf.send_alert(
            title="AI QA Coach — Báo cáo Chất lượng Tư vấn Sale",
            body=five_line_summary,
            link="/ai-hub?tab=qa",
        )
        db.add(
            AuditLog(
                actor="ai_qa_coach",
                action="QA_COACH_AUDIT_TELEGRAM",
                result="SENT" if telegram_sent else "FAILED",
                details_json=json.dumps(
                    {"audited_count": len(evaluated), "avg_score": avg_score, "low_score_count": len(low_score_convs)},
                    ensure_ascii=False,
                ),
                created_at=utcnow(),
            )
        )
        db.commit()

    # Sort evaluated so lowest-scoring / LOST conversations surface first for coaching!
    evaluated.sort(key=lambda r: (0 if r["lead_outcome"] == "LOST" else 1, r["overall_score"]))

    return {
        "ok": True,
        "audited_count": len(evaluated),
        "avg_score": avg_score,
        "low_score_count": len(low_score_convs),
        "top_missed": [{"issue": k, "count": v} for k, v in top_missed],
        "sale_leaderboard": sale_leaderboard,
        "five_line_summary": five_line_summary,
        "telegram_sent": telegram_sent,
        "reports": evaluated,
    }


def get_qa_dashboard_snapshot(db: Session, *, limit: int = 40) -> dict[str, Any]:
    """Read stored `SaleQaAuditReport` rows (or run initial lightweight audit if empty) for `/ai-hub?tab=qa`."""
    if not inspect(db.connection()).has_table(SaleQaAuditReport.__tablename__):
        return {
            "audited_count": 0,
            "avg_score": 0.0,
            "low_score_count": 0,
            "top_missed": [],
            "sale_leaderboard": [],
            "reports": [],
        }
    count_existing = db.query(SaleQaAuditReport).count()
    if count_existing == 0 and db.query(Conversation).count() > 0:
        return run_daily_qa_coach_audit(db, limit_conversations=limit, send_telegram=False)

    rows = (
        db.query(SaleQaAuditReport)
        .order_by(SaleQaAuditReport.overall_score.asc(), SaleQaAuditReport.updated_at.desc())
        .limit(limit)
        .all()
    )
    reports: list[dict[str, Any]] = []
    missed_counter: dict[str, int] = {}
    by_sale: dict[str, list[int]] = {}
    for r in rows:
        try:
            missed = json.loads(r.missed_opportunities_json or "[]")
        except Exception:
            missed = []
        try:
            checklist = json.loads(r.checklist_json or "{}")
        except Exception:
            checklist = {}
        by_sale.setdefault(r.account_id, []).append(int(r.overall_score))
        for m_item in missed:
            short_key = str(m_item).split("(")[0].strip()
            missed_counter[short_key] = missed_counter.get(short_key, 0) + 1
        reports.append(
            {
                "conversation_id": r.conversation_id,
                "account_id": r.account_id,
                "channel_type": r.channel_type,
                "customer_name": r.customer_name,
                "lead_outcome": r.lead_outcome,
                "overall_score": int(r.overall_score),
                "first_response_seconds": r.first_response_seconds,
                "checklist": checklist,
                "missed_opportunities": missed,
                "coaching_tip": r.coaching_tip,
            }
        )

    avg_score = round(sum(x["overall_score"] for x in reports) / len(reports), 1) if reports else 0.0
    sale_leaderboard = [
        {
            "account_id": acc_id,
            "conversations_audited": len(scores),
            "avg_score": round(sum(scores) / len(scores), 1),
        }
        for acc_id, scores in sorted(by_sale.items(), key=lambda kv: sum(kv[1]) / max(1, len(kv[1])), reverse=True)
    ]
    top_missed = [{"issue": k, "count": v} for k, v in sorted(missed_counter.items(), key=lambda kv: kv[1], reverse=True)[:4]]
    return {
        "audited_count": len(reports),
        "avg_score": avg_score,
        "low_score_count": sum(1 for x in reports if x["overall_score"] < 65),
        "top_missed": top_missed,
        "sale_leaderboard": sale_leaderboard,
        "reports": reports,
    }
