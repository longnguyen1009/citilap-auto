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
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 0)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 24)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)

    u_a, session_a, _ = create_desk_user(db_session, username="sale_a", display_name="Sale A")
    u_b, session_b, _ = create_desk_user(db_session, username="sale_b", display_name="Sale B")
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
    from app.core.desk_collab import get_online_eligible_sales

    assert not get_online_eligible_sales(db_session, account_id="acc_r", now=t0 + timedelta(seconds=45))
    assert session_a is not None and session_b is not None
    session_a.last_seen_at = session_b.last_seen_at = t0 + timedelta(seconds=195)
    db_session.commit()
    rotated = escalate_overdue_waiting_conversations(db_session, now=t0 + timedelta(seconds=200))
    assert c1.id in rotated
    refreshed = db_session.get(ConversationAssignment, c1.id)
    assert refreshed is not None
    assert refreshed.assigned_user_id != first_assignee_id
    assert refreshed.assigned_user_id != u_busy.id
    assert refreshed.assignment_reason == "sla_reassigned"
    assert refreshed.reassigned_count >= 1


def test_p36_first_unanswered_capacity_recovery_and_revocation(db_session, monkeypatch):
    from app.core.desk_collab import update_desk_user_policy
    from app.core.models import ConversationInboxState, ConversationInternalNote

    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 8)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 22)
    monkeypatch.setattr(settings, "sale_max_waiting_conversations", 1)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)
    now = datetime(2026, 12, 27, 3, tzinfo=UTC)
    a, sa, _ = create_desk_user(db_session, username="sale_p36_a", display_name="A")
    sa.last_seen_at = now
    c1 = _seed_conv(db_session, "acc_p36", "first")
    c2 = _seed_conv(db_session, "acc_p36", "second")
    db_session.get(Message, "m_first").created_at = now - timedelta(seconds=60)
    db_session.get(Message, "m_second").created_at = now
    db_session.commit()
    one = assign_waiting_human_conversation(db_session, c1, now=now)
    assert one.assigned_user_id == a.id
    deadline = now + timedelta(seconds=120)
    assert one.sla_deadline_at.replace(tzinfo=UTC) == deadline
    db_session.add_all([
        ConversationInternalNote(id="note36", conversation_id=c1.id, note_text="fixture"),
        ConversationInboxState(conversation_id=c1.id, is_unread=False, last_read_at=now),
        Message(id="m_follow", conversation_id=c1.id, account_id=c1.account_id,
                channel_type=c1.channel_type, external_msg_id="follow", sender_origin="CUSTOMER",
                content_text="fixture", created_at=now + timedelta(seconds=2)),
    ])
    db_session.commit()
    again = assign_waiting_human_conversation(db_session, c1, now=now + timedelta(seconds=5))
    assert again.sla_deadline_at.replace(tzinfo=UTC) == deadline
    two = assign_waiting_human_conversation(db_session, c2, now=now + timedelta(seconds=6))
    assert two.assignment_reason == "waiting_capacity" and two.assigned_user_id is None
    b, sb, _ = create_desk_user(db_session, username="sale_p36_b", display_name="B")
    sb.last_seen_at = now
    db_session.commit()
    assert escalate_overdue_waiting_conversations(db_session, now=now + timedelta(seconds=7)) == [c2.id]
    db_session.refresh(two)
    assert two.assigned_user_id == b.id
    update_desk_user_policy(db_session, a.id, explicit_account_scope=True, allowed_account_ids=[])
    escalate_overdue_waiting_conversations(db_session, now=now + timedelta(seconds=8))
    db_session.refresh(one)
    assert one.assigned_user_id is None and one.assignment_reason == "waiting_capacity"
    assert one.sla_deadline_at.replace(tzinfo=UTC) == deadline
    assert db_session.query(Task).filter_by(account_id=c1.account_id).count() == 0


