"""Regression tests for core UX & workflow fixes:
1. Chatwoot check_connection() auto-detecting mismatched account_id via /api/v1/profile.
2. Operator comment retry releasing same-post AuthorLead reservation without weakening cross-post F2 dedup.
3. Truthful lead status & Vietnamese error display when latest task failed/cancelled/uncertain.
4. Real-Playwright Group post composer dialog selector priority, Lexical keyboard input & pending-approval detection.
5. Search-first /api/catalog/search & /publish NOT dumping all catalog products visibly on initial load.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.api as api_mod
import app.api.routes_ops as ops_mod
import app.api.routes_ui as ui_mod
import app.api.state as state_mod
import app.db as db_mod
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    ensure_stop_all_flag_bootstrapped,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AuthorLead,
    Base,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    PublishPlanStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.transport import MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient
from app.transport.playwright_facebook import GroupPlaywrightDriver


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None, "Missing csrf_token in rendered HTML"
    return m.group(1)


@pytest.fixture()
def ux_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_fixture: CatalogAdapter):
    db_file = tmp_path / "ux_fixes.db"
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")

    def _override_get_db():
        with TestingSession() as s:
            yield s

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_api_token", "ux_test_secret_456")
    monkeypatch.setattr(state_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ops_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ui_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSession)
    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db

    try:
        with TestClient(api_mod.app) as client:
            r_login = client.post(
                "/login",
                data={"username": "admin", "password": "ux_test_secret_456", "next": "/"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            yield client, TestingSession
    finally:
        api_mod.app.dependency_overrides.clear()
        engine.dispose()


def test_chatwoot_check_connection_auto_detects_account_id_on_404() -> None:
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/api/v1/accounts/1/inboxes":
            return httpx.Response(404, json={"error": "Resource could not be found"})
        if request.url.path == "/api/v1/profile":
            return httpx.Response(
                200,
                json={"id": 2, "account_id": 2, "name": "CitiLap", "email": "citilap@example.com"},
            )
        if request.url.path == "/api/v1/accounts/2/inboxes":
            return httpx.Response(
                200,
                json={"payload": [{"id": 7, "name": "Fanpage CitiLap", "channel_type": "Channel::FacebookPage"}]},
            )
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(_handler))
    cw = ChatwootClient(
        base_url="http://127.0.0.1:3000",
        api_token="cw_valid_token",
        chatwoot_account_id=1,
        dry_run=False,
        http_client=mock_http,
    )

    res = cw.check_connection()
    assert res["ok"] is True
    assert res["reachable"] is True
    assert res["account_id"] == 2
    assert res["detected_account_id"] == 2
    assert res["account_id_auto_corrected"] is True
    assert len(res["inboxes"]) == 1
    assert res["inboxes"][0]["id"] == 7
    assert seen_paths == [
        "/api/v1/accounts/1/inboxes",
        "/api/v1/profile",
        "/api/v1/accounts/2/inboxes",
    ]


def test_operator_retry_releases_same_post_author_reservation_only(
    ux_client: tuple[TestClient, Any],
    catalog_fixture: CatalogAdapter,
) -> None:
    client, SessionFactory = ux_client
    csrf = _extract_csrf(client.get("/leads").text)
    sku = catalog_fixture.get_sellable_items(limit=1)[0].sku
    snap = catalog_fixture.get_snapshot()
    fp = {sku: snap.items_by_sku[sku].commercial_fingerprint()}

    with SessionFactory() as db:
        set_stop_all(db, enabled=False, actor="test")
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.group_mode = GroupMode.AI_AUTO.value
        acc.min_action_gap_seconds = 0
        acc.stop_flag = False
        grp = db.get(FacebookGroup, "grp_sv")
        assert grp is not None
        grp.assigned_account_id = "acc_sale_1"
        grp.allow_comment = True

        post = DiscoveredPost(
            id="dp_retry_same_1",
            fb_post_id="998877665544",
            group_id="grp_sv",
            author_id="author_retry_1",
            author_name="Khách Cần Gửi Lại",
            content_text="Cần mua laptop học kế toán tầm 10tr",
            post_url="https://www.facebook.com/groups/fb_grp_1001/posts/998877665544/",
            status=DiscoveredPostStatus.NEW.value,
            assigned_account_id="acc_sale_1",
            intent="BUY_LAPTOP",
            lead_score=90,
            recommended_skus_json=json.dumps([sku]),
            rendered_comment_text="Bên em có sẵn máy phù hợp nhu cầu ạ.",
            created_at=utcnow(),
        )
        db.add(post)
        db.add(
            AuthorLead(
                author_id="author_retry_1",
                author_name="Khách Cần Gửi Lại",
                first_seen_group_id="grp_sv",
                last_commented_at=utcnow(),
                last_commented_by_account_id="acc_sale_1",
                last_commented_post_id="998877665544",
                total_interactions=1,
                lead_status="NEW",
                created_at=utcnow(),
            )
        )
        failed_task = Task(
            id="tsk_cmt_retry_1",
            account_id="acc_sale_1",
            discovered_post_id="dp_retry_same_1",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=10,
            idempotency_key="comment:998877665544",
            status=TaskStatus.CANCELLED_STALE.value,
            error_message="AUTHOR_RECENTLY_CONTACTED_BY_acc_sale_1_ON_998877665544",
            payload_json=json.dumps(
                {
                    "fb_post_id": "998877665544",
                    "group_id": "grp_sv",
                    "author_id": "author_retry_1",
                    "text": "Bên em có sẵn máy phù hợp nhu cầu ạ.",
                }
            ),
            referenced_skus_json=json.dumps([sku]),
            catalog_snapshot_json=json.dumps(fp),
            expected_policy_v=catalog_fixture.policy_version,
            created_at=utcnow(),
        )
        db.add(failed_task)
        db.commit()

    # 1. Before retry: /leads MUST show truthful failure + Vietnamese hint + Retry button (not misleading "Đã duyệt — Đang chờ gửi")
    html_leads = client.get("/leads").text
    assert "Gửi chưa thành công" in html_leads
    assert "Gửi lại bình luận ngay" in html_leads
    assert "Bị chặn chống spam vì khách này vừa được tương tác trước đó" in html_leads

    # 2. Operator clicks approve/retry -> releases same-post reservation and requeues PENDING
    r_retry = client.post(
        "/api/discovered-posts/dp_retry_same_1/approve-comment",
        data={"csrf_token": csrf, "redirect_to": "/leads"},
        follow_redirects=False,
    )
    assert r_retry.status_code == 303

    # 3. Task can now pass authorize_dispatch without self-blocking on AUTHOR_RECENTLY_CONTACTED
    with SessionFactory() as db:
        lock = acquire_account_lock(db, account_id="acc_sale_1", worker_id="w_retry")
        assert lock is not None
        leased = lease_next_task(
            db,
            account_id="acc_sale_1",
            worker_id="w_retry",
            allowed_types=[TaskType.GROUP_COMMENT.value],
        )
        assert leased is not None and leased.task_id == "tsk_cmt_retry_1"
        ok, reason = authorize_dispatch(
            db,
            task_id="tsk_cmt_retry_1",
            worker_id="w_retry",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock.lock_generation,
            pre_send_catalog_validator=catalog_fixture.make_task_validator(),
        )
        assert ok is True, f"Expected retry dispatch authorization to succeed, got: {reason}"
        assert reason == "AUTHORIZED_SENDING"


def test_real_playwright_group_post_prioritizes_dialog_and_detects_pending_approval(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
) -> None:
    acc = db_session.get(Account, "acc_sale_1")
    assert acc is not None
    acc.group_mode = GroupMode.AI_AUTO.value
    acc.min_action_gap_seconds = 0
    db_session.commit()

    publisher = MetaPagesPublisher()
    plan, task = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_pw_post")
    assert lock is not None
    leased = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_pw_post",
        allowed_types=[TaskType.GROUP_POST.value],
    )
    assert leased is not None

    class _FakeMouse:
        def wheel(self, _dx: int, _dy: int) -> None:
            return None

    class _FakeKeyboard:
        def __init__(self, page_ref: Any) -> None:
            self.page_ref = page_ref
            self.typed_lines: list[str] = []

        def insert_text(self, text: str) -> None:
            self.typed_lines.append(text)

        def press(self, key: str) -> None:
            self.page_ref.pressed_keys.append(key)

    class _FakeElement:
        def __init__(self, on_click: Any = None) -> None:
            self._on_click = on_click
            self.clicked = False

        def scroll_into_view_if_needed(self) -> None:
            return None

        def click(self) -> None:
            self.clicked = True
            if callable(self._on_click):
                self._on_click()

    class _FakeRealPlaywrightGroupPage:
        def __init__(self) -> None:
            self.url = "https://www.facebook.com/groups/fb_grp_1001/"
            self.mouse = _FakeMouse()
            self.keyboard = _FakeKeyboard(self)
            self.pressed_keys: list[str] = []
            self.dialog_open = False
            self.submitted = False
            self.trigger_btn = _FakeElement(on_click=self._open_dialog)
            self.dialog_box = _FakeElement()
            self.feed_comment_box = _FakeElement()
            self.submit_btn = _FakeElement(on_click=self._submit_dialog)

        def _open_dialog(self) -> None:
            self.dialog_open = True

        def _submit_dialog(self) -> None:
            self.submitted = True
            self.dialog_open = False

        def goto(self, url: str, **_kw: Any) -> None:
            self.url = url

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def wait_for_selector(self, _sel: str, **_kw: Any) -> Any:
            return self.dialog_box if self.dialog_open else None

        def query_selector(self, sel: str) -> Any:
            if "Bạn viết gì đi" in sel:
                return self.trigger_btn
            if sel.startswith("div[role='dialog']") and "textbox" in sel:
                return self.dialog_box if self.dialog_open else None
            if sel.startswith("div[role='dialog']") and "Đăng" in sel:
                return self.submit_btn if self.dialog_open else None
            if sel == "div[role='textbox'][contenteditable='true']":
                # Simulate a random feed comment box that MUST NOT be selected instead of the modal!
                return self.feed_comment_box
            return None

        def inner_text(self, _sel: str) -> str:
            if self.submitted:
                return "Bài viết của bạn đã được gửi và đang chờ quản trị viên phê duyệt."
            return "Chợ Laptop Sinh Viên"

    fake_pw_page = _FakeRealPlaywrightGroupPage()
    driver = GroupPlaywrightDriver()
    ok, ext_id = driver.execute_group_post_task(
        db_session,
        task_id=task.id,
        worker_id="w_pw_post",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=fake_pw_page,
        catalog_adapter=catalog_fixture,
    )

    assert ok is True
    assert ext_id.startswith("fb_grp_post_")
    assert fake_pw_page.trigger_btn.clicked is True
    assert fake_pw_page.dialog_box.clicked is True
    assert fake_pw_page.feed_comment_box.clicked is False
    assert fake_pw_page.submit_btn.clicked is True
    assert len(fake_pw_page.keyboard.typed_lines) >= 1
    db_session.refresh(plan)
    assert plan.status == PublishPlanStatus.PENDING_APPROVAL.value


def test_catalog_search_api_and_publish_hides_full_product_dump(
    ux_client: tuple[TestClient, Any],
) -> None:
    client, _SessionFactory = ux_client

    # 1. /publish hides results grid until user searches/filters (never dumps all catalog cards on initial UI)
    r_pub = client.get("/publish")
    assert r_pub.status_code == 200
    assert 'id="sku-search-input"' in r_pub.text
    assert 'id="sku-brand-filter"' in r_pub.text
    assert 'id="sku-price-filter"' in r_pub.text
    assert 'id="sku-results-grid" class="sku-grid" hidden' in r_pub.text

    # 2. /api/catalog/search filters accurately by keyword, brand, and price range
    r_all = client.get("/api/catalog/search?limit=8")
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert d_all["ok"] is True
    assert d_all["total_in_stock"] >= 1
    assert isinstance(d_all["brands"], list)

    r_dell = client.get("/api/catalog/search?brand=Dell&limit=5")
    assert r_dell.status_code == 200
    d_dell = r_dell.json()
    assert d_dell["ok"] is True
    assert all(it["brand"] == "Dell" for it in d_dell["items"])

    r_price = client.get("/api/catalog/search?price_range=under_10&limit=10")
    assert r_price.status_code == 200
    assert all(it["price_vnd"] < 10_000_000 for it in r_price.json()["items"])


def test_hunt_review_filters_and_dispatch_fencing(ux_client, catalog_fixture):
    from datetime import timedelta
    from app.core.models import HuntReply

    client, factory = ux_client
    csrf = _extract_csrf(client.get("/leads").text)
    sku = catalog_fixture.get_sellable_items(limit=1)[0].sku
    now = utcnow()
    with factory() as db:
        for key, status in [("unclear", "UNCERTAIN"), ("sending", "SENDING"), ("leased", "LEASED"),
                            ("sent", "SUCCEEDED"), ("pending", "PENDING")]:
            db.add(DiscoveredPost(id=key, group_id="grp_sv", fb_post_id=key, assigned_account_id="acc_sale_1",
                                  rendered_comment_text="Nội dung cũ", status="NEW", recommended_skus_json=json.dumps([sku])))
            db.add(Task(id=key, discovered_post_id=key, account_id="acc_sale_1", type="GROUP_COMMENT",
                        idempotency_key="comment:" + key, status=status, lease_owner="old", payload_json=json.dumps({"text": "Thử <b>gửi</b>"})))
        db.add(Task(id="second", discovered_post_id="unclear", account_id="acc_sale_1", type="GROUP_COMMENT",
                    idempotency_key="other", status="FAILED", created_at=now + timedelta(seconds=1)))
        db.add(Task(id="earlier", discovered_post_id="unclear", account_id="acc_sale_1", type="GROUP_COMMENT",
                    idempotency_key="older", status="UNCERTAIN", created_at=now - timedelta(hours=1),
                    payload_json=json.dumps({"text": "Nội dung trước"})))
        for key in ("due", "future", "done", "other"):
            db.add(DiscoveredPost(id=key, group_id="grp_sv", fb_post_id=key, assigned_account_id="acc_sale_1",
                                  status="COMMENTED", has_customer_reply=True, external_comment_id="c" + key))
            for i in range(2):
                db.add(HuntReply(id=key+str(i), post_id=key, author_key="123", body="Xin tư vấn", kind="advice" if i else "OTHER",
                                 state="DONE" if key == "done" else ("OPEN" if i else "LATER"),
                                 account_id="acc_sale_2" if key == "other" else "acc_sale_1",
                                 due_at=now + timedelta(hours=1 if key == "future" else -1)))
        db.commit()

    for status, key in [("UNCERTAIN", "unclear"), ("OVERDUE", "due")]:
        url = "/api/leads/items?status=" + status
        data = client.get(url).json()
        assert data["status_counts"][status] == data["total_matched"] == 1
        item, = data["items"]
        assert item["id"] == key and item["locked"] and not item["can_approve"] and not item["is_retry"]
        assert bool(item["overdue"]) == (key == "due")
        assert not client.get(url + "&post_ids_csv=future").json()["items"]
        assert not client.get(url + "&account_id=acc_sale_2").json()["items"]
        html = client.get("/leads?status=" + status).text
        assert f'data-lead-row="{key}"' in html and 'data-lead-row="future"' not in html
        assert ("Đã khóa gửi lại" if key == "unclear" else "Quá hạn ") in html
        if key == "unclear":
            assert "Thử &lt;b&gt;gửi&lt;/b&gt;" in html and "hoặc bấm Gửi lại" not in html
            assert item["attempt"]["text"] == "Thử <b>gửi</b>"
            assert [a["task_id"] for a in item["attempts"]] == ["unclear", "earlier"]
            assert html.count("Đối soát Facebook") == 2 and "Nội dung trước" in html
            board = client.get("/api/leads/shift-board").text
            assert "1 bài cần đối soát" in board
            assert "status=UNCERTAIN&amp;account_id=acc_sale_1#leads-table-body" in board
            path = "/api/leads/reconcile/unclear"
            assert client.post(path, data={"task_id": key}).status_code == 403
            assert client.post(path, data={"task_id": "second", "csrf_token": csrf}).json()["result"] == "STALE"

    headers = {"Accept": "application/json"}
    base = "/api/discovered-posts/"
    for key in ("unclear", "sending", "leased", "sent", "pending"):
        assert client.post(base + key + "/approve-comment", data={"csrf_token": csrf}, headers=headers).status_code == 409
    for action in ("skip", "regenerate", "mark-noise"):
        assert client.post(base + "unclear/" + action, data={"csrf_token": csrf}, headers=headers).status_code == 409
    for action in ("approve", "skip", "reassign"):
        ids = "unclear,sending,leased,sent" + (",pending" if action == "approve" else "")
        res = client.post(base + "bulk-action", headers=headers, data={
            "csrf_token": csrf, "action": action, "post_ids_csv": ids, "target_account_id": "acc_sale_2"})
        assert res.json()["affected"] == 0
    with factory() as db:
        assert db.get(Task, "unclear").status == "UNCERTAIN"
        assert db.get(Task, "sending").lease_owner == "old"
        assert db.get(DiscoveredPost, "unclear").status == "NEW"


def test_lead_quota_matches_dispatch_across_utc_midnight(ux_client, monkeypatch):
    from datetime import timedelta
    from app.core import leads_query
    from app.core.engine import _query_account_quota_usage

    client, factory = ux_client
    now = utcnow().replace(hour=0, minute=20)
    monkeypatch.setattr(leads_query, "utcnow", lambda: now)
    monkeypatch.setattr("app.core.engine.utcnow", lambda: now)
    with factory() as db:
        sale = db.get(Account, "acc_sale_1")
        sale.max_comments_per_hour, sale.max_comments_per_day = 150, 500
        sale.comments_sent_today = 99
        for i, (status, minutes) in enumerate([("SENDING", 1), ("UNCERTAIN", 10), ("SUCCEEDED", 60),
                                               ("SUCCEEDED", 61), ("PENDING", 3), ("FAILED", 1)]):
            db.add(Task(id=f"q{i}", idempotency_key=f"q{i}", account_id=sale.id, type="GROUP_COMMENT",
                        status=status, sending_started_at=now - timedelta(minutes=minutes), completed_at=now))
        db.commit()
        assert _query_account_quota_usage(db, sale, now)[:2] == (3, 2)
    lanes = client.get("/api/leads/items").json()["sale_lanes"]
    lane = next(row for row in lanes if row["account_id"] == "acc_sale_1")
    assert (lane["comments_last_hour"], lane["comments_sent_today"]) == (3, 2)
    assert "Giờ 3/150 · Ngày 2/500" in client.get("/leads").text
    account = next(a for a in client.get("/api/health").json()["accounts"] if a["id"] == "acc_sale_1")
    assert (account["comments_last_hour"], account["comments_sent_today"]) == (3, 2)
    assert "data-acc-cmt-quota>2/500" in client.get("/accounts").text
    assert "<strong>2</strong>/500" in client.get("/").text
    with factory() as db:
        assert db.get(Account, "acc_sale_1").comments_sent_today == 99


def test_legacy_gap_can_keep_value_but_not_lower_limit(ux_client):
    client, factory = ux_client
    with factory() as db:
        sale = db.get(Account, "acc_sale_1")
        sale.min_action_gap_seconds = 0
        db.commit()
    page = client.get("/accounts").text
    assert "Hiện tại 0 giây" in page
    data = {"name": "Sale 1", "csrf_token": _extract_csrf(page), "min_action_gap_seconds": "",
            "max_comments_per_hour": 150, "max_comments_per_day": 500}
    url = "/api/accounts/acc_sale_1/settings"
    assert client.post(url, data=data, headers={"Accept": "application/json"}).status_code == 200
    with factory() as db:
        sale = db.get(Account, "acc_sale_1")
        assert (sale.max_comments_per_hour, sale.max_comments_per_day, sale.min_action_gap_seconds) == (150, 500, 0)
    assert client.post(url, data={**data, "min_action_gap_seconds": 29}).status_code == 422
