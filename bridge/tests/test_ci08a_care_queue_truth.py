"""Post-purchase care needs explicit AI eligibility and honest queue status."""
import pytest

from app.autosale.retention_and_qa import trigger_or_process_due_care_schedules
from app.core.engine import set_stop_all
from app.core.models import Account, Conversation, PostPurchaseCareSchedule, Task, utcnow


@pytest.mark.parametrize(("mode", "handoff", "sync", "should_queue"), [
    ("AI_DRAFT", "AI_AUTO", "READY", False),
    ("HUMAN_ONLY", "AI_AUTO", "READY", False),
    ("AI_AUTO", "AI_DRAFT", "READY", False),
    ("AI_AUTO", "WAITING_HUMAN", "READY", False),
    ("AI_AUTO", "AI_AUTO", "SYNC_GAP", False),
    ("AI_AUTO", "AI_AUTO", "READY", True),
])
def test_care_queue_eligibility_and_status(db_session, mode, handoff, sync, should_queue):
    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, "acc_sale_1")
    account.messenger_mode = mode
    conv = Conversation(
        id="ci08a-conv", account_id=account.id, channel_type=account.channel_type,
        external_thread_id="ci08a-thread", handoff_state=handoff, sync_state=sync,
        lead_outcome="WON",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08a-care", account_id=account.id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="SCHEDULED",
        draft_text="fixture care only",
    )
    db_session.add_all([conv, schedule])
    db_session.commit()
    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=schedule.id)
    tasks = db_session.query(Task).filter(Task.conversation_id == conv.id).all()
    assert len(tasks) == int(should_queue)
    db_session.refresh(schedule)
    assert schedule.status != "SENT", "Queueing a PENDING task is not confirmed delivery"
    if should_queue:
        assert schedule.status == "QUEUED"


def test_skipping_already_queued_care_does_not_rollback_caller_changes(db_session):
    account = db_session.get(Account, "acc_sale_2")
    conv = Conversation(
        id="ci08a-skip-conv", account_id=account.id, channel_type=account.channel_type,
        external_thread_id="ci08a-skip-thread",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08a-skip-care", account_id=account.id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="QUEUED",
    )
    db_session.add_all([conv, schedule])
    db_session.commit()
    account.name = "pending caller edit"
    trigger_or_process_due_care_schedules(db_session, force_schedule_id=schedule.id)
    db_session.refresh(account)
    assert account.name == "pending caller edit", "Skipping a schedule must not discard caller data"


@pytest.mark.parametrize("autonomous_send", [True, False])
def test_concurrent_care_force_creates_one_dispatch(db_session, autonomous_send):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from app.core.models import Message, OutboundDispatch

    set_stop_all(db_session, enabled=False, actor="fixture")
    conv = Conversation(
        id="ci08a-race-conv", account_id="acc_sale_2", channel_type="PERSONAL",
        external_thread_id="ci08a-race-thread", handoff_state="AI_AUTO", sync_state="READY",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08a-race-care", account_id=conv.account_id, conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="SCHEDULED", draft_text="fixture",
    )
    db_session.add_all([conv, schedule])
    db_session.commit()
    engine = db_session.get_bind()
    start = Barrier(8)

    def trigger(_):
        with Session(engine) as session:
            start.wait(timeout=10)
            return trigger_or_process_due_care_schedules(
                session, autonomous_send=autonomous_send, force_schedule_id="ci08a-race-care",
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(trigger, range(8)))
    assert all(result["ok"] is True for result in results)
    assert db_session.query(Task).filter(Task.idempotency_key == "care:ci08a-race-care").count() == int(autonomous_send)
    assert db_session.query(OutboundDispatch).filter(OutboundDispatch.source_id == "br:care:ci08a-race-care").count() == int(autonomous_send)
    assert db_session.query(Message).filter(Message.source_id == "br:care:ci08a-race-care").count() == int(not autonomous_send)


