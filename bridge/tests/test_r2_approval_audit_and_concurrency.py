"""Offline regression tests for R2: atomic approval/reject, planner audit, follow-up concurrency, UI errors."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.autosale.ai_director import AISalesDirector
from app.autosale.followups import (
    cancel_followup_schedule,
    cancel_followups_for_conversation,
    process_due_followups,
    schedule_followups_for_conversation,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    AuditLog,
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
from app.db import make_engine
from app.supervisor import supervisor


def _sample_rows() -> list[dict[str, Any]]:
    return [
        {
            "sku": "TP-T14-R2",
            "model_name": "ThinkPad T14 Gen 2",
            "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 11_500_000,
            "status": "CON_HANG",
            "warranty_note": "BH 6 tháng",
            "battery_test": "Pin ~4h",
            "source_updated_at": "2026-11-23T01:00:00Z",
        }
    ]


@pytest.fixture()
def r2_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r2_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_sample_rows(), fetched_at=datetime.now(UTC))
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))

    with SessionFactory() as s:
        s.add(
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
        set_stop_all(s, enabled=False, actor="test")

    yield SessionFactory, adapter, tmp_path
    eng.dispose()


def _seed_decision(
    SessionFactory,
    *,
    decision_id: str,
    status: str = "PROPOSED",
    tool_name: str = "analyze_catalog_and_demand",
    payload_json: str = '{"days": 7}',
) -> None:
    with SessionFactory() as s:
        s.add(
            AIAgentDecision(
                id=decision_id,
                cycle_id="cyc_r2",
                tool_name=tool_name,
                decision_type="PROPOSED_ACTION",
                reasoning="R2 test",
                payload_json=payload_json,
                execution_mode="ADVISORY",
                status=status,
                created_at=utcnow(),
            )
        )
        s.commit()


# ==================== 1. Atomic Approval & Reject ====================


def test_two_stale_sessions_approve_same_proposed_decision_executes_once(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    _seed_decision(SessionFactory, decision_id="aid_race_1")

    director = AISalesDirector(catalog_adapter=adapter)
    calls: list[dict[str, Any]] = []

    def _pure_executor(db, *, tool_name: str, arguments: Any, autonomy_level: str) -> dict[str, Any]:
        calls.append({"tool_name": tool_name, "arguments": arguments, "autonomy_level": autonomy_level})
        return {"ok": True, "echo": tool_name}

    monkeypatch.setattr(director, "execute_tool", _pure_executor)

    # Two independent sessions both hold stale PROPOSED row in their identity maps
    s1 = SessionFactory()
    s2 = SessionFactory()
    try:
        stale_1 = s1.get(AIAgentDecision, "aid_race_1")
        stale_2 = s2.get(AIAgentDecision, "aid_race_1")
        assert stale_1 is not None and stale_1.status == "PROPOSED"
        assert stale_2 is not None and stale_2.status == "PROPOSED"

        res1 = director.approve_and_execute_decision(s1, decision_id="aid_race_1")
        res2 = director.approve_and_execute_decision(s2, decision_id="aid_race_1")

        assert res1["ok"] is True
        assert res1["status"] == "APPROVED"
        assert res2["ok"] is False
        assert res2["status"] == "APPROVED"
        assert res2["error"] == "CANNOT_APPROVE_STATUS:APPROVED"
        assert len(calls) == 1
    finally:
        s1.close()
        s2.close()


@pytest.mark.parametrize(
    "status_val",
    ["FAILED", "EXECUTING", "APPROVED", "EXECUTED", "UNCERTAIN", "REJECTED"],
)
def test_approve_rejects_non_proposed_statuses_without_retry(
    r2_db, monkeypatch: pytest.MonkeyPatch, status_val: str
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    dec_id = f"aid_no_retry_{status_val.lower()}"
    _seed_decision(SessionFactory, decision_id=dec_id, status=status_val)

    director = AISalesDirector(catalog_adapter=adapter)
    invocations = 0

    def _pure_executor(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        return {"ok": True}

    monkeypatch.setattr(director, "execute_tool", _pure_executor)

    with SessionFactory() as s:
        res = director.approve_and_execute_decision(s, decision_id=dec_id)
        assert res["ok"] is False
        assert res["status"] == status_val
        assert res["error"] == f"CANNOT_APPROVE_STATUS:{status_val}"
        assert invocations == 0


def test_approve_exception_after_claim_marks_uncertain_and_blocks_replay(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    _seed_decision(SessionFactory, decision_id="aid_crash_1")

    director = AISalesDirector(catalog_adapter=adapter)
    invocations = 0

    def _crashing_executor(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        raise RuntimeError("simulated crash after partial side effect")

    monkeypatch.setattr(director, "execute_tool", _crashing_executor)

    with SessionFactory() as s:
        res1 = director.approve_and_execute_decision(s, decision_id="aid_crash_1")
        assert res1["ok"] is False
        assert res1["status"] == "UNCERTAIN"
        assert "TOOL_EXECUTION_ERROR:RuntimeError" in res1["result"]["error"]
        assert invocations == 1

        # Replay attempt MUST be denied
        res2 = director.approve_and_execute_decision(s, decision_id="aid_crash_1")
        assert res2["ok"] is False
        assert res2["status"] == "UNCERTAIN"
        assert res2["error"] == "CANNOT_APPROVE_STATUS:UNCERTAIN"
        assert invocations == 1


def test_real_execute_tool_notifier_exception_preserves_prior_audit_and_marks_uncertain(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Using the REAL execute_tool (not mocked):
    1. In run_autonomous_cycle(SEMI_AUTO), when step 1 (analyze_catalog_and_demand) succeeds and
       step 2 (send_owner_briefing) raises RuntimeError inside notifier.send_alert, step 1's
       decision audit MUST remain persisted in DB (not wiped by step 2's rollback), and step 2
       MUST be marked UNCERTAIN (not FAILED / EXECUTED).
    2. In approve_and_execute_decision with REAL execute_tool, a RuntimeError inside
       notifier.send_alert marks the decision UNCERTAIN and blocks replay.
    """
    import app.autosale.ai_director as dir_mod

    SessionFactory, adapter, _tmp = r2_db
    director = AISalesDirector(catalog_adapter=adapter)

    monkeypatch.setattr(
        director,
        "_plan_with_9router_llm",
        lambda **kwargs: [
            {"tool_name": "analyze_catalog_and_demand", "arguments": {"days": 7}, "reasoning": "step 1"},
            {
                "tool_name": "send_owner_briefing",
                "arguments": {"title": "Brief", "summary": "Summary"},
                "reasoning": "step 2",
            },
        ],
    )

    def _boom_notify(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("telegram transport crash")

    monkeypatch.setattr(dir_mod.notifier, "send_alert", _boom_notify)

    with SessionFactory() as s:
        cyc = director.run_autonomous_cycle(s, autonomy_level="SEMI_AUTO")
        assert cyc["decisions_count"] == 2
        assert cyc["audit_result"] == "PARTIAL_FAILURE"

        db_rows = (
            s.query(AIAgentDecision)
            .filter(AIAgentDecision.cycle_id == cyc["cycle_id"])
            .order_by(AIAgentDecision.created_at.asc())
            .all()
        )
        assert len(db_rows) == 2
        by_tool = {r.tool_name: r for r in db_rows}
        assert by_tool["analyze_catalog_and_demand"].status == "EXECUTED"
        assert by_tool["analyze_catalog_and_demand"].execution_mode == "SEMI_AUTO"
        assert by_tool["send_owner_briefing"].status == "UNCERTAIN"
        assert by_tool["send_owner_briefing"].execution_mode == "SEMI_AUTO"

    # Also test approve_and_execute_decision via REAL execute_tool when notifier raises
    _seed_decision(
        SessionFactory,
        decision_id="aid_real_notify_crash",
        tool_name="send_owner_briefing",
        payload_json='{"title": "Brief", "summary": "Body"}',
    )
    with SessionFactory() as s:
        app_res = director.approve_and_execute_decision(s, decision_id="aid_real_notify_crash")
        assert app_res["ok"] is False
        assert app_res["status"] == "UNCERTAIN"
        assert "TOOL_EXECUTION_ERROR:RuntimeError" in app_res["result"]["error"]

        replay = director.approve_and_execute_decision(s, decision_id="aid_real_notify_crash")
        assert replay["ok"] is False
        assert replay["status"] == "UNCERTAIN"
        assert replay["error"] == "CANNOT_APPROVE_STATUS:UNCERTAIN"


def test_reject_is_conditional_on_proposed_and_never_overwrites_executed(r2_db) -> None:
    SessionFactory, adapter, _tmp = r2_db
    director = AISalesDirector(catalog_adapter=adapter)

    for terminal in ("APPROVED", "EXECUTED", "EXECUTING", "FAILED", "UNCERTAIN"):
        dec_id = f"aid_rej_{terminal.lower()}"
        _seed_decision(SessionFactory, decision_id=dec_id, status=terminal)
        with SessionFactory() as s:
            res = director.reject_decision(s, decision_id=dec_id)
            assert res["ok"] is False
            assert res["status"] == terminal
            assert res["error"] == f"CANNOT_REJECT_STATUS:{terminal}"
            fresh = s.execute(
                select(AIAgentDecision).where(AIAgentDecision.id == dec_id).execution_options(populate_existing=True)
            ).scalar_one()
            assert fresh.status == terminal

    # Two stale sessions rejecting PROPOSED: only first succeeds
    _seed_decision(SessionFactory, decision_id="aid_rej_race", status="PROPOSED")
    s1, s2 = SessionFactory(), SessionFactory()
    try:
        assert s1.get(AIAgentDecision, "aid_rej_race").status == "PROPOSED"
        assert s2.get(AIAgentDecision, "aid_rej_race").status == "PROPOSED"
        r1 = director.reject_decision(s1, decision_id="aid_rej_race")
        r2 = director.reject_decision(s2, decision_id="aid_rej_race")
        assert r1["ok"] is True and r1["status"] == "REJECTED"
        assert r2["ok"] is False and r2["status"] == "REJECTED"
    finally:
        s1.close()
        s2.close()


def test_malformed_persisted_payload_fails_without_calling_executor(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    _seed_decision(
        SessionFactory,
        decision_id="aid_bad_json",
        tool_name="schedule_or_run_followups",
        payload_json="[]",
    )
    director = AISalesDirector(catalog_adapter=adapter)
    invocations = 0

    def _pure_executor(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        return {"ok": True}

    monkeypatch.setattr(director, "execute_tool", _pure_executor)

    with SessionFactory() as s:
        res = director.approve_and_execute_decision(s, decision_id="aid_bad_json")
        assert res["ok"] is False
        assert res["status"] == "FAILED"
        assert "INVALID_DECISION_PAYLOAD" in res["result"]["error"]
        assert invocations == 0

        # Cannot retry FAILED decision
        res2 = director.approve_and_execute_decision(s, decision_id="aid_bad_json")
        assert res2["ok"] is False
        assert res2["error"] == "CANNOT_APPROVE_STATUS:FAILED"


# ==================== 2. Planner Audit (REJECTED_MALFORMED vs NO_ACTION vs UNAVAILABLE) ====================


def test_planner_audit_distinguishes_malformed_no_action_and_unavailable(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    director = AISalesDirector(catalog_adapter=adapter)

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-r2-test")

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

    with SessionFactory() as s:
        # 1. HTTP 200 with malformed tool_calls -> ok=False, PLANNER_REJECTED, 0 mutations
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
        r_mal = director.run_autonomous_cycle(s, autonomy_level="FULL_AUTO")
        assert r_mal["ok"] is False
        assert r_mal["used_llm_planner"] is True
        assert r_mal["planner_status"] == "REJECTED_MALFORMED"
        assert r_mal["audit_result"] == "PLANNER_REJECTED"
        assert r_mal["decisions_count"] == 0
        audit_mal = s.query(AuditLog).filter(AuditLog.action == "AI_DIRECTOR_CYCLE").order_by(AuditLog.id.desc()).first()
        assert audit_mal is not None and audit_mal.result == "PLANNER_REJECTED"

        # 2. HTTP 200 valid envelope with empty tool_calls -> ok=True, NO_ACTION, 0 mutations
        _patch_http(200, {"choices": [{"message": {"content": "Kho ổn, không cần thao tác", "tool_calls": []}}]})
        r_noop = director.run_autonomous_cycle(s, autonomy_level="FULL_AUTO")
        assert r_noop["ok"] is True
        assert r_noop["used_llm_planner"] is True
        assert r_noop["planner_status"] == "NO_ACTION"
        assert r_noop["audit_result"] == "NO_ACTION"
        assert r_noop["decisions_count"] == 0
        audit_noop = s.query(AuditLog).filter(AuditLog.action == "AI_DIRECTOR_CYCLE").order_by(AuditLog.id.desc()).first()
        assert audit_noop is not None and audit_noop.result == "NO_ACTION"

        # 3. HTTP 503 -> UNAVAILABLE -> deterministic fallback allowed
        _patch_http(503, {"error": "down"})
        r_fb = director.run_autonomous_cycle(s, autonomy_level="ADVISORY")
        assert r_fb["ok"] is True
        assert r_fb["used_llm_planner"] is False
        assert r_fb["planner_status"] == "UNAVAILABLE"
        assert r_fb["decisions_count"] >= 2


# ==================== 3. Follow-up Concurrency & Conditional Task Cancel ====================


def test_concurrent_schedule_followups_two_threads_creates_exactly_two_steps(r2_db) -> None:
    """
    Two concurrent threads / two independent Sessions calling schedule_followups_for_conversation
    simultaneously on a conversation with no cadence must serialize cleanly and produce
    exactly 2 rows ([1, 2]), preserving context_version and handoff_version.
    """
    import threading

    SessionFactory, _adapter, _tmp = r2_db
    with SessionFactory() as s:
        s.add(
            Conversation(
                id="conv_conc_sched",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_thread_id="th_conc_sched",
                customer_name="Anh Khoa",
                handoff_state=HandoffState.AI_AUTO.value,
                handoff_version=3,
                context_version=5,
                sync_state=SyncState.READY.value,
                lead_outcome="QUALIFIED",
                created_at=utcnow(),
            )
        )
        s.commit()

    barrier = threading.Barrier(2)
    counts: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker() -> None:
        with SessionFactory() as sess:
            barrier.wait(timeout=5.0)
            try:
                created = schedule_followups_for_conversation(sess, conversation_id="conv_conc_sched")
                with lock:
                    counts.append(len(created))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == [], f"Unexpected thread errors: {errors}"
    assert sorted(counts) == [0, 2]
    with SessionFactory() as verify:
        rows = (
            verify.query(FollowUpSchedule)
            .filter(FollowUpSchedule.conversation_id == "conv_conc_sched")
            .order_by(FollowUpSchedule.step_number.asc())
            .all()
        )
        assert [r.step_number for r in rows] == [1, 2]
        conv = verify.get(Conversation, "conv_conc_sched")
        assert conv is not None
        assert conv.handoff_version == 3
        assert conv.context_version == 5


def test_two_sessions_process_due_followups_with_stale_snapshot_no_duplicates(r2_db) -> None:
    SessionFactory, adapter, _tmp = r2_db
    with SessionFactory() as s:
        conv = Conversation(
            id="conv_fup_race",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_fup_race",
            customer_name="Anh Hùng",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        s.add(conv)
        s.commit()
        fups = schedule_followups_for_conversation(s, conversation_id=conv.id)
        fups[0].due_at = utcnow() - timedelta(minutes=10)
        s.commit()
        fup_id = fups[0].id

    s1, s2 = SessionFactory(), SessionFactory()
    try:
        # Both sessions hold stale SCHEDULED row in identity map
        assert s1.get(FollowUpSchedule, fup_id).status == "SCHEDULED"
        assert s2.get(FollowUpSchedule, fup_id).status == "SCHEDULED"

        r1 = process_due_followups(s1, catalog_adapter=adapter, autonomous_send=True)
        r2 = process_due_followups(s2, catalog_adapter=adapter, autonomous_send=True)

        assert r1["processed_count"] == 1
        assert r2["processed_count"] == 0

        with SessionFactory() as verify:
            assert verify.query(Task).count() == 1
            assert verify.query(OutboundDispatch).count() == 1
            assert verify.query(Message).count() == 1
            assert verify.get(FollowUpSchedule, fup_id).status == "QUEUED"
    finally:
        s1.close()
        s2.close()


@pytest.mark.parametrize("protected_status", [TaskStatus.SENDING.value, TaskStatus.UNCERTAIN.value])
def test_conditional_cancel_never_overwrites_sending_or_uncertain_from_stale_session(
    r2_db, protected_status: str
) -> None:
    SessionFactory, adapter, _tmp = r2_db
    conv_id = f"conv_prot_{protected_status.lower()}"
    with SessionFactory() as s:
        s.add(
            Conversation(
                id=conv_id,
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_thread_id=f"th_{conv_id}",
                customer_name="Chị Lan",
                handoff_state=HandoffState.AI_AUTO.value,
                handoff_version=1,
                context_version=1,
                sync_state=SyncState.READY.value,
                lead_outcome="QUALIFIED",
                created_at=utcnow(),
            )
        )
        s.commit()
        fups = schedule_followups_for_conversation(s, conversation_id=conv_id)
        fups[0].due_at = utcnow() - timedelta(minutes=5)
        s.commit()
        process_due_followups(s, catalog_adapter=adapter, autonomous_send=True)
        fup_id = fups[0].id
        task_id = s.query(Task).filter(Task.idempotency_key == f"followup:{fup_id}").one().id

    # Session 1 loads stale PENDING task; Session 2 transitions it to SENDING/UNCERTAIN
    s1, s2 = SessionFactory(), SessionFactory()
    try:
        stale_task = s1.get(Task, task_id)
        assert stale_task is not None and stale_task.status == TaskStatus.PENDING.value

        live_task = s2.get(Task, task_id)
        assert live_task is not None
        live_task.status = protected_status
        s2.commit()

        # Session 1 cancels follow-up; conditional SQL UPDATE must NOT overwrite SENDING/UNCERTAIN!
        _row, did_cancel = cancel_followup_schedule(s1, followup_id=fup_id, reason="OWNER_CANCELLED")
        assert did_cancel is True

        with SessionFactory() as verify:
            t_after = verify.get(Task, task_id)
            assert t_after is not None
            assert t_after.status == protected_status

        # Also verify cancel_followups_for_conversation respects protected status
        cancel_followups_for_conversation(s1, conversation_id=conv_id, reason="CUSTOMER_REPLIED")
        with SessionFactory() as verify:
            assert verify.get(Task, task_id).status == protected_status
    finally:
        s1.close()
        s2.close()


def test_followup_single_tx_no_processing_gap_and_error_reports_ok_false(
    r2_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    1. process_due_followups must NOT commit an intermediate PROCESSING state visible to another session.
    2. Customer inbound arriving before claim cancels the schedule so processor queues 0 tasks.
    3. When compose/DB fails with a fresh catalog, process_due_followups returns ok=False, error_count=1,
       rolls back cleanly (not stuck in PROCESSING), and creates 0 tasks/messages.
    """
    import app.autosale.followups as fup_mod
    from app.core.sync import observe_personal_messenger_event

    SessionFactory, adapter, _tmp = r2_db
    with SessionFactory() as s:
        conv = Conversation(
            id="conv_tx_atom",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_tx_atom",
            customer_name="Anh Nam",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        s.add(conv)
        s.commit()
        fups = schedule_followups_for_conversation(s, conversation_id=conv.id)
        fups[0].due_at = utcnow() - timedelta(minutes=5)
        s.commit()
        fup_id = fups[0].id

    # A. Verify no committed PROCESSING state is visible from a second session during compose
    seen_other_session_status: list[str] = []
    orig_compose = fup_mod._compose_followup_message

    def _spy_compose(*args: Any, **kwargs: Any):
        with SessionFactory() as s_other:
            row_other = s_other.get(FollowUpSchedule, fup_id)
            assert row_other is not None
            seen_other_session_status.append(row_other.status)
        return orig_compose(*args, **kwargs)

    monkeypatch.setattr(fup_mod, "_compose_followup_message", _spy_compose)
    with SessionFactory() as s:
        res_ok = process_due_followups(s, catalog_adapter=adapter, autonomous_send=True)
        assert res_ok["ok"] is True
        assert res_ok["processed_count"] == 1
    assert seen_other_session_status == ["SCHEDULED"]

    # B. Customer inbound arrives while another session holds stale SCHEDULED -> 0 tasks queued
    with SessionFactory() as s:
        conv2 = Conversation(
            id="conv_inbound_race",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_inbound_race",
            customer_name="Anh Dũng",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        s.add(conv2)
        s.commit()
        fups2 = schedule_followups_for_conversation(s, conversation_id=conv2.id)
        fups2[0].due_at = utcnow() - timedelta(minutes=5)
        s.commit()
        fup2_id = fups2[0].id

    monkeypatch.setattr(fup_mod, "_compose_followup_message", orig_compose)
    s_proc, s_inb = SessionFactory(), SessionFactory()
    try:
        assert s_proc.get(FollowUpSchedule, fup2_id).status == "SCHEDULED"
        observe_personal_messenger_event(
            s_inb,
            account_id="acc_sale_1",
            external_thread_id="th_inbound_race",
            external_msg_id="m_inb_race_1",
            is_outgoing_on_dom=False,
            content_text="Em ơi anh nhắn lại nè",
        )
        res_after_inb = process_due_followups(s_proc, catalog_adapter=adapter, autonomous_send=True)
        assert res_after_inb["ok"] is True
        assert res_after_inb["processed_count"] == 0
        with SessionFactory() as verify:
            assert verify.get(FollowUpSchedule, fup2_id).status == "CANCELLED_CUSTOMER_REPLIED"
            assert verify.query(Task).filter(Task.idempotency_key == f"followup:{fup2_id}").count() == 0
    finally:
        s_proc.close()
        s_inb.close()

    # C. Compose failure with fresh catalog returns ok=False, error_count=1, and rolls back cleanly
    with SessionFactory() as s:
        conv3 = Conversation(
            id="conv_compose_err",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_compose_err",
            customer_name="Chị Hoa",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        s.add(conv3)
        s.commit()
        fups3 = schedule_followups_for_conversation(s, conversation_id=conv3.id)
        fups3[0].due_at = utcnow() - timedelta(minutes=5)
        s.commit()
        fup3_id = fups3[0].id

    def _boom_compose(*args: Any, **kwargs: Any):
        raise RuntimeError("compose boom")

    monkeypatch.setattr(fup_mod, "_compose_followup_message", _boom_compose)
    with SessionFactory() as s:
        res_err = process_due_followups(s, catalog_adapter=adapter, autonomous_send=True)
        assert res_err["ok"] is False
        assert res_err["processed_count"] == 0
        assert res_err["error_count"] == 1
        assert res_err["items"][0]["action"] == "FAILED:RuntimeError"
        with SessionFactory() as verify:
            assert verify.get(FollowUpSchedule, fup3_id).status == "SCHEDULED"
            assert verify.query(Task).filter(Task.idempotency_key == f"followup:{fup3_id}").count() == 0


# ==================== 4. UI Error Reporting for Approve / Reject ====================


def test_ui_approve_and_reject_endpoints_do_not_flash_false_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "r2_ui.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")

    def _override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "r2_secret_token")
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login = client.post(
                "/login",
                data={"username": "admin", "password": "r2_secret_token", "next": "/ai-hub"},
                follow_redirects=False,
            )
            assert login.status_code == 303
            html = client.get("/ai-hub?tab=director").text
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
            assert m is not None
            csrf = m.group(1)

            _seed_decision(TestingSessionLocal, decision_id="aid_ui_1")

            # First approve succeeds -> kind=ok
            ok_resp = client.post(
                "/api/ai-director/decisions/aid_ui_1/approve",
                data={"csrf_token": csrf, "redirect_to": "/ai-hub?tab=director"},
                follow_redirects=False,
            )
            assert ok_resp.status_code == 303
            assert "kind=ok" in ok_resp.headers["location"]

            # Second approve fails -> kind=danger (NOT kind=ok!)
            dup_resp = client.post(
                "/api/ai-director/decisions/aid_ui_1/approve",
                data={"csrf_token": csrf, "redirect_to": "/ai-hub?tab=director"},
                follow_redirects=False,
            )
            assert dup_resp.status_code == 303
            assert "kind=danger" in dup_resp.headers["location"]

            # Rejecting an already APPROVED decision -> kind=warn (NOT kind=info / kind=ok!)
            rej_resp = client.post(
                "/api/ai-director/decisions/aid_ui_1/reject",
                data={"csrf_token": csrf, "redirect_to": "/ai-hub?tab=director"},
                follow_redirects=False,
            )
            assert rej_resp.status_code == 303
            assert "kind=warn" in rej_resp.headers["location"]

            # run-due followups flashes kind=danger when process_due_followups reports ok=False
            monkeypatch.setattr(
                api_mod.routes_autosale if hasattr(api_mod, "routes_autosale") else __import__("app.api.routes_autosale", fromlist=["process_due_followups"]),
                "process_due_followups",
                lambda *a, **kw: {"ok": False, "processed_count": 0, "blocked_count": 0, "error_count": 1, "items": []},
            )
            fup_err_resp = client.post(
                "/api/autosale/followups/run-due",
                data={"csrf_token": csrf, "redirect_to": "/ai-hub?tab=followup", "autonomous_send": "false"},
                follow_redirects=False,
            )
            assert fup_err_resp.status_code == 303
            assert "kind=danger" in fup_err_resp.headers["location"]
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()
