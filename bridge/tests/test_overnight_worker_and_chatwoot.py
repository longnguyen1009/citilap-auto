"""
Tests for Overnight Sprint:
- Native Chatwoot v3.14/v4.x Webhook Normalization & ChatwootClient Provisioning/Healthcheck
- GroupPlaywrightDriver.execute_group_post_task
- AccountWorkerOrchestrator & BackgroundWorkerManager
- Owner-Edited Comment Guardrail, Account Settings Modal, System Diagnostics & Pancake KB Form
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.catalog.adapter import (
    CatalogAdapter,
    CatalogStatus,
    _mint_service_account_access_token,
    parse_catalog_rows,
    parse_google_sheets_values_payload,
)
from app.config import settings
from app.core.engine import (
    acquire_account_lock,
    ensure_stop_all_flag_bootstrapped,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    GroupMode,
    MessengerMode,
    PublishPlanStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import make_engine
from app.supervisor import SELECTOR_REGISTRY_V1, supervisor
from app.transport import MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient, normalize_native_chatwoot_webhook
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
)


class _FakeElement:
    def __init__(self, page: _FakeGroupPage, kind: str) -> None:
        self.page = page
        self.kind = kind

    def click(self) -> None:
        self.page.clicks.append(self.kind)

    def fill(self, text: str) -> None:
        self.page.filled_texts.append(text)

    def press(self, key: str) -> None:
        self.page.pressed_keys.append(key)
        if self.page.raise_on_submit:
            raise RuntimeError("SIMULATED_DOM_SUBMIT_ERROR")
        if self.page.append_on_submit and self.page.filled_texts:
            self.page.body_text += "\n" + self.page.filled_texts[-1]


class _FakeGroupPage:
    def comment_receipts(self, pid: str, text: str) -> dict[str, object]:
        return {"ids": ["827362901"] if text in self.body_text else [], "pending": False}

    def __init__(
        self,
        *,
        url: str = "https://www.facebook.com/groups/fb_grp_1001/",
        body_text: str = "",
        has_composer_trigger: bool = True,
        has_box: bool = True,
        has_submit_btn: bool = False,
        append_on_submit: bool = True,
        raise_on_submit: bool = False,
        verify_present: bool | None = None,
    ) -> None:
        self.url = url
        self.body_text = body_text
        self.has_composer_trigger = has_composer_trigger
        self.has_box = has_box
        self.has_submit_btn = has_submit_btn
        self.append_on_submit = append_on_submit
        self.raise_on_submit = raise_on_submit
        self.verify_present = verify_present
        self.clicks: list[str] = []
        self.filled_texts: list[str] = []
        self.pressed_keys: list[str] = []

    def inner_text(self, selector: str) -> str:
        return self.body_text

    def query_selector(self, selector: str) -> _FakeElement | None:
        if "Bạn viết gì đi" in selector:
            return _FakeElement(self, "composer_trigger") if self.has_composer_trigger else None
        if "contenteditable" in selector:
            return _FakeElement(self, "box") if self.has_box else None
        if "aria-label='Đăng'" in selector:
            return _FakeElement(self, "submit_btn") if self.has_submit_btn else None
        return None

    def verify_post_present(self, text: str) -> bool:
        if self.verify_present is not None:
            return self.verify_present
        return text[:40] in self.body_text

    def verify_comment_present(self, text: str) -> bool:
        if self.verify_present is not None:
            return self.verify_present
        return text in self.body_text


def _sign_hmac(raw_body: bytes, secret: str) -> tuple[str, str]:
    ts = str(int(time.time()))
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}", ts


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def isolated_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "overnight_test.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")

    def _override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "overnight_admin_secret_123")
    monkeypatch.setattr(settings, "chatwoot_webhook_secret", "overnight_webhook_secret_456")
    monkeypatch.setattr(settings, "chatwoot_webhook_auth_mode", "hmac")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            r_login = client.post(
                "/login",
                data={"username": "admin", "password": "overnight_admin_secret_123", "next": "/"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            yield client, TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_native_chatwoot_webhook_normalization_and_endpoint(isolated_client) -> None:
    client, SessionFactory = isolated_client

    with SessionFactory() as db:
        # 1. Non-message event ignored cleanly
        st_ign, norm_ign = normalize_native_chatwoot_webhook({"event": "conversation_updated"}, db)
        assert st_ign == "IGNORED_EVENT:conversation_updated"
        assert norm_ign is None

        # 2. Unmapped inbox ignored cleanly
        st_unm, norm_unm = normalize_native_chatwoot_webhook(
            {"event": "message_created", "inbox": {"id": 9999}, "message_type": "outgoing"},
            db,
        )
        assert st_unm == "UNMAPPED_INBOX"
        assert norm_unm is None

        # 3. Integer message_type=1 (outgoing) mapped to PERSONAL_API_CHANNEL for acc_sale_1 (inbox 101)
        native_personal = {
            "event": "message_created",
            "id": 7711,
            "content": "Dạ shop gửi bạn ảnh máy Dell Latitude 5420 nhé!",
            "message_type": 1,
            "private": False,
            "inbox": {"id": 101, "channel_type": "Channel::Api"},
            "conversation": {
                "id": 3101,
                "inbox_id": 101,
                "contact_inbox": {"source_id": "fb_thread_native_101"},
                "meta": {"sender": {"name": "Trần Văn Khách", "identifier": "fb_thread_native_101"}},
            },
        }
        st_ok, norm_ok = normalize_native_chatwoot_webhook(native_personal, db)
        assert st_ok == "NORMALIZED"
        assert norm_ok is not None
        assert norm_ok["inbox_type"] == "PERSONAL_API_CHANNEL"
        assert norm_ok["account_id"] == "acc_sale_1"
        assert norm_ok["external_thread_id"] == "fb_thread_native_101"
        assert norm_ok["message_type"] == "outgoing"
        assert norm_ok["chatwoot_conversation_id"] == 3101

        # 4. Fanpage native channel mapped to FANPAGE_NATIVE (inbox 100)
        native_fanpage = {
            "event": "message_created",
            "id": 7712,
            "content": "Shop còn ThinkPad T14 Gen 2 không?",
            "message_type": "incoming",
            "private": False,
            "inbox": {"id": 100, "channel_type": "Channel::FacebookPage"},
            "conversation": {
                "id": 3102,
                "inbox_id": 100,
                "contact_inbox": {"source_id": "psid_9988"},
                "meta": {"sender": {"name": "Lê Anh Minh"}},
            },
        }
        st_fp, norm_fp = normalize_native_chatwoot_webhook(native_fanpage, db)
        assert st_fp == "NORMALIZED"
        assert norm_fp is not None
        assert norm_fp["inbox_type"] == "FANPAGE_NATIVE"
        assert norm_fp["account_id"] == "acc_fanpage_main"

    # 5. End-to-end POST /api/webhooks/chatwoot with native Chatwoot JSON + HMAC
    raw_bytes = json.dumps(native_personal, ensure_ascii=False).encode("utf-8")
    sig, ts = _sign_hmac(raw_bytes, "overnight_webhook_secret_456")
    resp = client.post(
        "/api/webhooks/chatwoot",
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Chatwoot-Signature": sig,
            "X-Chatwoot-Timestamp": ts,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["action"] == "HUMAN_DISPATCH_QUEUED"
    assert data["created_task_id"] is not None

    # 6. Ignored event returns 200 ignored without DB writes
    raw_ign = json.dumps({"event": "conversation_status_changed"}).encode("utf-8")
    sig_ign, ts_ign = _sign_hmac(raw_ign, "overnight_webhook_secret_456")
    r_ign = client.post(
        "/api/webhooks/chatwoot",
        content=raw_ign,
        headers={
            "Content-Type": "application/json",
            "X-Chatwoot-Signature": sig_ign,
            "X-Chatwoot-Timestamp": ts_ign,
        },
    )
    assert r_ign.status_code == 200
    assert r_ign.json()["status"] == "ignored"


def test_chatwoot_connected_page_only_queues_approved_threads_once(isolated_client, monkeypatch):
    from app.core.models import ExternalConnection

    client, factory = isolated_client
    aid = "acc_fanpage_main"
    with factory() as db:
        db.get(Account, aid).messenger_mode = "AI_AUTO"
        db.add(ExternalConnection(id="conn", connector_type="meta_page", label="Page", external_id="pg",
                                  account_id=aid, enabled=True, status="CONNECTED", credentials_encrypted=""))
        db.commit()
    drafts, wakes = [], []
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr("app.core.realtime_bus.wake_connector_outbound", lambda: wakes.append(True))
    monkeypatch.setattr("app.core.kpi.MessengerAIConsultant.handle_customer_turn",
                        lambda self, db, **kw: drafts.append(kw["customer_text"]))

    def post(mid):
        body = json.dumps({"account_id": aid, "inbox_type": "META_API_CHANNEL", "message_type": "incoming",
                           "external_thread_id": "meta_msg:pg:user", "external_msg_id": mid, "content_text": mid}).encode()
        sig, ts = _sign_hmac(body, settings.chatwoot_webhook_secret)
        res = client.post("/api/webhooks/chatwoot", content=body,
                          headers={"X-Chatwoot-Signature": sig, "X-Chatwoot-Timestamp": ts})
        assert res.status_code == 200
        return res.json()

    first = post("first")
    assert first["handoff_state"] == "AI_DRAFT" and first["created_task_id"] is None
    with factory() as db:
        conv = db.get(Conversation, first["conversation_id"])
        conv.handoff_state = "AI_AUTO"
        conv.handoff_version += 1
        db.commit()
    second = post("second")
    assert post("second")["action"] == "DUPLICATE_IGNORED"
    assert drafts == ["first"] and wakes == [True]
    with factory() as db:
        assert db.query(Task).filter_by(conversation_id=first["conversation_id"]).one().id == second["created_task_id"]


def test_chatwoot_client_check_connection_and_provisioning(db_session: Session) -> None:
    calls: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path.endswith("/inboxes"):
            return httpx.Response(
                200,
                json={"payload": [{"id": 101, "name": "Sale 1 FB", "channel_type": "Channel::Api"}]},
            )
        if request.url.path.endswith("/contacts/search"):
            return httpx.Response(200, json={"payload": []})
        if request.url.path.endswith("/contacts"):
            return httpx.Response(200, json={"payload": {"contact": {"id": 88}}})
        if request.url.path.endswith("/conversations"):
            return httpx.Response(200, json={"id": 4455})
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"payload": ["src:group:grp_sv"]})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"id": 9001})
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(_handler))
    cw = ChatwootClient(
        base_url="http://127.0.0.1:3000",
        api_token="cw_live_token_test",
        chatwoot_account_id=1,
        dry_run=False,
        http_client=mock_http,
    )

    conn_res = cw.check_connection()
    assert conn_res["ok"] is True
    assert len(conn_res["inboxes"]) == 1
    assert conn_res["inboxes"][0]["id"] == 101

    # PersonalMessengerAdapter auto-provisions chatwoot_conversation_id via mocked Chatwoot API
    adapter = PersonalMessengerAdapter(chatwoot_client=cw)
    obs = adapter.handle_observed_dom_message(
        db_session,
        account_id="acc_sale_1",
        external_thread_id="fb_thread_provision_1",
        external_msg_id="m_prov_1",
        content_text="Shop ơi tư vấn máy 10tr",
        customer_name="Hoàng Minh",
        source_group_id="grp_sv",
    )
    assert obs["chatwoot_synced"] is True
    conv = db_session.get(Conversation, obs["conversation_id"])
    assert conv is not None
    assert conv.chatwoot_conversation_id == 4455

    # Dry-run or invalid token fails closed (never guesses 1001)
    dry_cw = ChatwootClient(dry_run=True)
    assert dry_cw.ensure_contact_and_conversation(inbox_id=101, external_thread_id="t1") is None


def test_group_post_playwright_execution_paths(
    db_session: Session, catalog_fixture: CatalogAdapter
) -> None:
    acc = db_session.get(Account, "acc_sale_1")
    assert acc is not None
    acc.group_mode = GroupMode.AI_AUTO.value
    acc.min_action_gap_seconds = 0
    db_session.commit()

    publisher = MetaPagesPublisher()
    driver = GroupPlaywrightDriver()

    # 1. Success path
    plan_ok, task_ok = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    lock = acquire_account_lock(db_session, account_id="acc_sale_1", worker_id="w_post")
    assert lock is not None
    leased = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_post",
        allowed_types=[TaskType.GROUP_POST.value],
    )
    assert leased is not None and leased.task_id == task_ok.id

    page_ok = _FakeGroupPage(append_on_submit=True)
    ok, ext_id = driver.execute_group_post_task(
        db_session,
        task_id=task_ok.id,
        worker_id="w_post",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=page_ok,
        catalog_adapter=catalog_fixture,
    )
    assert ok is True
    assert ext_id.startswith("fb_grp_post_")
    db_session.refresh(task_ok)
    db_session.refresh(plan_ok)
    assert task_ok.status == TaskStatus.SUCCEEDED.value
    assert plan_ok.status == PublishPlanStatus.SUBMITTED.value

    # 2. Missing composer box -> FAILED
    acc.posts_sent_today = 0
    acc.last_action_at = None
    db_session.commit()

    _plan_fail, task_fail = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    leased_f = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_post",
        allowed_types=[TaskType.GROUP_POST.value],
    )
    assert leased_f is not None
    ok_f, reason_f = driver.execute_group_post_task(
        db_session,
        task_id=task_fail.id,
        worker_id="w_post",
        task_lease_generation=leased_f.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=_FakeGroupPage(has_box=False),
        catalog_adapter=catalog_fixture,
    )
    assert ok_f is False
    assert reason_f == "MISSING_GROUP_COMPOSER_SELECTOR"
    db_session.refresh(task_fail)
    assert task_fail.status == TaskStatus.FAILED.value

    # 3. Missing DOM verification after submit -> UNCERTAIN
    acc.posts_sent_today = 0
    acc.last_action_at = None
    db_session.commit()

    _plan_unc, task_unc = publisher.create_publish_plan(
        db_session,
        account_id="acc_sale_1",
        target_type="GROUP",
        target_id="grp_sv",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    leased_u = lease_next_task(
        db_session,
        account_id="acc_sale_1",
        worker_id="w_post",
        allowed_types=[TaskType.GROUP_POST.value],
    )
    assert leased_u is not None
    ok_u, reason_u = driver.execute_group_post_task(
        db_session,
        task_id=task_unc.id,
        worker_id="w_post",
        task_lease_generation=leased_u.lease_generation,
        account_lock_generation=lock.lock_generation,
        page=_FakeGroupPage(append_on_submit=False, verify_present=False),
        catalog_adapter=catalog_fixture,
    )
    assert ok_u is False
    assert reason_u == "UNCERTAIN"
    db_session.refresh(task_unc)
    assert task_unc.status == TaskStatus.UNCERTAIN.value


def test_account_worker_orchestrator_tick_and_deferral(
    db_session: Session, catalog_fixture: CatalogAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "meta_page_id", "123456789")
    monkeypatch.setattr(settings, "meta_page_access_token", "page_tok_test")
    orch = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)

    # 1. STOP_ALL blocks execution
    set_stop_all(db_session, enabled=True, actor="test")
    r_stop = orch.run_account_tick(db_session, account_id="acc_sale_1")
    assert r_stop["action"] == "SKIPPED_STOP_ALL"
    set_stop_all(db_session, enabled=False, actor="test")

    # 2. PAGE_POST executes without browser via mocked http_client
    publisher = MetaPagesPublisher(page_id="123456789", access_token="page_tok_test")
    _plan_pg, task_pg = publisher.create_publish_plan(
        db_session,
        account_id="acc_fanpage",
        target_type="PAGE",
        target_id="123456789",
        skus=["CL-DL-5420-01"],
        catalog_adapter=catalog_fixture,
    )
    mock_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"id": "123456789_999888"})
        )
    )
    r_pg = orch.run_account_tick(
        db_session,
        account_id="acc_fanpage",
        http_client=mock_http,
    )
    assert r_pg["ok"] is True
    assert r_pg["action"] == "EXECUTED_PAGE_POST"
    db_session.refresh(task_pg)
    assert task_pg.status == TaskStatus.SUCCEEDED.value

    # 3. GROUP_COMMENT defers cleanly if page is None, then executes when page is provided
    acc1 = db_session.get(Account, "acc_sale_1")
    assert acc1 is not None
    acc1.group_mode = GroupMode.AI_AUTO.value
    db_session.commit()

    snap = catalog_fixture.prepare_snapshot()
    assert snap is not None
    item = snap.items_by_sku["CL-DL-5420-01"]
    dp = DiscoveredPost(
        id="dp_worker_1",
        fb_post_id="P_WORKER_1",
        group_id="grp_sv",
        author_id="1000111222333",
        author_name="Khách Worker",
        content_text="Tìm laptop 10tr có phím số",
        status=DiscoveredPostStatus.NEW.value,
        assigned_account_id="acc_sale_1",
        rendered_comment_text="Mẫu Dell Latitude 5420 giá 10.500.000đ sẵn hàng nhé bạn!",
    )
    db_session.add(dp)
    db_session.flush()
    t_cmt = Task(
        id="tsk_worker_cmt_1",
        account_id="acc_sale_1",
        discovered_post_id=dp.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        priority=10,
        idempotency_key="comment:P_WORKER_1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(
            {
                "fb_post_id": "P_WORKER_1",
                "group_id": "grp_sv",
                "author_id": "1000111222333",
                "text": dp.rendered_comment_text,
            }
        ),
        referenced_skus_json=json.dumps(["CL-DL-5420-01"]),
        catalog_snapshot_json=json.dumps({"CL-DL-5420-01": item.commercial_fingerprint()}),
        expected_policy_v=catalog_fixture.policy_version,
        created_at=utcnow(),
    )
    db_session.add(t_cmt)
    db_session.commit()

    r_defer = orch.run_account_tick(db_session, account_id="acc_sale_1", page=None)
    assert r_defer["action"] == "DEFERRED_NO_BROWSER_PAGE"

    # Simulate task returning to PENDING (e.g. reclaimed lease) and execute with fake page
    t_cmt.status = TaskStatus.PENDING.value
    t_cmt.lease_owner = None
    db_session.commit()
    r_exec = orch.run_account_tick(
        db_session,
        account_id="acc_sale_1",
        page=_FakeGroupPage(append_on_submit=True),
    )
    assert r_exec["ok"] is True
    assert r_exec["action"] == "EXECUTED_GROUP_COMMENT"
    db_session.refresh(t_cmt)
    assert t_cmt.status == TaskStatus.SUCCEEDED.value


def test_owner_ux_endpoints_edit_draft_settings_diagnostics_and_worker(
    isolated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, SessionFactory = isolated_client
    csrf = _extract_csrf(client.get("/leads").text)

    # 1. Seed a SHADOW_LOGGED post and test edited_comment_text guardrail
    with SessionFactory() as db:
        dp = DiscoveredPost(
            id="dp_edit_1",
            fb_post_id="P_EDIT_1",
            group_id="grp_sv",
            author_id="1000555444333",
            author_name="Khách Sửa Nháp",
            content_text="Cần laptop tầm 10tr có phím số",
            status=DiscoveredPostStatus.SHADOW_LOGGED.value,
            assigned_account_id="acc_sale_1",
            recommended_skus_json=json.dumps(["CL-DL-3520-01"]),
            rendered_comment_text="Bên mình sẵn Dell Latitude 3520 giá 9.800.000đ ạ.",
        )
        db.add(dp)
        db.commit()

    # Forbidden marketing phrase blocked fail-closed (400 JSON)
    r_bad_edit = client.post(
        "/api/discovered-posts/dp_edit_1/approve-comment",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "edited_comment_text": "Máy này rẻ nhất thị trường luôn bạn ơi!",
        },
    )
    assert r_bad_edit.status_code == 400
    assert "BLOCKED_FORBIDDEN_PHRASE" in r_bad_edit.json()["detail"]

    # Valid edit accepted, updates rendered_comment_text and creates task
    r_good_edit = client.post(
        "/api/discovered-posts/dp_edit_1/approve-comment",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "edited_comment_text": "Chào bạn, shop đang sẵn Dell Latitude 3520 (9.800.000đ BH 6 tháng), nhắn mình gửi ảnh thật nhé!",
        },
    )
    assert r_good_edit.status_code == 200
    assert r_good_edit.json()["ok"] is True
    with SessionFactory() as db:
        dp_after = db.get(DiscoveredPost, "dp_edit_1")
        assert dp_after is not None
        assert "nhắn mình gửi ảnh thật nhé!" in (dp_after.rendered_comment_text or "")

    # 2. Account detailed settings update (/api/accounts/{id}/settings)
    r_set = client.post(
        "/api/accounts/acc_sale_1/settings",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "name": "Sale 1 — Ngọc Anh",
            "persona_id": "sale_1",
            "chatwoot_inbox_id": "111",
            "max_comments_per_hour": "150",
            "max_comments_per_day": "500",
            "max_posts_per_day": "2",
            "min_action_gap_seconds": "150",
        },
    )
    assert r_set.status_code == 200
    assert r_set.json()["name"] == "Sale 1 — Ngọc Anh"
    assert r_set.json()["chatwoot_inbox_id"] == 111
    assert r_set.json()["max_comments_per_hour"] == 150
    assert r_set.json()["max_comments_per_day"] == 500
    for key, value in (("hour", 151), ("day", 501)):
        assert client.post("/api/accounts/acc_sale_1/settings", data={
            "name": "Sale", "csrf_token": csrf, f"max_comments_per_{key}": value,
        }).status_code == 422

    # 3. Diagnostics endpoint (/api/system/diagnostics) never leaks secrets
    r_diag = client.get("/api/system/diagnostics")
    assert r_diag.status_code == 200
    diag = r_diag.json()["diagnostics"]
    assert diag["database"]["ok"] is True
    assert diag["catalog"]["sellable_count"] >= 1
    assert "overnight_admin_secret_123" not in json.dumps(diag)

    # 4. Worker toggle endpoint (single tick)
    r_tick = client.post(
        "/api/system/worker/toggle",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf, "action": "tick"},
    )
    assert r_tick.status_code == 200
    assert r_tick.json()["ok"] is True
    assert r_tick.json()["worker"]["ticks_completed"] >= 1

    # 5. Pancake KB form endpoint (/api/kb/pancake-process-form)
    sample_export = json.dumps(
        [
            {
                "conversation_id": "pk_1",
                "messages": [
                    {"sender": "customer", "text": "Số mình 0912345678 ở Quận 1"},
                    {"sender": "sale", "text": "Dạ giá 11.8 triệu BH 6 tháng"},
                ],
            }
        ]
    )
    r_pk = client.post(
        "/api/kb/pancake-process-form",
        data={"csrf_token": csrf, "pancake_json": sample_export, "redirect_to": "/system"},
        follow_redirects=False,
    )
    assert r_pk.status_code == 303
    assert "kind=ok" in r_pk.headers["location"]

    # 6. Chatwoot connection test endpoint (/api/inbox/test-chatwoot)
    r_cw_test = client.post(
        "/api/inbox/test-chatwoot",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf},
    )
    assert r_cw_test.status_code == 200
    assert r_cw_test.json()["ok"] is False  # dry/unconfigured in isolated test env


def test_omnichannel_chatwoot_routing_and_channel_registration(isolated_client) -> None:
    client, SessionFactory = isolated_client

    r_inbox = client.get("/inbox")
    assert r_inbox.status_code == 200
    csrf = _extract_csrf(r_inbox.text)

    # 1. Shop Owner registers Website Widget, Zalo OA, and TikTok Inbox via /api/inbox/channels/add
    channels_to_add = [
        ("WEBSITE", "CitiLap Website Widget", "301"),
        ("ZALO", "Zalo OA CitiLap", "302"),
        ("TIKTOK", "TikTok Shop CitiLap", "303"),
    ]
    for ch_type, ch_name, inbox_id in channels_to_add:
        r_add = client.post(
            "/api/inbox/channels/add",
            data={
                "csrf_token": csrf,
                "channel_type": ch_type,
                "name": ch_name,
                "chatwoot_inbox_id": inbox_id,
                "redirect_to": "/inbox",
            },
            follow_redirects=False,
        )
        assert r_add.status_code == 303
        assert "kind=ok" in r_add.headers["location"]

    # Duplicate inbox ID rejected cleanly
    r_dup = client.post(
        "/api/inbox/channels/add",
        data={
            "csrf_token": csrf,
            "channel_type": "ZALO",
            "name": "Duplicate Inbox",
            "chatwoot_inbox_id": "302",
            "redirect_to": "/inbox",
        },
        follow_redirects=False,
    )
    assert r_dup.status_code == 303
    assert "kind=danger" in r_dup.headers["location"]

    # Invalid channel type rejected cleanly
    r_bad = client.post(
        "/api/inbox/channels/add",
        data={
            "csrf_token": csrf,
            "channel_type": "TELEGRAM",
            "name": "Unsupported",
            "chatwoot_inbox_id": "399",
            "redirect_to": "/inbox",
        },
        follow_redirects=False,
    )
    assert r_bad.status_code == 303
    assert "kind=danger" in r_bad.headers["location"]

    secret = "overnight_webhook_secret_456"

    def _send_webhook(payload_dict: dict) -> dict:
        raw = json.dumps(payload_dict).encode("utf-8")
        sig, ts = _sign_hmac(raw, secret)
        r = client.post(
            "/api/webhooks/chatwoot",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Chatwoot-Signature": sig,
                "X-Chatwoot-Timestamp": ts,
            },
        )
        assert r.status_code == 200
        return r.json()

    # 2. Website Widget (native delivery): incoming ingests WEBSITE; outgoing triggers HUMAN_TAKEOVER (no bridge task)
    res_web_in = _send_webhook(
        {
            "event": "message_created",
            "id": 9001,
            "message_type": "incoming",
            "content": "Shop ơi Dell XPS còn không?",
            "inbox": {"id": 301, "channel_type": "Channel::WebWidget"},
            "conversation": {"id": 8801},
            "sender": {"id": "web_u1", "name": "Khách Web"},
        }
    )
    assert res_web_in["action"] == "INGESTED_INBOUND"
    res_web_out = _send_webhook(
        {
            "event": "message_created",
            "id": 9002,
            "message_type": "outgoing",
            "content": "Dạ bên em còn sẵn Dell XPS ạ",
            "inbox": {"id": 301, "channel_type": "Channel::WebWidget"},
            "conversation": {"id": 8801},
            "sender": {"id": 1, "name": "Sale Web"},
        }
    )
    assert res_web_out["action"] == "HUMAN_TAKEOVER"
    assert res_web_out["created_task_id"] is None

    # 3. Zalo & TikTok API channels: incoming ingests + outgoing queues P0 HUMAN outbound task with channel_type
    for inbox_id, conv_cw_id, ch_type, msg_base in [
        (302, 8802, "ZALO", 9100),
        (303, 8803, "TIKTOK", 9200),
    ]:
        res_in = _send_webhook(
            {
                "event": "message_created",
                "id": msg_base + 1,
                "message_type": "incoming",
                "content": f"Chào shop từ {ch_type}",
                "inbox": {"id": inbox_id, "channel_type": "Channel::Api"},
                "conversation": {"id": conv_cw_id},
                "sender": {"id": f"{ch_type.lower()}_u1", "name": f"Khách {ch_type}"},
            }
        )
        assert res_in["action"] == "INGESTED_INBOUND"

        res_out = _send_webhook(
            {
                "event": "message_created",
                "id": msg_base + 2,
                "message_type": "outgoing",
                "content": f"Chào bạn, Sale trả lời qua {ch_type}",
                "inbox": {"id": inbox_id, "channel_type": "Channel::Api"},
                "conversation": {"id": conv_cw_id},
                "sender": {"id": 2, "name": "Sale Omni"},
            }
        )
        assert res_out["action"] == "HUMAN_DISPATCH_QUEUED"
        assert res_out["created_task_id"] is not None

        with SessionFactory() as db:
            t_row = db.get(Task, res_out["created_task_id"])
            assert t_row is not None
            assert json.loads(t_row.payload_json)["channel_type"] == ch_type
            c_row = db.get(Conversation, res_in["conversation_id"])
            assert c_row is not None
            assert c_row.channel_type == ch_type

    # 4. /inbox filters accurately per omnichannel platform
    for ch_type, cust_label in [
        ("WEBSITE", "Khách Web"),
        ("ZALO", "Khách ZALO"),
        ("TIKTOK", "Khách TIKTOK"),
    ]:
        r_filt = client.get(f"/inbox?channel={ch_type}")
        assert r_filt.status_code == 200
        assert cust_label in r_filt.text


class _FakeReplyCheckPage:
    def __init__(
        self,
        *,
        url: str = "https://www.facebook.com/groups/fb_grp_1001/posts/999/",
        body_text: str = "Bình luận bình thường",
        comments: list[dict[str, str]] | None = None,
    ) -> None:
        self.url = url
        self.body_text = body_text
        self._comments = comments or []
        self.visited: list[str] = []

    def goto(self, target_url: str) -> None:
        self.visited.append(target_url)

    def inner_text(self, selector: str) -> str:
        return self.body_text

    def extract_comments(self) -> list[dict[str, str]]:
        return self._comments


def test_group_reply_check_playwright_and_worker(isolated_client) -> None:
    client, SessionFactory = isolated_client
    client.get("/")

    with SessionFactory() as db:
        set_stop_all(db, False)
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.status = AccountStatus.ACTIVE.value
        acc.stop_flag = False
        acc.min_action_gap_seconds = 0

        dp = DiscoveredPost(
            id="dp_reply_check_1",
            group_id="grp_sv",
            fb_post_id="fb_post_reply_1",
            post_url="https://www.facebook.com/groups/fb_grp_1001/posts/999/",
            author_id="fb_cust_reply_777",
            author_name="Minh Thư",
            content_text="Mình cần tìm Dell Latitude 10tr",
            status=DiscoveredPostStatus.COMMENTED.value,
            assigned_account_id="acc_sale_1",
            has_customer_reply=False,
            created_at=utcnow(),
        )
        db.add(dp)
        t_ok = Task(
            id="tsk_rc_1",
            account_id="acc_sale_1",
            discovered_post_id="dp_reply_check_1",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_REPLY_CHECK.value,
            priority=4,
            idempotency_key="rc:dp_reply_check_1:1",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"discovered_post_id": "dp_reply_check_1"}),
            created_at=utcnow(),
        )
        db.add(t_ok)
        db.commit()

        orch = AccountWorkerOrchestrator(pw_supervisor=supervisor)
        page_ok = _FakeReplyCheckPage(
            comments=[
                {
                    "author_id": "fb_cust_reply_777",
                    "text": "Ib mình xem ảnh thật Dell Latitude 5420 nhé!",
                }
            ]
        )
        res = orch.run_account_tick(db, account_id="acc_sale_1", page=page_ok)
        assert res["ok"] is True
        assert res["action"] == "EXECUTED_GROUP_REPLY_CHECK"
        assert res["detail"] == "CUSTOMER_REPLY_DETECTED"
        assert page_ok.visited == ["https://www.facebook.com/groups/fb_grp_1001/posts/999/"]

        db.refresh(dp)
        db.refresh(t_ok)
        assert dp.has_customer_reply is True
        assert t_ok.status == TaskStatus.SUCCEEDED.value

        # Checkpoint detection mid-reply-check halts and marks NEEDS_HUMAN_AUTH
        t_cp = Task(
            id="tsk_rc_cp",
            account_id="acc_sale_1",
            discovered_post_id="dp_reply_check_1",
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_REPLY_CHECK.value,
            priority=4,
            idempotency_key="rc:dp_reply_check_1:2",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"discovered_post_id": "dp_reply_check_1"}),
            created_at=utcnow(),
        )
        db.add(t_cp)
        db.commit()

        page_cp = _FakeReplyCheckPage(
            url="https://www.facebook.com/checkpoint/?next",
            body_text="Your account has been locked",
        )
        res_cp = orch.run_account_tick(db, account_id="acc_sale_1", page=page_cp)
        assert res_cp["ok"] is False
        assert res_cp["detail"] == "HALTED_CHECKPOINT_BEFORE_REPLY_CHECK"
        db.refresh(t_cp)
        db.refresh(acc)
        assert t_cp.status == TaskStatus.FAILED.value
        assert acc.status == AccountStatus.NEEDS_HUMAN_AUTH.value
        assert acc.stop_flag is True


class _FakeMessengerPollPage:
    def __init__(
        self,
        *,
        url: str = "https://www.messenger.com/t/thread_omni_1",
        body_text: str = "Messenger",
        has_e2ee_pin: bool = False,
        threads: list[dict] | None = None,
    ) -> None:
        self.url = url
        self.body_text = body_text
        self.has_e2ee_pin = has_e2ee_pin
        self._threads = threads or []

    def inner_text(self, selector: str) -> str:
        return self.body_text

    def query_selector(self, selector: str):
        if selector == SELECTOR_REGISTRY_V1["messenger_personal"]["e2ee_pin_modal"]:
            return {"pin": True} if self.has_e2ee_pin else None
        return None

    def extract_unread_threads(self, max_threads: int, max_messages: int) -> list[dict]:
        return self._threads[:max_messages]


def test_poll_messenger_inbox_slice_e2ee_sync_and_worker(isolated_client) -> None:
    client, SessionFactory = isolated_client
    client.get("/")

    recorded_requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded_requests.append((request.method, request.url.path, body))
        if request.method == "GET" and "/contacts/search" in request.url.path:
            return httpx.Response(200, json={"payload": []})
        if request.method == "POST" and request.url.path.endswith("/contacts"):
            return httpx.Response(200, json={"payload": {"contact": {"id": 601}}})
        if request.method == "POST" and request.url.path.endswith("/conversations"):
            return httpx.Response(200, json={"id": 4455})
        if request.method == "POST" and "/conversations/4455/messages" in request.url.path:
            return httpx.Response(200, json={"id": 9901})
        return httpx.Response(200, json={})

    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    cw_client = ChatwootClient(
        base_url="http://chatwoot.local",
        api_token="cw_test_token",
        chatwoot_account_id=1,
        dry_run=False,
        http_client=mock_http,
    )

    with SessionFactory() as db:
        set_stop_all(db, False)
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.status = AccountStatus.ACTIVE.value
        acc.stop_flag = False
        acc.messenger_mode = MessengerMode.AI_DRAFT.value
        acc.chatwoot_inbox_id = 101
        db.commit()

        adapter = PersonalMessengerAdapter(
            tier=PersonalMessengerTier.N2_TWO_WAY_REPLY,
            chatwoot_client=cw_client,
            pw_supervisor=supervisor,
            dry_run=False,
        )

        # 1. Live inbound Messenger poll auto-provisions Chatwoot conversation + posts incoming + AI Private Note
        page_msg = _FakeMessengerPollPage(
            threads=[
                {
                    "external_thread_id": "thread_msg_700",
                    "external_msg_id": "mid.msg_700_1",
                    "content_text": "Shop ơi báo giá giúp mình laptop Dell 10 triệu văn phòng",
                    "customer_name": "Lan Anh",
                    "is_outgoing_on_dom": False,
                }
            ]
        )
        poll_res = adapter.poll_messenger_inbox_slice(
            db,
            account_id="acc_sale_1",
            page=page_msg,
            catalog_adapter=CatalogAdapter(),
        )
        assert poll_res["ok"] is True
        assert poll_res["action"] == "MESSENGER_POLLED"
        assert poll_res["processed_messages"] == 1
        assert len(poll_res["ai_actions"]) == 1
        assert poll_res["ai_actions"][0]["action"] == "AI_DRAFT_PRIVATE_NOTE_CREATED"

        # Verify incoming message synced AND Private Note was pushed with private=True
        post_msgs = [
            req_body
            for m, path, req_body in recorded_requests
            if m == "POST" and path.endswith("/conversations/4455/messages") and req_body is not None
        ]
        assert any(m.get("message_type") == "incoming" for m in post_msgs)
        assert any(m.get("private") is True for m in post_msgs)

        # 2. Idle worker tick dispatches Messenger polling when page URL is messenger.com
        orch = AccountWorkerOrchestrator(pw_supervisor=supervisor)
        page_worker = _FakeMessengerPollPage(
            threads=[
                {
                    "external_thread_id": "thread_msg_701",
                    "external_msg_id": "mid.msg_701_1",
                    "content_text": "Máy HP còn bảo hành không shop?",
                    "customer_name": "Hoàng Nam",
                }
            ]
        )
        tick_res = orch.run_account_tick(db, account_id="acc_sale_1", page=page_worker)
        assert tick_res["ok"] is True
        assert tick_res["action"] == "MESSENGER_POLLED"
        assert tick_res["processed_messages"] == 1

        # 3. E2EE PIN modal triggers immediate NEEDS_HUMAN_AUTH halt
        page_pin = _FakeMessengerPollPage(has_e2ee_pin=True, body_text="")
        pin_res = adapter.poll_messenger_inbox_slice(db, account_id="acc_sale_1", page=page_pin)
        assert pin_res["ok"] is False
        assert pin_res["action"] == "HALTED_NEEDS_HUMAN_AUTH"
        db.refresh(acc)
        assert acc.status == AccountStatus.NEEDS_HUMAN_AUTH.value
        assert acc.stop_flag is True


def test_shop_owner_kpi_card_and_publish_sku_search(isolated_client) -> None:
    client, _SessionFactory = isolated_client

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Báo cáo KPI Kinh doanh" in r_home.text
    assert "INCONCLUSIVE" in r_home.text

    r_pub = client.get("/publish")
    assert r_pub.status_code == 200
    assert 'id="sku-search-input"' in r_pub.text
    assert "data-sku-option" in r_pub.text
    assert "data-sku-search=" in r_pub.text


def test_accounts_needs_human_auth_resume_and_hidden_css_rule(isolated_client) -> None:
    client, SessionFactory = isolated_client
    client.get("/")

    with SessionFactory() as db:
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.status = AccountStatus.NEEDS_HUMAN_AUTH.value
        acc.stop_flag = False
        db.commit()

    r_acc = client.get("/accounts")
    assert r_acc.status_code == 200
    assert "Xác nhận đã đăng nhập &amp; Mở lại nick" in r_acc.text
    csrf = _extract_csrf(r_acc.text)

    r_css = client.get("/static/app.css")
    assert r_css.status_code == 200
    assert "[hidden] {\n  display: none !important;\n}" in r_css.text.replace("\r\n", "\n")

    r_resume = client.post(
        "/api/accounts/acc_sale_1/toggle-stop",
        data={"csrf_token": csrf, "stop_flag": "false", "redirect_to": "/accounts"},
        follow_redirects=False,
    )
    assert r_resume.status_code == 303
    assert "kind=ok" in r_resume.headers["location"]

    with SessionFactory() as db:
        refreshed = db.get(Account, "acc_sale_1")
        assert refreshed is not None
        assert refreshed.status == AccountStatus.ACTIVE.value
        assert refreshed.stop_flag is False


def test_vietnamese_google_sheets_bang_gia_ban_normalization_and_fail_closed() -> None:
    # 1. Sheet containing only Giá nhập (without Giá bán) must FAIL CLOSED
    import_only_payload = {
        "majorDimension": "ROWS",
        "values": [
            ["Ngày nhập", "ID", "Tên", "Phân loại", "Trạng thái", "Nhà cung cấp", "Giá nhập"],
            ["2026-10-01", "1346", "Legion 5 Pro", "Legion 5 Pro 25-26", "Sẵn hàng", "SecretNCC", "36,56"],
        ],
    }
    with pytest.raises(ValueError, match="missing required columns"):
        parse_google_sheets_values_payload(import_only_payload)

    # 2. Clean Bang_Gia_Ban payload parses Vietnamese headers, statuses, and prices while stripping sensitive cols
    bang_gia_payload = {
        "majorDimension": "ROWS",
        "values": [
            [
                "ID",
                "Tên",
                "Phân loại",
                "Trạng thái",
                "Giá bán",
                "Ngày nhập",
                "Bảo hành",
                "Giá nhập",
                "Nhà cung cấp",
                "Serial",
            ],
            [
                "1346",
                "Legion 5 Pro 2025 R9000P R9-8945HX/16/1T",
                "Legion 5 Pro 25-26",
                "Sẵn hàng",
                "39.500.000",
                "2026-10-01",
                "BH 6 tháng",
                "36,56",
                "We-Secret",
                "PF5HMAKN",
            ],
            [
                "1431",
                "Dell 16 Plus DB16250 Ultra7-265V/32/1T",
                "Dell",
                "Sẵn hàng",
                "24,5",
                "2026-10-01",
                "BH 6 tháng",
                "20,05",
                "Que Anh",
                "HY0HH94",
            ],
            [
                "1484",
                "Legion 5 Pro 2023 R9000P",
                "Legion 5 Pro 23-24",
                "Đã bán",
                "28.900.000đ",
                "2026-10-01",
                "BH 6 tháng",
                "26,24",
                "We-Secret",
                "PF4GHQEK",
            ],
        ],
    }
    row_dicts = parse_google_sheets_values_payload(bang_gia_payload)
    assert len(row_dicts) == 3
    for rd in row_dicts:
        assert "giá nhập" not in rd
        assert "nhà cung cấp" not in rd
        assert "serial" not in rd

    snap = parse_catalog_rows(row_dicts)
    assert snap.items_by_sku["1346"].status == CatalogStatus.CON_HANG.value
    assert snap.items_by_sku["1346"].price_vnd == 39_500_000
    assert snap.items_by_sku["1431"].status == CatalogStatus.CON_HANG.value
    assert snap.items_by_sku["1431"].price_vnd == 24_500_000
    assert snap.items_by_sku["1484"].status == CatalogStatus.HET_HANG.value
    assert snap.items_by_sku["1484"].price_vnd == 28_900_000


def test_kho_laptop_t11_import_markup_and_oauth_jwt_minting(monkeypatch: pytest.MonkeyPatch) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    # 1. With import_price_markup_vnd=4_000_000, Kho Laptop T11/26 computes Giá bán = Giá nhập + 4tr
    #    while still stripping Nhà cung cấp, Serial, Giá nhập from output row dicts.
    kho_t11_payload = {
        "majorDimension": "ROWS",
        "values": [
            [
                "Ngày nhập",
                "ID",
                "Tên",
                "Phân loại",
                "Trạng thái",
                "Nhà cung cấp",
                "Serial",
                "Ghi chú",
                "Giá mua",
                "Phí vận chuyển",
                "Tỷ giá",
                "Giá nhập",
                "Tracking TQ",
                "__status_code",
            ],
            [
                "2026-10-01",
                "1346",
                "Legion 5 Pro 2025 R9000P R9-8945HX/16/1T",
                "Legion 5 Pro 25-26",
                "Sẵn hàng",
                "We-Secret",
                "PF5HMAKN",
                "Ghi chú nội bộ",
                "9200",
                "0",
                "3930",
                "36,56",
                "SF515",
                "STOCK",
            ],
            [
                "2026-10-01",
                "1484",
                "Legion 5 Pro 2023",
                "Legion 5 Pro 23-24",
                "Đã bán",
                "We-Secret",
                "PF4GHQEK",
                "ok",
                "6600",
                "0",
                "3915",
                "26,24",
                "SF021",
                "SOLD",
            ],
        ],
    }
    rows = parse_google_sheets_values_payload(kho_t11_payload, import_price_markup_vnd=4_000_000)
    assert len(rows) == 2
    for r in rows:
        assert "giá nhập" not in r
        assert "nhà cung cấp" not in r
        assert "serial" not in r
        assert "tracking tq" not in r
    snap = parse_catalog_rows(rows)
    assert snap.items_by_sku["1346"].status == CatalogStatus.CON_HANG.value
    assert snap.items_by_sku["1346"].price_vnd == 40_560_000
    assert snap.items_by_sku["1484"].status == CatalogStatus.HET_HANG.value
    assert snap.items_by_sku["1484"].price_vnd == 30_240_000

    # 2. If explicit Giá bán column is later added, explicit Giá bán wins on populated rows
    mixed_payload = {
        "majorDimension": "ROWS",
        "values": [
            ["Ngày nhập", "ID", "Tên", "Phân loại", "Trạng thái", "Giá nhập", "Giá bán"],
            ["2026-10-01", "1431", "Dell 16 Plus", "Dell", "Sẵn hàng", "20,05", "25.900.000"],
            ["2026-10-01", "1531", "Legion 5 Pro", "Legion", "Sẵn hàng", "26,00", ""],
        ],
    }
    rows_mixed = parse_google_sheets_values_payload(mixed_payload, import_price_markup_vnd=4_000_000)
    snap_mixed = parse_catalog_rows(rows_mixed)
    assert snap_mixed.items_by_sku["1431"].price_vnd == 25_900_000
    assert snap_mixed.items_by_sku["1531"].price_vnd == 30_000_000

    # 3. RS256 OAuth2 JWT token minting exchanges assertion cleanly with httpx.MockTransport
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_str = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    seen_forms: list[str] = []

    def token_handler(request: httpx.Request) -> httpx.Response:
        seen_forms.append(request.content.decode("utf-8"))
        return httpx.Response(200, json={"access_token": "ya29.test_jwt_token", "expires_in": 3600})

    mock_http = httpx.Client(transport=httpx.MockTransport(token_handler))
    tok, exp_ts = _mint_service_account_access_token(
        {
            "client_email": "citilap-admin-db@virtual-firefly-511509-i0.iam.gserviceaccount.com",
            "private_key": pem_str,
            "token_uri": "https://oauth2.googleapis.com/token",
            "scope": "https://www.googleapis.com/auth/spreadsheets.readonly",
        },
        http_client=mock_http,
    )
    assert tok == "ya29.test_jwt_token"
    assert exp_ts > time.time()
    assert len(seen_forms) == 1
    assert "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer" in seen_forms[0]
    assert "assertion=" in seen_forms[0]


def test_group_974987664661608_shadow_scan_with_kho_t11_plus_4m_catalog(
    isolated_client, tmp_path
) -> None:
    from app.core.models import FacebookGroup

    _client, SessionFactory = isolated_client

    # Build a CatalogAdapter using Kho Laptop T11/26 structure + 4,000,000 VND markup
    adapter = CatalogAdapter(
        source_mode="google_sheets",
        spreadsheet_id="1bDDrap9Cbs6wzBNT75uv2ajB0fzXQlOpn23bAzUmirQ",
        sheets_range="Kho Laptop T11/26!A1:N500",
        import_price_markup_vnd=4_000_000,
        sheets_fetcher=lambda _sid, _rng, _sa: {
            "majorDimension": "ROWS",
            "values": [
                [
                    "Ngày nhập",
                    "ID",
                    "Tên",
                    "Phân loại",
                    "Trạng thái",
                    "Nhà cung cấp",
                    "Serial",
                    "Ghi chú",
                    "Giá mua",
                    "Phí vận chuyển",
                    "Tỷ giá",
                    "Giá nhập",
                    "Tracking TQ",
                    "__status_code",
                ],
                [
                    "2026-10-01",
                    "1431",
                    "Dell 16 Plus DB16250 Ultra7-265V/32/1T",
                    "Dell Ultra 7 / RAM 32GB / SSD 1TB",
                    "Sẵn hàng",
                    "Quế Anh Mua",
                    "HY0HH94",
                    "ok",
                    "5000",
                    "0",
                    "3930",
                    "20,05",
                    "JDK002",
                    "STOCK",
                ],
            ],
        },
    )
    adapter.prepare_snapshot(force_refresh=True)
    assert adapter.get_sellable_items()[0].price_vnd == 24_050_000

    with SessionFactory() as db:
        set_stop_all(db, False)
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.status = AccountStatus.ACTIVE.value
        acc.stop_flag = False
        acc.group_mode = GroupMode.SHADOW.value

        # Replace group assignment with the requested target group 974987664661608
        for existing in db.query(FacebookGroup).all():
            existing.assigned_account_id = "acc_sale_2"
        db.add(
            FacebookGroup(
                id="grp_974987664661608",
                fb_group_id="974987664661608",
                name="Group Test CitiLap",
                allow_comment=True,
                allow_post=True,
                assigned_account_id="acc_sale_1",
            )
        )
        db.commit()

        class _FakeRealGroupFeedPage:
            url = "https://www.facebook.com/groups/974987664661608/"

            def on(self, event: str, handler) -> None:
                pass

            def goto(self, target_url: str) -> None:
                self.url = target_url

            def inner_text(self, selector: str) -> str:
                return "Group feed"

            def query_selector_all(self, selector: str) -> list[dict]:
                return [
                    {
                        "data_ft_top_level_post_id": "post_974987664661608_1",
                        "author_href": "https://www.facebook.com/profile.php?id=1000888111222",
                        "author_name": "Khách Tìm Dell",
                        "data_utime": int(time.time()) - 1200,
                        "comments_count": 0,
                        "text": "Mình cần tìm laptop Dell tầm 24 triệu làm việc văn phòng và code ở HCM",
                    }
                ]

        orch = AccountWorkerOrchestrator(catalog_adapter=adapter, pw_supervisor=supervisor)
        res = orch.run_account_tick(db, account_id="acc_sale_1", page=_FakeRealGroupFeedPage())
        assert res["ok"] is True
        assert res["action"] == "GROUP_SCANNED"
        assert res["group_id"] == "grp_974987664661608"
        assert res["discovered_count"] == 1
        assert res["created_tasks"] == 0  # SHADOW mode never sends comments

        dp = (
            db.query(DiscoveredPost)
            .filter(DiscoveredPost.fb_post_id == "post_974987664661608_1")
            .one()
        )
        assert dp.status == DiscoveredPostStatus.SHADOW_LOGGED.value
        assert dp.rendered_comment_text is not None
        assert "1431" in (dp.recommended_skus_json or "")
        assert "Quế Anh" not in dp.rendered_comment_text
        assert "HY0HH94" not in dp.rendered_comment_text
        assert "20,05" not in dp.rendered_comment_text


def test_integer_million_price_and_supervisor_command_queue_and_scan_now(
    isolated_client, monkeypatch
) -> None:
    import threading

    from app.ai.client import StatelessAIOrchestrator
    from app.content.guardrail import seed_default_templates
    from app.supervisor import LOGIN_STATE_LOGGED_IN, ManagedBrowserSession
    from app.transport.playwright_facebook import extract_post_from_dom_card

    # 1. Integer millions < 500 + zero-width character cleaning
    rows = parse_google_sheets_values_payload(
        {
            "values": [
                ["Ngày nhập", "ID", "Tên", "Phân loại", "Trạng thái", "Giá nhập"],
                ["2026-10-01", "2193", "Legion 5\u200b Pro 2025", "Legion\u200b 5 Pro", "Sẵn hàng", "43"],
                ["2026-10-01", "1972", "Dell Latitude 7320", "Dell", "Sẵn hàng", 8],
            ]
        },
        import_price_markup_vnd=4_000_000,
    )
    snap = parse_catalog_rows(rows)
    assert snap.items_by_sku["2193"].model_name == "Legion 5 Pro 2025"
    assert snap.items_by_sku["2193"].specs_summary == "Legion 5 Pro"
    assert snap.items_by_sku["2193"].price_vnd == 47_000_000
    assert snap.items_by_sku["1972"].price_vnd == 12_000_000

    # 2. multi_permalinks URL extraction for real Comet Facebook groups
    dom_p = extract_post_from_dom_card(
        {
            "permalink_href": "https://www.facebook.com/groups/974987664661608/?multi_permalinks=1122334455667788",
            "author_href": "https://www.facebook.com/user/10001234567890",
            "author_name": "Tuấn Anh",
            "text": "Tìm laptop gaming 20tr",
        }
    )
    assert dom_p.fb_post_id == "1122334455667788"

    # 3. Markdown code-fence JSON stripping in 9Router selector
    client, SessionFactory = isolated_client
    client.get("/")
    with SessionFactory() as db:
        seed_default_templates(db)
        fenced_json = (
            "```json\n"
            '{"intent":"BUY_LAPTOP","lead_score":88,"recommended_skus":["CL-DL-5420-01"],'
            '"intro_template_id":"s1_intro_budget_match","outro_template_id":"s1_outro_battery_untested",'
            '"customer_budget_vnd":11000000,"need_handoff":false,"handoff_reason":null}\n'
            "```"
        )

        def _rt_handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "resp_fence_1",
                    "choices": [{"message": {"role": "assistant", "content": fenced_json}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                },
            )

        orch = StatelessAIOrchestrator(
            mode="direct_9router",
            http_transport=httpx.MockTransport(_rt_handler),
        )
        ok_ai, parsed_ai, _ = orch.execute_stateless_workflow(
            db,
            account_id="acc_sale_1",
            entity_id="post_fence_test",
            task_type="comment",
            persona_id="sale_1",
            customer_text="Tìm Dell 11 triệu",
            catalog_adapter=CatalogAdapter(),
        )
        assert ok_ai is True
        assert parsed_ai is not None and parsed_ai["lead_score"] == 88

    # 4. PlaywrightSupervisor cross-thread command queue & /api/leads/scan-now endpoint
    stop_ev = threading.Event()
    fake_page_obj = object()
    ms = ManagedBrowserSession(
        account_id="acc_sale_1",
        stop_event=stop_ev,
        running=True,
        login_state=LOGIN_STATE_LOGGED_IN,
    )

    def _pump() -> None:
        while not stop_ev.is_set():
            try:
                cmd = ms.command_queue.get(timeout=0.05)
            except Exception:
                continue
            cmd.result = cmd.fn("fake_ctx", fake_page_obj)
            cmd.done_event.set()

    pump_t = threading.Thread(target=_pump, daemon=True)
    pump_t.start()
    with supervisor._sessions_lock:
        supervisor._managed_sessions["acc_sale_1"] = ms
    try:
        assert supervisor.has_live_managed_session("acc_sale_1") is True
        cmd_ok, cmd_res = supervisor.run_on_account_page(
            "acc_sale_1",
            lambda _ctx, pg: pg is fake_page_obj,
            timeout=2.0,
        )
        assert cmd_ok is True
        assert cmd_res is True

        r_leads = client.get("/leads")
        assert r_leads.status_code == 200
        assert "/api/leads/scan-now" in r_leads.text
        csrf = _extract_csrf(r_leads.text)

        r_scan_json = client.post(
            "/api/leads/scan-now",
            headers={"Accept": "application/json"},
            data={"csrf_token": csrf},
        )
        assert r_scan_json.status_code == 200
        assert r_scan_json.json()["summary"]["action"] == "CYCLE_COMPLETED"

        with SessionFactory() as db:
            set_stop_all(db, True, actor="test")
        r_scan_stopped = client.post(
            "/api/leads/scan-now",
            headers={"Accept": "application/json"},
            data={"csrf_token": csrf},
        )
        assert r_scan_stopped.status_code == 200
        assert r_scan_stopped.json()["action"] == "STOP_ALL_ACTIVE"
    finally:
        stop_ev.set()
        pump_t.join(timeout=1.0)
        with supervisor._sessions_lock:
            supervisor._managed_sessions.pop("acc_sale_1", None)


def test_lock_release_stale_recovery_age_filter_and_fanpage_comments(isolated_client) -> None:
    from datetime import timedelta

    from app.core.engine import clear_stale_idle_account_locks
    from app.core.models import AccountLock, FacebookGroup
    from app.transport import FacebookGroupPipeline

    client, SessionFactory = isolated_client
    client.get("/")

    with SessionFactory() as db:
        set_stop_all(db, False, actor="test")
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.status = AccountStatus.ACTIVE.value
        acc.stop_flag = False
        acc.group_mode = GroupMode.SHADOW.value
        db.commit()

        # 1. Expired idle lock gets cleared cleanly at startup while SENDING-protected lock is preserved
        now = utcnow()
        lk = AccountLock(
            account_id="acc_sale_1",
            lock_owner="pw_worker_acc_sale_1",
            lock_generation=1,
            lock_until=now - timedelta(seconds=60),
            updated_at=now,
        )
        db.add(lk)
        db.commit()

        cleared = clear_stale_idle_account_locks(db, actor="test_startup")
        assert cleared == 1
        db.refresh(lk)
        assert lk.lock_owner is None

        # Back-to-back ticks release AccountLock cleanly (no SKIPPED_LOCK_BUSY deadlock!)
        orch = AccountWorkerOrchestrator(pw_supervisor=supervisor)
        tick1 = orch.run_account_tick(db, account_id="acc_sale_1")
        tick2 = orch.run_account_tick(db, account_id="acc_sale_1")
        assert tick1["action"] == "IDLE_NO_TASKS"
        assert tick2["action"] == "IDLE_NO_TASKS"

        # 2. Age filter (1.5h) skips older posts cleanly with SKIP:OLD_POST & competitor spam tags
        pipeline = FacebookGroupPipeline(catalog_adapter=CatalogAdapter())
        old_dp, _ = pipeline.process_scanned_post(
            db,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id="post_old_5h",
            author_id="1000111",
            author_name="Cũ",
            content_text="Mình cần tìm laptop Dell 10tr",
            post_age_hours=5.0,
            max_post_age_hours=1.5,
        )
        assert old_dp.status == DiscoveredPostStatus.SKIPPED.value
        assert old_dp.intent == "SKIP:OLD_POST"

        spam_dp, _ = pipeline.process_scanned_post(
            db,
            group_id="grp_sv",
            account_id="acc_sale_1",
            fb_post_id="post_spam_1",
            author_id="1000222",
            author_name="Shop Đối Thủ",
            content_text="Em sẵn kho xả lỗ 100 chiếc laptop gaming giá sỉ",
            post_age_hours=0.3,
            max_post_age_hours=1.5,
        )
        assert spam_dp.status == DiscoveredPostStatus.SKIPPED.value
        assert spam_dp.intent == "SKIP:COMPETITOR_OR_SPAM"

        # 3. MetaPagesPublisher scan_page_comments & reply_to_page_comment via httpx.MockTransport
        def fb_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/page_999/posts"):
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "page_999_1",
                                "permalink_url": "https://facebook.com/page_999/posts/1",
                                "comments": {
                                    "data": [
                                        {
                                            "id": "cmt_self",
                                            "from": {"id": "page_999", "name": "CitiLap"},
                                            "message": "Comment của chính shop",
                                        },
                                        {
                                            "id": "cmt_buyer_1",
                                            "from": {"id": "cust_888", "name": "Ngọc Hân"},
                                            "message": "Cần tư vấn laptop tầm 10tr học kế toán có phím số",
                                            "created_time": utcnow().isoformat(),
                                        },
                                    ]
                                },
                            }
                        ]
                    },
                )
            if request.method == "POST" and request.url.path.endswith("/cmt_buyer_1/comments"):
                return httpx.Response(200, json={"id": "cmt_reply_999"})
            return httpx.Response(404, json={})

        mock_http = httpx.Client(transport=httpx.MockTransport(fb_handler))
        pub = MetaPagesPublisher(page_id="page_999", access_token="EAAG_test_tok")
        scan_fp = pub.scan_page_comments(
            db,
            account_id="acc_fanpage_main",
            catalog_adapter=CatalogAdapter(),
            http_client=mock_http,
        )
        assert scan_fp["ok"] is True
        assert scan_fp["posts_checked"] == 1
        assert scan_fp["comments_discovered"] == 1
        cmt_dp = (
            db.query(DiscoveredPost)
            .filter(DiscoveredPost.fb_post_id == "page_cmt_cmt_buyer_1")
            .one()
        )
        assert cmt_dp.status == DiscoveredPostStatus.SHADOW_LOGGED.value
        assert cmt_dp.intent == "BUY_LAPTOP"
        assert db.get(FacebookGroup, "grp_fanpage_comments") is not None

        rep_ok, rep_id = pub.reply_to_page_comment(
            comment_id="cmt_buyer_1",
            message_text="Dạ em gửi anh chị mẫu Dell phù hợp ạ",
            http_client=mock_http,
        )
        assert rep_ok is True
        assert rep_id == "cmt_reply_999"

    # 4. New UI routes render cleanly
    r_pub = client.get("/publish")
    assert r_pub.status_code == 200
    assert "/api/publish/dispatch-now" in r_pub.text

    r_acc = client.get("/accounts")
    assert r_acc.status_code == 200
    assert "/api/fanpage/scan-comments" in r_acc.text


def test_multigroup_round_robin_bulk_import_add_sale_and_realtime_live_feed(
    isolated_client,
) -> None:
    """Verify multi-sale creation, multi-group bulk import + Round-Robin scan, and real-time live-feed API/UI."""
    client, SessionFactory = isolated_client
    csrf = _extract_csrf(client.get("/accounts").text)

    # 1. Add a brand-new Facebook Sale account (beyond the initial 5)
    r_add = client.post(
        "/api/accounts/add",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "name": "Sale 6 — Minh Gaming",
            "persona_id": "sale_4",
            "chatwoot_inbox_id": "606",
            "group_mode": "SHADOW",
            "messenger_mode": "AI_DRAFT",
            "max_comments_per_hour": "4",
            "max_comments_per_day": "10",
        },
    )
    assert r_add.status_code == 200
    add_data = r_add.json()
    assert add_data["ok"] is True
    assert add_data["account_id"] == "acc_sale_6"
    assert add_data["chatwoot_inbox_id"] == 606

    # Duplicate Chatwoot inbox ID rejected cleanly with 409
    r_dup = client.post(
        "/api/accounts/add",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "name": "Sale 7 — Trùng Inbox",
            "persona_id": "sale_1",
            "chatwoot_inbox_id": "606",
        },
    )
    assert r_dup.status_code == 409

    # 2. Bulk import multiple Facebook Groups with AUTO_DISTRIBUTE + duplicate skip
    r_bulk = client.post(
        "/api/groups/bulk-add",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "groups_text": (
                "Chợ Laptop Gaming SG | https://www.facebook.com/groups/111222333\n"
                "https://www.facebook.com/groups/444555666\n"
                "777888999\n"
                "https://www.facebook.com/groups/111222333\n"
            ),
            "assigned_account_id": "AUTO_DISTRIBUTE",
            "allow_comment": "true",
            "allow_post": "true",
        },
    )
    assert r_bulk.status_code == 200
    bulk_data = r_bulk.json()
    assert bulk_data["ok"] is True
    assert bulk_data["added_count"] == 3
    assert bulk_data["skipped_duplicates"] == 1

    # Verify delete group works cleanly
    del_id = bulk_data["added_ids"][-1]
    r_del = client.post(
        f"/api/groups/{del_id}/delete",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf},
    )
    assert r_del.status_code == 200
    assert r_del.json()["deleted_group_id"] == del_id

    # 3. Verify AccountWorkerOrchestrator rotates Round-Robin across 3 groups assigned to acc_sale_6
    from app.core.models import FacebookGroup

    with SessionFactory() as db:
        for idx, fid in enumerate(("rr_101", "rr_102", "rr_103"), start=1):
            db.add(
                FacebookGroup(
                    id=f"grp_rr_{idx}",
                    fb_group_id=fid,
                    name=f"Nhóm RR {idx}",
                    assigned_account_id="acc_sale_6",
                    allow_comment=True,
                    allow_post=True,
                    created_at=utcnow(),
                )
            )
        db.commit()

        orch = AccountWorkerOrchestrator(catalog_adapter=CatalogAdapter())
        visited_groups: list[str] = []
        for _ in range(4):
            fake_page = _FakeGroupPage()
            res = orch.run_account_tick(
                db,
                account_id="acc_sale_6",
                page=fake_page,
                max_post_age_hours=1.5,
            )
            assert res["ok"] is True
            assert res["action"] == "GROUP_SCANNED"
            visited_groups.append(str(res["group_id"]))
            assert res.get("group_name")
        assert visited_groups == ["grp_rr_1", "grp_rr_2", "grp_rr_3", "grp_rr_1"]

    # 4. Verify Real-Time Background Worker live-feed API & UI pages
    r_toggle = client.post(
        "/api/system/worker/toggle",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "action": "tick",
            "interval_seconds": "30",
            "max_post_age_hours": "1.5",
        },
    )
    assert r_toggle.status_code == 200
    assert r_toggle.json()["ok"] is True

    r_feed = client.get("/api/worker/live-feed", headers={"Accept": "application/json"})
    assert r_feed.status_code == 200
    feed = r_feed.json()
    assert feed["ok"] is True
    assert "worker" in feed
    assert "recent_events" in feed["worker"]
    assert "next_tick_in_seconds" in feed["worker"]
    assert feed["active_groups_count"] >= 2

    # 5. Verify expanded UI templates render cleanly without hardcoded 5-sale limits
    r_leads = client.get("/leads")
    assert r_leads.status_code == 200
    assert 'id="realtime-scanner-root"' in r_leads.text
    assert "/api/system/worker/toggle" in r_leads.text

    r_groups_tab = client.get("/leads?tab=groups")
    assert r_groups_tab.status_code == 200
    assert "/api/groups/bulk-add" in r_groups_tab.text
    assert "AUTO_DISTRIBUTE" in r_groups_tab.text

    r_acc = client.get("/accounts")
    assert r_acc.status_code == 200
    assert 'id="add-sale-dialog"' in r_acc.text
    assert 'id="account-search-input"' in r_acc.text
    assert "Sale 6" in r_acc.text

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "/6 nick đã đăng nhập" in r_home.text


def test_desktop_studio_auto_login_and_port_finder(isolated_client) -> None:
    """Verify native Windows desktop app /desktop-launch is fail-closed and issues session cookie."""
    from app.api.routes_ui import set_desktop_launch_token
    from app.desktop import bind_desktop_socket

    client, _SessionFactory = isolated_client

    # 1. Fail-closed when no desktop launch token is registered
    set_desktop_launch_token(None)
    r_no_tok = client.get("/desktop-launch", follow_redirects=False)
    assert r_no_tok.status_code == 403

    # 2. Wrong token rejected
    set_desktop_launch_token("secret_desktop_tok_123")
    r_bad_tok = client.get("/desktop-launch?token=wrong", follow_redirects=False)
    assert r_bad_tok.status_code == 403

    # 3. Valid token issues session cookie and redirects to /
    from app.api.auth import SESSION_COOKIE_NAME

    url = "/desktop-launch?token=secret_desktop_tok_123"
    assert client.get(url, follow_redirects=False).status_code == 403
    local = TestClient(api_mod.app, client=("127.0.0.1", 12345))
    assert local.get("/desktop-launch?token=á", follow_redirects=False).status_code == 403
    r_ok = local.get(url, follow_redirects=False)
    assert local.get(url, follow_redirects=False).status_code == 403
    assert r_ok.headers["referrer-policy"] == "no-referrer"
    assert r_ok.status_code == 303
    assert r_ok.headers["location"] == "/"
    assert f"{SESSION_COOKIE_NAME}=" in (r_ok.headers.get("set-cookie") or "")
    set_desktop_launch_token(None)

    # 4. Port finder returns a valid localhost TCP port
    with bind_desktop_socket(0) as occupied:
        occupied.listen()
        port = occupied.getsockname()[1]
        with bind_desktop_socket(port) as fallback:
            assert fallback.getsockname()[0] == "127.0.0.1"
            assert fallback.getsockname()[1] != port


def test_unified_settings_page_and_one_click_auto_comment_mode(
    isolated_client, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify unified /settings page, safe .env save, and 1-click Auto-Scan + Auto-Comment toggle."""
    import app.config as cfg_mod
    from app.core.worker import worker_manager

    client, SessionFactory = isolated_client
    csrf = _extract_csrf(client.get("/settings").text)

    # 1. Unified Settings page renders cleanly
    r_set = client.get("/settings")
    assert r_set.status_code == 200
    assert "/api/settings/save" in r_set.text
    assert "Google Sheets" in r_set.text
    assert "9Router" in r_set.text

    # 2. Save settings into isolated temp .env (never touching workspace .env)
    monkeypatch.setattr(cfg_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(settings, "ninerouter_api_key", "existing_secret_key")
    monkeypatch.setattr(settings, "default_max_comments_per_hour", 3)
    monkeypatch.setattr(settings, "default_max_comments_per_day", 8)
    r_save = client.post(
        "/api/settings/save",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "catalog_source_mode": "csv",
            "google_sheets_spreadsheet_id": "sheet_test_123",
            "google_sheets_range": "Kho!A1:N100",
            "catalog_import_price_markup_vnd": "4000000",
            "ai_provider_mode": "heuristic_fallback",
            "ninerouter_base_url": "http://127.0.0.1:20128/v1",
            "ninerouter_api_key": "",  # Blank -> preserves existing secret!
            "ninerouter_classify_model": "citilap-pool",
            "ninerouter_select_model": "citilap-pool",
            "ninerouter_fallback_model": "cx/gpt-5.6-sol",
            "chatwoot_base_url": "http://127.0.0.1:3000",
            "chatwoot_account_id": "1",
            "default_max_comments_per_hour": "150",
            "default_max_comments_per_day": "500",
            "default_min_action_gap_seconds": "120",
            "author_cooldown_days": "3",
        },
    )
    assert r_save.status_code == 200
    assert r_save.json()["ok"] is True
    assert settings.ninerouter_api_key == "existing_secret_key"
    written_env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "DEFAULT_MAX_COMMENTS_PER_HOUR=150" in written_env
    assert "DEFAULT_MAX_COMMENTS_PER_DAY=500" in written_env
    defaults = client.get("/accounts").text
    assert 'name="max_comments_per_hour" value="150" min="1" max="150"' in defaults
    assert 'name="max_comments_per_day" value="500" min="1" max="500"' in defaults
    assert "GOOGLE_SHEETS_SPREADSHEET_ID=sheet_test_123" in written_env
    assert "CATALOG_IMPORT_PRICE_MARKUP_VND=4000000" in written_env

    # 3. 1-click Auto-Scan & Auto-Comment switch on /leads
    r_auto = client.post(
        "/api/leads/set-auto-mode",
        headers={"Accept": "application/json"},
        data={
            "csrf_token": csrf,
            "mode": "AI_AUTO",
            "start_realtime": "false",
            "interval_seconds": "30",
            "max_post_age_hours": "1.5",
        },
    )
    assert r_auto.status_code == 200
    assert r_auto.json()["mode"] == "AI_AUTO"
    assert r_auto.json()["accounts_updated"] >= 1
    with SessionFactory() as db:
        acc1 = db.get(Account, "acc_sale_1")
        assert acc1 is not None
        assert acc1.group_mode == GroupMode.AI_AUTO.value

    r_leads = client.get("/leads")
    assert r_leads.status_code == 200
    assert "/api/leads/set-auto-mode" in r_leads.text
    assert "ĐANG TỰ ĐỘNG BÌNH LUẬN" in r_leads.text
    worker_manager.stop()


