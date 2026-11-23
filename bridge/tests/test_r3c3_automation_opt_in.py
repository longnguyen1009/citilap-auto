"""Offline regression tests for R3C3: Opt-in BackgroundWorkerManager automation jobs."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.autosale.ai_director as director_mod
import app.db as db_mod
from app.autosale.ai_director import AISalesDirector
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import AIAgentDecision, AuditLog, AutomationJobState, Base, utcnow
from app.core.worker import (
    AUTOMATION_JOB_DIRECTOR,
    AUTOMATION_JOB_FOLLOWUPS,
    BackgroundWorkerManager,
    reconcile_automation_job,
)
from app.db import make_engine
from app.supervisor import supervisor


@pytest.fixture()
def r3c3_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r3c3_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    with SessionFactory() as s:
        set_stop_all(s, enabled=False, actor="test")

    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 300)
    monkeypatch.setattr(settings, "auto_director_interval_seconds", 1800)

    yield SessionFactory, tmp_path
    eng.dispose()


def test_automation_opt_in_default_off_calls_nothing(r3c3_db) -> None:
    SessionFactory, _tmp = r3c3_db
    assert settings.auto_followup_scheduler_enabled is False
    assert settings.auto_director_scheduler_enabled is False

    called: list[str] = []
    mgr = BackgroundWorkerManager()
    res = mgr.run_single_cycle(
        session_factory=SessionFactory,
        followup_executor=lambda _s: (called.append("followup") or {"ok": True}),
        director_executor=lambda _s: (called.append("director") or {"ok": True}),
    )
    assert res["ok"] is True
    assert called == []
    with SessionFactory() as s:
        assert s.query(AutomationJobState).count() == 0


def test_automation_claim_committed_before_executor_not_due_and_restart_no_replay(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 300)
    monkeypatch.setattr(settings, "auto_director_interval_seconds", 1800)

    t0 = utcnow()
    seen_running: dict[str, tuple[str, str | None, datetime | None, bool]] = {}
    counts = {"followup": 0, "director": 0}

    def _fake_followup(exec_s) -> dict[str, Any]:
        counts["followup"] += 1
        in_tx = exec_s.in_transaction()
        with SessionFactory() as other:
            row = other.get(AutomationJobState, AUTOMATION_JOB_FOLLOWUPS)
            assert row is not None
            seen_running["followup"] = (row.status, row.run_token, row.next_due_at, in_tx)
        return {"ok": True, "processed_count": 0}

    def _fake_director(exec_s) -> dict[str, Any]:
        counts["director"] += 1
        in_tx = exec_s.in_transaction()
        with SessionFactory() as other:
            row = other.get(AutomationJobState, AUTOMATION_JOB_DIRECTOR)
            assert row is not None
            seen_running["director"] = (row.status, row.run_token, row.next_due_at, in_tx)
        return {"ok": True, "decisions_count": 0}

    # Tick 1 at t0: both jobs claim, commit RUNNING (next_due_at=None), and enter executor with in_transaction=False
    mgr1 = BackgroundWorkerManager()
    mgr1.run_single_cycle(
        session_factory=SessionFactory,
        now=t0,
        followup_executor=_fake_followup,
        director_executor=_fake_director,
    )
    assert counts == {"followup": 1, "director": 1}
    assert seen_running["followup"][0] == "RUNNING"
    assert seen_running["followup"][1] is not None
    assert seen_running["followup"][2] is None
    assert seen_running["followup"][3] is False
    assert seen_running["director"][0] == "RUNNING"
    assert seen_running["director"][1] is not None
    assert seen_running["director"][2] is None
    assert seen_running["director"][3] is False

    # Tick 2 at t0 + 100s from a BRAND NEW manager instance (simulates restart): neither due -> 0 calls
    mgr2 = BackgroundWorkerManager()
    mgr2.run_single_cycle(
        session_factory=SessionFactory,
        now=t0 + timedelta(seconds=100),
        followup_executor=_fake_followup,
        director_executor=_fake_director,
    )
    assert counts == {"followup": 1, "director": 1}

    # Tick 3 at t0 + 305s: only due_followups is due -> followup runs again, director does not
    mgr2.run_single_cycle(
        session_factory=SessionFactory,
        now=t0 + timedelta(seconds=305),
        followup_executor=_fake_followup,
        director_executor=_fake_director,
    )
    assert counts == {"followup": 2, "director": 1}


def test_automation_next_due_computed_from_completion_not_claim(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job running longer than interval (120s > 60s) must schedule next_due from completion (t0+180s), not claim (t0+60s)."""
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 60)

    t0 = utcnow()
    now_box = [t0]
    calls = 0

    def _slow_followup(_s) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        # Simulate 120s execution duration
        now_box[0] = now_box[0] + timedelta(seconds=120)
        return {"ok": True, "processed_count": 0}

    mgr = BackgroundWorkerManager()
    mgr.run_single_cycle(
        session_factory=SessionFactory,
        clock=lambda: now_box[0],
        followup_executor=_slow_followup,
    )
    assert calls == 1

    # 10s after completion (t0 + 130s): must NOT run immediately even though t0+130s > t0+60s
    now_box[0] = t0 + timedelta(seconds=130)
    mgr.run_single_cycle(
        session_factory=SessionFactory,
        clock=lambda: now_box[0],
        followup_executor=_slow_followup,
    )
    assert calls == 1

    # 65s after completion (t0 + 185s): now due -> runs second time
    now_box[0] = t0 + timedelta(seconds=185)
    mgr.run_single_cycle(
        session_factory=SessionFactory,
        clock=lambda: now_box[0],
        followup_executor=_slow_followup,
    )
    assert calls == 2


