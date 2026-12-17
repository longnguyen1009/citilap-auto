"""Offline regression tests for R1: AI Director trust boundary & Follow-up lifecycle."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.autosale.ai_director import AISalesDirector, TOOL_ARG_MODELS
from app.autosale.followups import (
    cancel_followup_schedule,
    process_due_followups,
    schedule_followups_for_conversation,
)
from app.autosale.spec_card import generate_spec_card_png, validate_persona_id
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    ensure_stop_all_flag_bootstrapped,
    lease_next_task,
    set_stop_all,
)
from app.core.kpi import tag_conversation_sales_outcome
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    FollowUpSchedule,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SyncState,
    Task,
    TaskStatus,
    utcnow,
)
from app.core.sync import (
    InboxType,
    handle_chatwoot_message_webhook,
    observe_personal_messenger_event,
)
from app.db import make_engine


def _sample_catalog_rows() -> list[dict[str, Any]]:
    return [
        {
            "sku": "TP-T14-G2",
            "model_name": "ThinkPad T14 Gen 2",
            "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 11_500_000,
            "status": "CON_HANG",
            "warranty_note": "BH 6 tháng",
            "battery_test": "Pin ~4h xem YouTube",
            "source_updated_at": "2026-11-23T01:00:00Z",
        },
        {
            "sku": "DELL-7420-COC",
            "model_name": "Dell Latitude 7420",
            "specs_summary": "i7-1185G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 12_900_000,
            "status": "DAT_COC",
            "warranty_note": "BH 6 tháng",
            "battery_test": "Pin ~5h",
            "source_updated_at": "2026-11-23T01:00:00Z",
        },
    ]


@pytest.fixture()
def r1_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r1_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_sample_catalog_rows(), fetched_at=datetime.now(UTC))

    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))

    with SessionFactory() as session:
        session.add(
            Account(
                id="acc_sale_1",
                name="Sale 1",
                channel_type=ChannelType.PERSONAL.value,
                persona_id="sale_1",
                status=AccountStatus.ACTIVE.value,
                stop_flag=False,
                messenger_mode=MessengerMode.AI_AUTO.value,
            )
        )
        session.commit()
        yield session, adapter, tmp_path

    eng.dispose()


def _make_conv(
    session: Session,
    *,
    conv_id: str,
    account_id: str = "acc_sale_1",
    handoff_state: str = HandoffState.AI_AUTO.value,
    sync_state: str = SyncState.READY.value,
    channel_type: str = ChannelType.PERSONAL.value,
    lead_outcome: str | None = "QUALIFIED",
) -> Conversation:
    conv = Conversation(
        id=conv_id,
        channel_type=channel_type,
        account_id=account_id,
        external_thread_id=f"th_{conv_id}",
        customer_name="Anh Minh",
        handoff_state=handoff_state,
        handoff_version=1,
        context_version=1,
        sync_state=sync_state,
        lead_outcome=lead_outcome,
        created_at=utcnow(),
    )
    session.add(conv)
    session.commit()
    return conv


# ==================== Part A: AI Director Trust Boundary ====================


def test_tool_registry_matches_allowed_models_and_rejects_unadvertised(r1_env) -> None:
    session, adapter, _tmp = r1_env
    advertised = {t["function"]["name"] for t in AISalesDirector.TOOL_SCHEMAS}
    assert advertised == set(TOOL_ARG_MODELS.keys())

    director = AISalesDirector(catalog_adapter=adapter)
    for unadvertised in ("copilot_compare", "copilot_installment", "search_pancake_memory", "drop_db"):
        res = director.execute_tool(
            session,
            tool_name=unadvertised,
            arguments={},
            autonomy_level="SEMI_AUTO",
        )
        assert res["ok"] is False
        assert str(res["error"]).startswith("UNKNOWN_TOOL:")


def test_planner_rejects_malformed_envelopes_and_arguments(r1_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _session, adapter, _tmp = r1_env
    director = AISalesDirector(catalog_adapter=adapter)

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-offline")

    def _run_with_payload(payload: Any) -> list[dict[str, Any]] | None:
        class _FakeResp:
            status_code = 200

            def json(self) -> Any:
                return payload

        class _FakeClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def __enter__(self) -> _FakeClient:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def post(self, *args: Any, **kwargs: Any) -> _FakeResp:
                return _FakeResp()

        monkeypatch.setattr(httpx, "Client", _FakeClient)
        return director._plan_with_9router_llm(goal="test", context_snapshot={})

    # R0-07: malformed JSON string in 200 response returns [] (never None/fallback, never {})
    assert _run_with_payload(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "schedule_or_run_followups", "arguments": "NOT_JSON"}}
                        ]
                    }
                }
            ]
        }
    ) == []

    # R0-08: JSON list arguments in 200 response rejected -> []
    assert _run_with_payload(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "schedule_or_run_followups", "arguments": "[]"}}
                        ]
                    }
                }
            ]
        }
    ) == []

    # null / bool / empty string / unknown tool / wrong param types / extra keys -> []
    bad_tool_calls = [
        {"function": {"name": "schedule_or_run_followups", "arguments": "null"}},
        {"function": {"name": "schedule_or_run_followups", "arguments": "true"}},
        {"function": {"name": "schedule_or_run_followups", "arguments": ""}},
        {"function": {"name": "schedule_or_run_followups", "arguments": []}},
        {"function": {"name": "unknown_tool", "arguments": "{}"}},
        {"function": {"name": "analyze_catalog_and_demand", "arguments": '{"days": true}'}},
        {"function": {"name": "analyze_catalog_and_demand", "arguments": '{"days": -10}'}},
        {"function": {"name": "schedule_or_run_followups", "arguments": '{"unexpected": 1}'}},
        "not-a-dict",
        {"function": "not-a-dict"},
    ]
    assert _run_with_payload({"choices": [{"message": {"tool_calls": bad_tool_calls}}]}) == []

    # Malformed top-level envelopes on HTTP 200 do not crash and return [] (no fallback mutation)
    for bad_env in (
        None,
        [],
        {"choices": "bad"},
        {"choices": []},
        {"choices": ["bad"]},
        {"choices": [{"message": None}]},
        {"choices": [{"message": {"tool_calls": "bad"}}]},
    ):
        assert _run_with_payload(bad_env) == []

    # Mixed valid + malformed: only valid tool call survives
    mixed = _run_with_payload(
        {
            "choices": [
                {
                    "message": {
                        "content": "Phân tích 14 ngày",
                        "tool_calls": [
                            {"function": {"name": "schedule_or_run_followups", "arguments": "NOT_JSON"}},
                            {"function": {"name": "analyze_catalog_and_demand", "arguments": '{"days": 14}'}},
                        ],
                    }
                }
            ]
        }
    )
    assert mixed is not None
    assert len(mixed) == 1
    assert mixed[0]["tool_name"] == "analyze_catalog_and_demand"
    assert mixed[0]["arguments"] == {"days": 14}


def test_full_cycle_does_not_fallback_to_mutations_on_rejected_llm_200(
    r1_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    End-to-end cycle regression: HTTP 200 with rejected/malformed tool_calls returns []
    and MUST NOT trigger deterministic fallback mutations in FULL_AUTO mode.
    HTTP 503 (LLM unavailable) returns None and is allowed to fall back.
    """
    session, adapter, tmp_path = r1_env
    set_stop_all(session, enabled=False, actor="test")
    _make_conv(session, conv_id="conv_cycle_guard")
    director = AISalesDirector(catalog_adapter=adapter)
    spec_dir = tmp_path / "spec_cards"

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-offline")

    def _patch_http(status_code: int, payload: Any) -> None:
        class _FakeResp:
            def __init__(self) -> None:
                self.status_code = status_code

            def json(self) -> Any:
                return payload

        class _FakeClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def __enter__(self) -> _FakeClient:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def post(self, *args: Any, **kwargs: Any) -> _FakeResp:
                return _FakeResp()

        monkeypatch.setattr(httpx, "Client", _FakeClient)

    # 1. HTTP 200 with malformed arguments -> 0 decisions, 0 followups, 0 tasks, 0 PNGs
    _patch_http(
        200,
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "schedule_or_run_followups", "arguments": "NOT_JSON"}}
                        ]
                    }
                }
            ]
        },
    )
    cyc_rejected = director.run_autonomous_cycle(session, autonomy_level="FULL_AUTO")
    assert cyc_rejected["ok"] is False
    assert cyc_rejected["used_llm_planner"] is True
    assert cyc_rejected["planner_status"] == "REJECTED_MALFORMED"
    assert cyc_rejected["audit_result"] == "PLANNER_REJECTED"
    assert cyc_rejected["decisions_count"] == 0
    assert cyc_rejected["decisions"] == []
    assert session.query(FollowUpSchedule).count() == 0
    assert session.query(Task).count() == 0
    assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []

    # 2. HTTP 503 (LLM unavailable) -> returns None -> deterministic fallback allowed
    _patch_http(503, {"error": "service unavailable"})
    cyc_fallback = director.run_autonomous_cycle(session, autonomy_level="ADVISORY")
    assert cyc_fallback["ok"] is True
    assert cyc_fallback["used_llm_planner"] is False
    assert cyc_fallback["decisions_count"] >= 2