def test_urgent_specific_model_buyer_post_passes_hard_filter_and_ranks_model(
    db_session: Session,
) -> None:
    """Real-world regression: 'HN em cần gấp 1 chiếc R9000P 2024 màu trắng, lấy ngay trong hôm nay ạ,' must be ELIGIBLE."""
    from app.ai.client import _rank_catalog_for_customer_text, evaluate_hard_eligibility_filter
    from app.catalog.adapter import CatalogItem
    from app.core.models import FacebookGroup

    grp = db_session.get(FacebookGroup, "grp_sv")
    assert grp is not None
    post_text = "HN em cần gấp 1 chiếc R9000P 2024 màu trắng, lấy ngay trong hôm nay ạ,"
    dec = evaluate_hard_eligibility_filter(
        db_session,
        group=grp,
        fb_post_id="p_r9000p_urgent_1",
        content_text=post_text,
        post_age_hours=0.5,
    )
    assert dec.eligible is True
    assert dec.status == "ELIGIBLE"

    items = [
        CatalogItem(sku="SKU-1", model_name="Dell Latitude 5420", specs_summary="i5 16GB", price_vnd=9_500_000, status="CON_HANG"),
        CatalogItem(sku="SKU-2", model_name="Legion 5 Pro 2024 R9000P", specs_summary="R9-7945HX RTX 4060", price_vnd=30_500_000, status="CON_HANG"),
    ]
    ranked = _rank_catalog_for_customer_text(post_text, items)
    assert ranked[0].sku == "SKU-2"


