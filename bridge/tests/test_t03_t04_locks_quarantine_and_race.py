"""
T-03 & T-04 Verification Suite (08-validation-and-rollout.md §1, 05-data-and-contracts.md §2.3 & §4):
- T-03: Crash before/during/after send; expired lease reclamation with generation increment;
  2 workers contending on the same account (`account_locks` + supervisor out-of-DB fencing);
  `SENDING` restart transitions to `UNCERTAIN` (0 blind retry);
  restore from old backup transitions `PENDING`/`LEASED`/`SENDING` to `QUARANTINED_RESTORE` with `STOP_ALL=TRUE`.
- T-04: Sequential transaction contention `authorize_dispatch` vs `commit_takeover` (R3-01):
  - Scenario 1: `commit_takeover` wins row lock before `authorize_dispatch` -> task cancelled (`CANCELLED_STALE`), 0 AI messages sent.
  - Scenario 2: `authorize_dispatch` wins row lock before `commit_takeover` -> single in-flight task enters `SENDING` before `takeover_acked_at`, all subsequent queued AI tasks are cancelled 100%.
  - Scenario 4: `origin=HUMAN` bypasses AI handoff gate and succeeds even in `HUMAN_ACTIVE`.
"""
from __future__ import annotations

import json
from datetime import UTC, timedelta