def test_execute_tool_validates_autonomy_args_and_approve_payload(r1_env) -> None:
    session, adapter, tmp_path = r1_env
    director = AISalesDirector(catalog_adapter=adapter)
    spec_dir = tmp_path / "spec_cards"

    # R0-03: invalid autonomy rejected without side effects
    bad_auto = director.execute_tool(
        session,
        tool_name="generate_spec_card",
        arguments={"sku": "TP-T14-G2", "persona_id": "sale_1"},
        autonomy_level="INVALID",
    )
    assert bad_auto["ok"] is False
    assert "INVALID_AUTONOMY_LEVEL" in bad_auto["error"]
    assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []

    # run_autonomous_cycle must reject unknown autonomy level (never upgrade to SEMI_AUTO)
    with pytest.raises(ValueError, match="INVALID_AUTONOMY_LEVEL"):
        director.run_autonomous_cycle(session, autonomy_level="SUPER_GOD_MODE")

    # Direct execute_tool rejects non-object arguments and invalid param types
    res_list = director.execute_tool(
        session,
        tool_name="analyze_catalog_and_demand",
        arguments=[],  # type: ignore[arg-type]
        autonomy_level="SEMI_AUTO",
    )
    assert res_list["ok"] is False
    assert "INVALID_ARGUMENTS" in res_list["error"]

    res_bool = director.execute_tool(
        session,
        tool_name="analyze_catalog_and_demand",
        arguments={"days": True},
        autonomy_level="SEMI_AUTO",
    )
    assert res_bool["ok"] is False
    assert "INVALID_ARGUMENTS" in res_bool["error"]

    # approve_and_execute_decision rejects malformed payload_json instead of coercing to {}
    bad_dec = AIAgentDecision(
        id="aid_bad_payload",
        cycle_id="cyc_1",
        tool_name="schedule_or_run_followups",
        decision_type="PROPOSED_ACTION",
        reasoning="bad",
        payload_json="NOT_JSON",
        execution_mode="ADVISORY",
        status="PROPOSED",
        created_at=utcnow(),
    )
    session.add(bad_dec)
    session.commit()
    app_res = director.approve_and_execute_decision(session, decision_id="aid_bad_payload")
    assert app_res["ok"] is False
    assert app_res["status"] == "FAILED"
    assert "INVALID_DECISION_PAYLOAD" in app_res["result"]["error"]