def test_p36_shift_boundary_default_wait_and_morning(db_session, monkeypatch):
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 8)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 22)
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", False)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)
    close = datetime(2026, 12, 27, 15, tzinfo=UTC)
    opening = close + timedelta(hours=10)
    user, session, _ = create_desk_user(db_session, username="night36", display_name="Night")
    session.last_seen_at = close - timedelta(seconds=1)
    conv = _seed_conv(db_session, "acc_shift", "night36")
    db_session.get(Message, "m_night36").created_at = close
    db_session.commit()
    row = assign_waiting_human_conversation(db_session, conv, now=close)
    assert row.is_night_shift_queued and row.assigned_user_id is None
    assert row.sla_deadline_at.replace(tzinfo=UTC) == opening + timedelta(seconds=180)
    assert not escalate_overdue_waiting_conversations(db_session, now=close + timedelta(seconds=10))
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0
    session.last_seen_at = opening
    db_session.commit()
    assert escalate_overdue_waiting_conversations(db_session, now=opening) == [conv.id]
    db_session.refresh(row)
    assert row.assigned_user_id == user.id and not row.is_night_shift_queued


@pytest.mark.parametrize("gate", ["stop", "account", "takeover"])
def test_p36_dispatch_guard_after_ai_lease(db_session, monkeypatch, gate):
    from app.core import engine
    from app.core.models import AuditLog, TaskOrigin, TaskStatus, TaskType

    conv = _seed_conv(db_session, "acc_guard36", "guard36", handoff_state="AI_AUTO")
    task = Task(id="p36_task", account_id=conv.account_id, conversation_id=conv.id,
                origin=TaskOrigin.AI.value, type=TaskType.MESSENGER_SEND.value,
                status=TaskStatus.PENDING.value, idempotency_key="p36_fixture", payload_json="{}",
                expected_handoff_v=1, expected_context_v=1)
    db_session.add(task)
    db_session.commit()
    lock = engine.acquire_account_lock(db_session, conv.account_id, "p36_fixture", ttl_seconds=60)
    assert lock is not None
    lease = engine.lease_next_task(db_session, conv.account_id, "p36_fixture", lease_seconds=60)
    assert lease is not None
    if gate == "stop":
        monkeypatch.setattr(engine, "is_stop_all_enabled", lambda *args, **kwargs: True)
        reason = "STOP_ALL_ACTIVE"
    elif gate == "account":
        db_session.get(Account, conv.account_id).stop_flag = True
        reason = "ACCOUNT_STOPPED_OR_INACTIVE"
    else:
        conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
        reason = "HANDOFF_STATE_HUMAN_ACTIVE"
    db_session.commit()
    db_session.refresh(task)
    assert engine.authorize_dispatch(db_session, task.id, "p36_fixture", task.lease_generation,
                                     lock.lock_generation) == (False, reason)
    db_session.refresh(task)
    assert task.status != TaskStatus.SENDING.value
    entry = db_session.query(AuditLog).filter_by(task_id=task.id, action="AI_DISPATCH_BLOCKED").one()
    assert (entry.account_id, entry.actor, entry.result) == (conv.account_id, "p36_fixture", reason)
    assert entry.details_json is None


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
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 0)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 24)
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