def test_ai_batch_classification_bypasses_keywords_for_post_list(
    db_session: Session, catalog_fixture: CatalogAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ai_provider_mode='direct_9router', AI evaluates the entire batch list without keyword gating."""
    from app.ai.client import StatelessAIOrchestrator
    from app.transport import FacebookGroupPipeline

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    calls_made: list[dict] = []

    def mock_9router(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls_made.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "results": [
                                        {
                                            "id": "batch_p1",
                                            "is_buyer": True,
                                            "intent": "BUY_LAPTOP",
                                            "lead_score": 92,
                                            "reason": "Khách hỏi R9000P màu trắng",
                                        },
                                        {
                                            "id": "batch_p2",
                                            "is_buyer": False,
                                            "intent": "SELL_OR_COMPETITOR",
                                            "lead_score": 10,
                                            "reason": "Cá nhân đăng bán lại máy cũ",
                                        },
                                    ]
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 60},
            },
        )

    orch = StatelessAIOrchestrator()
    mock_http = httpx.Client(transport=httpx.MockTransport(mock_9router))
    batch_res = orch.classify_posts_batch_with_ai(
        db_session,
        account_id="acc_sale_1",
        posts=[
            {"id": "batch_p1", "text": "R9000P 2024 màu trắng ship hỏa tốc không shop"},
            {"id": "batch_p2", "text": "Dư dùng nhượng lại máy cũ"},
        ],
        http_client=mock_http,
    )
    assert len(calls_made) == 1
    assert batch_res["batch_p1"]["is_buyer"] is True
    assert batch_res["batch_p2"]["is_buyer"] is False

    # Pipeline skips batch_p2 with AI's exact Vietnamese reason (no keyword filter needed)
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_fixture, ai_orchestrator=orch)
    dp_skip, task_skip = pipeline.process_scanned_post(
        db_session,
        group_id="grp_sv",
        account_id="acc_sale_1",
        fb_post_id="batch_p2",
        author_id="fb_seller_2",
        author_name="Người bán",
        content_text="Dư dùng nhượng lại máy cũ",
        ai_batch_decision=batch_res["batch_p2"],
    )
    assert task_skip is None
    assert dp_skip.status == DiscoveredPostStatus.SKIPPED.value
    assert dp_skip.intent == "SKIP:AI:Cá nhân đăng bán lại máy cũ"


def test_leads_command_center_filters_reassign_bulk_actions_and_rebalance(
    isolated_client,
) -> None:
    """Verify all 6 /leads upgrades: multi-filters, Sale lanes, reassign, bulk actions, and group rebalance."""
    client, SessionFactory = isolated_client
    csrf = _extract_csrf(client.get("/leads").text)

    with SessionFactory() as db:
        db.add(
            DiscoveredPost(
                id="dp_cc_1",
                fb_post_id="fb_cc_1",
                group_id="grp_sv",
                author_id="u_cc_1",
                author_name="Khách Thinkbook",
                content_text="HCM cần mua gấp Thinkbook 14 G8+ tầm 20tr",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id="acc_sale_1",
                intent="BUY_LAPTOP",
                lead_score=94,
                recommended_skus_json=json.dumps(["CL-DL-3520-01"]),
                rendered_comment_text="Chào bạn, bên mình sẵn máy tầm giá 20tr ạ.",
                created_at=utcnow(),
            )
        )
        db.commit()

    # 1. Multi-dimensional search + score filter
    r_filt = client.get("/leads?tab=leads&q=Thinkbook&min_score=80&account_id=acc_sale_1")
    assert r_filt.status_code == 200
    assert "Khách Thinkbook" in r_filt.text
    assert 'id="leads-filter-form"' in r_filt.text
    assert 'class="sale-lanes-grid"' in r_filt.text

    # 2. Inline reassign post to acc_sale_2
    r_re = client.post(
        "/api/discovered-posts/dp_cc_1/reassign",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf, "assigned_account_id": "acc_sale_2"},
    )
    assert r_re.status_code == 200
    assert r_re.json()["assigned_account_id"] == "acc_sale_2"

    # 3. Bulk approve then bulk skip
    r_bulk_ok = client.post(
        "/api/discovered-posts/bulk-action",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf, "action": "approve", "post_ids_csv": "dp_cc_1"},
    )
    assert r_bulk_ok.status_code == 200
    assert r_bulk_ok.json()["affected"] == 1

    r_bulk_skip = client.post(
        "/api/discovered-posts/bulk-action",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf, "action": "skip", "post_ids_csv": "dp_cc_1"},
    )
    assert r_bulk_skip.status_code == 200
    assert r_bulk_skip.json()["affected"] == 1

    # 4. Group rebalance across active Sales
    r_reb = client.post(
        "/api/groups/rebalance",
        headers={"Accept": "application/json"},
        data={"csrf_token": csrf},
    )
    assert r_reb.status_code == 200
    assert r_reb.json()["ok"] is True
