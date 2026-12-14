from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token
from app.api.routes_ui import router
from app.autosale import pipeline
from app.config import settings
from app.core.models import (
    Conversation,
    ConversationInternalNote,
    DealPipelineItem,
    DealPipelineActivity,
    DiscoveredPost,
    Message,
    Task,
    utcnow,
)
from app.db import get_db
from app.hunting import care, journey

SALE = "acc_sale_1"
AUTHOR = "798123456"


@pytest.fixture
def lead(db_session):
    p = DiscoveredPost(
        id="dp45",
        group_id="grp_sv",
        fb_post_id="111222333",
        assigned_account_id=SALE,
        status="COMMENTED",
        intent="BUY_LAPTOP",
        external_comment_id="987654321",
        author_name="An <b>",
        author_id=AUTHOR,
        content_text="Cần tìm laptop văn phòng 10tr",
        customer_budget_vnd=10000000,
    )
    db_session.add(p)
    db_session.commit()
    add(db_session, p, "Ngân sách tối đa 12tr, còn hàng không?", "12")
    return p


def add(db, p, text, rid):
    row = care.observe(db, p, [dict(id=rid, parent=p.external_comment_id, author_id=AUTHOR, text=text)])[0]
    db.commit()
    return row


def inbox(db, thread=AUTHOR, account=SALE, inbound=True):
    c = Conversation(
        id="in45",
        external_thread_id=thread,
        customer_name="An <b>",
        account_id=account,
        channel_type="PERSONAL",
        handoff_state="AI_AUTO",
    )
    db.add(c)
    db.flush()
    db.add(
        Message(
            id="m45",
            conversation_id=c.id,
            channel_type="PERSONAL",
            account_id=account,
            external_msg_id="ext45",
            sender_origin="CUSTOMER" if inbound else "AI",
            content_text="Mình cần xem máy 0901234567",
        )
    )
    db.commit()
    return c


def act(db, p, catalog, action, **kw):
    kw.setdefault("latest", journey.replies(db, p)[-1].id)
    journey.apply(db, p.id, action, catalog=catalog, **kw)


def test_context_budget_and_recheck(db_session, lead, catalog_fixture):
    db = db_session
    db.autoflush = False
    cat = catalog_fixture
    view = journey.panel(db, lead, cat)
    assert view["consult"]["budget"] == "12.000.000đ"
    offer = view["consult"]["offer"]
    assert offer and offer["price"] in view["consult"]["draft"]
    act(db, lead, cat, "create")
    act(db, lead, cat, "create")
    assert db.query(DealPipelineItem).count() == 1
    args = dict(expected_stage="CONSULTING", stage="QUOTED_SPECCARD", sku=offer["sku"], price=offer["value"])
    with pytest.raises(ValueError):
        act(db, lead, cat, "stage", **(args | dict(price=1)))
    act(db, lead, cat, "stage", **args)
    db.expire_all()
    assert journey.card(db, lead).deal_value_vnd == offer["value"]
    add(db, lead, "Chỉ có 8tr thôi", "13")
    assert not journey.panel(db, lead, cat)["consult"]["offer"]
    with pytest.raises(ValueError):
        act(db, lead, cat, "turn", latest=view["latest"], text="outdated")


@pytest.mark.parametrize("params", [dict(thread="12345678"), dict(account="acc_sale_2"), dict(inbound=False)])
def test_no_wrong_thread(db_session, lead, catalog_fixture, params):
    c = inbox(db_session, **params)
    assert not journey.candidate(db_session, lead)
    with pytest.raises(ValueError):
        act(db_session, lead, catalog_fixture, "handoff", conversation_id=c.id)
    assert c.handoff_state == "AI_AUTO" and not db_session.query(ConversationInternalNote).count()


def test_handoff_once_and_no_duplicate_crm_sync(db_session, lead, catalog_fixture):
    db = db_session
    c = inbox(db)
    t = Task(
        id="old",
        account_id=SALE,
        conversation_id=c.id,
        type="MESSENGER_SEND",
        origin="AI",
        idempotency_key="pending_old",
        status="PENDING",
    )
    db.add(t)
    db.commit()
    for _ in range(2):
        act(db, lead, catalog_fixture, "handoff", conversation_id=c.id)
    db.refresh(t)
    assert t.status == "CANCELLED_STALE" and c.handoff_state == "HUMAN_ACTIVE" and c.handoff_version == 2
    assert db.query(ConversationInternalNote).count() == 1
    assert db.query(Task).count() == 1
    pipeline.bootstrap_pipeline_from_existing_leads(db, catalog_adapter=catalog_fixture)
    assert db.query(DealPipelineItem).count() == 1
    view = journey.panel(db, lead, catalog_fixture)
    assert view["linked"] and "focus=in45" in view["inbox"]
    assert "0901234567" not in str(view["turns"])
    assert any(t["who"] == "Khách · Inbox" for t in view["turns"])
    assert journey.summary(db, SALE)["linked"] == 1
    from app.autosale.inbox_pro import build_living_customer_memory

    link = db.query(DealPipelineActivity).filter_by(action="INBOX_LINKED").one()
    link.detail_json = '{"conversation_id":"in45"}'  # Before V5.1
    db.add(ConversationInternalNote(id="hunt_wrong", conversation_id=c.id, author="Săn khách", note_text="PRIVATE"))
    db.commit()
    ctx = build_living_customer_memory(db, c)
    assert "12tr" in ctx["group_handoff"]["text"] and "PRIVATE" not in str(ctx)
    link.detail_json = '{"conversation_id":"other"}'
    db.commit()
    assert "group_handoff" not in build_living_customer_memory(db, c)