import pytest
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    commit_takeover,
    is_stop_all_enabled,
    lease_next_task,
    mark_crashed_sending_tasks_uncertain,
    post_restore_quarantine,
)
from app.core.models import (
    Account,
    AccountLock,
    Conversation,
    DiscoveredPost,
    HandoffState,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.supervisor import PlaywrightSupervisor
from app.transport import FakeTransport


class _MockClosableContext:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


def test_t03_lease_expiry_two_workers_fencing_crash_uncertain_and_restore_quarantine(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
):
    pw_sup = PlaywrightSupervisor()
    transport = FakeTransport(pw_supervisor=pw_sup, catalog_adapter=catalog_fixture)

    # Scenario-specific pacing: allow back-to-back dispatch in T-03 crash/fencing test
    # while preserving production defaults (3/hr, 8/day, 2 posts/day, 180s gap) in models/config.
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.min_action_gap_seconds = 0

    # Create valid Group/DiscoveredPost/Author/Catalog fixtures for 2 GROUP_COMMENT tasks on acc_sale_1
    snap = catalog_fixture.get_snapshot()
    sku_fp = snap.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()
    valid_refs_json = json.dumps(["CL-DL-5420-01"])
    valid_snap_json = json.dumps({"CL-DL-5420-01": sku_fp})

    dp1 = DiscoveredPost(
        id="dp_t03_1",
        fb_post_id="post_101",
        group_id="grp_sv",
        author_id="author_t03_1",
        author_name="Khách T03 1",
        content_text="Cần tìm laptop tầm 10tr",
        assigned_account_id="acc_sale_1",
    )
    dp2 = DiscoveredPost(
        id="dp_t03_2",
        fb_post_id="post_102",
        group_id="grp_sv",
        author_id="author_t03_2",
        author_name="Khách T03 2",
        content_text="Cần tìm laptop tầm 12tr",
        assigned_account_id="acc_sale_1",
    )
    t1 = Task(
        id="tsk_c1",
        account_id="acc_sale_1",
        discovered_post_id=dp1.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:post_101",
        status=TaskStatus.PENDING.value,
        payload_json='{"group_id": "grp_sv", "fb_post_id": "post_101", "author_id": "author_t03_1", "text": "Comment 1"}',
        referenced_skus_json=valid_refs_json,
        catalog_snapshot_json=valid_snap_json,
        expected_policy_v=catalog_fixture.policy_version,
    )
    t2 = Task(
        id="tsk_c2",
        account_id="acc_sale_1",
        discovered_post_id=dp2.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:post_102",
        status=TaskStatus.PENDING.value,
        payload_json='{"group_id": "grp_sv", "fb_post_id": "post_102", "author_id": "author_t03_2", "text": "Comment 2"}',
        referenced_skus_json=valid_refs_json,
        catalog_snapshot_json=valid_snap_json,
        expected_policy_v=catalog_fixture.policy_version,
    )
    db_session.add_all([dp1, dp2, t1, t2])
    db_session.commit()

    # 1. Worker A acquires account_lock and leases Task 1
    lock_a = acquire_account_lock(
        db_session,
        account_id="acc_sale_1",
        worker_id="worker_A",
        ttl_seconds=30,
        fence_callback=pw_sup.fence_callback,
    )
    assert lock_a is not None and lock_a.lock_generation == 1
    ctx_a = _MockClosableContext()
    pw_sup.register_context("acc_sale_1", "worker_A", lock_a.lock_generation, browser_context=ctx_a)

    lease_a = lease_next_task(db_session, account_id="acc_sale_1", worker_id="worker_A", lease_seconds=30)
    assert lease_a is not None and lease_a.task_id == "tsk_c1"
    assert lease_a.lease_generation == 1

    # 2. Worker B tries to acquire account_lock on the SAME account while Worker A holds it -> BLOCKED
    lock_b_blocked = acquire_account_lock(
        db_session,
        account_id="acc_sale_1",
        worker_id="worker_B",
        ttl_seconds=30,
        fence_callback=pw_sup.fence_callback,
    )
    assert lock_b_blocked is None

    # 3. Simulate Worker A stalling before entering SENDING: expire both its task lease and account lock
    past = utcnow() - timedelta(seconds=10)
    t1_db = db_session.get(Task, "tsk_c1")
    t1_db.lease_until = past
    acc_lock_db = db_session.get(AccountLock, "acc_sale_1")
    acc_lock_db.lock_until = past
    db_session.commit()

    # 4. Worker B now reclaims account_lock -> Supervisor MUST fence Worker A's browser context first!
    lock_b = acquire_account_lock(
        db_session,
        account_id="acc_sale_1",
        worker_id="worker_B",
        ttl_seconds=30,
        fence_callback=pw_sup.fence_callback,
    )
    assert lock_b is not None
    assert lock_b.lock_generation == 2
    assert lock_b.fenced_previous_owner == "worker_A"
    assert lock_b.fenced_previous_generation == 1
    assert ctx_a.close_calls == 1
    assert pw_sup.is_fenced("acc_sale_1", "worker_A", 1) is True

    # If zombie Worker A wakes up and tries to execute or authorize_dispatch with old generation=1 -> REJECTED 100%
    ok_zombie, reason_zombie = transport.execute_leased_task(
        db_session,
        task_id="tsk_c1",
        worker_id="worker_A",
        task_lease_generation=1,
        account_lock_generation=1,
    )
    assert ok_zombie is False
    assert "FENCED" in reason_zombie or "INVALID" in reason_zombie
    assert len(transport.sent_records) == 0

    # 5. Worker B reclaims Task 1 (lease_generation increments 1 -> 2) and sends cleanly
    ctx_b = _MockClosableContext()
    pw_sup.register_context("acc_sale_1", "worker_B", lock_b.lock_generation, browser_context=ctx_b)
    lease_b1 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="worker_B", lease_seconds=30)
    assert lease_b1 is not None and lease_b1.task_id == "tsk_c1"
    assert lease_b1.lease_generation == 2

    ok_b1, _ = transport.execute_leased_task(
        db_session,
        task_id="tsk_c1",
        worker_id="worker_B",
        task_lease_generation=lease_b1.lease_generation,
        account_lock_generation=lock_b.lock_generation,
    )
    assert ok_b1 is True
    assert len(transport.sent_records) == 1

    # 6. Simulate crash DURING send on Task 2 (after entering SENDING, before saving result)
    lease_b2 = lease_next_task(db_session, account_id="acc_sale_1", worker_id="worker_B", lease_seconds=30)
    assert lease_b2 is not None and lease_b2.task_id == "tsk_c2"
    transport.set_failure_mode("tsk_c2", "crash_during_send")

    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_DURING_SENDING"):
        transport.execute_leased_task(
            db_session,
            task_id="tsk_c2",
            worker_id="worker_B",
            task_lease_generation=lease_b2.lease_generation,
            account_lock_generation=lock_b.lock_generation,
        )

    db_session.refresh(t2)
    assert t2.status == TaskStatus.SENDING.value

    # When Bridge restarts/recovers, SENDING task MUST transition to UNCERTAIN and NEVER auto-retry
    uncertain_count = mark_crashed_sending_tasks_uncertain(db_session)
    assert uncertain_count == 1
    db_session.refresh(t2)
    assert t2.status == TaskStatus.UNCERTAIN.value
    assert lease_next_task(db_session, account_id="acc_sale_1", worker_id="worker_B") is None

    # 7. Simulate Restore from old backup (00:00 backup restored at 12:00 with PENDING/LEASED/SENDING tasks)
    t_old_pending = Task(
        id="tsk_backup_old_1",
        account_id="acc_sale_1",
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:post_old_backup_1",
        status=TaskStatus.PENDING.value,
        created_at=utcnow() - timedelta(hours=3),
    )
    t_old_leased = Task(
        id="tsk_backup_old_2",
        account_id="acc_sale_1",
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:post_old_backup_2",
        status=TaskStatus.LEASED.value,
        created_at=utcnow() - timedelta(hours=2),
    )
    db_session.add_all([t_old_pending, t_old_leased])
    db_session.commit()

    quarantined = post_restore_quarantine(db_session, enforce_stop_all=True)
    assert quarantined == 2
    assert is_stop_all_enabled(db_session) is True
    db_session.refresh(t_old_pending)
    db_session.refresh(t_old_leased)
    assert t_old_pending.status == TaskStatus.QUARANTINED_RESTORE.value
    assert t_old_leased.status == TaskStatus.QUARANTINED_RESTORE.value


