from dataclasses import replace

import pytest

from app.catalog.adapter import CatalogItem
from app.core.models import Account, FacebookGroup, Task
from app.hunting import advisor, cases
from app.transport import FacebookGroupPipeline


def test_consultation(db_session, catalog_fixture):
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text="Cần tìm laptop tầm 10tr học kế toán",
    )
    assert task, (post.intent, post.lead_score, post.rendered_comment_text, post.status)
    assert "nhập liệu" in post.rendered_comment_text
    assert cases.ranked(db_session, "acc_sale_1")[0]["score"] == post.lead_score


@pytest.mark.parametrize(
    "body,kind",
    [
        ("Mình cần bán laptop, giá tốt", "seller"),
        ("Ai sửa laptop không lên nguồn?", "support"),
        ("Cần mua laptop lấy ngay hôm nay", "urgent"),
        ("Phân vân ThinkPad hay Latitude", "compare"),
        ("Thu cũ đổi mới laptop bù tiền", "trade"),
        ("Dell giá này có ổn không?", "price"),
    ],
)
def test_triage(body, kind):
    assert advisor.understand(body, {}).kind == kind


def test_catalog_and_updated_cap():
    item = CatalogItem("A", "Lenovo Legion 5 R7000P", "RTX 4060 / 16GB", 19_000_000, "CON_HANG")
    body = "Cần mua Legion 5 R7000P RTX4060 tầm 20tr"
    need = advisor.understand(body, {"comments": [{"owner": False, "text": "10tr"}]})
    assert need.budget == 20_000_000
    assert advisor.matches(
        need,
        [
            replace(item, status="HET_HANG"),
            replace(item, model_name="Legion 5 Y7000P"),
            replace(item, specs_summary="RTX 4050"),
            item,
        ],
    ) == [item]
    changed = advisor.understand(body, {"comments": [{"owner": True, "text": "Tối đa 18tr"}]})
    assert changed.budget == 18_000_000
    assert not advisor.matches(changed, [item])
    assert sum(advisor.points(changed, False, 3, 80).values()) < sum(
        advisor.points(need, True, 1, 80).values()
    )


@pytest.mark.parametrize(
    "body",
    [
        "Cần tìm laptop tầm 10tr học kế toán có phím số",
        "Cần tìm laptop tối đa 10tr",
        "Cần tìm laptop Legion 5 tầm 20tr",
    ],
)
def test_no_unverified_offer(db_session, catalog_fixture, body):
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text=body,
    )
    assert not task and post.status == "SHADOW_LOGGED"
    assert post.recommended_skus_json == "[]" and not any(c.isdigit() for c in post.rendered_comment_text)


def test_one_owner_shared_group_and_transfer(db_session, catalog_fixture):
    db_session.get(FacebookGroup, "grp_sv").assigned_account_id = None
    db_session.get(Account, "acc_sale_2").group_mode = "AI_AUTO"
    db_session.commit()
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)

    def scan(sale, pid):
        return pipeline.process_scanned_post(
            db_session,
            group_id="grp_sv",
            account_id=sale,
            fb_post_id=pid,
            author_id="127812",
            author_name="An",
            content_text="Cần tìm laptop tầm 12tr học kế toán",
        )

    first, task = scan("acc_sale_1", "3456")
    assert task and scan("acc_sale_2", "3456") == (first, None)
    dup, other = scan("acc_sale_2", "3457")
    assert not other and dup.intent == "SKIP:OWNER" and dup.assigned_account_id == "acc_sale_1"
    assert db_session.query(Task).filter_by(type="GROUP_COMMENT").count() == 1
    assert cases.can_transfer(db_session, first)
    assert cases.owner_block(db_session, first, "3456", "127812", "acc_sale_2") == "HUNT_OWNER_CHANGED"
    task.status = "UNCERTAIN"
    db_session.commit()
    assert not cases.can_transfer(db_session, first)