def test_turn_idempotency_and_closing(db_session, lead, catalog_fixture):
    db = db_session
    care.schedule(db, lead, SALE, utcnow())
    act(db, lead, catalog_fixture, "create")
    for _ in range(2):
        act(db, lead, catalog_fixture, "turn", text="Đã gửi ảnh thật 0901234567")
    assert db.query(DealPipelineActivity).filter_by(action="SALE_TURN").count() == 1
    assert not care.queue(db, SALE)
    add(db, lead, "Cho mình xin địa chỉ", "44")
    d = journey.card(db, lead)
    d.stage_entered_at = utcnow() - timedelta(hours=25)
    db.commit()
    assert journey.summary(db, SALE)["stuck"] == 1
    act(db, lead, catalog_fixture, "stage", expected_stage="CONSULTING", stage="LOST")
    assert not care.queue(db, SALE) and not db.query(Task).filter_by(status="PENDING").count()
    assert journey.panel(db, lead, catalog_fixture)["ended"]
    with pytest.raises(ValueError):
        act(db, lead, catalog_fixture, "turn", text="late")


@pytest.fixture
def client(db_session, monkeypatch, catalog_fixture):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "admin_api_token", "journey-test")
    monkeypatch.setattr("app.api.routes_ui.catalog_adapter", catalog_fixture)
    with TestClient(app) as client:
        yield client


def test_http_csrf_and_escaped_context(db_session, lead, client):
    latest = add(db_session, lead, "<script>alert(1)</script>", "59").id
    path = "/api/leads/journey/" + lead.id
    data = {"action": "create", "latest": latest}
    assert client.post(path, data=data).status_code in (401, 403)
    client.headers.update({"X-Admin-Token": "journey-test"})
    assert client.post(path, data=data).status_code == 403
    token = issue_csrf_token("journey-test")
    client.cookies.set(CSRF_COOKIE_NAME, token)
    data.update(csrf_token=token)
    assert client.post(path, data=data).status_code == 200
    html = client.get("/api/leads/context/" + lead.id).text
    assert "&lt;script&gt;" in html and "<script>" not in html and "Lưu giai đoạn" in html
    assert (
        client.post(path, data=data | {"action": "handoff", "conversation_id": "unknown"}).status_code == 409
    )


def test_inbox_updates_cap_only_after_verified_link(db_session, lead, catalog_fixture):
    c = inbox(db_session)
    msg = db_session.get(Message, "m45")
    msg.content_text = "Mình chỉ có 8tr, shop còn máy không?"
    db_session.commit()
    assert journey.panel(db_session, lead, catalog_fixture)["consult"]["offer"]
    act(db_session, lead, catalog_fixture, "handoff", conversation_id=c.id)
    panel = journey.panel(db_session, lead, catalog_fixture)
    assert not panel["consult"]["offer"] and panel["consult"]["budget"] == "8.000.000đ"
    assert not db_session.query(Task).count()


def test_focus_respects_account_and_reaches_old_conversations(db_session, client):
    c = inbox(db_session)
    db_session.add_all(
        [
            Conversation(
                id=f"new{i}", account_id=SALE, channel_type="PERSONAL", external_thread_id=f"thread{i}"
            )
            for i in range(65)
        ]
    )
    db_session.commit()
    client.headers.update({"X-Admin-Token": "journey-test"})
    assert client.get("/inbox?focus=in45&account_id=acc_sale_2").status_code == 404
    response = client.get(f"/inbox?focus={c.id}&account_id={SALE}")
    assert response.status_code == 200 and 'data-selected-conv="in45"' in response.text


def test_stale_quote_and_stopped_customer(db_session, lead, catalog_fixture, monkeypatch):
    db = db_session
    cat = catalog_fixture
    offer = journey.panel(db, lead, cat)["consult"]["offer"]
    act(db, lead, cat, "create")
    monkeypatch.setattr(cat, "is_stale", lambda *a, **kw: True)
    with pytest.raises(ValueError):
        act(
            db,
            lead,
            cat,
            "stage",
            expected_stage="CONSULTING",
            stage="QUOTED_SPECCARD",
            sku=offer["sku"],
            price=offer["value"],
        )
    add(db, lead, "Đừng liên hệ nữa", "101")
    assert journey.panel(db, lead, cat)["ended"]
    with pytest.raises(ValueError):
        act(db, lead, cat, "turn", text="late")