def test_spec_card_rejects_missing_unsellable_stale_and_persona_traversal(r1_env) -> None:
    session, adapter, tmp_path = r1_env
    director = AISalesDirector(catalog_adapter=adapter)
    spec_dir = tmp_path / "spec_cards"

    # R0-02: Missing SKU must fail, never substitute first sellable SKU
    missing = director.execute_tool(
        session,
        tool_name="generate_spec_card",
        arguments={"sku": "MISSING-SKU", "persona_id": "sale_1"},
        autonomy_level="SEMI_AUTO",
    )
    assert missing["ok"] is False
    assert missing["error"] == "SKU_NOT_FOUND:MISSING-SKU"
    assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []

    # R0-03: DAT_COC SKU must fail
    unsellable = director.execute_tool(
        session,
        tool_name="generate_spec_card",
        arguments={"sku": "DELL-7420-COC", "persona_id": "sale_1"},
        autonomy_level="SEMI_AUTO",
    )
    assert unsellable["ok"] is False
    assert "SKU_NOT_SELLABLE" in unsellable["error"]
    assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []

    # Persona path traversal rejected both in tool and shared generator
    for bad_persona in ("../../evil", "sale/1", "sale\\1", "sale.1", ""):
        res_trav = director.execute_tool(
            session,
            tool_name="generate_spec_card",
            arguments={"sku": "TP-T14-G2", "persona_id": bad_persona},
            autonomy_level="SEMI_AUTO",
        )
        assert res_trav["ok"] is False
        with pytest.raises(ValueError, match="INVALID_PERSONA_ID"):
            validate_persona_id(bad_persona)

    item = adapter.get_snapshot().items_by_sku["TP-T14-G2"]
    with pytest.raises(ValueError, match="INVALID_PERSONA_ID"):
        generate_spec_card_png(item, persona_id="../escape", output_dir=spec_dir)

    # Stale catalog rejected
    stale_time = datetime.now(UTC) - timedelta(minutes=45)
    adapter.set_snapshot_from_rows(_sample_catalog_rows(), fetched_at=stale_time)
    stale_res = director.execute_tool(
        session,
        tool_name="generate_spec_card",
        arguments={"sku": "TP-T14-G2", "persona_id": "sale_1"},
        autonomy_level="SEMI_AUTO",
    )
    assert stale_res["ok"] is False
    assert str(stale_res["error"]).startswith("CATALOG_STALE")
    assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []


