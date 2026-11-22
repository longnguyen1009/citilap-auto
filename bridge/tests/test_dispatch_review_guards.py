"""Reviewer regressions for limits and terminal task protection."""
import json

import pytest

from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    lease_next_task,
)
from app.core.models import Account, Task, TaskOrigin, TaskStatus, TaskType


def test_human_group_post_still_obeys_account_post_quota(db_session):
    account = db_session.get(Account, "acc_sale_1")
    account.max_posts_per_day = 0
    account.min_action_gap_seconds = 0
    task = Task(
        id="review-human-post",
        account_id=account.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.GROUP_POST.value,
        idempotency_key="review-human-post",
        payload_json=json.dumps({"group_id": "grp_sv"}),
    )
    db_session.add(task)
    db_session.commit()
    lock = acquire_account_lock(db_session, account.id, "review-worker")
    lease = lease_next_task(db_session, account.id, "review-worker")
    assert lock is not None and lease is not None
    allowed, reason = authorize_dispatch(
        db_session, task.id, "review-worker", lease.lease_generation, lock.lock_generation
    )
    assert not allowed, reason
    assert reason.startswith("DAILY_POST_LIMIT_REACHED")


def test_late_worker_cannot_overwrite_restore_quarantine(db_session):
    task = Task(
        id="review-quarantine",
        account_id="acc_sale_1",
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="review-quarantine",
        status=TaskStatus.QUARANTINED_RESTORE.value,
    )
    db_session.add(task)
    db_session.commit()
    with pytest.raises(ValueError):
        complete_task_dispatch(db_session, task.id, TaskStatus.SUCCEEDED)
    db_session.rollback()
    assert db_session.get(Task, task.id).status == TaskStatus.QUARANTINED_RESTORE.value