@pytest.mark.parametrize(
    "bad_output",
    [
        {"ok": False, "uncertain": True, "error": "SIDE_EFFECT_UNKNOWN"},
        {
            "ok": True,
            "audit_result": "PARTIAL_FAILURE",
            "decisions": [
                {"id": "d1", "tool_name": "send_owner_briefing", "status": "EXECUTED"},
                {"id": "d2", "tool_name": "optimize_group_roi", "status": "FAILED"},
            ],
        },
        {
            "ok": True,
            "audit_result": "SUCCEEDED",
            "decisions": [{"id": "d1", "tool_name": "send_owner_briefing", "status": "UNCERTAIN"}],
        },
        {
            "ok": True,
            "audit_result": "SUCCEEDED",
            "decisions": [{"id": "d1", "tool_name": "send_owner_briefing", "status": "EXECUTING"}],
        },
        {
            "ok": False,
            "processed_count": 1,
            "blocked_count": 0,
            "error_count": 1,
            "items": [{"id": "f1", "action": "FAILED:RuntimeError"}],
        },
        "not_a_dict_malformed_output",
        {"missing_ok_key": True},
    ],
)
def test_automation_returned_uncertainty_partial_failure_and_malformed_never_auto_replay(
    r3c3_db, monkeypatch: pytest.MonkeyPatch, bad_output: Any
) -> None:
    """Returned uncertain, Director PARTIAL_FAILURE/UNCERTAIN/EXECUTING, followup errors, or malformed output -> UNCERTAIN, no replay."""
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 60)

    t0 = utcnow()
    calls = 0

    def _executor(_s) -> Any:
        nonlocal calls
        calls += 1
        return bad_output

    mgr = BackgroundWorkerManager()
    mgr.run_single_cycle(
        session_factory=SessionFactory,
        now=t0,
        followup_executor=_executor,
    )
    assert calls == 1

    with SessionFactory() as s:
        row = s.get(AutomationJobState, AUTOMATION_JOB_FOLLOWUPS)
        assert row is not None
        assert row.status == "UNCERTAIN"
        assert row.run_token is not None
        assert row.next_due_at is None

    # Tick at t0 + 120s (> interval 60s): MUST NOT replay
    mgr.run_single_cycle(
        session_factory=SessionFactory,
        now=t0 + timedelta(seconds=120),
        followup_executor=_executor,
    )
    assert calls == 1


