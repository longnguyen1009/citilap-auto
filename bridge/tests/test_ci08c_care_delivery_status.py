"""Care list must reflect delivery evidence rather than a stale queue snapshot."""
import pytest

from app.autosale.retention_and_qa import list_post_purchase_care_schedules
from app.core.models import Conversation, OutboundDispatch, PostPurchaseCareSchedule, Task, utcnow


@pytest.mark.parametrize(("task_status", "delivery_status", "receipt", "expected"), [
    ("PENDING", "queued", None, "QUEUED"),
    ("SENDING", "sending", None, "SENDING"),
    ("UNCERTAIN", "uncertain", None, "UNCERTAIN"),
    ("FAILED", "failed", None, "FAILED"),
    ("SUCCEEDED", "sent", "confirmed-receipt", "SENT"),
    ("SUCCEEDED", "sent", None, "UNCONFIRMED"),
])
def test_care_list_projects_current_delivery_evidence(db_session, task_status, delivery_status, receipt, expected):
    conv = Conversation(
        id="ci08c-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08c-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    task = Task(
        id="ci08c-task", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{schedule.id}", status=task_status,
    )
    db_session.add_all([conv, schedule, task])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="ci08c-dispatch", task_id=task.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{schedule.id}",
        delivery_status=delivery_status, external_msg_id=receipt,
    ))
    db_session.commit()
    rows = list_post_purchase_care_schedules(db_session, conversation_id=conv.id)
    assert len(rows) == 1
    assert rows[0]["status"] == expected
    db_session.refresh(schedule)
    assert schedule.status == "QUEUED", "Read-side projection must preserve stored scheduling history"


@pytest.mark.parametrize(
    ("sched_status", "task_status", "delivery_status", "receipt", "expected"),
    [
        ("QUEUED", "LEASED", "queued", None, "QUEUED"),
        ("QUEUED", "CANCELLED_STALE", "cancelled", None, "CANCELLED"),
        ("QUEUED", "SUCCEEDED", "sent", "   ", "UNCONFIRMED"),
        ("QUEUED", "SUCCEEDED", "queued", "rcpt-contradict", "UNCONFIRMED"),
        ("CANCELLED", "SENDING", "sending", None, "SENDING"),
        ("CANCELLED", "UNCERTAIN", "uncertain", None, "UNCERTAIN"),
        ("CANCELLED", "SUCCEEDED", "sent", "rcpt-after-cancel", "SENT"),
    ],
)
def test_care_list_cancelled_snapshot_never_hides_inflight_uncertain_or_sent_and_checks_contradictions(
    db_session, sched_status, task_status, delivery_status, receipt, expected
):
    conv = Conversation(
        id="ci08c-edge-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-edge-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08c-edge-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status=sched_status,
    )
    task = Task(
        id="ci08c-edge-task", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{schedule.id}", status=task_status,
    )
    db_session.add_all([conv, schedule, task])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="ci08c-edge-disp", task_id=task.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{schedule.id}",
        delivery_status=delivery_status, external_msg_id=receipt,
    ))
    db_session.commit()

    rows = list_post_purchase_care_schedules(db_session, conversation_id=conv.id)
    assert len(rows) == 1
    assert rows[0]["status"] == expected
    db_session.refresh(schedule)
    assert schedule.status == sched_status