@pytest.mark.parametrize(
    ("stop_all", "acc_status", "stop_flag", "handoff", "sync"),
    [
        (True, "ACTIVE", False, "AI_AUTO", "READY"),
        (False, "PAUSED", False, "AI_AUTO", "READY"),
        (False, "ACTIVE", True, "AI_AUTO", "READY"),
        (False, "ACTIVE", False, "HUMAN_ACTIVE", "READY"),
        (False, "ACTIVE", False, "AI_AUTO", "BACKFILLING"),
    ],
)
def test_care_blocks_stop_all_inactive_human_active_and_backfilling(
    db_session, stop_all, acc_status, stop_flag, handoff, sync
):
    set_stop_all(db_session, enabled=stop_all, actor="fixture")
    account = db_session.get(Account, "acc_sale_2")
    assert account is not None
    account.status = acc_status
    account.stop_flag = stop_flag
    conv = Conversation(
        id="ci08a-blk-conv",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci08a-blk-thread",
        handoff_state=handoff,
        sync_state=sync,
        lead_outcome="WON",
    )
    schedule = PostPurchaseCareSchedule(
        id="ci08a-blk-care",
        account_id=account.id,
        conversation_id=conv.id,
        milestone_type="DAY_3_CHECKIN",
        due_at=utcnow(),
        status="SCHEDULED",
        draft_text="fixture care only",
    )
    db_session.add_all([conv, schedule])
    db_session.commit()

    res = trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=schedule.id)
    if stop_all:
        assert res["ok"] is False and res.get("blocked_by_stop_all") is True
    assert db_session.query(Task).filter(Task.conversation_id == conv.id).count() == 0
    db_session.refresh(schedule)
    assert schedule.status != "QUEUED" and schedule.status != "SENT"


