"""Final dispatch must observe an operator's change from another DB session."""
from sqlalchemy.orm import Session

from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task
from app.core.models import Account, GroupMode, Task, TaskOrigin, TaskStatus, TaskType


def test_dispatch_rechecks_mode_after_another_session_disables_account(db_session):
    cached_account = db_session.get(Account, "acc_sale_1")
    assert cached_account.group_mode == GroupMode.AI_AUTO.value
    task = Task(
        id="review_cached_mode",
        account_id=cached_account.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="comment:review_cached_mode",
        payload_json='{"group_id":"grp_sv","text":"offline test"}',
    )
    db_session.add(task)
    db_session.commit()
    lock = acquire_account_lock(db_session, cached_account.id, "review_worker")
    lease = lease_next_task(db_session, cached_account.id, "review_worker")
    assert lock is not None and lease is not None

    with Session(db_session.get_bind()) as operator:
        operator.get(Account, cached_account.id).group_mode = GroupMode.OFF.value
        operator.commit()

    # SessionLocal uses expire_on_commit=False: holding this object reproduces stale cache.
    assert cached_account.group_mode == GroupMode.AI_AUTO.value
    authorized, reason = authorize_dispatch(
        db_session, task.id, "review_worker", lease.lease_generation, lock.lock_generation
    )
    assert not authorized, f"Dispatch ignored operator's OFF mode: {reason}"
