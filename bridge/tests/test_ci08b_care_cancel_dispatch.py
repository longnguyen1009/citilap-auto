"""Cancelling post-purchase care must stop outbound tasks not yet sent."""
import pytest

from app.autosale.retention_and_qa import cancel_post_purchase_care
from app.core.models import Conversation, OutboundDispatch, PostPurchaseCareSchedule, Task, utcnow


@pytest.mark.parametrize("task_status", ["PENDING", "LEASED", "SENDING", "UNCERTAIN"])
def test_cancel_care_stops_only_unsent_task(db_session, task_status):
    conv = Conversation(
        id="ci08b-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08b-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08b-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    task = Task(
        id="ci08b-task", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{schedule.id}", status=task_status,
    )
    db_session.add_all([conv, schedule, task])
    db_session.flush()
    dispatch = OutboundDispatch(
        dispatch_id="ci08b-dispatch", task_id=task.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{schedule.id}",
        delivery_status="queued" if task_status in ("PENDING", "LEASED") else task_status.lower(),
    )
    db_session.add(dispatch)
    db_session.commit()
    cancel_post_purchase_care(db_session, schedule_id=schedule.id)
    db_session.refresh(task)
    db_session.refresh(dispatch)
    if task_status in ("PENDING", "LEASED"):
        assert task.status.startswith("CANCELLED"), "Cancelled care must not remain eligible for dispatch"
        assert dispatch.delivery_status == "cancelled"
    else:
        assert task.status == task_status, "In-flight or ambiguous delivery must never be reset for retry"
        assert dispatch.delivery_status == task_status.lower()


@pytest.mark.parametrize("terminal_status", ["SUCCEEDED", "FAILED"])
def test_cancel_care_preserves_succeeded_and_failed_tasks_and_dispatch(db_session, terminal_status):
    conv = Conversation(
        id="ci08b-term-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08b-term-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08b-term-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    task = Task(
        id="ci08b-term-task", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{schedule.id}", status=terminal_status,
    )
    db_session.add_all([conv, schedule, task])
    db_session.flush()
    dispatch = OutboundDispatch(
        dispatch_id="ci08b-term-dispatch", task_id=task.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{schedule.id}",
        delivery_status="queued",
    )
    db_session.add(dispatch)
    db_session.commit()

    cancel_post_purchase_care(db_session, schedule_id=schedule.id)
    db_session.refresh(task)
    db_session.refresh(dispatch)
    assert task.status == terminal_status
    assert dispatch.delivery_status == "queued"


def test_cancel_care_stale_session_does_not_override_db_sending(db_session):
    from sqlalchemy import update

    conv = Conversation(
        id="ci08b-stale-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08b-stale-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08b-stale-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    task = Task(
        id="ci08b-stale-task", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{schedule.id}", status="PENDING",
    )
    db_session.add_all([conv, schedule, task])
    db_session.flush()
    dispatch = OutboundDispatch(
        dispatch_id="ci08b-stale-dispatch", task_id=task.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{schedule.id}",
        delivery_status="queued",
    )
    db_session.add(dispatch)
    db_session.commit()

    # Worker moved task to SENDING directly in DB while db_session still caches PENDING
    db_session.execute(
        update(Task)
        .where(Task.id == task.id)
        .values(status="SENDING")
        .execution_options(synchronize_session=False)
    )
    db_session.commit()
    assert task.status == "PENDING"  # stale in memory

    cancel_post_purchase_care(db_session, schedule_id=schedule.id)
    db_session.refresh(task)
    db_session.refresh(dispatch)
    assert task.status == "SENDING"
    assert dispatch.delivery_status == "queued"