def test_real_director_releases_read_tx_before_planner_and_commits_decision_before_notifier(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Exercise real `BackgroundWorkerManager -> AISalesDirector.run_autonomous_cycle` (not mocking Director):
    - Planner HTTP boundary sees `db.in_transaction() == False` and committed `RUNNING` job claim.
    - Notifier side-effect boundary sees `db.in_transaction() == False` and committed `EXECUTING` decision audit.
    """
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_interval_seconds", 300)
    monkeypatch.setattr(settings, "ai_autonomy_level", "SEMI_AUTO")

    observed: dict[str, Any] = {}
    active_exec_session: list[Any] = []

    orig_run_cycle = AISalesDirector.run_autonomous_cycle

    def _spy_run_cycle(self, db, *args, **kwargs):
        active_exec_session.append(db)
        observed["director_entry_in_tx"] = db.in_transaction()
        return orig_run_cycle(self, db, *args, **kwargs)

    def _fake_planner(self, *, goal: str, context_snapshot: dict[str, Any]):
        db = active_exec_session[-1]
        observed["planner_in_tx"] = db.in_transaction()
        with SessionFactory() as other:
            job = other.get(AutomationJobState, AUTOMATION_JOB_DIRECTOR)
            observed["planner_job_status"] = job.status if job else None
        self._last_planner_status = "VALID_PLAN"
        self._last_planner_reason = None
        return [
            {
                "tool_name": "send_owner_briefing",
                "arguments": {"title": "Test Briefing", "summary": "Offline check"},
                "reasoning": "Test real Director tx boundaries",
            }
        ]

    def _fake_send_alert(*, title: str, body: str) -> bool:
        db = active_exec_session[-1]
        observed["notifier_in_tx"] = db.in_transaction()
        with SessionFactory() as other:
            decs = other.query(AIAgentDecision).filter(AIAgentDecision.tool_name == "send_owner_briefing").all()
            observed["notifier_decision_statuses"] = [d.status for d in decs]
        return True

    monkeypatch.setattr(AISalesDirector, "run_autonomous_cycle", _spy_run_cycle)
    monkeypatch.setattr(AISalesDirector, "_plan_with_9router_llm", _fake_planner)
    monkeypatch.setattr(director_mod.notifier, "send_alert", _fake_send_alert)

    mgr = BackgroundWorkerManager()
    res = mgr.run_single_cycle(session_factory=SessionFactory, now=utcnow())
    assert res["ok"] is True
    assert observed["director_entry_in_tx"] is False
    assert observed["planner_in_tx"] is False
    assert observed["planner_job_status"] == "RUNNING"
    assert observed["notifier_in_tx"] is False
    assert observed["notifier_decision_statuses"] == ["EXECUTING"]

    with SessionFactory() as s:
        job = s.get(AutomationJobState, AUTOMATION_JOB_DIRECTOR)
        assert job is not None
        assert job.status == "IDLE"
        dec = s.query(AIAgentDecision).filter(AIAgentDecision.tool_name == "send_owner_briefing").one()
        assert dec.status == "EXECUTED"


def test_real_director_rechecks_stop_all_after_planner_blocks_side_effects_allows_readonly(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    If STOP_ALL is enabled from another Session while planner HTTP is in flight:
    - Read-only analytical tool (`analyze_catalog_and_demand`) may still run.
    - Side-effect tool (`send_owner_briefing`) MUST be blocked (`notifier` called 0 times),
      with decision intent + `STOP_ALL_ACTIVE` persisted in DB audit.
    """
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_interval_seconds", 300)
    monkeypatch.setattr(settings, "ai_autonomy_level", "SEMI_AUTO")

    notifier_calls = 0

    def _planner_toggles_stop_all(self, *, goal: str, context_snapshot: dict[str, Any]):
        # Another operator session turns on STOP_ALL while planner HTTP is in flight!
        with SessionFactory() as other:
            set_stop_all(other, enabled=True, actor="owner_emergency")
        self._last_planner_status = "VALID_PLAN"
        self._last_planner_reason = None
        return [
            {
                "tool_name": "analyze_catalog_and_demand",
                "arguments": {"days": 30},
                "reasoning": "Read-only analytics",
            },
            {
                "tool_name": "send_owner_briefing",
                "arguments": {"title": "Should Be Blocked", "summary": "STOP_ALL active"},
                "reasoning": "Outbound notification after STOP_ALL toggled",
            },
        ]

    def _fake_send_alert(*, title: str, body: str) -> bool:
        nonlocal notifier_calls
        notifier_calls += 1
        return True

    monkeypatch.setattr(AISalesDirector, "_plan_with_9router_llm", _planner_toggles_stop_all)
    monkeypatch.setattr(director_mod.notifier, "send_alert", _fake_send_alert)

    mgr = BackgroundWorkerManager()
    res = mgr.run_single_cycle(session_factory=SessionFactory, now=utcnow())
    assert res["ok"] is True
    assert notifier_calls == 0

    with SessionFactory() as s:
        job = s.get(AutomationJobState, AUTOMATION_JOB_DIRECTOR)
        assert job is not None
        assert job.status == "FAILED"
        assert job.last_error == "STOP_ALL_ACTIVE"

        dec_ro = s.query(AIAgentDecision).filter(AIAgentDecision.tool_name == "analyze_catalog_and_demand").one()
        assert dec_ro.status == "EXECUTED"

        dec_notif = s.query(AIAgentDecision).filter(AIAgentDecision.tool_name == "send_owner_briefing").one()
        assert dec_notif.status == "FAILED"
        res_payload = json.loads(dec_notif.result_json or "{}")
        assert res_payload.get("error") == "STOP_ALL_ACTIVE"
        assert res_payload.get("blocked_by_stop_all") is True


def test_automation_concurrent_ticks_only_one_claims_and_stop_all_blocks(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 300)

    t0 = utcnow()
    barrier = threading.Barrier(2)
    exec_count = 0
    errors: list[BaseException] = []
    mu = threading.Lock()

    def _pure_exec(_s) -> dict[str, Any]:
        nonlocal exec_count
        with mu:
            exec_count += 1
        return {"ok": True}

    def _tick_worker() -> None:
        mgr = BackgroundWorkerManager()
        barrier.wait(timeout=5.0)
        try:
            mgr.run_single_cycle(
                session_factory=SessionFactory,
                now=t0,
                followup_executor=_pure_exec,
            )
        except BaseException as exc:
            with mu:
                errors.append(exc)

    th1 = threading.Thread(target=_tick_worker)
    th2 = threading.Thread(target=_tick_worker)
    th1.start()
    th2.start()
    th1.join(timeout=10.0)
    th2.join(timeout=10.0)
    assert not th1.is_alive() and not th2.is_alive()
    assert errors == []
    assert exec_count == 1

    # STOP_ALL blocks even when due
    with SessionFactory() as s:
        set_stop_all(s, enabled=True, actor="test")
    mgr_stop = BackgroundWorkerManager()
    res_stop = mgr_stop.run_single_cycle(
        session_factory=SessionFactory,
        now=t0 + timedelta(seconds=600),
        followup_executor=_pure_exec,
    )
    assert res_stop["action"] == "STOP_ALL_ACTIVE"
    assert exec_count == 1


def test_automation_crash_or_stuck_running_never_replays_and_reconcile_requires_fences(
    r3c3_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, _tmp = r3c3_db
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", True)
    monkeypatch.setattr(settings, "auto_followup_interval_seconds", 300)
    monkeypatch.setattr(settings, "auto_director_interval_seconds", 600)

    t0 = utcnow()
    calls = {"director": 0, "followup": 0}

    def _crashing_director(_s) -> dict[str, Any]:
        calls["director"] += 1
        raise RuntimeError("simulated crash after claim")

    def _ok_followup(_s) -> dict[str, Any]:
        calls["followup"] += 1
        return {"ok": True}

    # Pre-seed a stuck RUNNING row for followup (simulates hard process kill mid-run)
    with SessionFactory() as s:
        s.add(
            AutomationJobState(
                job_name=AUTOMATION_JOB_FOLLOWUPS,
                status="RUNNING",
                run_token="run_killed_process",
                last_started_at=t0 - timedelta(hours=2),
                updated_at=t0 - timedelta(hours=2),
            )
        )
        s.commit()

    # Tick 1: followup is stuck RUNNING (must NOT replay), director crashes -> UNCERTAIN
    mgr1 = BackgroundWorkerManager()
    mgr1.run_single_cycle(
        session_factory=SessionFactory,
        now=t0,
        followup_executor=_ok_followup,
        director_executor=_crashing_director,
    )
    assert calls["followup"] == 0
    assert calls["director"] == 1

    with SessionFactory() as s:
        dir_row = s.get(AutomationJobState, AUTOMATION_JOB_DIRECTOR)
        assert dir_row is not None
        assert dir_row.status == "UNCERTAIN"
        assert dir_row.run_token is not None
        dir_token = dir_row.run_token
        assert "RuntimeError" in (dir_row.last_error or "")

    # Tick 2 from a brand new manager 1 hour later: NEITHER RUNNING nor UNCERTAIN replays!
    mgr2 = BackgroundWorkerManager()
    mgr2.run_single_cycle(
        session_factory=SessionFactory,
        now=t0 + timedelta(hours=1),
        followup_executor=_ok_followup,
        director_executor=_crashing_director,
    )
    assert calls["followup"] == 0
    assert calls["director"] == 1

    # Reconcile guards: full 2x2 matrix of (enabled, STOP_ALL) + owner_acknowledged + run_token
    with SessionFactory() as s:
        # 1. Without owner_acknowledged -> blocked
        r1 = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token=dir_token, owner_acknowledged=False
        )
        assert r1["ok"] is False and r1["error"] == "OWNER_ACKNOWLEDGEMENT_REQUIRED"

        # 2. Matrix cell (enabled=True, STOP_ALL=False) -> blocked
        r2 = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token=dir_token, owner_acknowledged=True
        )
        assert r2["ok"] is False and r2["error"] == "RECONCILE_BLOCKED_JOB_ENABLED_AND_STOP_ALL_OFF"

        # 3. Matrix cell (enabled=True, STOP_ALL=True) -> still blocked (job opt-in MUST be OFF too!)
        set_stop_all(s, enabled=True, actor="owner")
        r2b = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token=dir_token, owner_acknowledged=True
        )
        assert r2b["ok"] is False and r2b["error"] == "RECONCILE_BLOCKED_JOB_ENABLED"

        # 4. Matrix cell (enabled=False, STOP_ALL=False) -> still blocked (STOP_ALL MUST be ON too!)
        monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
        set_stop_all(s, enabled=False, actor="owner")
        r2c = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token=dir_token, owner_acknowledged=True
        )
        assert r2c["ok"] is False and r2c["error"] == "RECONCILE_BLOCKED_STOP_ALL_REQUIRED"

        # 5. Matrix cell (enabled=False, STOP_ALL=True) -> allowed only with exact run_token
        set_stop_all(s, enabled=True, actor="owner")

        r3 = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token=None, owner_acknowledged=True
        )
        assert r3["ok"] is False and r3["error"] == "EXPECTED_RUN_TOKEN_REQUIRED"

        r4 = reconcile_automation_job(
            s, job_name=AUTOMATION_JOB_DIRECTOR, expected_run_token="run_wrong", owner_acknowledged=True
        )
        assert r4["ok"] is False and r4["error"] == "RUN_TOKEN_MISMATCH"

        r5 = reconcile_automation_job(
            s,
            job_name=AUTOMATION_JOB_DIRECTOR,
            expected_run_token=dir_token,
            owner_acknowledged=True,
            actor="owner",
        )
        assert r5["ok"] is True and r5["status"] == "IDLE"

        audit = (
            s.query(AuditLog)
            .filter(AuditLog.action == "RECONCILE_AUTOMATION_JOB", AuditLog.result == AUTOMATION_JOB_DIRECTOR)
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert audit is not None
        details = json.loads(audit.details_json or "{}")
        assert details["previous_status"] == "UNCERTAIN"
        assert details["previous_run_token"] == dir_token
        assert "RuntimeError" in (details["previous_error"] or "")

        # Re-open STOP_ALL and re-enable job to verify post-reconcile schedule window
        set_stop_all(s, enabled=False, actor="owner")
        monkeypatch.setattr(settings, "auto_director_scheduler_enabled", True)

    # Tick immediately after reconcile -> still not due yet (no immediate replay)
    mgr2.run_single_cycle(
        session_factory=SessionFactory,
        now=utcnow(),
        followup_executor=_ok_followup,
        director_executor=lambda _s: (calls.__setitem__("director", calls["director"] + 1) or {"ok": True}),
    )
    assert calls["director"] == 1

    # Tick after interval passes -> now allowed to run
    mgr2.run_single_cycle(
        session_factory=SessionFactory,
        now=utcnow() + timedelta(seconds=650),
        followup_executor=_ok_followup,
        director_executor=lambda _s: (calls.__setitem__("director", calls["director"] + 1) or {"ok": True}),
    )
    assert calls["director"] == 2


def test_automation_status_and_reconcile_api_auth_and_csrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "r3c3_api.sqlite"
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
    monkeypatch.setattr(settings, "admin_api_token", "r3c3_secret_token")
    monkeypatch.setattr(settings, "auto_followup_scheduler_enabled", False)
    monkeypatch.setattr(settings, "auto_director_scheduler_enabled", False)
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            # 1. Unauthenticated requests rejected (401)
            assert client.get("/api/autosale/automation/status").status_code == 401
            assert client.post("/api/autosale/automation/ai_director_cycle/reconcile").status_code == 401

            # 2. Login
            assert client.post(
                "/login",
                data={"username": "admin", "password": "r3c3_secret_token", "next": "/ai-hub"},
                follow_redirects=False,
            ).status_code == 303

            # Seed an UNCERTAIN job row
            with TestingSessionLocal() as s:
                s.add(
                    AutomationJobState(
                        job_name=AUTOMATION_JOB_DIRECTOR,
                        status="UNCERTAIN",
                        run_token="run_abc",
                        last_error="RuntimeError: boom",
                        updated_at=utcnow(),
                    )
                )
                s.commit()

            # 3. Status endpoint returns both jobs accurately
            st = client.get("/api/autosale/automation/status")
            assert st.status_code == 200
            jobs = {j["job_name"]: j for j in st.json()["jobs"]}
            assert jobs[AUTOMATION_JOB_FOLLOWUPS]["enabled"] is False
            assert jobs[AUTOMATION_JOB_DIRECTOR]["status"] == "UNCERTAIN"
            assert jobs[AUTOMATION_JOB_DIRECTOR]["run_token"] == "run_abc"
            assert jobs[AUTOMATION_JOB_DIRECTOR]["needs_reconcile"] is True

            # 4. Reconcile without valid CSRF -> 403
            bad_csrf = client.post(
                "/api/autosale/automation/ai_director_cycle/reconcile",
                data={"csrf_token": "wrong_token"},
                headers={"Accept": "application/json"},
            )
            assert bad_csrf.status_code == 403

            # 5. Reconcile with valid CSRF but missing ack/token -> ok=False
            html = client.get("/ai-hub?tab=director").text
            assert "ai_director_cycle" in html
            assert "owner_acknowledged" in html
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
            assert m is not None
            csrf = m.group(1)

            no_ack = client.post(
                "/api/autosale/automation/ai_director_cycle/reconcile",
                data={"csrf_token": csrf, "expected_run_token": "run_abc"},
                headers={"Accept": "application/json"},
            )
            assert no_ack.status_code == 200
            assert no_ack.json()["ok"] is False
            assert no_ack.json()["error"] == "OWNER_ACKNOWLEDGEMENT_REQUIRED"

            # 6. Reconcile with valid CSRF + matching token + owner_acknowledged -> 200 IDLE
            ok_rec = client.post(
                "/api/autosale/automation/ai_director_cycle/reconcile",
                data={
                    "csrf_token": csrf,
                    "expected_run_token": "run_abc",
                    "owner_acknowledged": "true",
                },
                headers={"Accept": "application/json"},
            )
            assert ok_rec.status_code == 200
            assert ok_rec.json()["ok"] is True
            assert ok_rec.json()["status"] == "IDLE"
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()
