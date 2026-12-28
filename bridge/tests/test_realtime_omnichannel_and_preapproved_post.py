from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.api.routes_ops as ops_mod
import app.api.routes_ui as ui_mod
import app.api.state as state_mod
import app.db as db_mod
from app.core import realtime_bus as bus
from app.catalog.adapter import CatalogAdapter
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
    ChannelType,
    Conversation,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    PublishPlanStatus,
    SenderOrigin,
    TaskType,
    utcnow,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.core.worker import AccountWorkerOrchestrator
from app.transport import MetaPagesPublisher
from app.transport.playwright_facebook import GroupPlaywrightDriver


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None, "Missing csrf_token in rendered HTML"
    return m.group(1)


@pytest.fixture()
def rt_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_fixture: CatalogAdapter):
    db_file = tmp_path / "rt_omnichannel.db"
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")

    def _override_get_db():
        with TestingSession() as s:
            yield s

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(settings, "admin_api_token", "test_rt_secret_token")
    monkeypatch.setattr(state_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ops_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ui_mod, "catalog_adapter", catalog_fixture)
    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db

    try:
        with TestClient(api_mod.app) as client:
            r_login = client.post(
                "/login",
                data={"username": settings.admin_username, "password": "test_rt_secret_token", "next": "/"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            yield client, TestingSession, catalog_fixture
    finally:
        api_mod.app.dependency_overrides.pop(api_mod.get_db, None)
        engine.dispose()


def test_preapproved_group_post_flips_immediately_to_approved_not_pending(rt_env) -> None:
    _client, SessionFactory, cat = rt_env
    sellable = cat.get_sellable_items(limit=1)
    assert sellable
    sku = sellable[0].sku

    with SessionFactory() as db:
        state_mod.seed_initial_demo_data(db)
        set_stop_all(db, enabled=False, actor="test")
        acc = db.get(Account, "acc_sale_1")
        assert acc is not None
        acc.group_mode = GroupMode.AI_AUTO.value
        acc.status = AccountStatus.ACTIVE.value
        acc.min_action_gap_seconds = 0
        acc.stop_flag = False

        grp = db.get(FacebookGroup, "grp_sv")
        assert grp is not None
        grp.assigned_account_id = "acc_sale_1"
        grp.allow_post = True
        db.commit()

        publisher = MetaPagesPublisher()
        plan, task = publisher.create_publish_plan(
            db,
            account_id="acc_sale_1",
            target_type="GROUP",
            target_id="grp_sv",
            skus=[sku],
            catalog_adapter=cat,
        )
        lock = acquire_account_lock(db, account_id="acc_sale_1", worker_id="w_preapp")
        assert lock is not None
        leased = lease_next_task(
            db,
            account_id="acc_sale_1",
            worker_id="w_preapp",
            allowed_types=[TaskType.GROUP_POST.value],
        )
        assert leased is not None and leased.task_id == task.id

        class _FakeMouse:
            def wheel(self, _dx: int, _dy: int) -> None:
                return None

        class _FakeKeyboard:
            def insert_text(self, _text: str) -> None:
                return None

            def press(self, _key: str) -> None:
                return None

        class _FakeElement:
            def __init__(self, on_click: Any = None, href: str | None = None, text: str = "") -> None:
                self._on_click = on_click
                self._href = href
                self._text = text

            def scroll_into_view_if_needed(self) -> None:
                return None

            def click(self) -> None:
                if callable(self._on_click):
                    self._on_click()

            def inner_text(self) -> str:
                return self._text

            def get_attribute(self, name: str) -> str | None:
                return self._href if name == "href" else None

            def query_selector(self, sel: str) -> Any:
                if "/posts/" in sel and self._href:
                    return _FakeElement(href=self._href)
                return None

        class _PreApprovedGroupPage:
            """Left sidebar has 'Bài viết đang chờ', while feed immediately renders the pre-approved post!"""

            def __init__(self, published_text: str) -> None:
                self.url = f"https://www.facebook.com/groups/{grp.fb_group_id}/"
                self.mouse = _FakeMouse()
                self.keyboard = _FakeKeyboard()
                self.dialog_open = False
                self.submitted = False
                self._published_text = published_text
                self.trigger_btn = _FakeElement(on_click=lambda: setattr(self, "dialog_open", True))
                self.dialog_box = _FakeElement()
                self.submit_btn = _FakeElement(
                    on_click=lambda: (setattr(self, "submitted", True), setattr(self, "dialog_open", False))
                )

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
                if sel == "div[role='feed']" and self.submitted:
                    return _FakeElement(
                        href=f"https://www.facebook.com/groups/{grp.fb_group_id}/posts/11223344556677/",
                        text=f"Bài mới trên tường nhóm: {self._published_text}",
                    )
                return None

            def inner_text(self, _sel: str) -> str:
                if not self.submitted:
                    return "Chợ Laptop Gaming Sài Gòn"
                return f"Menu trái: Bài viết đang chờ | Feed: {self._published_text}"

        page = _PreApprovedGroupPage(plan.rendered_text)
        driver = GroupPlaywrightDriver()
        ok, ext_id = driver.execute_group_post_task(
            db,
            task_id=task.id,
            worker_id="w_preapp",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock.lock_generation,
            page=page,
            catalog_adapter=cat,
        )
        assert ok is True
        assert "11223344556677" in ext_id
        db.refresh(plan)
        assert plan.status == PublishPlanStatus.APPROVED.value

        # Also verify feed reconciliation flips PENDING_APPROVAL -> APPROVED on scan
        plan.status = PublishPlanStatus.PENDING_APPROVAL.value
        db.commit()
        approved_cnt = driver.reconcile_group_publish_plans_from_feed(
            db,
            group_id=grp.id,
            extracted_posts=[],
            feed_text=f"Tường nhóm: {plan.rendered_text}",
        )
        assert approved_cnt == 1
        db.refresh(plan)
        assert plan.status == PublishPlanStatus.APPROVED.value


def test_pancake_and_zalo_two_way_chatwoot_sync_and_echo_filter(rt_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _client, SessionFactory, cat = rt_env
    dispatched_pancake: list[tuple[str, str]] = []

    def _fake_pancake_reply(db: Any, *, conversation_id: str, message: str, **kwargs: Any) -> dict[str, Any]:
        dispatched_pancake.append((conversation_id, message))
        return {"ok": True, "message_id": "pk_m_99"}

    monkeypatch.setattr("app.connectors.pancake_chat.pancake_reply_conversation", _fake_pancake_reply)

    with SessionFactory() as db:
        state_mod.seed_initial_demo_data(db)
        set_stop_all(db, enabled=False, actor="test")
        pk_acc = Account(
            id="acc_pancake_1263399453516317",
            channel_type=ChannelType.FANPAGE.value,
            name="Pancake — CitiLap Ultrabook",
            status=AccountStatus.ACTIVE.value,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.AI_DRAFT.value,
            chatwoot_inbox_id=301,
            stop_flag=False,
            created_at=utcnow(),
        )
        db.merge(pk_acc)
        db.merge(
            ExternalConnection(
                id="conn_pk_1263399453516317",
                connector_type="pancake_chat",
                label="Pancake — CitiLap Ultrabook",
                account_id=pk_acc.id,
                external_id="1263399453516317",
                perm_level="full",
                enabled=True,
                status="CONNECTED",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.commit()

        # 1. Mirrored message from Bridge (`br:sync:...`) MUST be ignored as echo
        echo_res = handle_chatwoot_message_webhook(
            db,
            inbox_type=InboxType.PANCAKE_API_CHANNEL.value,
            account_id=pk_acc.id,
            external_thread_id="pancake:1263399453516317:1263399453516317_cust99",
            external_msg_id="cw_echo_1",
            message_type="incoming",
            private=False,
            source_id="br:sync:msg_pk_123",
            content_text="Em cần tìm ThinkPad tầm 12tr",
            chatwoot_conversation_id=777,
        )
        assert echo_res.action == "IGNORED_ECHO"

        # 2. Human Sale replies in Chatwoot -> queues MESSENGER_SEND and locks HUMAN_ACTIVE
        hum_res = handle_chatwoot_message_webhook(
            db,
            inbox_type=InboxType.PANCAKE_API_CHANNEL.value,
            account_id=pk_acc.id,
            external_thread_id="pancake:1263399453516317:1263399453516317_cust99",
            external_msg_id="cw_hum_2",
            message_type="outgoing",
            private=False,
            source_id="cw:agent:99",
            content_text="Dạ CitiLap đang sẵn ThinkPad T14 Gen 2 pin tốt mời anh xem ạ!",
            chatwoot_conversation_id=777,
            customer_name="Anh Tuấn",
        )
        assert hum_res.action == "HUMAN_DISPATCH_QUEUED"
        assert hum_res.handoff_state == HandoffState.HUMAN_ACTIVE.value

        # 3. Worker executes the Pancake outbound task without needing Playwright Chrome
        orch = AccountWorkerOrchestrator(catalog_adapter=cat)
        tick_res = orch.run_account_tick(db, account_id=pk_acc.id)
        assert tick_res["ok"] is True
        assert tick_res["action"] == "EXECUTED_CONNECTOR_REPLY"
        assert dispatched_pancake == [
            ("1263399453516317_cust99", "Dạ CitiLap đang sẵn ThinkPad T14 Gen 2 pin tốt mời anh xem ạ!")
        ]


@pytest.fixture()
def offline_sse_stream(db_session, monkeypatch):
    from app.core.desk_collab import DeskPrincipal

    monkeypatch.setattr(ops_mod, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    owner = DeskPrincipal(user_id="fixture", username="fixture", display_name="Test",
                          role="OWNER", auth_kind="bearer_token", is_master_token=True)

    def open_stream(endpoint):
        if endpoint is ops_mod.inbox_sse_stream_endpoint:
            return endpoint(once=False, principal=owner, db=db_session).body_iterator
        return endpoint(once=False, _auth="fixture").body_iterator

    return open_stream


@pytest.mark.parametrize("tabs", [5, 20, 50])
async def test_idle_sse_does_not_occupy_executor(tabs, monkeypatch, offline_sse_stream):
    streams = [
        offline_sse_stream(endpoint)
        for _ in range(tabs)
        for endpoint in (ops_mod.inbox_sse_stream_endpoint, ops_mod.unified_realtime_sse_stream_endpoint)
    ]
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "run_in_executor", lambda *_: pytest.fail("SSE occupied executor"))
    for stream in streams:
        assert "connected" in await anext(stream)
    reads = [asyncio.create_task(anext(s)) for s in streams]
    await asyncio.sleep(0)
    producer = threading.Thread(target=bus.publish_inbox_event, kwargs={"conv_id": "fixture"})
    producer.start()
    producer.join(timeout=1)
    messages = await asyncio.wait_for(asyncio.gather(*reads), 2)
    assert all(json.loads(m.removeprefix("data: "))["conv_id"] == "fixture" for m in messages)
    for stream in streams:
        await stream.aclose()
    assert not bus._SUBSCRIBERS and not bus._REALTIME_SUBSCRIBERS


@pytest.mark.parametrize("endpoint,limit", [
    (ops_mod.inbox_sse_stream_endpoint, 64),
    (ops_mod.unified_realtime_sse_stream_endpoint, 128),
])
async def test_sse_overflow_resync_and_cancel(endpoint, limit, offline_sse_stream):
    stream = offline_sse_stream(endpoint)
    await anext(stream)
    for i in range(limit + 1):
        bus.publish_inbox_event(conv_id=str(i))
    assert "resync" in await anext(stream)
    bus.publish_inbox_event(conv_id="newest")
    assert "newest" in await anext(stream)
    waiting = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert not bus._SUBSCRIBERS and not bus._REALTIME_SUBSCRIBERS


def test_realtime_state_and_pancake_style_inbox_endpoints(rt_env) -> None:
    client, SessionFactory, _cat = rt_env
    with SessionFactory() as db:
        state_mod.seed_initial_demo_data(db)
        conv = Conversation(
            id="conv_pk_ui_test",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage_main",
            external_thread_id="thread_ui_01",
            customer_name="Chị Lan",
            handoff_state=HandoffState.AI_DRAFT.value,
            created_at=utcnow(),
        )
        db.merge(conv)
        db.merge(
            Message(
                id="msg_pk_ui_test_1",
                conversation_id=conv.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage_main",
                external_msg_id="ext_m_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop tư vấn giúp mình laptop văn phòng tầm 12 triệu pin trâu nhé",
                created_at=utcnow(),
            )
        )
        db.commit()

    r_inbox = client.get("/inbox")
    assert r_inbox.status_code == 200
    assert 'id="pancake-inbox-root"' in r_inbox.text
    assert "Chị Lan" in r_inbox.text
    csrf = _extract_csrf(r_inbox.text)

    r_rt = client.get("/api/realtime/state")
    assert r_rt.status_code == 200
    rt_json = r_rt.json()
    assert rt_json["ok"] is True
    assert "publish" in rt_json["signatures"]
    assert "inbox" in rt_json["signatures"]

    r_live = client.get("/api/inbox/live")
    assert r_live.status_code == 200
    assert any(c["id"] == "conv_pk_ui_test" for c in r_live.json()["conversations"])

    r_sug = client.post(
        "/api/chat/conv_pk_ui_test/ai-suggest",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_sug.status_code == 200
    sug_json = r_sug.json()
    assert sug_json["ok"] is True, f"Expected AI suggest ok, got: {sug_json}"
    assert len(sug_json["draft_text"]) > 10


def test_pancake_pro_slash_replies_media_folders_tags_notes_and_publish_preview(
    rt_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from PIL import Image
    import app.autosale.inbox_pro as inbox_pro_mod
    from app.ai.client import _rank_catalog_for_customer_text

    monkeypatch.setattr(inbox_pro_mod, "MEDIA_LIBRARY_DIR", (tmp_path / "media_lib").resolve())
    client, SessionFactory, cat = rt_env

    # 1. Precision catalog ranking prioritizes budget proximity + Vietnamese use-case
    sellable = cat.get_sellable_items(limit=50)
    ranked = _rank_catalog_for_customer_text("Cần tìm laptop kế toán tầm 10tr có phím số", sellable)
    assert len(ranked) == len(sellable)

    with SessionFactory() as db:
        state_mod.seed_initial_demo_data(db)
        conv = Conversation(
            id="conv_pro_test",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage_main",
            external_thread_id="thread_pro_01",
            customer_name="Anh Hoàng",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            created_at=utcnow(),
        )
        db.merge(conv)
        db.commit()

    csrf = _extract_csrf(client.get("/inbox").text)

    # 2. Slash '/' quick-replies + live '/kho' catalog search + Truth Guardrail blocking invented prices
    r_qr = client.get("/api/inbox/quick-replies?q=diachi")
    assert r_qr.status_code == 200
    qr_data = r_qr.json()
    assert qr_data["ok"] is True
    assert any(s["shortcut"] == "diachi" for s in qr_data["shortcuts"])

    r_kho = client.get("/api/inbox/quick-replies?q=kho")
    assert r_kho.status_code == 200
    assert len(r_kho.json()["catalog_items"]) >= 1

    # Attempt to save hardcoded price in shortcut -> blocked by Truth Guardrail!
    r_bad_qr = client.post(
        "/api/inbox/quick-replies",
        data={
            "csrf_token": csrf,
            "shortcut": "giasai",
            "title": "Báo giá tự gõ",
            "body_text": "Con này bên em bán giá 12.500.000đ nhé anh",
        },
        headers={"Accept": "application/json"},
    )
    assert r_bad_qr.status_code == 200
    assert r_bad_qr.json()["ok"] is False

    # Valid non-price shortcut -> saved cleanly
    r_good_qr = client.post(
        "/api/inbox/quick-replies",
        data={
            "csrf_token": csrf,
            "shortcut": "henshop",
            "title": "Hẹn qua shop",
            "body_text": "Mời {ten_khach} ghé showroom bên em trải nghiệm trực tiếp nhé ạ!",
        },
        headers={"Accept": "application/json"},
    )
    assert r_good_qr.status_code == 200
    assert r_good_qr.json()["ok"] is True

    # 3. Folder-based Image Library: create folder, upload real PNG, serve & attach to reply
    r_fld = client.post(
        "/api/media/folders",
        data={"csrf_token": csrf, "name": "Ảnh thật Legion", "color": "#fb7185"},
        headers={"Accept": "application/json"},
    )
    assert r_fld.status_code == 200
    fld_id = r_fld.json()["folder"]["id"]

    buf = io.BytesIO()
    Image.new("RGB", (320, 240), color=(20, 30, 40)).save(buf, format="PNG")
    r_up = client.post(
        "/api/media/upload",
        data={"csrf_token": csrf, "folder_id": fld_id, "sku": sellable[0].sku},
        files=[("files", ("legion_real.png", buf.getvalue(), "image/png"))],
        headers={"Accept": "application/json"},
    )
    assert r_up.status_code == 200
    up_json = r_up.json()
    assert up_json["ok"] is True
    asset_id = up_json["uploaded"][0]["id"]

    r_serve = client.get(f"/api/media/files/{asset_id}")
    assert r_serve.status_code == 200
    assert r_serve.headers["content-type"] == "image/png"

    # Send reply with attached image
    r_rep = client.post(
        "/api/chat/conv_pro_test/human-reply",
        data={"csrf_token": csrf, "reply_text": "Em gửi ảnh thật máy ạ", "media_asset_ids_csv": asset_id},
        headers={"Accept": "application/json"},
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["ok"] is True

    # 4. Colored Tags & Sticky Internal Notes
    r_tag = client.post(
        "/api/chat/conv_pro_test/tags/toggle",
        data={"csrf_token": csrf, "tag_key": "hen-qua-shop"},
        headers={"Accept": "application/json"},
    )
    assert r_tag.status_code == 200
    assert any(t["key"] == "hen-qua-shop" for t in r_tag.json()["tags"])

    r_note = client.post(
        "/api/chat/conv_pro_test/notes",
        data={"csrf_token": csrf, "note_text": "Khách hẹn 18h30 ghé xem máy"},
        headers={"Accept": "application/json"},
    )
    assert r_note.status_code == 200
    assert r_note.json()["notes"][0]["note_text"] == "Khách hẹn 18h30 ghé xem máy"

    # 5. Live Publish Post & Spec-Card Preview
    r_prev = client.post(
        "/api/publish-plans/preview",
        data={"csrf_token": csrf, "account_id": "acc_sale_1", "skus_csv": sellable[0].sku},
        headers={"Accept": "application/json"},
    )
    assert r_prev.status_code == 200
    prev_json = r_prev.json()
    assert prev_json["ok"] is True
    assert sellable[0].model_name in prev_json["rendered_text"]
    assert "/api/autosale/spec-card/" in prev_json["spec_card_url"]

