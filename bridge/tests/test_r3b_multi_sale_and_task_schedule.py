"""Offline regression tests for R3B: Multi-Sale verified author, persistent TaskSchedule stagger, idempotency."""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import sessionmaker

import app.autosale.multi_sale as ms_mod
from app.autosale.multi_sale import fan_out_post_to_multiple_sales
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    ensure_stop_all_flag_bootstrapped,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    ContentTemplate,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    Task,
    TaskSchedule,
    TaskStatus,
    utcnow,
)
from app.db import make_engine


def _r3b_catalog_rows() -> list[dict[str, Any]]:
    return [
        {
            "sku": "TP-T14-R3B",
            "model_name": "ThinkPad T14 Gen 2",
            "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 11_500_000,
            "status": "CON_HANG",
            "warranty_note": "BH 6 tháng CitiLap",
            "battery_test": "Pin ~4h xem YouTube",
            "source_updated_at": "2026-11-23T01:00:00Z",
        }
    ]


@pytest.fixture()
def r3b_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r3b_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_r3b_catalog_rows(), fetched_at=datetime.now(UTC))
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))
    monkeypatch.setattr(settings, "multi_sale_comment_mode", True)

    with SessionFactory() as s:
        s.add_all(
            [
                Account(
                    id="acc_sale_1",
                    name="Sale 1",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_1",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    group_mode=GroupMode.AI_AUTO.value,
                    messenger_mode=MessengerMode.AI_AUTO.value,
                ),
                Account(
                    id="acc_sale_2",
                    name="Sale 2",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_2",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    group_mode=GroupMode.AI_AUTO.value,
                    messenger_mode=MessengerMode.AI_AUTO.value,
                ),
                FacebookGroup(
                    id="grp_r3b",
                    name="Chợ Laptop R3B",
                    fb_group_id="555666777",
                    allow_comment=True,
                    allow_post=True,
                ),
                ContentTemplate(
                    id="tpl_intro_all",
                    persona_id="ALL",
                    slot_type="INTRO",
                    task_type="comment",
                    need_tag="general",
                    text_template="Chào bạn, bên CitiLap có mẫu phù hợp nhu cầu ạ:",
                    is_approved=True,
                ),
                ContentTemplate(
                    id="tpl_outro_all",
                    persona_id="ALL",
                    slot_type="OUTRO",
                    task_type="comment",
                    need_tag="general",
                    text_template="Cần thêm thông tin bạn nhắn shop nhé!",
                    is_approved=True,
                ),
            ]
        )
        set_stop_all(s, enabled=False, actor="test")

    yield SessionFactory, adapter, tmp_path
    eng.dispose()