@pytest.mark.parametrize("mismatch_kind", ["task_account", "task_conv", "disp_account", "disp_source"])
def test_care_list_rejects_mismatched_task_or_dispatch_for_sent_confirmation(db_session, mismatch_kind):
    conv = Conversation(
        id="ci08c-mm-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-mm-thread",
    )
    other_conv = Conversation(
        id="ci08c-mm-conv2", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-mm-thread2",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08c-mm-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    task = Task(
        id="ci08c-mm-task",
        account_id="acc_sale_2" if mismatch_kind == "task_account" else conv.account_id,
        conversation_id=other_conv.id if mismatch_kind == "task_conv" else conv.id,
        origin="AI",
        type="MESSENGER_SEND",
        idempotency_key=f"care:{schedule.id}",
        status="SUCCEEDED",
    )
    db_session.add_all([conv, other_conv, schedule, task])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="ci08c-mm-disp",
        task_id=task.id,
        account_id="acc_sale_2" if mismatch_kind == "disp_account" else conv.account_id,
        channel_type=conv.channel_type,
        source_id="br:care:other-schedule" if mismatch_kind == "disp_source" else f"br:care:{schedule.id}",
        delivery_status="sent",
        external_msg_id="rcpt-should-not-confirm",
    ))
    db_session.commit()

    rows = list_post_purchase_care_schedules(db_session, conversation_id=conv.id)
    assert len(rows) == 1
    assert rows[0]["status"] == "UNCONFIRMED"


@pytest.mark.parametrize(
    ("stored_status", "expected"),
    [
        ("SCHEDULED", "SCHEDULED"),
        ("DRAFT_CREATED", "DRAFT_CREATED"),
        ("CANCELLED", "CANCELLED"),
        ("SENT", "UNCONFIRMED"),
        ("QUEUED", "UNCONFIRMED"),
    ],
)
def test_care_list_no_task_preserves_non_sent_and_marks_legacy_sent_or_queued_unconfirmed(
    db_session, stored_status, expected
):
    conv = Conversation(
        id="ci08c-nt-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-nt-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08c-nt-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status=stored_status,
    )
    db_session.add_all([conv, schedule])
    db_session.commit()

    rows = list_post_purchase_care_schedules(db_session, conversation_id=conv.id)
    assert len(rows) == 1
    assert rows[0]["status"] == expected
    db_session.refresh(schedule)
    assert schedule.status == stored_status