def check_hunt_to_won(db, group_id, catalog):
    from app.content.guardrail import seed_default_templates
    from app.core.engine import acquire_account_lock, authorize_dispatch, complete_task_dispatch, lease_next_task
    from app.core.models import FollowUpSchedule, PostPurchaseCareSchedule, TaskStatus
    from app.transport import FacebookGroupPipeline

    seed_default_templates(db)
    post, task = FacebookGroupPipeline(catalog_adapter=catalog).process_scanned_post(
        db, group_id=group_id, account_id=SALE, fb_post_id="111222333", author_id=AUTHOR,
        author_name="An", content_text="Cần mua laptop văn phòng tầm 11 triệu học kế toán",
        created_timestamp=int(utcnow().timestamp()) - 120,
    )
    assert task and post.assigned_account_id == SALE, (post.intent, post.status)
    lock = acquire_account_lock(db, SALE, "journey")
    lease = lease_next_task(db, SALE, "journey")
    assert lock and lease and lease.task_id == task.id
    fence = dict(worker_id="journey", task_lease_generation=lease.lease_generation,
                 account_lock_generation=lock.lock_generation)
    ok, reason = authorize_dispatch(db, task.id, pre_send_catalog_validator=catalog.make_task_validator(), **fence)
    assert ok, reason
    # Simulate the external receipt without contacting Facebook.
    complete_task_dispatch(db, task.id, TaskStatus.SUCCEEDED, external_msg_id="987654321", **fence)
    assert post.status == "COMMENTED"
    add(db, post, "Ngân sách tối đa 12tr, còn hàng không?", "12")
    offer = journey.panel(db, post, catalog)["consult"]["offer"]
    assert 0 < offer["value"] <= 12_000_000
    act(db, post, catalog, "create")
    act(db, post, catalog, "stage", expected_stage="CONSULTING", stage="QUOTED_SPECCARD",
        sku=offer["sku"], price=offer["value"])
    conv = inbox(db)
    act(db, post, catalog, "handoff", conversation_id=conv.id)
    assert conv.handoff_state == "HUMAN_ACTIVE"
    from app.autosale.inbox_pro import build_living_customer_memory

    context = build_living_customer_memory(db, conv)
    assert "12tr" in context["group_handoff"]["text"]
    assert context["sale_takeover_at"] and context["historical_quote"]["at"]
    assert context["historical_quote"]["sku"] == offer["sku"]
    assert context["historical_quote"]["price_vnd"] == offer["value"]
    db.add(FollowUpSchedule(id="before-won", conversation_id=conv.id, account_id=SALE, due_at=utcnow()))
    db.commit()
    act(db, post, catalog, "stage", expected_stage="QUOTED_SPECCARD", stage="DEPOSIT_BOOKED")
    act(db, post, catalog, "stage", expected_stage="DEPOSIT_BOOKED", stage="WON")
    db.expire_all()
    deal = db.query(DealPipelineItem).filter_by(discovered_post_id=post.id).one()
    assert deal.conversation_id == conv.id and deal.stage_key == conv.lead_outcome == "WON"
    assert deal.sku == offer["sku"] and deal.deal_value_vnd == offer["value"]
    assert db.get(FollowUpSchedule, "before-won").status == "CANCELLED_OUTCOME"
    assert db.query(PostPurchaseCareSchedule).filter_by(conversation_id=conv.id, sku=deal.sku).count() == 2
    assert not care.queue(db, SALE) and not db.query(Task).filter_by(status="PENDING").count()
    assert journey.summary(db, SALE)["won"] == 1


def test_hunt_to_won(db_session, catalog_fixture):
    check_hunt_to_won(db_session, "grp_sv", catalog_fixture)


def test_lost_cancels_queued_followup_preserving_uncertain(db_session, lead, catalog_fixture):
    from app.core.models import FollowUpSchedule, PostPurchaseCareSchedule

    db = db_session
    conv = inbox(db)
    act(db, lead, catalog_fixture, "handoff", conversation_id=conv.id)
    for status in ("PENDING", "UNCERTAIN"):
        db.add(FollowUpSchedule(id=status, conversation_id=conv.id, account_id=SALE,
                                due_at=utcnow(), status="QUEUED"))
        db.add(Task(id=status, account_id=SALE, conversation_id=conv.id, origin="AI",
                    type="MESSENGER_SEND", idempotency_key=f"followup:{status}", status=status))
    db.commit()
    act(db, lead, catalog_fixture, "stage", expected_stage="CONSULTING", stage="LOST")
    db.expire_all()
    assert conv.lead_outcome == "LOST"
    assert db.get(Task, "PENDING").status == "CANCELLED_STALE"
    assert db.get(Task, "UNCERTAIN").status == "UNCERTAIN"
    assert not db.query(PostPurchaseCareSchedule).filter_by(conversation_id=conv.id).count()
