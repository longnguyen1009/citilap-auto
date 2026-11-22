"""Reviewer regressions for missing authority and unproved worker fencing."""
from datetime import timedelta

import pytest

from app.core.engine import (
    acquire_account_lock,
    complete_task_dispatch,
    is_stop_all_enabled,
    release_account_lock,
    set_stop_all,
)
from app.core.models import AccountLock, SystemFlag, Task, TaskStatus, TaskType, utcnow
from app.supervisor import PlaywrightSupervisor


@pytest.mark.parametrize("value", [None, "BROKEN"])
def test_missing_or_invalid_stop_flag_denies_work(db_session, value):
    db_session.query(SystemFlag).filter_by(key="STOP_ALL").delete()
    if value is not None:
        db_session.add(SystemFlag(key="STOP_ALL", value=value))
    db_session.commit()
    assert is_stop_all_enabled(db_session)


def test_expired_account_lock_requires_verified_fencing(db_session):
    set_stop_all(db_session, False)
    old = acquire_account_lock(db_session, "acc_sale_1", "old-worker")
    assert old is not None
    row = db_session.get(AccountLock, "acc_sale_1")
    row.lock_until = utcnow() - timedelta(seconds=1)
    db_session.commit()
    new = acquire_account_lock(db_session, "acc_sale_1", "new-worker")
    assert new is None
    db_session.refresh(row)
    assert row.lock_owner == "old-worker"
    assert row.lock_generation == old.lock_generation


def test_supervisor_cannot_prove_fencing_without_browser_handle(tmp_path):
    supervisor = PlaywrightSupervisor(profiles_base_dir=str(tmp_path))
    assert supervisor.fence_callback("acc_sale_1", "unknown-worker", 1) is False


def test_sending_completion_requires_worker_generation_proof(db_session):
    task = Task(
        id="review-unproved-completion",
        account_id="acc_sale_1",
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="review-unproved-completion",
        status=TaskStatus.SENDING.value,
        lease_owner="old-worker",
        lease_generation=7,
    )
    db_session.add(task)
    db_session.commit()
    with pytest.raises((ValueError, TypeError)):
        complete_task_dispatch(db_session, task.id, TaskStatus.SUCCEEDED)
    db_session.rollback()
    assert db_session.get(Task, task.id).status == TaskStatus.SENDING.value


def test_release_does_not_erase_owner_without_fencing_proof(db_session):
    set_stop_all(db_session, False)
    lock = acquire_account_lock(db_session, "acc_sale_1", "old-worker")
    assert lock is not None
    assert not release_account_lock(db_session, "acc_sale_1", "old-worker", lock.lock_generation)
    row = db_session.get(AccountLock, "acc_sale_1")
    db_session.refresh(row)
    assert row.lock_owner == "old-worker"
    assert row.lock_generation == lock.lock_generation


def test_active_owner_renewal_preserves_context_generation(db_session):
    set_stop_all(db_session, False)
    first = acquire_account_lock(db_session, "acc_sale_1", "same-worker")
    second = acquire_account_lock(db_session, "acc_sale_1", "same-worker")
    assert first is not None and second is not None
    assert second.lock_generation == first.lock_generation


def test_explicit_close_failure_cannot_prove_fencing(tmp_path):
    class FailedClose:
        def close(self):
            return False

    supervisor = PlaywrightSupervisor(profiles_base_dir=str(tmp_path))
    handle = supervisor.register_context("acc_sale_1", "worker", 1, browser_context=FailedClose())
    assert supervisor.fence_callback("acc_sale_1", "worker", 1) is False
    assert not handle.is_closed
