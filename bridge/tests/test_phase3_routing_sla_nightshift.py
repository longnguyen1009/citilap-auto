"""Phase 3 offline tests: Sticky Ownership, Weighted Round-Robin, SLA escalation, Night-Shift & Team KPI."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    DeskPrincipal,
    assign_waiting_human_conversation,
    claim_conversation_for_principal,
    compute_team_kpi_report,
    create_desk_user,
    escalate_overdue_waiting_conversations,
    record_human_send_attribution,
    record_outcome_attribution,
    set_user_availability,
)
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationTagAssignment,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    utcnow,
)


def _seed_conv(
    db: Session,
    acc_id: str,
    conv_id: str,
    *,
    customer_text: str = "Em muốn xem máy trực tiếp",
    handoff_state: str = HandoffState.WAITING_HUMAN.value,
) -> Conversation:
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Page {acc_id}",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=MessengerMode.AI_AUTO.value,
        )
        db.add(acc)
        db.flush()
    conv = Conversation(
        id=conv_id,
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id=f"meta_msg:{conv_id}",
        customer_name=f"Customer {conv_id}",
        handoff_state=handoff_state,
        sync_state=SyncState.READY.value,
        handoff_version=1,
        context_version=1,
    )
    msg = Message(
        id=f"m_{conv_id}",
        conversation_id=conv.id,
        channel_type=acc.channel_type,
        account_id=acc.id,
        external_msg_id=f"ext_{conv_id}",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text=customer_text,
        created_at=utcnow(),
    )
    db.add_all([conv, msg])
    db.commit()
    return conv


def test_round_robin_busy_skip_sticky_and_sla_rotation(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", False)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)

    u_a, _, _ = create_desk_user(db_session, username="sale_a", display_name="Sale A")
    u_b, _, _ = create_desk_user(db_session, username="sale_b", display_name="Sale B")
    u_busy, _, _ = create_desk_user(db_session, username="sale_busy", display_name="Sale Busy")
    set_user_availability(db_session, u_busy.id, "BUSY_AT_COUNTER")

    t0 = utcnow()
    c1 = _seed_conv(db_session, "acc_r", "conv_r1")
    c2 = _seed_conv(db_session, "acc_r", "conv_r2")

    a1 = assign_waiting_human_conversation(db_session, c1, handoff_reason="hot_lead", now=t0)
    first_assignee_id = a1.assigned_user_id
    a2 = assign_waiting_human_conversation(db_session, c2, handoff_reason="hot_lead", now=t0 + timedelta(seconds=1))
    assert {first_assignee_id, a2.assigned_user_id} == {u_a.id, u_b.id}

    # Sticky ownership keeps c1 on the same Sale when re-routed
    a1_again = assign_waiting_human_conversation(
        db_session, c1, handoff_reason="returning", now=t0 + timedelta(seconds=10)
    )
    assert a1_again.assigned_user_id == first_assignee_id
    assert a1_again.assignment_reason == "sticky_history"

    # SLA timeout rotates c1 to the other online Sale
    rotated = escalate_overdue_waiting_conversations(db_session, now=t0 + timedelta(seconds=200))
    assert c1.id in rotated
    refreshed = db_session.get(ConversationAssignment, c1.id)
    assert refreshed is not None
    assert refreshed.assigned_user_id != first_assignee_id
    assert refreshed.assigned_user_id != u_busy.id
    assert refreshed.assignment_reason == "sla_reassigned"
    assert refreshed.reassigned_count >= 1


def test_night_shift_autopilot_morning_queue_and_team_kpi(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_stop_all(db_session, enabled=False, actor="test")
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", True)
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 8)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 22)

    # 01:00 AM VN == 18:00 UTC previous day
    night_utc = datetime(2026, 12, 22, 18, 0, 0, tzinfo=UTC)
    c_night = _seed_conv(
        db_session,
        "acc_night",
        "conv_night",
        customer_text="Sáng gửi video giúp anh nhé, SĐT 0987654321",
    )
    an = assign_waiting_human_conversation(
        db_session, c_night, handoff_reason="video_request", now=night_utc
    )
    assert an.is_night_shift_queued is True
    assert an.assignment_reason == "morning_queue"

    # Phone tag extracted and single holding message queued
    phone_tag = (
        db_session.query(ConversationTagAssignment)
        .filter_by(conversation_id=c_night.id, tag_key="co-sdt")
        .first()
    )
    assert phone_tag is not None
    assert db_session.query(Task).filter_by(conversation_id=c_night.id).count() == 1

    # Morning: Sale Minh logs in ONLINE -> queue drains & assigns cleanly
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", False)
    u_minh, _, _ = create_desk_user(db_session, username="sale_minh_m", display_name="Sale Minh")
    morning_utc = utcnow()
    drained = escalate_overdue_waiting_conversations(db_session, now=morning_utc)
    assert c_night.id in drained
    db_session.refresh(an)
    assert an.is_night_shift_queued is False
    assert an.assigned_user_id == u_minh.id

    # Claim, reply, and close WON -> Team KPI reflects attribution
    principal = DeskPrincipal(
        user_id=u_minh.id,
        username=u_minh.username,
        display_name=u_minh.display_name,
        role="SALE",
        auth_kind="desk_bearer_token",
    )
    claim_conversation_for_principal(db_session, c_night, principal, now=morning_utc + timedelta(seconds=15))
    record_human_send_attribution(
        db_session, c_night, principal, approved_ai_draft=True, now=morning_utc + timedelta(seconds=30)
    )
    c_night.lead_outcome = "WON"
    record_outcome_attribution(db_session, c_night, principal, outcome="WON")
    db_session.commit()

    kpi = compute_team_kpi_report(db_session)
    assert kpi["ok"] is True
    minh_row = next(r for r in kpi["sales"] if r["user_id"] == u_minh.id)
    assert minh_row["won_count"] == 1
    assert minh_row["ai_drafts_approved"] == 1
    assert minh_row["human_messages"] == 1