def test_fan_out_rejects_missing_author_before_ai_card_or_task(
    r3b_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, adapter, tmp_path = r3b_db

    with SessionFactory() as s:
        s.add(
            DiscoveredPost(
                id="dp_no_author",
                fb_post_id="fb_no_author_1",
                group_id="grp_r3b",
                author_id=None,
                author_name="Ẩn danh",
                content_text="Tìm ThinkPad T14 tầm 11-12tr",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                intent="BUY_LAPTOP",
                lead_score=90,
                created_at=utcnow(),
            )
        )
        s.commit()

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Must NOT call AI or Spec-Card when author_id is unverified")

    monkeypatch.setattr(ms_mod, "generate_spec_card_png", _fail_if_called)
    monkeypatch.setattr(ms_mod.StatelessAIOrchestrator, "execute_stateless_workflow", _fail_if_called)

    with SessionFactory() as s:
        res = fan_out_post_to_multiple_sales(
            s,
            post_id="dp_no_author",
            catalog_adapter=adapter,
            max_sales=2,
        )
        assert res["ok"] is False
        assert res["error"] == "POST_MISSING_VERIFIED_AUTHOR_ID"
        assert res["tasks_created_count"] == 0
        assert s.query(Task).count() == 0
        assert s.query(TaskSchedule).count() == 0
        spec_dir = tmp_path / "spec_cards"
        assert not spec_dir.exists() or list(spec_dir.glob("*.png")) == []


def test_stagger_due_at_enforced_by_lease_and_authorize_across_sessions_and_safety_gates(
    r3b_db,
) -> None:
    SessionFactory, adapter, _tmp = r3b_db
    t0 = utcnow()

    with SessionFactory() as s:
        s.add(
            DiscoveredPost(
                id="dp_stagger_1",
                fb_post_id="fb_stagger_1",
                group_id="grp_r3b",
                author_id="fb_author_verified_1",
                author_name="Minh Dev",
                content_text="Cần tìm ThinkPad T14 tầm 11-12tr văn phòng code",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                intent="BUY_LAPTOP",
                lead_score=92,
                created_at=t0,
            )
        )
        s.commit()

        res = fan_out_post_to_multiple_sales(
            s,
            post_id="dp_stagger_1",
            catalog_adapter=adapter,
            max_sales=2,
            stagger_seconds=120,
            now=t0,
        )
        assert res["ok"] is True
        assert res["tasks_created_count"] == 2
        t1_id = res["tasks_created"][0]["task_id"]
        t2_id = res["tasks_created"][1]["task_id"]
        acc1 = res["tasks_created"][0]["account_id"]
        acc2 = res["tasks_created"][1]["account_id"]
        assert res["tasks_created"][0]["stagger_seconds"] == 0
        assert res["tasks_created"][1]["stagger_seconds"] == 120

        # Task 1 has no delay; Task 2 has persistent TaskSchedule(due_at = t0 + 120s) and authentic created_at
        assert s.get(TaskSchedule, t1_id) is None
        sched2 = s.get(TaskSchedule, t2_id)
        assert sched2 is not None

    # Open a brand new Session (simulates worker restart)
    with SessionFactory() as s_new:
        # 1. Sale 1 is immediately leasable and authorizable at t0
        lk1 = acquire_account_lock(s_new, account_id=acc1, worker_id="w_1")
        assert lk1 is not None
        leased1 = lease_next_task(s_new, account_id=acc1, worker_id="w_1", now=t0)
        assert leased1 is not None and leased1.task_id == t1_id
        ok1, rsn1 = authorize_dispatch(
            s_new,
            task_id=t1_id,
            worker_id="w_1",
            task_lease_generation=leased1.lease_generation,
            account_lock_generation=lk1.lock_generation,
            pre_send_catalog_validator=adapter.make_task_validator(),
            now=t0,
        )
        assert ok1 is True, f"Sale 1 should authorize at t0, got {rsn1}"

        # 2. Sale 2 BEFORE due (t0 + 30s): lease_next_task MUST return None
        t_before = t0 + timedelta(seconds=30)
        lk2 = acquire_account_lock(s_new, account_id=acc2, worker_id="w_2")
        assert lk2 is not None
        assert lease_next_task(s_new, account_id=acc2, worker_id="w_2", now=t_before) is None

        # 3. Direct authorize_dispatch bypass attempt BEFORE due MUST return TASK_NOT_DUE_YET
        t2_row = s_new.get(Task, t2_id)
        assert t2_row is not None
        t2_row.status = TaskStatus.LEASED.value
        t2_row.lease_owner = "w_2"
        t2_row.lease_generation = 1
        t2_row.lease_until = t_before + timedelta(seconds=60)
        s_new.commit()

        ok2_early, rsn2_early = authorize_dispatch(
            s_new,
            task_id=t2_id,
            worker_id="w_2",
            task_lease_generation=1,
            account_lock_generation=lk2.lock_generation,
            pre_send_catalog_validator=adapter.make_task_validator(),
            now=t_before,
        )
        assert ok2_early is False
        assert rsn2_early == "TASK_NOT_DUE_YET"
        s_new.refresh(t2_row)
        assert t2_row.status == TaskStatus.LEASED.value  # Not moved to SENDING

        # Reset task 2 to PENDING for normal post-due leasing checks
        t2_row.status = TaskStatus.PENDING.value
        t2_row.lease_owner = None
        t2_row.lease_until = None
        s_new.commit()

        # 4. AFTER due (t0 + 125s): STOP_ALL and account.stop_flag still block!
        t_after = t0 + timedelta(seconds=125)
        set_stop_all(s_new, enabled=True, actor="test")
        assert lease_next_task(s_new, account_id=acc2, worker_id="w_2", now=t_after) is None
        set_stop_all(s_new, enabled=False, actor="test")

        acc2_row = s_new.get(Account, acc2)
        assert acc2_row is not None
        acc2_row.stop_flag = True
        s_new.commit()
        assert lease_next_task(s_new, account_id=acc2, worker_id="w_2", now=t_after) is None
        acc2_row.stop_flag = False
        s_new.commit()

        # 5. AFTER due with safety gates open: lease + authorize succeeds!
        lk2_after = acquire_account_lock(s_new, account_id=acc2, worker_id="w_2", ttl_seconds=300)
        assert lk2_after is not None
        leased2 = lease_next_task(s_new, account_id=acc2, worker_id="w_2", now=t_after)
        assert leased2 is not None and leased2.task_id == t2_id
        ok2, rsn2 = authorize_dispatch(
            s_new,
            task_id=t2_id,
            worker_id="w_2",
            task_lease_generation=leased2.lease_generation,
            account_lock_generation=lk2_after.lock_generation,
            pre_send_catalog_validator=adapter.make_task_validator(),
            now=t_after,
        )
        assert ok2 is True, f"Sale 2 should authorize after due, got {rsn2}"


def test_fan_out_idempotent_concurrent_preserves_uncertain_and_no_unapproved_perk(r3b_db) -> None:
    SessionFactory, adapter, _tmp = r3b_db
    with SessionFactory() as s:
        s.add(
            DiscoveredPost(
                id="dp_idem_r3b",
                fb_post_id="fb_idem_r3b",
                group_id="grp_r3b",
                author_id="fb_author_idem_1",
                author_name="Tuấn",
                content_text="Tìm ThinkPad T14 tầm 11.5tr",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                intent="BUY_LAPTOP",
                lead_score=90,
                created_at=utcnow(),
            )
        )
        s.commit()

    # Concurrent fan-out from 2 threads / 2 Sessions
    barrier = threading.Barrier(2)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    mu = threading.Lock()

    def _run_fanout() -> None:
        with SessionFactory() as sess:
            barrier.wait(timeout=5.0)
            try:
                res = fan_out_post_to_multiple_sales(
                    sess,
                    post_id="dp_idem_r3b",
                    catalog_adapter=adapter,
                    max_sales=2,
                    stagger_seconds=60,
                )
                with mu:
                    results.append(res)
            except BaseException as exc:
                with mu:
                    errors.append(exc)

    th1 = threading.Thread(target=_run_fanout)
    th2 = threading.Thread(target=_run_fanout)
    th1.start()
    th2.start()
    th1.join(timeout=10.0)
    th2.join(timeout=10.0)

    assert errors == [], f"Unexpected concurrent fan-out errors: {errors}"
    assert sum(r["tasks_created_count"] for r in results) == 2

    with SessionFactory() as s:
        tasks = s.query(Task).order_by(Task.account_id.asc()).all()
        assert len(tasks) == 2
        for t in tasks:
            payload = json.loads(t.payload_json or "{}")
            assert "miễn phí nâng cấp" not in str(payload.get("text") or "").lower()

        # Mark first task UNCERTAIN and re-run fan-out -> MUST NOT retry or create duplicates
        tasks[0].status = TaskStatus.UNCERTAIN.value
        s.commit()

        rep = fan_out_post_to_multiple_sales(
            s,
            post_id="dp_idem_r3b",
            catalog_adapter=adapter,
            max_sales=2,
            stagger_seconds=60,
        )
        assert rep["tasks_created_count"] == 0
        assert rep["skipped_existing_count"] == 2
        s.refresh(tasks[0])
        assert tasks[0].status == TaskStatus.UNCERTAIN.value
        assert s.query(Task).count() == 2


def test_introspection_failure_fails_closed_and_missing_schedule_metadata_is_blocked(
    r3b_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    1. Real introspection failure in engine.inspect MUST propagate / fail closed (never fail-open
       to lease or authorize a delayed task early).
    2. A task whose payload declares stagger_seconds>0 / due_at without a TaskSchedule row
       (or on a legacy baseline schema missing task_schedules) MUST be blocked (None on lease,
       TASK_SCHEDULE_MISSING on authorize_dispatch).
    3. On a legacy baseline schema without task_schedules, a normal non-scheduled task still
       leases and authorizes cleanly.
    """
    import app.core.engine as engine_mod
    from sqlalchemy import text

    SessionFactory, adapter, _tmp = r3b_db
    t0 = utcnow()

    with SessionFactory() as s:
        s.add(
            DiscoveredPost(
                id="dp_failclosed_1",
                fb_post_id="fb_fc_1",
                group_id="grp_r3b",
                author_id="fb_author_fc_1",
                author_name="Hải",
                content_text="Tìm ThinkPad T14 tầm 11.5tr",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                intent="BUY_LAPTOP",
                lead_score=90,
                created_at=t0,
            )
        )
        s.commit()
        res = fan_out_post_to_multiple_sales(
            s,
            post_id="dp_failclosed_1",
            catalog_adapter=adapter,
            max_sales=2,
            stagger_seconds=3600,
            now=t0,
        )
        assert res["tasks_created_count"] == 2
        t1_id = res["tasks_created"][0]["task_id"]
        t2_id = res["tasks_created"][1]["task_id"]
        acc1 = res["tasks_created"][0]["account_id"]
        acc2 = res["tasks_created"][1]["account_id"]

    # 1. Real introspection failure MUST fail closed (propagate, NEVER lease or authorize early)
    orig_inspect = engine_mod.inspect

    def _boom_inspect(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("REVIEW_INTROSPECTION_FAILURE")

    monkeypatch.setattr(engine_mod, "inspect", _boom_inspect)
    with SessionFactory() as s:
        with pytest.raises(RuntimeError, match="REVIEW_INTROSPECTION_FAILURE"):
            lease_next_task(s, account_id=acc2, worker_id="w_2", now=t0)

        lk2 = acquire_account_lock(s, account_id=acc2, worker_id="w_2")
        assert lk2 is not None
        t2 = s.get(Task, t2_id)
        assert t2 is not None
        t2.status = TaskStatus.LEASED.value
        t2.lease_owner = "w_2"
        t2.lease_generation = 1
        t2.lease_until = t0 + timedelta(seconds=60)
        s.commit()

        with pytest.raises(RuntimeError, match="REVIEW_INTROSPECTION_FAILURE"):
            authorize_dispatch(
                s,
                task_id=t2_id,
                worker_id="w_2",
                task_lease_generation=1,
                account_lock_generation=lk2.lock_generation,
                pre_send_catalog_validator=adapter.make_task_validator(),
                now=t0,
            )

    monkeypatch.setattr(engine_mod, "inspect", orig_inspect)

    # 2. Scheduled task missing its TaskSchedule row MUST be blocked (TASK_SCHEDULE_MISSING)
    with SessionFactory() as s:
        sched = s.get(TaskSchedule, t2_id)
        assert sched is not None
        s.delete(sched)
        s.commit()

        lk2 = acquire_account_lock(s, account_id=acc2, worker_id="w_2")
        assert lk2 is not None
        ok_missing, rsn_missing = authorize_dispatch(
            s,
            task_id=t2_id,
            worker_id="w_2",
            task_lease_generation=1,
            account_lock_generation=lk2.lock_generation,
            pre_send_catalog_validator=adapter.make_task_validator(),
            now=t0,
        )
        assert ok_missing is False
        assert rsn_missing == "TASK_SCHEDULE_MISSING"

        t2 = s.get(Task, t2_id)
        assert t2 is not None
        t2.status = TaskStatus.PENDING.value
        t2.lease_owner = None
        t2.lease_until = None
        s.commit()
        assert lease_next_task(s, account_id=acc2, worker_id="w_2", now=t0) is None
        s.refresh(t2)
        assert t2.status == TaskStatus.CANCELLED_STALE.value
        assert t2.error_message == "TASK_SCHEDULE_MISSING"

    # 3. Legacy baseline schema without task_schedules table: normal task (t1) works, delayed task (t2) quarantined
    with SessionFactory() as s:
        s.execute(text("DROP TABLE task_schedules"))
        t2 = s.get(Task, t2_id)
        assert t2 is not None
        t2.status = TaskStatus.PENDING.value
        t2.error_message = None
        s.commit()

        assert lease_next_task(s, account_id=acc2, worker_id="w_2", now=t0) is None
        s.refresh(t2)
        assert t2.status == TaskStatus.CANCELLED_STALE.value
        assert t2.error_message == "TASK_SCHEDULE_MISSING"

        lk1 = acquire_account_lock(s, account_id=acc1, worker_id="w_1")
        assert lk1 is not None
        leased1 = lease_next_task(s, account_id=acc1, worker_id="w_1", now=t0)
        assert leased1 is not None and leased1.task_id == t1_id
        ok1, rsn1 = authorize_dispatch(
            s,
            task_id=t1_id,
            worker_id="w_1",
            task_lease_generation=leased1.lease_generation,
            account_lock_generation=lk1.lock_generation,
            pre_send_catalog_validator=adapter.make_task_validator(),
            now=t0,
        )
        assert ok1 is True, f"Normal task on legacy schema should authorize, got {rsn1}"


def test_corrupted_scheduled_task_does_not_head_of_line_block_ready_task(r3b_db) -> None:
    """
    A high-priority task (priority=0) declaring stagger_seconds=60 without a TaskSchedule row
    must be transitioned to CANCELLED_STALE (error_message=TASK_SCHEDULE_MISSING) on tick 1
    so tick 2 cleanly leases the next ready task (priority=10) on the same account.
    """
    from app.core.models import TaskOrigin, TaskType

    SessionFactory, _adapter, _tmp = r3b_db
    t0 = utcnow()

    with SessionFactory() as s:
        bad_task = Task(
            id="tsk_broken_sched_0",
            account_id="acc_sale_1",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=0,
            idempotency_key="broken:sched:0",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"stagger_seconds": 60, "text": "broken"}),
            created_at=t0,
        )
        ready_task = Task(
            id="tsk_ready_10",
            account_id="acc_sale_1",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=10,
            idempotency_key="ready:10",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"text": "ready"}),
            created_at=t0,
        )
        s.add_all([bad_task, ready_task])
        s.commit()

        # Tick 1: broken priority=0 task is quarantined to CANCELLED_STALE, not leased
        tick1 = lease_next_task(s, account_id="acc_sale_1", worker_id="w_1", now=t0)
        assert tick1 is None
        s.refresh(bad_task)
        assert bad_task.status == TaskStatus.CANCELLED_STALE.value
        assert bad_task.error_message == "TASK_SCHEDULE_MISSING"

        # Tick 2: healthy priority=10 task is leased cleanly (no permanent head-of-line block)
        tick2 = lease_next_task(s, account_id="acc_sale_1", worker_id="w_1", now=t0)
        assert tick2 is not None
        assert tick2.task_id == "tsk_ready_10"