@pytest.mark.parametrize("ids,pending", [([], True), (["456", "457"], False), (["3456"], False), ([], False)])
def test_single_enter_when_unverified(db_session, catalog_fixture, ids, pending):
    from app.core.engine import acquire_account_lock, lease_next_task
    from app.transport.playwright_facebook import GroupPlaywrightDriver

    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="3456",
        author_id="127812",
        author_name="An",
        content_text="Cần tìm laptop tầm 12tr học kế toán",
    )
    lock = acquire_account_lock(db_session, account_id=task.account_id, worker_id="w")
    lease = lease_next_task(db_session, account_id=task.account_id, worker_id="w")

    class Page:
        presses = 0
        body = ""
        url = "https://www.facebook.com/groups/1001/posts/3456/"

        def comment_receipts(self, pid, text):
            return dict(ids=ids if self.presses else [], pending=pending and bool(self.presses))

        def query_selector(self, sel):
            return self

        def inner_text(self, sel):
            return self.body

        def fill(self, text):
            self.body = text

        def press(self, key):
            self.presses += 1

    page = Page()
    result = GroupPlaywrightDriver().execute_group_comment_task(
        db_session,
        task_id=task.id,
        worker_id="w",
        task_lease_generation=lease.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=page,
        catalog_adapter=catalog_fixture,
    )
    assert page.presses == 1 and result == (False, "UNCERTAIN")
    assert post.status == task.status == "UNCERTAIN" and not post.external_comment_id
    assert not lease_next_task(db_session, account_id=task.account_id, worker_id="w")


def test_priority_and_cross_group_sources(db_session, catalog_fixture):
    from app.core.models import DiscoveredPost, HuntReply, utcnow
    from app.hunting.care import history

    db = db_session
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture)
    body = "Cần tìm laptop tầm 12tr học kế toán"

    def scan(pid, author, group="grp_sv"):
        return pipeline.process_scanned_post(
            db, group_id=group, account_id="acc_sale_1", fb_post_id=pid,
            author_id=author, author_name="An", content_text=body,
        )

    db.add(FacebookGroup(id="second", fb_group_id="2002", name="Nhóm B", assigned_account_id="acc_sale_1"))
    db.commit()
    first, task = scan("3456", "123456")
    copy, duplicate_task = scan("3457", "123456", "second")
    other, _ = scan("3458", "123457")
    assert duplicate_task is None and copy.intent == "SKIP:OWNER"
    assert history(db, first)["duplicates"][0]["group"] == "Nhóm B"
    assert not history(db, other)["duplicates"]
    other.content_text = "Cần mua laptop lấy ngay hôm nay tầm 12tr"
    other.lead_score = 30
    db.commit()
    ranked = cases.ranked(db, "acc_sale_1")
    assert [r["id"] for r in ranked] == [other.id, first.id]
    assert ranked[1]["groups"] == 2 and "gấp" in ranked[0]["reason"]
    for text in ("Cần bán laptop", "Cần mua laptop, giá này có ổn không?", "Đã mua được rồi"):
        other.content_text = text
        db.commit()
        assert [r["id"] for r in cases.ranked(db, "acc_sale_1")] == [first.id]
    copy.content_text = body + " 16GB"
    task.status = "UNCERTAIN"
    other.content_text = body
    db.add(HuntReply(id="stop", post_id=other.id, author_key=other.author_id, account_id="acc_sale_1",
                     body="", kind="stop", state="DONE", due_at=utcnow()))
    db.commit()
    assert not cases.ranked(db, "acc_sale_1")
    assert not history(db, first)["duplicates"]
    assert db.get(DiscoveredPost, copy.id).status == "SKIPPED"