# ==================== Part B: Follow-up Lifecycle ====================


@pytest.mark.parametrize(
    "case_name,stop_all,acc_status,acc_stop,acc_mode,conv_handoff,conv_sync",
    [
        ("account_paused", False, AccountStatus.PAUSED.value, False, MessengerMode.AI_AUTO.value, HandoffState.AI_AUTO.value, SyncState.READY.value),
        ("account_stop_flag", False, AccountStatus.ACTIVE.value, True, MessengerMode.AI_AUTO.value, HandoffState.AI_AUTO.value, SyncState.READY.value),
        ("global_stop_all", True, AccountStatus.ACTIVE.value, False, MessengerMode.AI_AUTO.value, HandoffState.AI_AUTO.value, SyncState.READY.value),
        ("human_active", False, AccountStatus.ACTIVE.value, False, MessengerMode.AI_AUTO.value, HandoffState.HUMAN_ACTIVE.value, SyncState.READY.value),
        ("waiting_human", False, AccountStatus.ACTIVE.value, False, MessengerMode.AI_AUTO.value, HandoffState.WAITING_HUMAN.value, SyncState.READY.value),
        ("conv_ai_draft", False, AccountStatus.ACTIVE.value, False, MessengerMode.AI_AUTO.value, HandoffState.AI_DRAFT.value, SyncState.READY.value),
        ("mode_ai_draft", False, AccountStatus.ACTIVE.value, False, MessengerMode.AI_DRAFT.value, HandoffState.AI_AUTO.value, SyncState.READY.value),
        ("sync_backfilling", False, AccountStatus.ACTIVE.value, False, MessengerMode.AI_AUTO.value, HandoffState.AI_AUTO.value, SyncState.BACKFILLING.value),
    ],
)
def test_followup_blocks_auto_queue_on_safety_gates(
    r1_env,
    case_name: str,
    stop_all: bool,
    acc_status: str,
    acc_stop: bool,
    acc_mode: str,
    conv_handoff: str,
    conv_sync: str,
) -> None:
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=stop_all, actor="test")
    acc = session.get(Account, "acc_sale_1")
    assert acc is not None
    acc.status = acc_status
    acc.stop_flag = acc_stop
    acc.messenger_mode = acc_mode
    session.commit()

    conv = _make_conv(
        session,
        conv_id=f"conv_{case_name}",
        handoff_state=conv_handoff,
        sync_state=conv_sync,
    )
    created = schedule_followups_for_conversation(session, conversation_id=conv.id)
    assert len(created) == 2
    created[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()

    res = process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    assert res["processed_count"] == 1
    assert res["items"][0]["action"] == "DRAFT_CREATED"

    session.refresh(created[0])
    assert created[0].status == "DRAFT_CREATED"
    assert session.query(Task).count() == 0
    assert session.query(OutboundDispatch).count() == 0


def test_followup_queued_status_catalog_snapshot_and_truthful_copy(r1_env) -> None:
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=False, actor="test")
    conv = _make_conv(session, conv_id="conv_eligible")

    created = schedule_followups_for_conversation(session, conversation_id=conv.id)
    assert len(created) == 2
    created[0].due_at = utcnow() - timedelta(minutes=10)
    created[1].due_at = utcnow() - timedelta(minutes=5)
    session.commit()

    res = process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    assert res["ok"] is True
    assert res["processed_count"] == 2

    for fup in created:
        session.refresh(fup)
        # R0-04: PENDING task must be marked QUEUED, never SENT
        assert fup.status == "QUEUED"
        assert fup.draft_text is not None
        # Truthful copy: no fabricated stock count, weekday, or unverified prior message
        low = fup.draft_text.lower()
        assert "1 cây" not in low
        assert "cuối tuần" not in low
        assert "hôm qua em có gửi" not in low
        assert "ThinkPad T14 Gen 2" in fup.draft_text

    # R0-05: Task has valid catalog_snapshot_json and passes make_task_validator & authorize_dispatch
    tasks = session.query(Task).order_by(Task.created_at.asc()).all()
    assert len(tasks) == 2
    validator = adapter.make_task_validator()
    for task in tasks:
        assert task.catalog_snapshot_json is not None
        snap_map = json.loads(task.catalog_snapshot_json)
        assert "TP-T14-G2" in snap_map
        v_ok, v_err = validator(task)
        assert v_ok is True, f"Unexpected catalog validation error: {v_err}"

    lk = acquire_account_lock(session, account_id="acc_sale_1", worker_id="w_test")
    assert lk is not None
    leased = lease_next_task(session, account_id="acc_sale_1", worker_id="w_test")
    assert leased is not None
    auth_ok, auth_reason = authorize_dispatch(
        session,
        task_id=leased.task_id,
        worker_id="w_test",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lk.lock_generation,
        pre_send_catalog_validator=adapter.make_task_validator(),
    )
    assert auth_ok is True, f"authorize_dispatch rejected valid follow-up task: {auth_reason}"


