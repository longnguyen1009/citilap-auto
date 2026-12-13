from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    check_author_dedup,
    complete_task_dispatch,
    lease_next_task,
)
from app.core.models import Account, DiscoveredPost, HuntReply, Task, TaskSchedule, TaskStatus, utcnow
from app.hunting import care
from app.transport import FacebookGroupPipeline
from app.transport.playwright_facebook import GroupPlaywrightDriver

SALE = "acc_sale_1"
AUTHOR = "781000001"
PARENT = "84560001"


@pytest.fixture
def post(db_session):
    row = DiscoveredPost(
        id="dp_care",
        group_id="grp_sv",
        fb_post_id="1234567",
        external_comment_id=PARENT,
        assigned_account_id=SALE,
        author_id=AUTHOR,
        author_name="Hà <script>",
        status="COMMENTED",
    )
    db_session.add(row)
    db_session.commit()
    return row


def reply(text="Cho mình xin ảnh", rid="12345678"):
    return dict(author_id=AUTHOR, parent=PARENT, id=rid, text=text)


def test_schedule_after_verified_dispatch(db_session, catalog_fixture):
    db = db_session
    p, t = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db,
        group_id="grp_sv",
        account_id=SALE,
        fb_post_id="1234567",
        author_id=AUTHOR,
        author_name="An",
        content_text="Cần tìm laptop tầm 12tr học kế toán",
    )
    lock = acquire_account_lock(db, account_id=SALE, worker_id="w")
    lease = lease_next_task(db, account_id=SALE, worker_id="w")
    args = dict(
        task_id=t.id,
        worker_id="w",
        task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation,
    )
    assert authorize_dispatch(db, **args, pre_send_catalog_validator=catalog_fixture.make_task_validator())[0]
    complete_task_dispatch(db, **args, outcome=TaskStatus.SUCCEEDED, external_msg_id=PARENT)
    care.schedule(db, p, SALE, utcnow())
    db.commit()
    slots = db.query(TaskSchedule).order_by(TaskSchedule.due_at).all()
    assert len(slots) == 3
    assert [
        round((slot.due_at.replace(tzinfo=None) - t.completed_at.replace(tzinfo=None)).total_seconds() / 60)
        for slot in slots
    ] == [15, 120, 1440]
    assert not lease_next_task(db, account_id=SALE, worker_id="w")
    slots[0].due_at = utcnow() - timedelta(seconds=5)
    db.commit()
    leased = lease_next_task(db, account_id=SALE, worker_id="w")
    assert leased and leased.task_id == slots[0].task_id

    class Page:
        def goto(self, url):
            self.url = url

        def inner_text(self, selector):
            return "Facebook"

        def extract_comments(self):
            return [reply()]

    page = Page()
    ok, detail = GroupPlaywrightDriver().execute_group_reply_check_task(
        db,
        task_id=leased.task_id,
        worker_id="w",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=page,
    )
    assert ok and detail == "CUSTOMER_REPLY_DETECTED"
    assert page.url.endswith("?comment_id=" + PARENT)
    assert care.queue(db, SALE)[0]["kind"] == "Xin ảnh"


def test_dedup_and_reply_branch(db_session, post, monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "app.transport.playwright_facebook.notifier.send_alert", lambda **kw: alerts.append(kw)
    )
    driver = GroupPlaywrightDriver()
    batch = [
        reply() | dict(parent="99"),
        reply() | dict(author_id="nobody"),
        reply(),
        reply(),
        reply("Inbox mình 0901234567", "888"),
    ]
    for expected in [True, False]:
        assert (
            driver.detect_customer_reply_on_comment(
                db_session, discovered_post_id=post.id, observed_replies=batch
            )
            is expected
        )
    assert len(alerts) == 1 and "0901234567" not in alerts[0]["body"]
    assert db_session.query(HuntReply).count() == 2 and post.has_customer_reply
    assert not care.queue(db_session, "acc_sale_2")
    assert care.queue(db_session, SALE)[0]["kind"] == "Muốn trao đổi riêng"
    assert not care.observe(db_session, post, [reply(rid="")])