def test_comment_reconcile(db_session, catalog_fixture):
    import json
    from types import SimpleNamespace

    from app.core.engine import set_stop_all
    from app.core.models import AccountLock, AuditLog, OutboundDispatch
    from app.hunting.receipt import reconcile

    db = db_session
    post, task = FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
        db, group_id="grp_sv", account_id="acc_sale_1", fb_post_id="3456",
        author_id="127812", author_name="An", content_text="Cần tìm laptop tầm 12tr học kế toán",
    )
    task.status = post.status = "UNCERTAIN"
    db.add(OutboundDispatch(dispatch_id="d", account_id=task.account_id, task_id=task.id,
                            channel_type="PERSONAL", source_id="br:d", delivery_status="uncertain"))
    db.commit()
    data = json.loads(task.payload_json)
    ids = ["222"]
    pending = fenced = False
    visits = []

    def evaluate(script, args):
        from app.hunting.receipt import COMMENT_VIEW

        if script == COMMENT_VIEW:
            return "READY"
        assert args == ["3456", "123", data["text"].strip(), "fb_grp_1001"]
        return dict(ids=ids, pending=pending)

    page = SimpleNamespace(goto=lambda url, **kw: visits.append(url), evaluate=evaluate,
                           wait_for_selector=lambda *a, **kw: None, wait_for_timeout=lambda ms: None,
                           close=lambda: None, is_closed=lambda: True)
    supervisor = SimpleNamespace(
        has_live_managed_session=lambda a: True, get_account_session_state=lambda a: {"fb_user_id": "123"},
        fence_callback=lambda *a: True, is_fenced=lambda *a: fenced and bool(visits),
        run_on_account_page=lambda a, fn, timeout: (True, fn(SimpleNamespace(new_page=lambda: page), None)),
    )

    def check():
        result = reconcile(db, supervisor, post.id, task.id)
        db.expire_all()
        return result

    assert check() == "MANUAL"
    assert visits.pop() == "https://www.facebook.com/groups/fb_grp_1001/posts/3456/"
    task.payload_json = json.dumps(dict(data, sale_fb_uid="124"))
    db.commit()
    assert check() == "BLOCKED" and not visits
    task.payload_json = json.dumps(dict(data, sale_fb_uid="123"))
    db.commit()
    set_stop_all(db, True)
    assert check() == "BLOCKED" and not visits
    set_stop_all(db, False)
    pending = True
    assert check() == "PENDING"
    pending = False
    ids.append("333")
    assert check() == "CONFLICT"
    ids.pop()
    visits.clear()
    fenced = True
    assert check() == "STALE"
    fenced = False
    assert task.status == "UNCERTAIN" and not post.external_comment_id
    assert check() == "VERIFIED" and check() == "STALE"
    assert task.status == "SUCCEEDED" and post.status == "COMMENTED" and post.external_comment_id == "222"
    assert db.get(OutboundDispatch, "d").external_msg_id == "222"
    assert db.query(AuditLog).filter_by(action="HUNT_COMMENT_RECONCILED").count() == 1
    assert not db.get(AccountLock, task.account_id).lock_owner
    assert db.query(Task).filter_by(discovered_post_id=post.id).count() == 1


@pytest.mark.parametrize("state", ["DELETED", "UNAVAILABLE", "LOGIN", "LOADING", "INCOMPLETE"])
def test_unreadable_comment_never_verified(state):
    from types import SimpleNamespace

    from app.hunting.receipt import read_comment

    page = SimpleNamespace(evaluate=lambda script, args: state, wait_for_timeout=lambda ms: None,
                           comment_receipts=lambda *args: {"ids": ["999"], "pending": False})
    expected = "INCOMPLETE" if state == "LOADING" else state
    assert read_comment(page, "100", "123", "333", "Nội dung", lambda: True) == (expected, None)


def test_expand_comment_limit_and_stop():
    from types import SimpleNamespace

    from app.hunting.receipt import read_comment

    clicks = []

    def view(script, args):
        if not args[-1]:
            return "INCOMPLETE"
        clicks.append(1)
        return "EXPANDED"

    page = SimpleNamespace(evaluate=view, wait_for_timeout=lambda ms: None,
                           comment_receipts=lambda *args: {"ids": ["999"], "pending": False})
    assert read_comment(page, "100", "123", "333", "X", lambda: True) == ("INCOMPLETE", None)
    assert len(clicks) == 3
    clicks.clear()
    assert read_comment(page, "100", "123", "333", "X", lambda: not clicks) == ("STALE", None)
    assert len(clicks) == 1
    states = iter(["LOADING"] * 13 + ["EXPANDED", "READY", "READY"])
    page.evaluate = lambda *args: next(states)
    assert read_comment(page, "100", "123", "333", "X", lambda: True) == ("VERIFIED", "999")