@pytest.mark.parametrize("change, reason", [
    ("cancel", "INBOX_V5_FOLLOWUP"), ("account", "INBOX_V5_FOLLOWUP"),
    ("stop", "INBOX_V5_STOP"), ("context", "CONTEXT_VERSION_MISMATCH"),
])
def test_followup_rechecks_after_lease(r1_env, monkeypatch, change, reason):
    from app.core.models import Message

    session, adapter, _ = r1_env
    set_stop_all(session, enabled=False, actor="test")
    conv = _make_conv(session, conv_id="buyer")
    row = schedule_followups_for_conversation(session, conversation_id=conv.id)[0]
    row.due_at = utcnow() - timedelta(minutes=1)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    lock = acquire_account_lock(session, account_id=conv.account_id, worker_id="worker")
    lease = lease_next_task(session, account_id=conv.account_id, worker_id="worker")
    assert lease and lock
    if change == "cancel":
        row.status = "CANCELLED_MANUAL"
    elif change == "account":
        session.add(Account(id="acc_sale_2", name="Sale 2", channel_type="PERSONAL", persona_id="sale_2"))
        session.flush()
        row.account_id = "acc_sale_2"
    elif change == "context":
        conv.context_version += 1
    else:
        monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
        session.add(Message(id="stop", conversation_id=conv.id, external_msg_id="stop",
                            account_id=conv.account_id, channel_type=conv.channel_type,
                            sender_origin="CUSTOMER", content_text="Đừng nhắn nữa"))
    session.commit()
    assert authorize_dispatch(
        session, task_id=lease.task_id, worker_id="worker", task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation, pre_send_catalog_validator=adapter.make_task_validator(),
    ) == (False, reason)
    assert session.get(Task, lease.task_id).status == "CANCELLED_STALE"
    assert session.query(OutboundDispatch).filter_by(task_id=lease.task_id).one().delivery_status == "cancelled"


