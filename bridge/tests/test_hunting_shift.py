"""Hunting V2.0–V2.5 offline regressions."""

import json
from types import SimpleNamespace

from app.api.templating import jinja_env
from app.config import settings
from app.core.engine import set_stop_all
from app.core.models import Account, AccountLock, AccountSchedule, FacebookGroup, HuntProgress
from app.core.worker import AccountWorkerOrchestrator
from app.hunting import shift
from app.supervisor import PlaywrightSupervisor
from app.transport.playwright_facebook import GroupPlaywrightDriver, _FB_GROUP_DOM_EXTRACT_JS

SALE = "acc_sale_1"
GROUP = "grp_sv"


class Feed:
    url = "https://www.facebook.com/"

    def __init__(self):
        self.mouse = SimpleNamespace(wheel=self.wheel)
        self.pos = 0
        self.partial = False

    def goto(self, url, **kwargs):
        self.url = url
        self.pos = 0

    def wheel(self, x, y):
        self.pos += 1

    def wait_for_timeout(self, ms):
        pass

    def inner_text(self, sel):
        return ""

    def evaluate(self, js):
        if js != _FB_GROUP_DOM_EXTRACT_JS:
            return []
        return [
            {
                "permalink_href": f"/groups/1/posts/{91000000 + self.pos}/",
                "text": f"bài thử nghiệm {self.pos}",
                "expanded": self.pos == 1,
                "incomplete": self.partial,
                "truncated": self.partial,
            }
        ]


def test_virtual_feed_reads_each_viewport_and_resumes(db_session, catalog_fixture, monkeypatch):
    db = db_session
    db.get(Account, SALE).group_mode = "SHADOW"
    db.commit()
    monkeypatch.setattr(settings, "group_scan_min_interval_seconds", 0)
    for depth in [4, 8, 12]:
        worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
        page = Feed()
        res = worker.run_account_tick(db, account_id=SALE, page=page)
        assert res["action"] == "GROUP_SCANNED"
        assert page.pos == depth
        db.expire_all()
        saved = db.get(HuntProgress, (SALE, GROUP))
        assert saved.depth == depth % 12
        event = json.loads(saved.events_json)[0]
        assert event["read"] == depth + 1 and event["expanded"] == 1
        assert event["resume"] == (depth > 4)
        assert "thử nghiệm" not in saved.events_json
    assert db.get(HuntProgress, ("acc_sale_2", GROUP)) is None


def test_partial_and_lost_anchor(db_session):
    driver = GroupPlaywrightDriver()
    page = Feed()
    page.partial = True
    ok, posts, state = driver.scan_page_slice(db_session, account_id=SALE, page=page)
    assert ok and not posts and state == "PARTIAL"
    assert driver.read_stats["partial"] == 3
    page.partial = False
    ok, posts, state = driver.scan_page_slice(
        db_session, account_id=SALE, page=page, resume_anchor="99999999", resume_depth=1
    )
    assert ok and state == "ANCHOR_MISSING" and len(posts) == 4


def test_expanded_text_preserves_network_identity(db_session):
    payload = json.dumps({"post_id": "91000000", "message": {"text": "Short"}, "actors": [{"id": "777777"}]})
    card = {"permalink_href": "/posts/91000000", "text": "Short and full details"}
    _, posts, _ = GroupPlaywrightDriver().run_bounded_scan_slice(
        db_session, account_id=SALE, current_url=Feed.url, graphql_Payloads=[payload], dom_cards=[card]
    )
    assert len(posts) == 1 and posts[0].author_id == "777777" and posts[0].content_text == card["text"]


def test_pause_before_processing(db_session):
    page = Feed()
    ok, posts, state = GroupPlaywrightDriver().scan_page_slice(
        db_session, account_id=SALE, page=page, allowed=lambda: page.pos == 0
    )
    assert not ok and not posts and state == "READ_PAUSED" and page.pos == 1