@pytest.mark.parametrize("bulk", [False, True])
def test_p3_manual_assignment_requires_send_and_preserves_owner(db_session, bulk):
    from app.core.desk_collab import assign_conversation_from_admin_web, bulk_assign_conversations

    from app.core.desk_collab import get_ai_cancel_token, list_assignable_desk_users

    conv = _seed_conv(db_session, "acc_p3", "readonly")
    reader, _, _ = create_desk_user(
        db_session, username="p3_reader", display_name="Reader", allowed_account_ids=[conv.account_id],
        permissions={"view": True, "send": False},
    )
    actor = DeskPrincipal(user_id="p3_mgr", username="mgr", display_name="Manager",
                          role="OWNER", auth_kind="token", is_master_token=True)
    claim_conversation_for_principal(db_session, conv, actor, expected_handoff_version=1)
    token = get_ai_cancel_token(conv.id)
    assert reader.id not in {user["id"] for user in list_assignable_desk_users(db_session)}
    with pytest.raises(PermissionError):
        if bulk:
            bulk_assign_conversations(
                db_session, actor=actor, items=[{"conversation_id": conv.id, "expected_handoff_version": 2}],
                target_user_id=reader.id, confirmed=True,
            )
        else:
            assign_conversation_from_admin_web(db_session, conv, target_user_id=reader.id, expected_handoff_version=2)
    db_session.refresh(conv)
    assert get_ai_cancel_token(conv.id) == token
    assert conv.handoff_version == 2 and conv.handoff_state == "HUMAN_ACTIVE"
    assert db_session.get(ConversationAssignment, conv.id).assigned_user_id == actor.user_id
    assert db_session.query(Task).count() == 0


@pytest.mark.parametrize("bulk", [False, True])
def test_p3_shift_handover_new_turn_sla_after_previous_reply(db_session, monkeypatch, bulk):
    from app.core.desk_collab import assign_conversation_from_admin_web, bulk_assign_conversations

    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 8)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 22)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)
    now = datetime(2026, 12, 27, 4, tzinfo=UTC)
    a, sa, _ = create_desk_user(db_session, username="p3_a", display_name="A")
    b, sb, _ = create_desk_user(db_session, username="p3_b", display_name="B")
    c, sc, _ = create_desk_user(db_session, username="p3_c", display_name="C")
    conv = _seed_conv(db_session, "acc_p3", "shift", handoff_state="HUMAN_ACTIVE")
    db_session.get(Message, "m_shift").created_at = now - timedelta(minutes=10)
    prior = now - timedelta(minutes=9)
    db_session.add(ConversationAssignment(
        conversation_id=conv.id, assigned_user_id=a.id, assigned_at=prior, first_human_response_at=prior,
    ))
    for origin, when in [("HUMAN_CHATWOOT", prior), ("CUSTOMER", now)]:
        db_session.add(Message(id=origin, conversation_id=conv.id, account_id=conv.account_id,
                               channel_type=conv.channel_type, external_msg_id=origin, sender_origin=origin,
                               content_text="fixture", created_at=when))
    sa.last_seen_at = sb.last_seen_at = sc.last_seen_at = now
    db_session.commit()
    set_user_availability(db_session, a.id, "OFFLINE")
    args = dict(target_user_id=b.id, now=now + timedelta(seconds=20))
    if bulk:
        actor = DeskPrincipal(user_id="p3_mgr", username="mgr", display_name="Manager",
                              role="OWNER", auth_kind="token", is_master_token=True)
        bulk_assign_conversations(db_session, actor=actor, confirmed=True,
                                  items=[{"conversation_id": conv.id, "expected_handoff_version": 1}], **args)
    else:
        assign_conversation_from_admin_web(db_session, conv, expected_handoff_version=1, **args)
    row = db_session.get(ConversationAssignment, conv.id, populate_existing=True)
    assert row.assigned_user_id == b.id and conv.handoff_state == "WAITING_HUMAN"
    deadline = now + timedelta(seconds=180)
    assert row.sla_deadline_at.replace(tzinfo=UTC) == deadline
    sb.last_seen_at = sc.last_seen_at = deadline - timedelta(seconds=1)
    db_session.commit()
    assert not escalate_overdue_waiting_conversations(db_session, now=deadline - timedelta(seconds=1))
    assert escalate_overdue_waiting_conversations(db_session, now=deadline) == [conv.id]
    db_session.refresh(row)
    assert row.assigned_user_id == c.id and row.reassigned_count == 1
    assert row.sla_deadline_at.replace(tzinfo=UTC) == deadline + timedelta(seconds=180)
    assert not escalate_overdue_waiting_conversations(db_session, now=deadline)
    assert db_session.query(Task).count() == 0
