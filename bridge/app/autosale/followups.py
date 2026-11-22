"""Feature #3: Smart Follow-up Cadence (24h / 72h drip for silent qualified conversations)."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    Conversation,
    FollowUpSchedule,
    HandoffState,
    Message,
    OutboundDispatch,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)


def schedule_followups_for_conversation(
    db: Session,
    *,
    conversation_id: str,
    step1_hours: int = 24,
    step2_hours: int = 72,
) -> list[FollowUpSchedule]:
    """Create 24h (step 1) and 72h (step 2) follow-up schedules for a non-closed conversation."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise ValueError(f"Conversation {conversation_id} not found")
    if conv.lead_outcome in ("WON", "LOST"):
        return []

    existing_steps = {
        row.step_number
        for row in db.query(FollowUpSchedule)
        .filter(
            FollowUpSchedule.conversation_id == conv.id,
            FollowUpSchedule.status.in_(["SCHEDULED", "DRAFT_CREATED"]),
        )
        .all()
    }
    now = utcnow()
    created: list[FollowUpSchedule] = []
    for step_num, hours in ((1, step1_hours), (2, step2_hours)):
        if step_num in existing_steps:
            continue
        item = FollowUpSchedule(
            id=f"fup_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            account_id=conv.account_id,
            step_number=step_num,
            due_at=now + timedelta(hours=hours),
            status="SCHEDULED",
            created_at=now,
            updated_at=now,
        )
        db.add(item)
        created.append(item)
    if created:
        db.commit()
    return created


def cancel_followups_for_conversation(
    db: Session,
    *,
    conversation_id: str,
    reason: str = "CUSTOMER_REPLIED",
) -> int:
    """Cancel all pending/draft follow-ups immediately when customer replies or deal closes."""
    rows = (
        db.query(FollowUpSchedule)
        .filter(
            FollowUpSchedule.conversation_id == conversation_id,
            FollowUpSchedule.status.in_(["SCHEDULED", "DRAFT_CREATED"]),
        )
        .all()
    )
    now = utcnow()
    for row in rows:
        row.status = (
            "CANCELLED_CUSTOMER_REPLIED"
            if reason == "CUSTOMER_REPLIED"
            else "CANCELLED_OUTCOME"
            if reason in ("WON", "LOST")
            else "CANCELLED_MANUAL"
        )
        row.cancel_reason = reason
        row.updated_at = now
    if rows:
        db.commit()
    return len(rows)


def _compose_followup_message(
    conv: Conversation,
    step_number: int,
    catalog_adapter: CatalogAdapter,
) -> tuple[str, list[str]]:
    sellable = catalog_adapter.get_sellable_items(limit=5)
    cust = conv.customer_name or "anh/chị"
    if sellable:
        top = sellable[0]
        price_str = f"{int(top.price_vnd):,}đ".replace(",", ".")
        if step_number == 1:
            txt = (
                f"Chào {cust}, hôm qua em có gửi thông tin máy bên CitiLap — hiện mẫu "
                f"{top.model_name} ({price_str}) vẫn còn sẵn 1 cây đẹp tại shop. "
                f"Anh/chị có cần em quay video test máy thực tế gửi xem trước không ạ?"
            )
        else:
            txt = (
                f"Chào {cust}, cuối tuần này anh/chị đã chọn được laptop ưng ý chưa ạ? "
                f"Bên CitiLap (23/40 Tạ Quang Bửu · citilap.vn) hỗ trợ 1 đổi 1 trong 7 ngày, ship COD đồng kiểm toàn quốc "
                f"và miễn phí nâng cấp/cài đặt tại shop — mẫu {top.model_name} ({price_str}) đang sẵn máy đẹp. Cần tư vấn thêm cứ nhắn em nhé!"
            )
        return txt, [top.sku]
    txt = (
        f"Chào {cust}, anh/chị đã chọn được mẫu laptop phù hợp chưa ạ? "
        f"Nếu cần em tư vấn thêm cấu hình hoặc quay video máy thật thì cứ nhắn em nhé!"
    )
    return txt, []


def process_due_followups(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    autonomous_send: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """
    Process due `SCHEDULED` follow-ups:
    - Cancels automatically if conversation is `WON` / `LOST`.
    - Creates Truth-Guardrail grounded follow-up draft message in Bridge `Message` table.
    - If `autonomous_send=True`, `STOP_ALL=FALSE`, and conversation is not `HUMAN_ACTIVE`,
      queues a guarded `MESSENGER_SEND` task for outbound delivery.
    """
    now = utcnow()
    due_rows = (
        db.query(FollowUpSchedule)
        .filter(
            FollowUpSchedule.status == "SCHEDULED",
            FollowUpSchedule.due_at <= now,
        )
        .order_by(FollowUpSchedule.due_at.asc())
        .limit(limit)
        .all()
    )
    processed: list[dict[str, Any]] = []
    stop_all = is_stop_all_enabled(db)

    for row in due_rows:
        conv = db.get(Conversation, row.conversation_id)
        if conv is None or conv.lead_outcome in ("WON", "LOST"):
            row.status = "CANCELLED_OUTCOME"
            row.cancel_reason = conv.lead_outcome if conv else "CONVERSATION_MISSING"
            row.updated_at = now
            processed.append({"id": row.id, "action": "CANCELLED"})
            continue

        draft_text, skus = _compose_followup_message(conv, row.step_number, catalog_adapter)
        row.draft_text = draft_text
        row.recommended_skus_json = json.dumps(skus)
        row.updated_at = now

        acc = db.get(Account, conv.account_id)
        can_auto_queue = (
            autonomous_send
            and not stop_all
            and acc is not None
            and not acc.stop_flag
            and conv.handoff_state != HandoffState.HUMAN_ACTIVE.value
        )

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
                referenced_skus_json=json.dumps(skus),
                expected_handoff_v=conv.handoff_version,
                expected_context_v=conv.context_version,
                expected_policy_v=catalog_adapter.policy_version,
                created_at=now,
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
                    created_at=now,
                )
            )
            row.status = "SENT"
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
                created_at=now,
            )
        )
        processed.append({"id": row.id, "conversation_id": conv.id, "action": action_label})

    if due_rows:
        db.commit()
    return {"ok": True, "processed_count": len(processed), "items": processed}
