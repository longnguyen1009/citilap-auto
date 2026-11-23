"""
Offline automated tests for ChatbotX-inspired enhancements (Packages 1, 2, 3):
- Package 1: Smart Delay / Inbound Message Batching & Per-Contact Circuit Breaker
- Package 2: Send-Time Window, Working-Hours Response SLA & KB Retrieval Diagnostics
- Package 3: CRM Kanban Pipeline (idempotency, Truth Guardrail pricing, stuck deals, API/UI)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import app
from app.autosale.followups import schedule_followups_for_conversation
from app.autosale.pipeline import (
    create_deal_item,
    find_stuck_deals,
    list_pipeline_board,
    move_deal_stage,
)
from app.autosale.response_sla import (
    close_human_reply_sla,
    evaluate_conversation_sla,
    open_human_reply_sla,
)
from app.autosale.schedule import (
    add_working_seconds,
    calculate_next_valid_send_time,
    working_seconds_between,
)
from app.autosale.semantic_memory import (
    diagnose_kb_retrieval,
    ingest_pancake_conversations_to_kb,
)
from app.autosale.smart_delay import (
    cancel_inbound_message_batch,
    enqueue_inbound_message_batch,
    flush_due_inbound_batches,
    matches_immediate_keyword,
    try_acquire_contact_circuit,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.models import (
    Account,
    AccountSchedule,
    Base,
    ChannelType,
    Conversation,
    DealPipelineActivity,
    HandoffState,
    MessengerMode,
    SyncState,
    Task,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.db import get_db


def _make_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    return SessionLocal()


def _seed_account_and_conv(db, *, mode: str = MessengerMode.AI_AUTO.value):
    acc = Account(
        id="acc_sale_1",
        name="Sale 1",
        channel_type=ChannelType.PERSONAL.value,
        messenger_mode=mode,
    )
    conv = Conversation(
        id="conv_1",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="fb_thread_1",
        customer_name="Anh Nam",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc, conv])
    db.commit()
    return acc, conv


# ==================== Package 1 Tests ====================


def test_smart_delay_coalesces_burst_and_flushes_single_task():
    db = _make_session()
    _seed_account_and_conv(db)
    t0 = datetime(2026, 6, 1, 3, 0, 0, tzinfo=timezone.utc)

    r1 = enqueue_inbound_message_batch(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        message_id="m1",
        content_text="shop ơi",
        delay_seconds=8,
        now_utc=t0,
        commit=True,
    )
    assert r1.action == "BUFFERED"
    assert r1.message_count == 1

    # Second message 4s later extends window
    r2 = enqueue_inbound_message_batch(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        message_id="m2",
        content_text="con thinkpad x1 còn không?",
        delay_seconds=8,
        now_utc=t0 + timedelta(seconds=4),
        commit=True,
    )
    assert r2.action == "BUFFERED"
    assert r2.message_count == 2
    assert "shop ơi\ncon thinkpad x1 còn không?" == r2.combined_text

    # Not due yet at t0 + 10s (due at t0 + 12s)
    early = flush_due_inbound_batches(db, now_utc=t0 + timedelta(seconds=10))
    assert early["flushed_count"] == 0

    # Due at t0 + 13s -> creates 1 coalesced AI task
    due = flush_due_inbound_batches(db, now_utc=t0 + timedelta(seconds=13))
    assert due["flushed_count"] == 1
    assert due["tasks_created"] == 1
    tasks = db.query(Task).filter(Task.conversation_id == "conv_1").all()
    assert len(tasks) == 1
    assert "thinkpad x1" in (tasks[0].payload_json or "").lower()


def test_smart_delay_immediate_keyword_and_media_only_and_cancel():
    db = _make_session()
    _seed_account_and_conv(db)
    t0 = datetime(2026, 6, 1, 3, 0, 0, tzinfo=timezone.utc)

    # Media-only without text is skipped
    media_res = enqueue_inbound_message_batch(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        message_id="m_img",
        content_text="",
        has_attachments=True,
        delay_seconds=8,
        now_utc=t0,
        commit=True,
    )
    assert media_res.action == "SKIPPED_MEDIA_ONLY"

    # High-intent Vietnamese keyword bypasses delay
    assert matches_immediate_keyword("Cho anh STK đặt cọc luôn em ơi")
    imm = enqueue_inbound_message_batch(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        message_id="m_imm",
        content_text="Cho anh STK đặt cọc luôn em ơi",
        delay_seconds=8,
        now_utc=t0,
        commit=True,
    )
    assert imm.action == "IMMEDIATE"

    # Buffer then cancel on human takeover
    buf = enqueue_inbound_message_batch(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        message_id="m_buf",
        content_text="hello shop",
        delay_seconds=8,
        now_utc=t0 + timedelta(seconds=20),
        commit=True,
    )
    assert buf.action == "BUFFERED"
    assert cancel_inbound_message_batch(db, conversation_id="conv_1", commit=True) is True
    after_cancel = flush_due_inbound_batches(db, now_utc=t0 + timedelta(seconds=60))
    assert after_cancel["flushed_count"] == 0


def test_per_contact_circuit_breaker_trips_and_recovers():
    db = _make_session()
    t0 = datetime(2026, 6, 1, 3, 0, 0, tzinfo=timezone.utc)

    for i in range(3):
        res = try_acquire_contact_circuit(
            db,
            rule_key="followup_send",
            contact_key="conv_spam",
            limit=3,
            window_seconds=60,
            now_utc=t0 + timedelta(seconds=i),
            commit=True,
        )
        assert res.allowed is True

    tripped = try_acquire_contact_circuit(
        db,
        rule_key="followup_send",
        contact_key="conv_spam",
        limit=3,
        window_seconds=60,
        now_utc=t0 + timedelta(seconds=10),
        commit=True,
    )
    assert tripped.allowed is False
    assert tripped.tripped_count == 1

    # Window expires after 60s -> allowed again
    recovered = try_acquire_contact_circuit(
        db,
        rule_key="followup_send",
        contact_key="conv_spam",
        limit=3,
        window_seconds=60,
        now_utc=t0 + timedelta(seconds=65),
        commit=True,
    )
    assert recovered.allowed is True
    assert recovered.run_count == 1


# ==================== Package 2 Tests ====================


def test_send_time_window_shifts_night_and_lunch_to_working_hours():
    db = _make_session()
    _seed_account_and_conv(db)
    sched = AccountSchedule(
        account_id="acc_sale_1",
        enabled=True,
        timezone_offset_hours=7,
        work_start_hour=8,
        work_end_hour=22,
        break_start_hour=12,
        break_end_hour=13,
        golden_hours_csv="11,20,21",
    )
    db.add(sched)
    db.commit()

    # 2026-06-01 19:30 UTC == 2026-06-02 02:30 VN (night) -> should shift to 2026-06-02 08:00 VN (01:00 UTC)
    night_utc = datetime(2026, 6, 1, 19, 30, 0, tzinfo=timezone.utc)
    shifted = calculate_next_valid_send_time(db, account_id="acc_sale_1", base_utc=night_utc)
    shifted_vn = shifted + timedelta(hours=7)
    assert shifted_vn.hour == 8
    assert shifted_vn.minute == 0

    # 2026-06-02 05:20 UTC == 12:20 VN (lunch break) -> shifts to 13:00 VN (06:00 UTC)
    lunch_utc = datetime(2026, 6, 2, 5, 20, 0, tzinfo=timezone.utc)
    shifted_lunch = calculate_next_valid_send_time(db, account_id="acc_sale_1", base_utc=lunch_utc)
    assert (shifted_lunch + timedelta(hours=7)).hour == 13

    # Follow-up scheduler uses Send-Time Window cleanly
    fups = schedule_followups_for_conversation(db, conversation_id="conv_1", step1_hours=24, step2_hours=72)
    assert len(fups) == 2


def test_working_hours_response_sla_lifecycle():
    db = _make_session()
    _seed_account_and_conv(db)
    sched = AccountSchedule(
        account_id="acc_sale_1",
        enabled=True,
        timezone_offset_hours=7,
        work_start_hour=9,
        work_end_hour=18,
        break_start_hour=12,
        break_end_hour=12,  # no lunch break
    )
    db.add(sched)
    db.commit()

    # Customer messages at 02:00 VN (19:00 UTC prev day) -> SLA clock starts at 09:00 VN (02:00 UTC)
    msg_utc = datetime(2026, 6, 1, 19, 0, 0, tzinfo=timezone.utc)
    sla = open_human_reply_sla(
        db,
        conversation_id="conv_1",
        account_id="acc_sale_1",
        target_seconds=900,  # 15 min
        now_utc=msg_utc,
        commit=True,
    )
    assert sla is not None
    due_vn = sla.response_due_at + timedelta(hours=7)
    assert due_vn.hour == 9 and due_vn.minute == 15

    # At 09:05 VN -> OK
    ev_ok = evaluate_conversation_sla(sla, now_utc=datetime(2026, 6, 2, 2, 5, 0, tzinfo=timezone.utc))
    assert ev_ok["status"] == "OK"

    # At 09:12 VN -> BREACHING (within last 25% of 15 min)
    ev_breaching = evaluate_conversation_sla(sla, now_utc=datetime(2026, 6, 2, 2, 12, 0, tzinfo=timezone.utc))
    assert ev_breaching["status"] == "BREACHING"

    # At 09:20 VN -> BREACHED
    ev_breached = evaluate_conversation_sla(sla, now_utc=datetime(2026, 6, 2, 2, 20, 0, tzinfo=timezone.utc))
    assert ev_breached["status"] == "BREACHED"

    # Human replies at 09:10 VN -> working seconds = 600s <= 900s -> SLA met!
    closed = close_human_reply_sla(
        db,
        conversation_id="conv_1",
        now_utc=datetime(2026, 6, 2, 2, 10, 0, tzinfo=timezone.utc),
        commit=True,
    )
    assert closed is not None
    assert closed.last_response_seconds == 600
    assert closed.last_sla_met is True
    assert evaluate_conversation_sla(closed)["status"] == "CLOSED"

    # Direct helper sanity check
    assert working_seconds_between(
        db,
        account_id="acc_sale_1",
        start_utc=msg_utc,
        end_utc=datetime(2026, 6, 2, 2, 10, 0, tzinfo=timezone.utc),
    ) == 600
    assert add_working_seconds(db, account_id="acc_sale_1", start_utc=msg_utc, seconds=900) == datetime(
        2026, 6, 2, 2, 15, 0, tzinfo=timezone.utc
    )


def test_kb_retrieval_diagnostics_verdicts():
    db = _make_session()
    empty_diag = diagnose_kb_retrieval(db, query_text="pin chai không shop")
    assert empty_diag["diagnosis"] == "no_ready_examples"

    ingest_pancake_conversations_to_kb(
        db,
        conversations=[
            {
                "conversation_id": "pk_diag_1",
                "messages": [
                    {"sender": "customer", "text": "Ở tỉnh ship COD có được kiểm tra máy không?"},
                    {"sender": "sale", "text": "Dạ có ạ, bên em gửi video test máy và anh được đồng kiểm trước khi thanh toán ạ!"},
                ],
            }
        ],
    )

    hit_diag = diagnose_kb_retrieval(
        db,
        query_text="ship tỉnh COD kiểm tra máy",
        expected_text="đồng kiểm",
        min_similarity=0.05,
    )
    assert hit_diag["diagnosis"] == "ok"
    assert hit_diag["expected"]["verdict"] == "in_top_results"
    assert len(hit_diag["results"]) == 1

    # High threshold -> all_below_threshold
    thresh_diag = diagnose_kb_retrieval(
        db,
        query_text="ship tỉnh",
        expected_text="đồng kiểm",
        min_similarity=0.99,
    )
    assert thresh_diag["diagnosis"] == "all_below_threshold"
    assert thresh_diag["expected"]["verdict"] == "found_but_low_rank"


# ==================== Package 3 Tests ====================


def test_crm_pipeline_idempotency_truth_guardrail_and_stuck_deals():
    db = _make_session()
    _seed_account_and_conv(db)
    adapter = CatalogAdapter()
    sellable = adapter.get_sellable_items(limit=1)
    assert sellable, "Demo CSV catalog should have at least 1 CON_HANG item"
    sku = sellable[0].sku
    expected_price = int(sellable[0].price_vnd)

    # Create deal idempotently with Truth Guardrail price auto-fill from CatalogAdapter
    deal1, created1 = create_deal_item(
        db,
        customer_name="Anh Tuấn",
        account_id="acc_sale_1",
        stage_key="NEW_LEAD",
        sku=sku,
        conversation_id="conv_1",
        idempotency_key="conv:conv_1",
        catalog_adapter=adapter,
    )
    assert created1 is True
    assert deal1.deal_value_vnd == expected_price

    # Replay returns existing deal without duplicate
    deal2, created2 = create_deal_item(
        db,
        customer_name="Anh Tuấn",
        account_id="acc_sale_1",
        stage_key="NEW_LEAD",
        idempotency_key="conv:conv_1",
    )
    assert created2 is False
    assert deal2.id == deal1.id

    # Move stage to QUOTED_SPECCARD -> records DealPipelineActivity
    moved = move_deal_stage(db, deal_id=deal1.id, to_stage="QUOTED_SPECCARD", actor="ai_director")
    assert moved.stage_key == "QUOTED_SPECCARD"
    activities = db.query(DealPipelineActivity).filter(DealPipelineActivity.deal_id == deal1.id).all()
    assert len(activities) == 2

    # Backdate stage_entered_at by 30h -> detected as stuck
    moved.stage_entered_at = datetime.now(timezone.utc) - timedelta(hours=30)
    db.commit()
    stuck = find_stuck_deals(db, stuck_hours=24.0)
    assert len(stuck) == 1
    assert stuck[0]["id"] == deal1.id

    # Move to WON -> updates linked Conversation.lead_outcome = WON
    won_deal = move_deal_stage(db, deal_id=deal1.id, to_stage="WON", actor="owner_ui")
    assert won_deal.closed_at is not None
    conv = db.get(Conversation, "conv_1")
    assert conv is not None and conv.lead_outcome == "WON"

    board = list_pipeline_board(db)
    assert board["total_deals"] == 1
    assert board["won_value_vnd"] == expected_price
    assert board["stuck_count"] == 0


def test_webhook_sync_opens_and_closes_sla_and_respects_smart_delay(monkeypatch):
    db = _make_session()
    acc = Account(
        id="acc_fp_1",
        name="Fanpage",
        channel_type=ChannelType.FANPAGE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    db.add(acc)
    db.commit()

    monkeypatch.setattr(settings, "smart_delay_seconds", 8)
    out = handle_chatwoot_message_webhook(
        db,
        inbox_type=InboxType.FANPAGE_NATIVE.value,
        account_id="acc_fp_1",
        external_thread_id="fp_th_1",
        external_msg_id="m_1",
        message_type="incoming",
        private=False,
        source_id=None,
        content_text="shop ơi",
    )
    assert out.action == "INGESTED_INBOUND"
    # Buffered by Smart Delay -> no immediate AI task yet
    assert out.created_task_id is None

    # Human replies on Chatwoot -> cancels buffer and closes SLA
    out_h = handle_chatwoot_message_webhook(
        db,
        inbox_type=InboxType.FANPAGE_NATIVE.value,
        account_id="acc_fp_1",
        external_thread_id="fp_th_1",
        external_msg_id="m_2",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="Dạ em chào anh ạ!",
    )
    assert out_h.action == "HUMAN_TAKEOVER"


def test_api_and_ui_routes_for_packages_1_2_3(monkeypatch):
    db = _make_session()
    _seed_account_and_conv(db)
    monkeypatch.setattr(settings, "admin_api_token", "test-secret-token")

    def _override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    try:
        from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token

        csrf = issue_csrf_token("test-secret-token")
        client = TestClient(app, cookies={CSRF_COOKIE_NAME: csrf})
        headers = {"X-Admin-Token": "test-secret-token", "Accept": "application/json"}

        # Package 1: Circuit breaker status
        r_cb = client.get("/api/autosale/circuit-breaker/status", headers=headers)
        assert r_cb.status_code == 200
        assert r_cb.json()["ok"] is True

        # Package 2: SLA summary + KB Diagnostics
        r_sla = client.get("/api/autosale/sla/summary", headers=headers)
        assert r_sla.status_code == 200
        assert r_sla.json()["ok"] is True

        r_diag = client.post(
            "/api/autosale/kb/diagnose",
            data={"query": "ship cod kiểm hàng", "csrf_token": csrf},
            headers=headers,
        )
        assert r_diag.status_code == 200
        assert r_diag.json()["ok"] is True

        # Package 3: Pipeline API & Kanban UI tab
        r_deal = client.post(
            "/api/autosale/pipeline/deals",
            data={
                "customer_name": "Chị Hoa",
                "account_id": "acc_sale_1",
                "stage_key": "NEW_LEAD",
                "csrf_token": csrf,
            },
            headers=headers,
        )
        assert r_deal.status_code == 200
        deal_id = r_deal.json()["deal"]["id"]

        r_move = client.post(
            f"/api/autosale/pipeline/deals/{deal_id}/move",
            data={"to_stage": "QUOTED_SPECCARD", "csrf_token": csrf},
            headers=headers,
        )
        assert r_move.status_code == 200
        assert r_move.json()["deal"]["stage_key"] == "QUOTED_SPECCARD"

        r_board = client.get("/api/autosale/pipeline", headers=headers)
        assert r_board.status_code == 200
        assert r_board.json()["total_deals"] == 1

        # UI pages render cleanly
        ui_headers = {"X-Admin-Token": "test-secret-token"}
        assert client.get("/leads?tab=pipeline", headers=ui_headers).status_code == 200
        assert client.get("/inbox", headers=ui_headers).status_code == 200
        assert client.get("/ai-hub?tab=memory", headers=ui_headers).status_code == 200
    finally:
        app.dependency_overrides.clear()