def test_care_list_bulk_reads_fresh_db_without_n_plus_1(db_session):
    from sqlalchemy import event, update

    conv = Conversation(
        id="ci08c-bulk-conv", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-bulk-thread",
    )
    conv2 = Conversation(
        id="ci08c-bulk-conv2", account_id="acc_sale_1", channel_type="PERSONAL", external_thread_id="ci08c-bulk-thread2",
    )
    s1 = PostPurchaseCareSchedule(
        id="ci08c-bulk-1", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    s2 = PostPurchaseCareSchedule(
        id="ci08c-bulk-2", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="MONTH_6_MAINTENANCE", due_at=utcnow(), status="QUEUED",
    )
    s3 = PostPurchaseCareSchedule(
        id="ci08c-bulk-3", account_id=conv2.account_id, conversation_id=conv2.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="SCHEDULED",
    )
    t1 = Task(
        id="ci08c-bulk-t1", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{s1.id}", status="PENDING",
    )
    t2 = Task(
        id="ci08c-bulk-t2", account_id=conv.account_id, conversation_id=conv.id,
        origin="AI", type="MESSENGER_SEND", idempotency_key=f"care:{s2.id}", status="PENDING",
    )
    db_session.add_all([conv, conv2, s1, s2, s3, t1, t2])
    db_session.flush()
    d1 = OutboundDispatch(
        dispatch_id="ci08c-bulk-d1", task_id=t1.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{s1.id}", delivery_status="queued",
    )
    d2 = OutboundDispatch(
        dispatch_id="ci08c-bulk-d2", task_id=t2.id, account_id=conv.account_id,
        channel_type=conv.channel_type, source_id=f"br:care:{s2.id}", delivery_status="queued",
    )
    db_session.add_all([d1, d2])
    db_session.commit()

    # Mutate DB directly behind stale ORM identity map
    db_session.execute(
        update(Task).where(Task.id == t1.id).values(status="SUCCEEDED").execution_options(synchronize_session=False)
    )
    db_session.execute(
        update(OutboundDispatch)
        .where(OutboundDispatch.dispatch_id == d1.dispatch_id)
        .values(delivery_status="sent", external_msg_id="rcpt-fresh-1")
        .execution_options(synchronize_session=False)
    )
    db_session.execute(
        update(Task).where(Task.id == t2.id).values(status="UNCERTAIN").execution_options(synchronize_session=False)
    )
    db_session.commit()
    assert t1.status == "PENDING" and d1.delivery_status == "queued"  # stale in memory

    sql_statements: list[str] = []
    engine = db_session.get_bind()

    def _capture(_conn, _cursor, statement, *_args):
        sql_statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        rows = list_post_purchase_care_schedules(db_session, limit=20)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    by_id = {r["id"]: r["status"] for r in rows}
    assert by_id[s1.id] == "SENT"
    assert by_id[s2.id] == "UNCERTAIN"
    assert by_id[s3.id] == "SCHEDULED"
    select_count = sum(1 for q in sql_statements if q.lstrip().upper().startswith("SELECT"))
    assert select_count <= 3, f"Expected bulk queries (<=3 SELECTs), got {select_count}: {sql_statements}"


def test_ai_hub_retention_template_delivery_labels_cancel_controls_and_no_replay():
    from types import SimpleNamespace

    from app.api.templating import jinja_env

    def _row(rid: str, status: str) -> dict[str, str]:
        return {
            "id": rid,
            "customer_name": f"Khach {status}",
            "account_id": "acc_1",
            "sku": "SKU1",
            "order_code": f"ORD-{rid}",
            "milestone_type": "DAY_3_CHECKIN",
            "milestone_label": "3 ngày",
            "due_at": "09:00 10/12",
            "status": status,
            "draft_text": "noi dung cham soc",
        }

    tpl = jinja_env.get_template("ai_hub.html")
    html = tpl.render(
        request=SimpleNamespace(url=SimpleNamespace(path="/ai-hub")),
        active_page="ai_hub",
        active_tab="retention",
        csrf_token="csrf_ci08c",
        stop_all=False,
        nav_badges={},
        flash_msg="",
        flash_kind="ok",
        autonomy_level="SEMI_AUTO",
        director_decisions=[],
        matches=[],
        market_report={"demand_by_budget": [], "missed_inventory": [], "group_roi": []},
        followups=[],
        retention_schedules=[
            _row("r_sched", "SCHEDULED"),
            _row("r_draft", "DRAFT_CREATED"),
            _row("r_queued", "QUEUED"),
            _row("r_sending", "SENDING"),
            _row("r_uncertain", "UNCERTAIN"),
            _row("r_failed", "FAILED"),
            _row("r_unconf", "UNCONFIRMED"),
            _row("r_sent", "SENT"),
        ],
        qa_dashboard={"avg_score": 0, "total_audited": 0, "sale_ranking": [], "recent_reports": []},
        kb_examples=[],
        catalog_items=[],
        accounts=[],
        schedules=[],
        conversations=[],
        attribution_rows=[],
        automation_jobs=[],
    )
    assert "Đang gửi (Sending)" in html
    assert "Chưa rõ kết quả gửi (Uncertain)" in html
    assert "Gửi thất bại (Failed)" in html
    assert "Chưa đủ bằng chứng gửi (Unconfirmed)" in html
    # Cancel CSRF forms exist for SCHEDULED, DRAFT_CREATED, QUEUED
    for cid in ("r_sched", "r_draft", "r_queued"):
        assert f'action="/api/autosale/retention/{cid}/cancel"' in html
    # Trigger draft form exists ONLY for SCHEDULED
    assert 'action="/api/autosale/retention/r_sched/trigger"' in html
    for no_replay_id in ("r_draft", "r_queued", "r_sending", "r_uncertain", "r_failed", "r_unconf", "r_sent"):
        assert f'action="/api/autosale/retention/{no_replay_id}/trigger"' not in html
    # No cancel or replay form for in-flight / uncertain / unconfirmed / sent
    for locked_id in ("r_sending", "r_uncertain", "r_failed", "r_unconf", "r_sent"):
        assert f'action="/api/autosale/retention/{locked_id}/cancel"' not in html