def test_care_reads_fresh_db_not_stale_session_and_is_idempotent_on_repeat_and_default_draft(db_session):
    from sqlalchemy import update

    from app.core.models import OutboundDispatch, TaskStatus

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, "acc_sale_2")
    assert account is not None and account.messenger_mode == "AI_AUTO"

    # 1. Default autonomous_send=False creates draft only, 0 Tasks
    conv_draft = Conversation(
        id="ci08a-draft-conv",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci08a-draft-thread",
        handoff_state="AI_AUTO",
        sync_state="READY",
        lead_outcome="WON",
    )
    sched_draft = PostPurchaseCareSchedule(
        id="ci08a-draft-care",
        account_id=account.id,
        conversation_id=conv_draft.id,
        milestone_type="DAY_3_CHECKIN",
        due_at=utcnow(),
        status="SCHEDULED",
        draft_text="draft care only",
    )
    db_session.add_all([conv_draft, sched_draft])
    db_session.commit()
    res_d = trigger_or_process_due_care_schedules(db_session, force_schedule_id=sched_draft.id)
    assert res_d["ok"] is True
    assert db_session.query(Task).filter(Task.conversation_id == conv_draft.id).count() == 0
    db_session.refresh(sched_draft)
    assert sched_draft.status == "DRAFT_CREATED"

    # 2. Stale session: DB flipped to HUMAN_ACTIVE & account HUMAN_ONLY via raw UPDATE -> must NOT queue
    conv_stale = Conversation(
        id="ci08a-stale-conv",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci08a-stale-thread",
        handoff_state="AI_AUTO",
        sync_state="READY",
        handoff_version=3,
        context_version=4,
        lead_outcome="WON",
    )
    sched_stale = PostPurchaseCareSchedule(
        id="ci08a-stale-care",
        account_id=account.id,
        conversation_id=conv_stale.id,
        milestone_type="DAY_3_CHECKIN",
        due_at=utcnow(),
        status="SCHEDULED",
        draft_text="stale check",
    )
    db_session.add_all([conv_stale, sched_stale])
    db_session.commit()
    db_session.execute(
        update(Conversation)
        .where(Conversation.id == conv_stale.id)
        .values(handoff_state="HUMAN_ACTIVE")
        .execution_options(synchronize_session=False)
    )
    db_session.commit()
    assert conv_stale.handoff_state == "AI_AUTO"  # stale in memory
    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=sched_stale.id)
    assert db_session.query(Task).filter(Task.conversation_id == conv_stale.id).count() == 0

    # 2b. Stale Account in Session: DB flipped messenger_mode to HUMAN_ONLY via raw UPDATE -> must NOT queue
    conv_stale_acc = Conversation(
        id="ci08a-stale-acc-conv",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci08a-stale-acc-thread",
        handoff_state="AI_AUTO",
        sync_state="READY",
        lead_outcome="WON",
    )
    sched_stale_acc = PostPurchaseCareSchedule(
        id="ci08a-stale-acc-care",
        account_id=account.id,
        conversation_id=conv_stale_acc.id,
        milestone_type="DAY_3_CHECKIN",
        due_at=utcnow(),
        status="SCHEDULED",
        draft_text="stale account check",
    )
    db_session.add_all([conv_stale_acc, sched_stale_acc])
    db_session.commit()
    db_session.execute(
        update(Account)
        .where(Account.id == account.id)
        .values(messenger_mode="HUMAN_ONLY")
        .execution_options(synchronize_session=False)
    )
    db_session.commit()
    assert account.messenger_mode == "AI_AUTO"  # stale in memory
    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=sched_stale_acc.id)
    assert db_session.query(Task).filter(Task.conversation_id == conv_stale_acc.id).count() == 0
    # Restore account to AI_AUTO for positive test below
    account.messenger_mode = "AI_AUTO"
    db_session.commit()

    # 3. Positive AI_AUTO + READY queues exactly 1 Task with expected versions & 1 OutboundDispatch;
    #    repeating force (even if schedule reset or Task became UNCERTAIN) never duplicates or replays
    conv_ok = Conversation(
        id="ci08a-ok-conv",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci08a-ok-thread",
        handoff_state="AI_AUTO",
        sync_state="READY",
        handoff_version=5,
        context_version=9,
        lead_outcome="WON",
    )
    sched_ok = PostPurchaseCareSchedule(
        id="ci08a-ok-care",
        account_id=account.id,
        conversation_id=conv_ok.id,
        milestone_type="DAY_3_CHECKIN",
        due_at=utcnow(),
        status="SCHEDULED",
        draft_text="care msg",
    )
    db_session.add_all([conv_ok, sched_ok])
    db_session.commit()

    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=sched_ok.id)
    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=sched_ok.id)
    tasks = db_session.query(Task).filter(Task.conversation_id == conv_ok.id).all()
    dispatches = db_session.query(OutboundDispatch).filter(OutboundDispatch.source_id == f"br:care:{sched_ok.id}").all()
    assert len(tasks) == 1 and len(dispatches) == 1
    assert tasks[0].status == TaskStatus.PENDING.value
    assert tasks[0].expected_handoff_v == 5 and tasks[0].expected_context_v == 9
    assert tasks[0].idempotency_key == f"care:{sched_ok.id}"
    db_session.refresh(sched_ok)
    assert sched_ok.status == "QUEUED"

    # Simulate an existing UNCERTAIN task + DRAFT_CREATED schedule -> must NOT replay, fake QUEUED, or raise IntegrityError
    tasks[0].status = TaskStatus.UNCERTAIN.value
    sched_ok.status = "DRAFT_CREATED"
    db_session.commit()
    trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=sched_ok.id)
    db_session.refresh(tasks[0])
    db_session.refresh(sched_ok)
    assert tasks[0].status == TaskStatus.UNCERTAIN.value
    assert sched_ok.status == "DRAFT_CREATED"
    assert db_session.query(Task).filter(Task.conversation_id == conv_ok.id).count() == 1