def test_cancel_care_scope_idempotency_no_task_and_not_leaseable(db_session):
    from app.core.engine import lease_next_task, set_stop_all

    set_stop_all(db_session, enabled=False, actor="fixture")
    conv = Conversation(
        id="ci08b-iso-conv", account_id="acc_sale_2", channel_type="PERSONAL",
        external_thread_id="ci08b-iso-thread", handoff_state="AI_AUTO", sync_state="READY",
    )
    conv_notask = Conversation(
        id="ci08b-iso-conv2", account_id="acc_sale_2", channel_type="PERSONAL",
        external_thread_id="ci08b-iso-thread2", handoff_state="AI_AUTO", sync_state="READY",
    )
    sched_target = PostPurchaseCareSchedule(
        id="ci08b-iso-target", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    sched_other = PostPurchaseCareSchedule(
        id="ci08b-iso-other", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="MONTH_6_MAINTENANCE", due_at=utcnow(), status="QUEUED",
    )
    sched_notask = PostPurchaseCareSchedule(
        id="ci08b-iso-notask", account_id=conv_notask.account_id, conversation_id=conv_notask.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="DRAFT_CREATED",
    )
    task_target = Task(
        id="ci08b-iso-task-1", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", priority=1,
        idempotency_key=f"care:{sched_target.id}", status="PENDING",
    )
    task_other = Task(
        id="ci08b-iso-task-2", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", priority=5,
        idempotency_key=f"care:{sched_other.id}", status="PENDING",
    )
    db_session.add_all([conv, conv_notask, sched_target, sched_other, sched_notask, task_target, task_other])
    db_session.flush()
    disp_target = OutboundDispatch(
        dispatch_id="ci08b-iso-disp-1", task_id=task_target.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{sched_target.id}", delivery_status="queued",
    )
    disp_other = OutboundDispatch(
        dispatch_id="ci08b-iso-disp-2", task_id=task_other.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{sched_other.id}", delivery_status="queued",
    )
    db_session.add_all([disp_target, disp_other])
    db_session.commit()

    # Cancel target twice (idempotent) + cancel schedule without task
    cancel_post_purchase_care(db_session, schedule_id=sched_target.id)
    cancel_post_purchase_care(db_session, schedule_id=sched_target.id)
    cancel_post_purchase_care(db_session, schedule_id=sched_notask.id)

    db_session.refresh(sched_target)
    db_session.refresh(sched_other)
    db_session.refresh(sched_notask)
    db_session.refresh(task_target)
    db_session.refresh(task_other)
    db_session.refresh(disp_target)
    db_session.refresh(disp_other)

    assert sched_target.status == "CANCELLED"
    assert sched_notask.status == "CANCELLED"
    assert task_target.status == "CANCELLED_STALE"
    assert disp_target.delivery_status == "cancelled"
    # Other schedule/task/dispatch must remain completely untouched
    assert sched_other.status == "QUEUED"
    assert task_other.status == "PENDING"
    assert disp_other.delivery_status == "queued"

    # Engine must NOT lease the cancelled higher-priority target task; it leases task_other instead
    leased = lease_next_task(db_session, account_id=conv.account_id, worker_id="w_ci08b")
    assert leased is not None
    assert leased.task_id == task_other.id
    # Subsequent lease returns None (no other pending task, cancelled target is never re-leased)
    assert lease_next_task(db_session, account_id=conv.account_id, worker_id="w_ci08b") is None


def test_cancel_and_force_queue_serialize_without_leaving_pending_dispatch(db_session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from app.autosale.retention_and_qa import trigger_or_process_due_care_schedules
    from app.core.engine import set_stop_all

    set_stop_all(db_session, enabled=False, actor="fixture")
    conv = Conversation(
        id="ci08b-race-conv", account_id="acc_sale_2", channel_type="PERSONAL",
        external_thread_id="ci08b-race-thread", handoff_state="AI_AUTO", sync_state="READY",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08b-race-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="SCHEDULED", draft_text="fixture",
    )
    db_session.add_all([conv, schedule])
    db_session.commit()
    engine = db_session.get_bind()
    start = Barrier(2)

    def run_queue():
        with Session(engine) as s:
            start.wait(timeout=10)
            return trigger_or_process_due_care_schedules(
                s, autonomous_send=True, force_schedule_id=schedule.id,
            )

    def run_cancel():
        with Session(engine) as s:
            start.wait(timeout=10)
            return cancel_post_purchase_care(s, schedule_id=schedule.id).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_q = pool.submit(run_queue)
        f_c = pool.submit(run_cancel)
        q_res = f_q.result()
        c_status = f_c.result()

    assert q_res["ok"] is True
    assert c_status == "CANCELLED"
    db_session.expire_all()
    sched_fresh = db_session.get(PostPurchaseCareSchedule, schedule.id)
    assert sched_fresh is not None and sched_fresh.status == "CANCELLED"
    active_tasks = (
        db_session.query(Task)
        .filter(Task.idempotency_key == f"care:{schedule.id}", Task.status.in_(["PENDING", "LEASED"]))
        .count()
    )
    queued_dispatches = (
        db_session.query(OutboundDispatch)
        .filter(OutboundDispatch.source_id == f"br:care:{schedule.id}", OutboundDispatch.delivery_status == "queued")
        .count()
    )
    assert active_tasks == 0
    assert queued_dispatches == 0