def test_open_once_only_in_shift_and_under_lock(db_session, monkeypatch):
    sup = PlaywrightSupervisor()
    worker = AccountWorkerOrchestrator(pw_supervisor=sup)
    opened = []

    def launch(**kwargs):
        assert db_session.get(AccountLock, SALE).lock_owner
        opened.append(kwargs["account_id"])
        return True, "started"

    monkeypatch.setattr(
        sup, "get_account_session_state", lambda _: dict(login_state="LOGGED_IN", browser_running=False)
    )
    monkeypatch.setattr(sup, "open_account_login_browser", launch)
    monkeypatch.setattr(shift.options, "hunting_auto_open_accounts", "")

    def tick():
        return worker.run_account_tick(db_session, account_id=SALE, start_browser=True)["action"]

    assert tick() == "SKIPPED_NOT_LOGGED_IN"
    monkeypatch.setattr(shift.options, "hunting_auto_open_accounts", SALE)
    set_stop_all(db_session, True, actor="test")
    assert tick() == "SKIPPED_STOP_ALL"
    set_stop_all(db_session, False, actor="test")
    sched = AccountSchedule(account_id=SALE, enabled=True, work_start_hour=8, work_end_hour=8)
    db_session.add(sched)
    db_session.commit()
    assert tick() == "SKIPPED_OUTSIDE_SCHEDULE"
    sched.enabled = False
    db_session.commit()
    assert tick() == "BROWSER_STARTING"
    assert tick() == "SKIPPED_NOT_LOGGED_IN"
    assert opened == [SALE]


def test_board_bounded_escaped_and_stale_login(db_session):
    db = db_session
    db.get(FacebookGroup, GROUP).name = "<script>bad()</script>"
    for i in range(12):
        row = shift.begin(db, SALE, GROUP)
        shift.finish(db, row, {"ok": True, "slice_status": "SLICE_COMPLETED", "anchor": "11111111"})
    assert len(json.loads(row.events_json)) == 10
    sup = SimpleNamespace(
        get_account_session_state=lambda _: dict(login_state="LOGGED_IN", browser_running=False)
    )
    shifts = shift.board(db, sup, True)
    assert len(shifts) == 2 and len(shifts[0]["events"]) == 8
    html = jinja_env.get_template("hunt_board.html").render(shifts=shifts)
    assert "Đã lưu đăng nhập · Chưa kết nối Chrome" in html and "<script>" not in html and "&lt;script&gt;" in html


def test_shift_endpoint_requires_login(db_session, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes_ui import router
    from app.db import get_db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "admin_api_token", "test-board")
    with TestClient(app) as client:
        path = "/api/leads/shift-board"
        assert client.get(path).status_code in (401, 403)
        response = client.get(path, headers={"X-Admin-Token": "test-board"})
        assert response.status_code == 200 and "Sale 1" in response.text
        assert response.headers["cache-control"] == "no-store"


def test_redirect_never_reads_a_different_group(db_session):
    class Redirect(Feed):
        def goto(self, url, **kwargs):
            self.url = "https://www.facebook.com/groups/another/"

    page = Redirect()
    ok, posts, state = GroupPlaywrightDriver().scan_page_slice(
        db_session, account_id=SALE, page=page, target_url="https://www.facebook.com/groups/123/"
    )
    assert not ok and not posts and state == "WRONG_GROUP" and page.pos == 0


def test_previous_checkpoint_retained_after_error(db_session):
    row = shift.begin(db_session, SALE, GROUP)
    shift.finish(db_session, row, dict(slice_status="SLICE_COMPLETED", ok=True, anchor="12345678", depth=4))
    shift.finish(db_session, shift.begin(db_session, SALE, GROUP), dict(slice_status="READ_ERROR"))
    assert row.anchor == "12345678" and row.depth == 4
    shift.finish(db_session, row, dict(slice_status="ANCHOR_MISSING"))
    assert row.anchor is None and row.depth == 0


def test_inbox_due_every_tick_does_not_starve_group(db_session, catalog_fixture, monkeypatch):
    from app.transport.playwright_facebook import PersonalMessengerAdapter

    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    sale = db_session.get(Account, SALE)
    sale.messenger_mode = "AI_AUTO"
    sale.group_mode = "SHADOW"
    db_session.commit()
    monkeypatch.setattr(settings, "messenger_poll_min_interval_seconds", 0)
    monkeypatch.setattr(
        PersonalMessengerAdapter,
        "poll_messenger_inbox_slice",
        lambda *a, **kw: {"ok": True, "action": "MESSENGER_POLLED"},
    )
    choices = []

    def choose(want_msg):
        choices.append(want_msg)
        return SimpleNamespace(url="https://www.messenger.com/") if want_msg else Feed()

    actions = [
        worker.run_account_tick(db_session, account_id=SALE, page_selector=choose)["action"] for _ in range(3)
    ]
    assert choices == [True, False, True]
    assert actions == ["MESSENGER_POLLED", "GROUP_SCANNED", "MESSENGER_POLLED"]
