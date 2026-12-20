"""Tests for Completed Screen Features across Overview, Accounts, Leads, Inbox, Publish, Settings & System."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, mark_crashed_sending_tasks_uncertain
from app.core.models import (
    Account,
    AuditLog,
    Base,
    ChannelType,
    ContentTemplate,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    HandoffState,
    Message,
    OutboundDispatch,
    PublishPlan,
    PublishPlanStatus,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import make_engine
from app.notify import TelegramNotifier
from app.supervisor import supervisor


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def authed_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "screens_test.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")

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
    monkeypatch.setattr(settings, "admin_api_token", "screen_test_secret_123")
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login_resp = client.post(
                "/login",
                data={"username": "admin", "password": "screen_test_secret_123", "next": "/"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303
            yield client, TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_overview_leaderboard_and_accounts_crud(authed_client) -> None:
    client, SessionLocal = authed_client

    # Overview renders real Sale KPI Leaderboard
    ov = client.get("/")
    assert ov.status_code == 200
    assert "Bảng xếp hạng Hiệu suất từng nick Sale" in ov.text
    csrf = _extract_csrf(ov.text)

    # Accounts page renders groups count & reset/delete controls
    acc_page = client.get("/accounts")
    assert acc_page.status_code == 200
    assert "Group phụ trách:" in acc_page.text

    # Add a new Sale account, reset its quota, then delete it cleanly
    add_res = client.post(
        "/api/accounts/add",
        data={"csrf_token": csrf, "name": "Sale Test 99", "persona_id": "sale_2"},
        headers={"Accept": "application/json"},
    )
    assert add_res.status_code == 200
    new_acc_id = add_res.json()["account_id"]

    with SessionLocal() as s:
        acc = s.get(Account, new_acc_id)
        assert acc is not None
        acc.comments_sent_today = 5
        s.commit()

    rst = client.post(
        f"/api/accounts/{new_acc_id}/reset-quota",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert rst.status_code == 200 and rst.json()["ok"] is True
    with SessionLocal() as s:
        assert s.get(Account, new_acc_id).comments_sent_today == 0

    # Block deletion while SENDING task exists
    with SessionLocal() as s:
        s.add(
            Task(
                id="tsk_sending_block",
                account_id=new_acc_id,
                origin=TaskOrigin.AI.value,
                type=TaskType.GROUP_COMMENT.value,
                idempotency_key="idem_sending_block",
                status=TaskStatus.SENDING.value,
            )
        )
        s.commit()

    del_blocked = client.post(
        f"/api/accounts/{new_acc_id}/delete",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert del_blocked.status_code == 409

    # Complete task and delete cleanly
    with SessionLocal() as s:
        t = s.get(Task, "tsk_sending_block")
        t.status = TaskStatus.SUCCEEDED.value
        s.commit()

    del_ok = client.post(
        f"/api/accounts/{new_acc_id}/delete",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert del_ok.status_code == 200 and del_ok.json()["deleted_account_id"] == new_acc_id


def test_leads_phone_filter_csv_export_regenerate_and_bulk_reassign(authed_client) -> None:
    client, SessionLocal = authed_client
    csrf = _extract_csrf(client.get("/leads").text)

    with SessionLocal() as s:
        grp = s.query(FacebookGroup).first()
        assert grp is not None
        s.add(
            DiscoveredPost(
                id="dp_phone_1",
                fb_post_id="fb_p_phone_1",
                group_id=grp.id,
                author_id="fb_u_phone_1",
                author_name="Minh Kế Toán",
                content_text="Cần tìm laptop tầm 10tr học kế toán có phím số, liên hệ 0912345678",
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id="acc_sale_1",
                intent="BUY_LAPTOP",
                lead_score=85,
                created_at=utcnow(),
            )
        )
        s.add(
            DiscoveredPost(
                id="dp_nophone_2",
                fb_post_id="fb_p_nophone_2",
                group_id=grp.id,
                author_id="fb_u_nophone_2",
                author_name="Lan Sinh Viên",
                content_text="Tìm máy văn phòng tầm 9 triệu",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id="acc_sale_1",
                intent="BUY_LAPTOP",
                lead_score=72,
                created_at=utcnow(),
            )
        )
        s.commit()

    # has_phone=1 filters only phone leads
    r_phone = client.get("/leads?has_phone=1")
    assert r_phone.status_code == 200
    assert "0912345678" in r_phone.text
    assert "Lan Sinh Viên" not in r_phone.text

    # Export CSV with has_phone=1
    csv_res = client.get("/api/leads/export-csv?has_phone=1")
    assert csv_res.status_code == 200
    assert "text/csv" in csv_res.headers["content-type"]
    assert "0912345678" in csv_res.text
    assert "Lan Sinh Viên" not in csv_res.text

    # Regenerate AI comment on SKIPPED post
    regen = client.post(
        "/api/discovered-posts/dp_phone_1/regenerate",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert regen.status_code == 200
    assert regen.json()["ok"] is True
    assert regen.json()["status"] == DiscoveredPostStatus.SHADOW_LOGGED.value

    # Bulk reassign to acc_sale_2
    bulk_re = client.post(
        "/api/discovered-posts/bulk-action",
        data={
            "csrf_token": csrf,
            "action": "reassign",
            "post_ids_csv": "dp_phone_1,dp_nophone_2",
            "target_account_id": "acc_sale_2",
        },
        headers={"Accept": "application/json"},
    )
    assert bulk_re.status_code == 200
    assert bulk_re.json()["affected"] == 2
    with SessionLocal() as s:
        assert s.get(DiscoveredPost, "dp_phone_1").assigned_account_id == "acc_sale_2"
        assert s.get(DiscoveredPost, "dp_nophone_2").assigned_account_id == "acc_sale_2"

    # Groups tab shows ROI stats & search box
    grp_tab = client.get("/leads?tab=groups")
    assert grp_tab.status_code == 200
    assert "group-search-input" in grp_tab.text
    assert "bài quét" in grp_tab.text


def test_inbox_filters_messages_modal_and_omnichannel_delete(authed_client) -> None:
    client, SessionLocal = authed_client
    csrf = _extract_csrf(client.get("/inbox").text)

    with SessionLocal() as s:
        conv = Conversation(
            id="conv_modal_1",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="thread_modal_1",
            customer_name="Khách Inbox Test",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            lead_outcome="WON",
            order_code="ORD-999",
            created_at=utcnow(),
        )
        s.add(conv)
        s.add(
            Message(
                id="msg_modal_1",
                conversation_id="conv_modal_1",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="ext_m_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop còn ThinkPad T14 không?",
                created_at=utcnow(),
            )
        )
        s.commit()

    # Filter by outcome=WON & q=ORD-999, and confirm "Trả về AI (Nháp)" button appears
    ibx = client.get("/inbox?q=ORD-999&outcome=WON&handoff=HUMAN_ACTIVE")
    assert ibx.status_code == 200
    assert "Khách Inbox Test" in ibx.text
    assert "Trả về AI (Nháp)" in ibx.text

    # Fetch messages JSON for modal
    msgs_res = client.get("/api/chat/conv_modal_1/messages")
    assert msgs_res.status_code == 200
    body = msgs_res.json()
    assert body["ok"] is True
    assert len(body["messages"]) == 1
    assert "ThinkPad T14" in body["messages"][0]["content_text"]

    # Add & delete omnichannel account
    add_ch = client.post(
        "/api/inbox/channels/add",
        data={"csrf_token": csrf, "channel_type": "ZALO", "name": "Zalo Test", "chatwoot_inbox_id": "299"},
        follow_redirects=False,
    )
    assert add_ch.status_code == 303
    with SessionLocal() as s:
        zalo_acc = s.query(Account).filter(Account.chatwoot_inbox_id == 299).first()
        assert zalo_acc is not None
        zalo_id = zalo_acc.id

    del_ch = client.post(
        f"/api/inbox/channels/{zalo_id}/delete",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert del_ch.status_code == 200 and del_ch.json()["deleted_account_id"] == zalo_id


def test_publish_edit_delete_and_templates_delete(authed_client) -> None:
    client, SessionLocal = authed_client
    csrf = _extract_csrf(client.get("/publish").text)

    with SessionLocal() as s:
        s.add(
            PublishPlan(
                id="pp_edit_1",
                account_id="acc_sale_1",
                target_type="GROUP",
                target_id="grp_sv",
                rendered_text="Sẵn máy Dell Inspiron 15 giá 10.5 triệu",
                status=PublishPlanStatus.PLANNED.value,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        s.add(
            ContentTemplate(
                id="tpl_temp_del",
                persona_id="sale_1",
                slot_type="INTRO",
                task_type="comment",
                need_tag="general",
                text_template="Mẫu tạm để test xóa",
                is_approved=True,
                version=1,
            )
        )
        s.commit()

    # Edit publish plan text
    ed = client.post(
        "/api/publish-plans/pp_edit_1/edit",
        data={"csrf_token": csrf, "rendered_text": "Sẵn Dell Inspiron 15 3520 giá 10.5 triệu, bao test 7 ngày ạ"},
        headers={"Accept": "application/json"},
    )
    assert ed.status_code == 200 and ed.json()["ok"] is True

    # Delete publish plan
    dp = client.post(
        "/api/publish-plans/pp_edit_1/delete",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert dp.status_code == 200 and dp.json()["deleted_plan_id"] == "pp_edit_1"

    # Delete template
    dt = client.post(
        "/api/templates/tpl_temp_del/delete",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert dt.status_code == 200 and dt.json()["deleted_template_id"] == "tpl_temp_del"


def test_recovery_and_manual_resolution_are_consistent(authed_client) -> None:
    client, sessions = authed_client
    with sessions() as db:
        db.add(Conversation(id="check-thread", account_id="acc_sale_1", channel_type="PERSONAL",
                            external_thread_id="external-thread"))
        db.flush()
        for key, status, delivery in [
            ("crash", "SENDING", "queued"), ("live", "PENDING", "queued"),
            ("receipt", "QUARANTINED_RESTORE", "sent"), ("hold", "QUARANTINED_RESTORE", "queued"),
        ]:
            db.add(Task(id=key, account_id="acc_sale_1", type="MESSENGER_SEND", status=status,
                        conversation_id="check-thread",
                        lease_generation=3, idempotency_key=key))
            db.flush()
            db.add(OutboundDispatch(dispatch_id=key, task_id=key, channel_type="PERSONAL",
                                    account_id="acc_sale_1", source_id=f"br:{key}", delivery_status=delivery))
        db.commit()
        assert mark_crashed_sending_tasks_uncertain(db) == 1
        assert mark_crashed_sending_tasks_uncertain(db) == 0
        assert db.get(OutboundDispatch, "crash").delivery_status == "uncertain"
        assert db.get(OutboundDispatch, "live").delivery_status == "queued"

    for url in ("/", "/system?task_status=UNCERTAIN"):
        html = client.get(url).text
        assert 'name="expected_status" value="UNCERTAIN"' in html
        assert 'name="expected_generation" value="3"' in html
        assert '<option value="" selected disabled>' in html
        assert '/inbox?account_id=acc_sale_1&amp;focus=check-thread' in html
    csrf = _extract_csrf(html)

    def resolve(key, status="UNCERTAIN", generation=3, result="FAILED", receipt=""):
        return client.post(f"/api/tasks/{key}/resolve-uncertain", follow_redirects=False, data={
            "csrf_token": csrf, "resolution": result, "external_msg_id": receipt, "expected_status": status, "expected_generation": generation,
        }).status_code

    assert resolve("live") == 409
    assert resolve("crash", generation=2) == 409
    assert resolve("crash", result="SUCCEEDED") == 422
    assert resolve("crash", result="SUCCEEDED", receipt="verified-1") == 303
    assert resolve("hold", "QUARANTINED_RESTORE", result="SUCCEEDED", receipt="verified-1") == 409
    assert resolve("crash") == 409
    assert resolve("receipt", "QUARANTINED_RESTORE") == 409
    assert resolve("hold", "QUARANTINED_RESTORE") == 303
    for key, code in (("live", 200), ("crash", 409)):
        assert client.post(f"/api/tasks/{key}/cancel", headers={"Accept": "application/json"},
                           data={"csrf_token": csrf}).status_code == code
    with sessions() as db:
        assert db.get(Task, "crash").status == "SUCCEEDED"
        assert db.get(Task, "receipt").status == "QUARANTINED_RESTORE"
        assert db.get(OutboundDispatch, "crash").delivery_status == "sent"
        assert db.get(OutboundDispatch, "crash").external_msg_id == "verified-1"
        assert db.get(OutboundDispatch, "live").delivery_status == "cancelled"
        assert db.get(OutboundDispatch, "hold").delivery_status == "failed"
        assert db.query(AuditLog).filter_by(action="RESOLVE_UNCERTAIN").count() == 2


def test_settings_tests_and_system_cancel_canary_audit(authed_client, monkeypatch: pytest.MonkeyPatch) -> None:
    client, SessionLocal = authed_client
    csrf = _extract_csrf(client.get("/settings").text)

    # Test AI in heuristic_fallback mode
    ai_test = client.post(
        "/api/settings/test-ai",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert ai_test.status_code == 200 and ai_test.json()["ok"] is True

    # Test Telegram when unconfigured -> ok False
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    tg_test = client.post(
        "/api/settings/test-telegram",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert tg_test.status_code == 200 and tg_test.json()["ok"] is False

    # Dynamic TelegramNotifier picks up updated settings without recreating instance
    dyn = TelegramNotifier()
    monkeypatch.setattr(settings, "telegram_bot_token", "tok_live_123")
    monkeypatch.setattr(settings, "telegram_chat_id", "chat_999")
    assert dyn.bot_token == "tok_live_123"
    assert dyn.chat_id == "chat_999"

    # Catalog refresh honors redirect_to=/settings
    ref = client.post(
        "/api/catalog/refresh",
        data={"csrf_token": csrf, "redirect_to": "/settings"},
        follow_redirects=False,
    )
    assert ref.status_code == 303
    assert ref.headers["location"].startswith("/settings?")

    # System: cancel pending task + canary check + audit log viewer
    with SessionLocal() as s:
        s.add(
            Task(
                id="tsk_cancel_me",
                account_id="acc_sale_1",
                origin=TaskOrigin.AI.value,
                type=TaskType.GROUP_COMMENT.value,
                idempotency_key="idem_cancel_me",
                status=TaskStatus.PENDING.value,
            )
        )
        s.commit()

    cancel_res = client.post(
        "/api/tasks/tsk_cancel_me/cancel",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == TaskStatus.CANCELLED_STALE.value

    canary_res = client.post(
        "/api/system/canary-check",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert canary_res.status_code == 200
    assert "status" in canary_res.json()

    sys_page = client.get("/system?task_status=CANCELLED_STALE")
    assert sys_page.status_code == 200
    assert "Nhật ký Hoạt động gần đây (Audit Log" in sys_page.text
    assert "tsk_cancel_me" in sys_page.text