@pytest.mark.parametrize("text,stop", [("Mình đã mua rồi", False), ("Đừng liên hệ nữa", True)])
def test_close_and_opt_out(db_session, post, text, stop):
    care.schedule(db_session, post, SALE, utcnow())
    db_session.commit()
    care.observe(db_session, post, [reply(text, "200"), reply()])
    db_session.commit()
    assert not care.queue(db_session, SALE)
    assert not db_session.query(Task).filter_by(status="PENDING").count()
    assert not care.observe(db_session, post, [reply("Còn hàng?", "300")])
    assert check_author_dedup(db_session, AUTHOR)[0] is not stop


def test_wrong_owner_or_paused_mode(db_session, post):
    care.schedule(db_session, post, SALE, utcnow())
    db_session.commit()
    task = db_session.query(Task).first()
    assert care.visit_allowed(db_session, task)
    db_session.get(Account, SALE).group_mode = "OFF"
    db_session.commit()
    assert not care.visit_allowed(db_session, task)
    db_session.get(Account, SALE).group_mode = "AI_AUTO"
    post.assigned_account_id = "acc_sale_2"
    db_session.commit()
    assert not care.visit_allowed(db_session, task)


def test_history_and_csrf(db_session, post, monkeypatch):
    from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token
    from app.api.routes_ui import router
    from app.db import get_db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "admin_api_token", "care-test")
    event = care.observe(db_session, post, [reply("<script>giá?</script>")])[0]
    db_session.commit()
    path = f"/api/leads/replies/{event.id}/action"
    with TestClient(app) as client:
        assert client.post(path, data={"action": "done"}).status_code in (401, 403)
        client.headers.update({"X-Admin-Token": "care-test"})
        token = issue_csrf_token("care-test")
        client.cookies.set(CSRF_COOKIE_NAME, token)
        html = client.get("/api/leads/context/" + post.id).text
        assert "&lt;script&gt;" in html and "<script>" not in html and "Nhắc sau" in html
        assert client.post(path, data={"action": "done"}).status_code == 403
        for action, status in [("later", 200), ("done", 200), ("later", 409)]:
            assert client.post(path, data={"csrf_token": token, "action": action}).status_code == status
            db_session.refresh(event)
            if event.state == "LATER":
                assert event.due_at.replace(tzinfo=None) > utcnow().replace(tzinfo=None) + timedelta(
                    minutes=119
                )
    assert event.state == "DONE" and not db_session.query(Task).count()


def test_identity_history_and_distinct_replies(db_session, post):
    assert care.classify("Anh hỏi giá máy này") == "price"
    assert care.classify("Có ảnh không shop?") == "photo"
    assert len(care.observe(db_session, post, [reply(rid="10"), reply(rid="11")])) == 2
    db_session.add_all(
        [
            DiscoveredPost(
                id=key,
                group_id="grp_sv",
                fb_post_id=key,
                author_name=post.author_name,
                author_id=author,
                content_text="Tìm laptop 0901234567",
                opportunity_id="opp" + key,
            )
            for key, author in [("prev", AUTHOR), ("other", "222")]
        ]
    )
    db_session.commit()
    previous = care.history(db_session, post)["previous"]
    assert len(previous) == 1 and previous[0]["id"] == "prev"
    assert "0901234567" not in previous[0]["text"]


def test_missed_visits_collapse(db_session, post):
    care.schedule(db_session, post, SALE, utcnow() - timedelta(hours=3))
    db_session.commit()
    tasks = (
        db_session.query(Task)
        .join(TaskSchedule, TaskSchedule.task_id == Task.id)
        .order_by(TaskSchedule.due_at)
        .all()
    )
    assert not care.visit_allowed(db_session, tasks[0])
    assert care.visit_allowed(db_session, tasks[1])
