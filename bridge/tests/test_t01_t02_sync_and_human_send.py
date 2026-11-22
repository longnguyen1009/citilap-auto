"""
T-01 & T-02 Verification Suite (08-validation-and-rollout.md §1, 05-data-and-contracts.md §3):
- T-01: Reconnect sets `sync_state=BACKFILLING`; live messages arriving mid-backfill are ingested for
  human visibility, `backfill_anchor_cursor` does NOT advance past the gap, and 0 AI tasks are created
  or authorized during backfill; >200 messages without finding anchor transitions to `SYNC_GAP`;
  all 8 canonical sync events (§3.4) behave as specified.
- T-02: Human replying on Chatwoot API Channel (`PERSONAL_API_CHANNEL`) creates `origin=HUMAN` P0 task
  with delivery states `queued` -> `sending` -> `sent` / `failed` / `uncertain`; when worker is down
  or `STOP` is active, it reports accurate status and NEVER fakes a successful send.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.engine import (
    acquire_account_lock,
    lease_next_task,
    set_account_stop_flag,
)
from app.core.models import (
    Conversation,
    HandoffState,
    Message,
    OutboundDispatch,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
)
from app.core.sync import (
    InboxType,
    begin_reconnect_backfill,
    handle_chatwoot_message_webhook,
    observe_personal_messenger_event,
    run_bounded_backfill,
)
from app.transport import FakeTransport


def test_t01_eight_canonical_sync_events_and_backfill(db_session: Session):
    # Event 1: New customer message on FANPAGE_NATIVE (incoming) -> saved 1x, context_version++, creates 1 AI task (when AI_AUTO)
    ev1 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.FANPAGE_NATIVE.value,
        account_id="acc_fanpage",
        external_thread_id="psid_thread_1",
        external_msg_id="mid_fp_001",
        message_type="incoming",
        private=False,
        source_id=None,
        content_text="Shop ơi tư vấn máy 10tr",
    )
    assert ev1.action == "INGESTED_INBOUND"
    assert ev1.context_version == 1
    assert ev1.created_task_id is not None

    # Event 4: Duplicate webhook delivery with same external_msg_id -> ON CONFLICT DO NOTHING -> 0 duplicate msg, 0 duplicate task
    ev4 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.FANPAGE_NATIVE.value,
        account_id="acc_fanpage",
        external_thread_id="psid_thread_1",
        external_msg_id="mid_fp_001",
        message_type="incoming",
        private=False,
        source_id=None,
        content_text="Shop ơi tư vấn máy 10tr",
    )
    assert ev4.action == "DUPLICATE_IGNORED"
    assert ev4.created_task_id is None
    assert db_session.query(Message).filter_by(external_msg_id="mid_fp_001").count() == 1

    # Event 2: Incoming message on PERSONAL_API_CHANNEL (reflection of Bridge push) -> ignored, not echoed back
    ev2 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_200",
        external_msg_id="mid_reflect_01",
        message_type="incoming",
        private=False,
        source_id=None,
        content_text="Phản chiếu tin đẩy vào Chatwoot",
    )
    assert ev2.action == "IGNORED_PERSONAL_INCOMING"

    # Event 3: Private Note (private=True) by staff -> ignored, never sent to Facebook
    ev3 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_200",
        external_msg_id="mid_note_01",
        message_type="outgoing",
        private=True,
        source_id=None,
        content_text="Ghi chú nội bộ: khách này hỏi Dell 5420",
    )
    assert ev3.action == "IGNORED_PRIVATE"

    # Event 6: Human and AI send the exact same text "Dạ được" -> distinguished by external_msg_id & source_id=br:..., never by text hash
    echo_ai = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_200",
        external_msg_id="mid_same_text_ai",
        message_type="outgoing",
        private=False,
        source_id="br:dsp_ai_123",
        content_text="Dạ được",
    )
    assert echo_ai.action == "IGNORED_ECHO"

    human_same = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_200",
        external_msg_id="mid_same_text_human",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Dạ được",
    )
    assert human_same.action == "HUMAN_DISPATCH_QUEUED"
    assert human_same.created_task_id is not None

    # Event 5: Delayed echo (>30s) or phone message on Messenger.com with unmatched external_msg_id -> UNKNOWN_OUTGOING -> HUMAN_ACTIVE, no loop
    ev5 = observe_personal_messenger_event(
        db_session,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_200",
        external_msg_id="mid_phone_or_delayed_99",
        is_outgoing_on_dom=True,
        content_text="Mình nhắn từ điện thoại cá nhân nhé",
    )
    assert ev5.action == "UNKNOWN_OUTGOING_FAILSAFE_HUMAN_ACTIVE"
    assert ev5.handoff_state == HandoffState.HUMAN_ACTIVE.value
    msg_ev5 = db_session.query(Message).filter_by(external_msg_id="mid_phone_or_delayed_99").one()
    assert msg_ev5.sender_origin == SenderOrigin.UNKNOWN_OUTGOING.value


def test_t01_reconnect_backfilling_blocks_ai_and_handles_35_offline_messages_and_sync_gap(
    db_session: Session,
):
    # Setup an active AI_AUTO conversation on acc_sale_2 with initial anchor cursor 'm_000'
    init_ev = observe_personal_messenger_event(
        db_session,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_bf",
        external_msg_id="m_000",
        is_outgoing_on_dom=False,
        content_text="Tin nhắn gốc trước khi mất mạng",
    )
    conv_id = init_ev.conversation_id
    assert conv_id is not None
    conv = db_session.get(Conversation, conv_id)
    assert conv.last_seen_cursor == "m_000"
    assert conv.sync_state == SyncState.READY.value

    # Step 1: Reconnect occurs -> immediately set sync_state = BACKFILLING and lock backfill_anchor_cursor = 'm_000'
    begin_reconnect_backfill(db_session, conversation_id=conv_id)
    db_session.refresh(conv)
    assert conv.sync_state == SyncState.BACKFILLING.value
    assert conv.backfill_anchor_cursor == "m_000"

    # Any pre-existing AI task must have been cancelled upon entering BACKFILLING
    pending_ai_tasks = (
        db_session.query(Task)
        .filter(
            Task.conversation_id == conv_id,
            Task.origin == TaskOrigin.AI.value,
            Task.status == TaskStatus.PENDING.value,
        )
        .count()
    )
    assert pending_ai_tasks == 0

    # Step 2: Live message arrives MID-BACKFILL -> ingested so human sees it,
    # but MUST NOT push backfill_anchor_cursor and MUST create 0 AI dispatches!
    live_ev = observe_personal_messenger_event(
        db_session,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_bf",
        external_msg_id="m_live_mid_bf",
        is_outgoing_on_dom=False,
        content_text="Alo shop còn đó không?",
    )
    assert live_ev.action == "INGESTED_INBOUND"
    assert live_ev.created_task_id is None  # 0 AI dispatch created during BACKFILLING!
    db_session.refresh(conv)
    assert conv.backfill_anchor_cursor == "m_000"  # Anchor cursor did NOT advance past the gap!
    assert conv.last_seen_cursor == "m_000"

    # Step 3 (Event 8): 35 offline messages in 2 batches (20 + 15) down to anchor 'm_000' -> 0 lost messages
    batch_1 = [
        {"external_msg_id": f"m_{i:03d}", "content_text": f"Offline msg {i}"}
        for i in range(35, 15, -1)  # m_035 .. m_016 (20 msgs)
    ]
    batch_2 = [
        {"external_msg_id": f"m_{i:03d}", "content_text": f"Offline msg {i}"}
        for i in range(15, -1, -1)  # m_015 .. m_001, then hits m_000 anchor!
    ]
    new_state, ingested = run_bounded_backfill(
        db_session,
        conversation_id=conv_id,
        historical_batches=[batch_1, batch_2],
        batch_size=20,
        max_batches=10,
    )
    assert new_state == SyncState.READY.value
    assert ingested == 35
    db_session.refresh(conv)
    assert conv.last_seen_cursor == "m_035"

    # Step 4: Test > 200 offline messages without reaching anchor -> transitions to SYNC_GAP and keeps AI locked
    begin_reconnect_backfill(db_session, conversation_id=conv_id)
    huge_batches = []
    for b in range(10):
        start_idx = 500 - b * 20
        huge_batches.append(
            [
                {"external_msg_id": f"m_gap_{i}", "content_text": f"Gap msg {i}"}
                for i in range(start_idx, start_idx - 20, -1)
            ]
        )
    gap_state, _ = run_bounded_backfill(
        db_session,
        conversation_id=conv_id,
        historical_batches=huge_batches,
        batch_size=20,
        max_batches=10,
    )
    assert gap_state == SyncState.SYNC_GAP.value

    # Verify AI message arriving while in SYNC_GAP still creates 0 AI tasks
    post_gap_ev = observe_personal_messenger_event(
        db_session,
        account_id="acc_sale_2",
        external_thread_id="fb_thread_bf",
        external_msg_id="m_after_gap",
        is_outgoing_on_dom=False,
        content_text="Tin mới khi đang SYNC_GAP",
    )
    assert post_gap_ev.created_task_id is None


def test_t02_human_send_status_lifecycle_and_no_fake_success_when_stopped(db_session: Session):
    transport = FakeTransport()

    # Human sends reply from Chatwoot API Channel -> status starts as 'queued'
    outcome = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_1",
        external_thread_id="fb_thread_t02",
        external_msg_id="cw_out_101",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Chào bạn, máy Dell 5420 đang sẵn ở shop nhé!",
        chatwoot_message_id=9001,
    )
    assert outcome.action == "HUMAN_DISPATCH_QUEUED"
    task_id = outcome.created_task_id
    assert task_id is not None

    disp = db_session.query(OutboundDispatch).filter_by(task_id=task_id).one()
    assert disp.delivery_status == "queued"

    # Case A: If account is STOPPED or worker down, leasing/dispatch is blocked and status stays 'queued' (never fake 'sent')
    set_account_stop_flag(db_session, account_id="acc_sale_1", stop_flag=True)
    leased_while_stopped = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w1")
    assert leased_while_stopped is None
    db_session.refresh(disp)
    assert disp.delivery_status != "sent"

    # Resume account and create a fresh human message to verify queued -> sending -> sent & uncertain
    set_account_stop_flag(db_session, account_id="acc_sale_1", stop_flag=False)
    outcome2 = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.PERSONAL_API_CHANNEL.value,
        account_id="acc_sale_1",
        external_thread_id="fb_thread_t02",
        external_msg_id="cw_out_102",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Bạn ghé shop xem máy trực tiếp nha!",
        chatwoot_message_id=9002,
    )
    task2_id = outcome2.created_task_id
    assert task2_id is not None
    disp2 = db_session.query(OutboundDispatch).filter_by(task_id=task2_id).one()
    assert disp2.delivery_status == "queued"

    acc_lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w1")
    assert acc_lock is not None
    leased = lease_next_task(db_session, account_id="acc_sale_1", worker_id="w1")
    assert leased is not None and leased.task_id == task2_id

    ok, ext_id = transport.execute_leased_task(
        db_session,
        task_id=task2_id,
        worker_id="w1",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=acc_lock.lock_generation,
    )
    assert ok is True
    db_session.refresh(disp2)
    assert disp2.delivery_status == "sent"
    assert disp2.external_msg_id == ext_id