def test_followup_stale_catalog_blocks_outbound_and_old_prices(r1_env) -> None:
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=False, actor="test")
    conv = _make_conv(session, conv_id="conv_stale_cat")
    created = schedule_followups_for_conversation(session, conversation_id=conv.id)
    created[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()

    stale_time = datetime.now(UTC) - timedelta(minutes=45)
    adapter.set_snapshot_from_rows(_sample_catalog_rows(), fetched_at=stale_time)

    res = process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    assert res["ok"] is False
    assert res["processed_count"] == 0
    assert res["blocked_count"] == 1
    assert res["items"][0]["action"] == "BLOCKED_CATALOG_STALE"

    session.refresh(created[0])
    assert created[0].status == "SCHEDULED"
    assert session.query(Task).count() == 0
    assert session.query(Message).count() == 0


def test_followup_idempotent_for_queued_and_sent_steps(r1_env) -> None:
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=False, actor="test")
    conv = _make_conv(session, conv_id="conv_idem")

    created = schedule_followups_for_conversation(session, conversation_id=conv.id)
    assert [c.step_number for c in created] == [1, 2]

    # Step 1 becomes QUEUED
    created[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    session.refresh(created[0])
    assert created[0].status == "QUEUED"

    # R0-06: Re-scheduling must NOT recreate step 1 when QUEUED
    dup_after_queued = schedule_followups_for_conversation(session, conversation_id=conv.id)
    assert dup_after_queued == []

    # Step 1 becomes SENT -> re-scheduling must still NOT recreate step 1
    created[0].status = "SENT"
    session.commit()
    dup_after_sent = schedule_followups_for_conversation(session, conversation_id=conv.id)
    assert dup_after_sent == []
    assert session.query(FollowUpSchedule).filter(FollowUpSchedule.conversation_id == conv.id).count() == 2


def test_followup_cancellation_on_reply_outcome_and_manual_preserves_sending_uncertain(r1_env) -> None:
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=False, actor="test")

    # 1. Chatwoot incoming webhook cancels QUEUED & SCHEDULED follow-ups + PENDING task
    conv_cw = _make_conv(
        session,
        conv_id="conv_cw_reply",
        channel_type=ChannelType.FANPAGE.value,
    )
    fups_cw = schedule_followups_for_conversation(session, conversation_id=conv_cw.id)
    fups_cw[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    session.refresh(fups_cw[0])
    assert fups_cw[0].status == "QUEUED"

    task_cw = session.query(Task).filter(Task.idempotency_key == f"followup:{fups_cw[0].id}").one()
    assert task_cw.status == TaskStatus.PENDING.value

    handle_chatwoot_message_webhook(
        session,
        inbox_type=InboxType.FANPAGE_NATIVE.value,
        account_id="acc_sale_1",
        external_thread_id=conv_cw.external_thread_id,
        external_msg_id="m_cust_cw_1",
        message_type="incoming",
        private=False,
        source_id=None,
        content_text="Shop ơi cho mình xem thêm ảnh máy này",
        create_ai_task_if_auto=False,
    )
    session.refresh(fups_cw[0])
    session.refresh(fups_cw[1])
    session.refresh(task_cw)
    assert fups_cw[0].status == "CANCELLED_CUSTOMER_REPLIED"
    assert fups_cw[1].status == "CANCELLED_CUSTOMER_REPLIED"
    assert task_cw.status == TaskStatus.CANCELLED_STALE.value

    # 2. Messenger observer incoming cancels QUEUED follow-up, but preserves UNCERTAIN task!
    conv_ms = _make_conv(session, conv_id="conv_ms_reply")
    fups_ms = schedule_followups_for_conversation(session, conversation_id=conv_ms.id)
    fups_ms[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    task_ms = session.query(Task).filter(Task.idempotency_key == f"followup:{fups_ms[0].id}").one()
    task_ms.status = TaskStatus.UNCERTAIN.value
    session.commit()

    observe_personal_messenger_event(
        session,
        account_id="acc_sale_1",
        external_thread_id=conv_ms.external_thread_id,
        external_msg_id="m_cust_ms_1",
        is_outgoing_on_dom=False,
        content_text="Ok em ơi anh lấy máy này",
    )
    session.refresh(fups_ms[0])
    session.refresh(fups_ms[1])
    session.refresh(task_ms)
    assert fups_ms[0].status == "CANCELLED_CUSTOMER_REPLIED"
    assert fups_ms[1].status == "CANCELLED_CUSTOMER_REPLIED"
    # UNCERTAIN task contract preserved!
    assert task_ms.status == TaskStatus.UNCERTAIN.value

    # 3. WON/LOST outcome cancels QUEUED follow-up and PENDING task
    conv_won = _make_conv(session, conv_id="conv_won_cancel")
    fups_won = schedule_followups_for_conversation(session, conversation_id=conv_won.id)
    fups_won[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    task_won = session.query(Task).filter(Task.idempotency_key == f"followup:{fups_won[0].id}").one()

    tag_conversation_sales_outcome(session, conversation_id=conv_won.id, outcome="WON", order_code="ORD-R1")
    session.refresh(fups_won[0])
    session.refresh(fups_won[1])
    session.refresh(task_won)
    assert fups_won[0].status == "CANCELLED_OUTCOME"
    assert fups_won[1].status == "CANCELLED_OUTCOME"
    assert task_won.status == TaskStatus.CANCELLED_STALE.value

    # 4. Manual single cancel cancels QUEUED + PENDING task, and refuses to overwrite SENT
    conv_man = _make_conv(session, conv_id="conv_man_cancel")
    fups_man = schedule_followups_for_conversation(session, conversation_id=conv_man.id)
    fups_man[0].due_at = utcnow() - timedelta(minutes=5)
    session.commit()
    process_due_followups(session, catalog_adapter=adapter, autonomous_send=True)
    task_man = session.query(Task).filter(Task.idempotency_key == f"followup:{fups_man[0].id}").one()

    row_c, did_cancel = cancel_followup_schedule(session, followup_id=fups_man[0].id, reason="OWNER_CANCELLED")
    assert row_c is not None and did_cancel is True
    assert row_c.status == "CANCELLED_MANUAL"
    session.refresh(task_man)
    assert task_man.status == TaskStatus.CANCELLED_STALE.value

    fups_man[1].status = "SENT"
    session.commit()
    row_s, did_cancel_sent = cancel_followup_schedule(session, followup_id=fups_man[1].id, reason="OWNER_CANCELLED")
    assert row_s is not None and did_cancel_sent is False
    assert row_s.status == "SENT"


def test_followup_cancellation_is_durable_across_reschedule_and_director_cycle(r1_env) -> None:
    """
    Once a conversation's follow-up steps are cancelled (by customer reply or manual cancel),
    neither schedule_followups_for_conversation nor an AI Director cycle may recreate them.
    """
    session, adapter, _tmp = r1_env
    set_stop_all(session, enabled=False, actor="test")
    director = AISalesDirector(catalog_adapter=adapter)

    # 1. Schedule -> customer inbound reply cancels both -> reschedule & Director cycle create 0 new steps
    conv_reply = _make_conv(session, conv_id="conv_durable_reply")
    fups_reply = schedule_followups_for_conversation(session, conversation_id=conv_reply.id)
    assert len(fups_reply) == 2

    observe_personal_messenger_event(
        session,
        account_id="acc_sale_1",
        external_thread_id=conv_reply.external_thread_id,
        external_msg_id="m_durable_reply_1",
        is_outgoing_on_dom=False,
        content_text="Mình nhận được thông tin rồi nhé",
    )
    for fup in fups_reply:
        session.refresh(fup)
        assert fup.status == "CANCELLED_CUSTOMER_REPLIED"

    assert schedule_followups_for_conversation(session, conversation_id=conv_reply.id) == []
    tool_res = director.execute_tool(
        session,
        tool_name="schedule_or_run_followups",
        arguments={},
        autonomy_level="SEMI_AUTO",
    )
    assert tool_res["ok"] is True
    assert tool_res["newly_scheduled"] == 0
    assert (
        session.query(FollowUpSchedule)
        .filter(FollowUpSchedule.conversation_id == conv_reply.id)
        .count()
        == 2
    )

    # 2. Schedule -> manual cancel of step 1 -> reschedule & full Director cycle do NOT recreate step 1
    conv_manual = _make_conv(session, conv_id="conv_durable_manual")
    fups_manual = schedule_followups_for_conversation(session, conversation_id=conv_manual.id)
    assert len(fups_manual) == 2

    _, cancelled = cancel_followup_schedule(
        session, followup_id=fups_manual[0].id, reason="OWNER_CANCELLED"
    )
    assert cancelled is True
    assert schedule_followups_for_conversation(session, conversation_id=conv_manual.id) == []

    cyc_res = director.run_autonomous_cycle(session, autonomy_level="SEMI_AUTO")
    assert cyc_res["ok"] is True
    assert (
        session.query(FollowUpSchedule)
        .filter(FollowUpSchedule.conversation_id == conv_manual.id)
        .count()
        == 2
    )
    assert (
        session.query(FollowUpSchedule)
        .filter(FollowUpSchedule.conversation_id == conv_reply.id)
        .count()
        == 2
    )


def test_followups_keep_gap_when_both_due_overnight(r1_env, monkeypatch):
    from app.autosale import followups
    from app.core.models import AccountSchedule

    session, _, _ = r1_env
    conv = _make_conv(session, conv_id="night")
    session.add(AccountSchedule(account_id=conv.account_id, enabled=True))
    session.commit()
    monkeypatch.setattr(followups, "utcnow", lambda: datetime(2026, 12, 16, 16, tzinfo=UTC))
    first, second = schedule_followups_for_conversation(session, conversation_id=conv.id,
                                                        step1_hours=1, step2_hours=3)
    assert first.due_at.hour == 1
    assert second.due_at - first.due_at == timedelta(hours=2)