def test_ai_hub_retention_template_renders_queued_sent_cancelled_and_unknown_honestly():
    from types import SimpleNamespace

    from app.api.templating import jinja_env

    tpl = jinja_env.get_template("ai_hub.html")
    html = tpl.render(
        request=SimpleNamespace(url=SimpleNamespace(path="/ai-hub")),
        active_page="ai_hub",
        active_tab="retention",
        csrf_token="qa",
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
            {
                "id": "r_q",
                "customer_name": "Khach Queued",
                "account_id": "acc_1",
                "sku": "SKU1",
                "order_code": "ORD1",
                "milestone_type": "DAY_3_CHECKIN",
                "milestone_label": "3 ngày",
                "due_at": "09:00 10/12",
                "status": "QUEUED",
                "draft_text": "msg q",
            },
            {
                "id": "r_s",
                "customer_name": "Khach Sent",
                "account_id": "acc_1",
                "sku": "SKU1",
                "order_code": "ORD2",
                "milestone_type": "DAY_3_CHECKIN",
                "milestone_label": "3 ngày",
                "due_at": "09:00 10/12",
                "status": "SENT",
                "draft_text": "msg s",
            },
            {
                "id": "r_c",
                "customer_name": "Khach Cancelled",
                "account_id": "acc_1",
                "sku": "SKU1",
                "order_code": "ORD_C",
                "milestone_type": "DAY_3_CHECKIN",
                "milestone_label": "3 ngày",
                "due_at": "09:00 10/12",
                "status": "CANCELLED",
                "draft_text": "msg c",
            },
            {
                "id": "r_u",
                "customer_name": "Khach Unknown",
                "account_id": "acc_1",
                "sku": "SKU1",
                "order_code": "ORD3",
                "milestone_type": "DAY_3_CHECKIN",
                "milestone_label": "3 ngày",
                "due_at": "09:00 10/12",
                "status": "CUSTOM_PENDING_STATUS",
                "draft_text": "msg u",
            },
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
    assert "Đang chờ gửi (Queued)" in html
    assert "Đã gửi (Sent)" in html
    assert "CUSTOM_PENDING_STATUS" in html
    assert html.count("Đã hủy") == 1
    assert "Đã xếp gửi" not in html


@pytest.mark.parametrize("after_queue", [True, False])
def test_care_respects_customer_stop_before_and_after_queue(db_session, after_queue):
    from app.autosale.inbox_control import dispatch_block
    from app.core.models import Message

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, "acc_sale_1")
    account.messenger_mode = "AI_AUTO"
    conv = Conversation(id="buyers", account_id=account.id, channel_type=account.channel_type,
                        external_thread_id="buyers", handoff_state="AI_AUTO", sync_state="READY", lead_outcome="WON")
    row = PostPurchaseCareSchedule(id="care-stop", account_id=account.id, conversation_id=conv.id,
                                   milestone_type="DAY_3_CHECKIN", due_at=utcnow(), status="SCHEDULED")
    db_session.add_all([conv, row])
    db_session.commit()
    if after_queue:
        trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=row.id)
        task = db_session.query(Task).filter_by(conversation_id=conv.id).one()
        assert dispatch_block(db_session, task, conv) is None
    db_session.add(Message(id="m-stop", conversation_id=conv.id, account_id=account.id,
                           channel_type=conv.channel_type, external_msg_id="m-stop",
                           sender_origin="CUSTOMER", content_text="Đừng liên hệ nữa"))
    db_session.commit()
    if after_queue:
        assert dispatch_block(db_session, task, conv) == "INBOX_V5_STOP"
    else:
        trigger_or_process_due_care_schedules(db_session, autonomous_send=True, force_schedule_id=row.id)
        assert row.status == "CANCELLED"
        assert not db_session.query(Task).filter_by(conversation_id=conv.id).first()