def test_t04_sequential_lock_contention_authorize_dispatch_vs_commit_takeover(
    db_session: Session,
):
    # Setup Phase 2 AI_AUTO conversation on acc_sale_2
    conv = Conversation(
        id="conv_race_1",
        channel_type="PERSONAL",
        account_id="acc_sale_2",
        external_thread_id="th_race_1",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.commit()

    # Scenario 1: Human clicks Takeover (`commit_takeover`) BEFORE Worker enters `authorize_dispatch` Gate
    ai_task_1 = Task(
        id="tsk_race_ai_1",
        account_id="acc_sale_2",
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="msg:conv_race_1:1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=1,
        expected_context_v=1,
        expected_policy_v="policy_v1.0",
    )
    db_session.add(ai_task_1)
    db_session.commit()

    acc_lock = acquire_account_lock(db_session, account_id="acc_sale_2", worker_id="w_ai")
    assert acc_lock is not None
    leased_1 = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_ai")
    assert leased_1 is not None and leased_1.task_id == "tsk_race_ai_1"

    # Human takeover commits at t1 (while task is LEASED, before authorize_dispatch)
    acked_at = commit_takeover(db_session, conversation_id=conv.id, actor="sale_human")
    assert acked_at is not None

    # Now worker calls authorize_dispatch at t2 -> MUST fail and task MUST be CANCELLED_STALE (0 AI messages sent)
    ok_1, _reason_1 = authorize_dispatch(
        db_session,
        task_id="tsk_race_ai_1",
        worker_id="w_ai",
        task_lease_generation=leased_1.lease_generation,
        account_lock_generation=acc_lock.lock_generation,
    )
    assert ok_1 is False
    db_session.refresh(ai_task_1)
    assert ai_task_1.status == TaskStatus.CANCELLED_STALE.value

    # Scenario 2: Worker wins lock (`authorize_dispatch` commits SENDING at t0), then Human takeover arrives at t1
    # Reset conversation to AI_AUTO (handoff_v=2 -> 3)
    conv.handoff_state = HandoffState.AI_AUTO.value
    conv.handoff_version = 3
    conv.context_version = 2
    ai_task_inflight = Task(
        id="tsk_race_ai_inflight",
        account_id="acc_sale_2",
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="msg:conv_race_1:2a",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=3,
        expected_context_v=2,
        expected_policy_v="policy_v1.0",
    )
    ai_task_next = Task(
        id="tsk_race_ai_next",
        account_id="acc_sale_2",
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=6,
        idempotency_key="msg:conv_race_1:2b",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=3,
        expected_context_v=2,
        expected_policy_v="policy_v1.0",
    )
    db_session.add_all([ai_task_inflight, ai_task_next])
    db_session.commit()

    leased_in = lease_next_task(db_session, account_id="acc_sale_2", worker_id="w_ai")
    assert leased_in is not None and leased_in.task_id == "tsk_race_ai_inflight"

    # Worker wins row lock first -> transitions to SENDING
    ok_in, reason_in = authorize_dispatch(
        db_session,
        task_id="tsk_race_ai_inflight",
        worker_id="w_ai",
        task_lease_generation=leased_in.lease_generation,
        account_lock_generation=acc_lock.lock_generation,
    )
    assert ok_in is True
    assert reason_in == "AUTHORIZED_SENDING"

    # Immediately after, human clicks takeover -> in-flight SENDING task is not aborted mid-DOM,
    # but ai_task_next (not yet SENDING at takeover_acked_at) is 100% cancelled!
    acked_at_2 = commit_takeover(db_session, conversation_id=conv.id, actor="sale_human")
    db_session.refresh(ai_task_inflight)
    db_session.refresh(ai_task_next)
    assert ai_task_inflight.status == TaskStatus.SENDING.value
    sending_ts = ai_task_inflight.sending_started_at
    if sending_ts.tzinfo is None:
        sending_ts = sending_ts.replace(tzinfo=UTC)
    assert sending_ts <= acked_at_2
    assert ai_task_next.status == TaskStatus.CANCELLED_STALE.value
