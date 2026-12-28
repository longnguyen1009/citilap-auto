from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.autosale.sales_tools import SalesOrderDraft
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    create_desk_user,
    create_saved_view,
    reset_presence_for_test,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    Task,
    utcnow,
)
from app.db import get_db

CSRF_RE = re.compile(r'name="csrf_token"\s+value="([^"]+)"')


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _seed_p21_world(db_session: Session) -> dict[str, str]:
    reset_presence_for_test()
    ensure_desk_sync_tables(db_session)
    now = utcnow()

    acc_allowed = Account(
        id="acc_p21_allowed",
        name="Zalo Long P21",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_revoked = Account(
        id="acc_p21_revoked",
        name="Zalo Bi Thu Hoi P21",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add_all([acc_allowed, acc_revoked])
    db_session.flush()

    sale_user, _, sale_tok = create_desk_user(
        db_session,
        username="sale_p21",
        display_name="Sale P21",
        role="SALE",
        allowed_account_ids=[acc_allowed.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": True,
            "assign": False,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )
    _, _, sale_phone_tok = create_desk_user(
        db_session,
        username="sale_p21_phone",
        display_name="Sale P21 Phone",
        role="SALE",
        allowed_account_ids=[acc_allowed.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": True,
            "read_attachments": True,
            "assign": False,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )

    c_allowed = Conversation(
        id="conv_p21_allowed",
        account_id=acc_allowed.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo_grp_p21",
        customer_name="Nhom Khach Doanh Nghiep",
        order_code="ORD-P21-7788",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    c_revoked = Conversation(
        id="conv_p21_revoked",
        account_id=acc_revoked.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo_dm_revoked_p21",
        customer_name="Khach Ngoai Quyen",
        order_code="ORD-SECRET-9999",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add_all([c_allowed, c_revoked])
    db_session.flush()

    m_allowed = Message(
        id="msg_p21_allowed_1",
        conversation_id=c_allowed.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_allowed.id,
        sender_origin=SenderOrigin.CUSTOMER.value,
        external_msg_id="ext_p21_1",
        content_text="Anh xem giúp mã máy này nhé, số anh 0912345678",
        created_at=now,
    )
    m_revoked = Message(
        id="msg_p21_revoked_1",
        conversation_id=c_revoked.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_revoked.id,
        sender_origin=SenderOrigin.CUSTOMER.value,
        external_msg_id="ext_p21_2",
        content_text="Báo giá bí mật 0988777666",
        created_at=now - timedelta(minutes=2),
    )
    db_session.add_all([m_allowed, m_revoked])
    db_session.flush()

    db_session.add_all(
        [
            MessageContent(
                message_id=m_allowed.id,
                content_kind="TEXT",
                sender_name="Nguyễn Quang Thành",
            ),
            MessageContent(
                message_id=m_revoked.id,
                content_kind="TEXT",
                sender_name="Người Ngoài Quyền",
            ),
            SalesOrderDraft(
                id="draft_p21_1",
                conversation_id=c_allowed.id,
                account_id=acc_allowed.id,
                sku="THINKPAD-T14-G4-P21",
                model_name="ThinkPad T14 Gen 4",
                quoted_price_vnd=18900000,
                status="DRAFT",
                created_by_user_id=sale_user.id,
            ),
            SalesOrderDraft(
                id="draft_p21_secret",
                conversation_id=c_revoked.id,
                account_id=acc_revoked.id,
                sku="SECRET-SKU-999",
                model_name="Secret Model",
                quoted_price_vnd=25000000,
                status="DRAFT",
                created_by_user_id="usr_master_owner",
            ),
        ]
    )
    db_session.commit()

    # Pre-seed saved views simulating permissions revoked after the views were saved.
    create_saved_view(
        db_session,
        user_id=sale_user.id,
        server_origin="http://testserver",
        name="Bo loc tai khoan bi thu hoi",
        filters={"account_id": acc_revoked.id, "channel": "ZALO"},
    )
    create_saved_view(
        db_session,
        user_id=sale_user.id,
        server_origin="http://testserver",
        name="Bo loc tim SDT bi thu hoi",
        filters={"account_id": acc_allowed.id, "q": "0912345678"},
    )
    db_session.commit()

    return {
        "sale_token": sale_tok,
        "sale_phone_token": sale_phone_tok,
        "conv_allowed": c_allowed.id,
        "conv_revoked": c_revoked.id,
        "acc_allowed": acc_allowed.id,
        "acc_revoked": acc_revoked.id,
    }


def test_p21_search_matches_sender_name_order_sku_and_enforces_phone_and_account_acl(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p21-master-secret")
    seed = _seed_p21_world(db_session)
    client = _make_client(db_session)
    try:
        sale_headers = {"Authorization": f"Bearer {seed['sale_token']}"}
        sale_phone_headers = {"Authorization": f"Bearer {seed['sale_phone_token']}"}

        # 1) Search by Vietnamese sender_name (accent-insensitive) finds allowed thread
        r_sender = client.get(
            "/api/desk/v1/threads",
            params={"q": "Quang Thanh"},
            headers=sale_headers,
        )
        assert r_sender.status_code == 200
        ids_sender = [t["id"] for t in r_sender.json()["threads"]]
        assert seed["conv_allowed"] in ids_sender
        assert seed["conv_revoked"] not in ids_sender

        # 2) Search by sender_name on revoked account NEVER leaks revoked thread
        r_revoked_sender = client.get(
            "/api/desk/v1/threads",
            params={"q": "Nguoi Ngoai Quyen"},
            headers=sale_headers,
        )
        assert r_revoked_sender.status_code == 200
        assert r_revoked_sender.json()["threads"] == []

        # 3) Search by order_code and draft SKU finds allowed thread, never revoked SKU
        r_order = client.get(
            "/api/desk/v1/threads",
            params={"q": "ORD-P21-7788"},
            headers=sale_headers,
        )
        assert [t["id"] for t in r_order.json()["threads"]] == [seed["conv_allowed"]]

        r_sku = client.get(
            "/api/desk/v1/threads",
            params={"q": "THINKPAD-T14-G4-P21"},
            headers=sale_headers,
        )
        assert [t["id"] for t in r_sku.json()["threads"]] == [seed["conv_allowed"]]

        r_secret_sku = client.get(
            "/api/desk/v1/threads",
            params={"q": "SECRET-SKU-999"},
            headers=sale_headers,
        )
        assert r_secret_sku.status_code == 200
        assert r_secret_sku.json()["threads"] == []

        # 4) Phone search blocked without view_phone, allowed with view_phone
        r_phone_denied = client.get(
            "/api/desk/v1/threads",
            params={"q": "0912345678"},
            headers=sale_headers,
        )
        assert r_phone_denied.status_code == 200
        assert r_phone_denied.json()["threads"] == []

        r_phone_allowed = client.get(
            "/api/desk/v1/threads",
            params={"q": "0912345678"},
            headers=sale_phone_headers,
        )
        assert r_phone_allowed.status_code == 200
        assert [t["id"] for t in r_phone_allowed.json()["threads"]] == [seed["conv_allowed"]]
    finally:
        app.dependency_overrides.clear()


def test_p21_saved_views_drop_revoked_account_and_phone_filters_and_reject_unauthorized_create(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p21-master-secret")
    seed = _seed_p21_world(db_session)
    client = _make_client(db_session)
    try:
        sale_headers = {"Authorization": f"Bearer {seed['sale_token']}"}

        # GET /saved-views must drop view pointing at acc_p21_revoked and strip phone q
        r_views = client.get("/api/desk/v1/saved-views", headers=sale_headers)
        assert r_views.status_code == 200
        views = r_views.json()["views"]
        names = [v["name"] for v in views]
        assert "Bo loc tai khoan bi thu hoi" not in names
        assert "Bo loc tim SDT bi thu hoi" in names
        kept = next(v for v in views if v["name"] == "Bo loc tim SDT bi thu hoi")
        assert kept["filters"]["account_id"] == seed["acc_allowed"]
        assert kept["filters"].get("q", "") == ""

        # Creating a saved view targeting an unauthorized account fails closed (403)
        r_forbid_acc = client.post(
            "/api/desk/v1/saved-views",
            json={"name": "Try Revoked", "filters": {"account_id": seed["acc_revoked"]}},
            headers=sale_headers,
        )
        assert r_forbid_acc.status_code == 403

        # Creating a saved view with a phone query without view_phone fails closed (403)
        r_forbid_phone = client.post(
            "/api/desk/v1/saved-views",
            json={"name": "Try Phone", "filters": {"q": "0912345678"}},
            headers=sale_headers,
        )
        assert r_forbid_phone.status_code == 403

        # Valid saved view succeeds and remains private to its creator
        r_ok = client.post(
            "/api/desk/v1/saved-views",
            json={
                "name": "Zalo Khach Can Tu Van",
                "filters": {"account_id": seed["acc_allowed"], "channel": "ZALO", "tag": "vip"},
            },
            headers=sale_headers,
        )
        assert r_ok.status_code == 200
        assert any(v["name"] == "Zalo Khach Can Tu Van" for v in r_ok.json()["views"])

        r_other = client.get(
            "/api/desk/v1/saved-views",
            headers={"Authorization": f"Bearer {seed['sale_phone_token']}"},
        )
        assert r_other.status_code == 200
        assert r_other.json()["views"] == []
    finally:
        app.dependency_overrides.clear()


def test_p21_internal_note_never_enqueues_outbound_task_and_ssr_shows_sending_account(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p21-master-secret")
    seed = _seed_p21_world(db_session)
    client = _make_client(db_session)
    try:
        owner_headers = {"Authorization": "Bearer p21-master-secret"}
        r_page = client.get(f"/inbox?focus={seed['conv_allowed']}", headers=owner_headers)
        assert r_page.status_code == 200
        html = r_page.text
        assert "Tài khoản gửi:" in html
        assert "Phụ trách:" in html
        assert 'id="pk-composer-source-badge"' in html
        assert 'id="pk-internal-note-composer-form"' in html
        m_csrf = CSRF_RE.search(html)
        assert m_csrf is not None
        csrf = m_csrf.group(1)

        # Web note endpoint creates 0 outbound Tasks
        r_note = client.post(
            f"/api/chat/{seed['conv_allowed']}/notes",
            data={"csrf_token": csrf, "note_text": "Khách hẹn mai qua xem ThinkPad T14"},
            headers=owner_headers,
        )
        assert r_note.status_code == 200
        assert r_note.json()["ok"] is True

        # Desk note endpoint creates 0 outbound Tasks
        sale_headers = {"Authorization": f"Bearer {seed['sale_token']}"}
        r_desk_note = client.post(
            f"/api/desk/v1/threads/{seed['conv_allowed']}/notes",
            json={"note_text": "Ghi chú nội bộ từ Desk"},
            headers=sale_headers,
        )
        assert r_desk_note.status_code == 200
        assert r_desk_note.json()["ok"] is True

        tasks = db_session.query(Task).filter(Task.account_id == seed["acc_allowed"]).all()
        assert tasks == [], "Internal notes must NEVER enqueue outbound transport tasks"
    finally:
        app.dependency_overrides.clear()


def test_p21_messages_returns_confirmed_assignment_and_live_reports_empty_authorized_accounts(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p21-master-secret")
    seed = _seed_p21_world(db_session)

    # Create a Sale user with ZERO authorized accounts (all permissions revoked)
    _, _, zero_acc_tok = create_desk_user(
        db_session,
        username="sale_p21_zero_accounts",
        display_name="Sale Zero Accounts",
        role="SALE",
        allowed_account_ids=[],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "view_phone": False,
            "read_attachments": False,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )
    # Assign conv_allowed so /api/chat/{id}/messages returns confirmed assignee
    db_session.add(
        ConversationAssignment(
            conversation_id=seed["conv_allowed"],
            assigned_user_id="usr_master_owner",
            assigned_display_name="Owner",
            assignment_reason="owner_takeover",
            updated_at=utcnow(),
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        owner_headers = {"Authorization": "Bearer p21-master-secret"}
        sale_headers = {"Authorization": f"Bearer {seed['sale_token']}"}
        zero_headers = {"Authorization": f"Bearer {zero_acc_tok}"}

        # 1) Authorized /messages returns confirmed assignment metadata
        r_msg = client.get(
            f"/api/chat/{seed['conv_allowed']}/messages",
            headers=sale_headers,
        )
        assert r_msg.status_code == 200
        conv_data = r_msg.json()["conversation"]
        assert "assignment" in conv_data
        assert conv_data["assignment"] is not None
        assert conv_data["assignment"]["assigned_display_name"] == "Owner"

        # 2) Unauthorized out-of-list conversation fails closed (403), zero assignee leak
        r_forbid = client.get(
            f"/api/chat/{seed['conv_revoked']}/messages",
            headers=sale_headers,
        )
        assert r_forbid.status_code == 403

        # 3) /api/inbox/live reports confirmed authorized_account_ids (empty [] for zero-account Sale)
        r_live_sale = client.get("/api/inbox/live", headers=sale_headers)
        assert r_live_sale.status_code == 200
        assert r_live_sale.json()["authorized_account_ids"] == [seed["acc_allowed"]]

        r_live_zero = client.get(
            "/api/inbox/live",
            params={"account_id": seed["acc_allowed"]},
            headers=zero_headers,
        )
        assert r_live_zero.status_code == 200
        assert r_live_zero.json()["authorized_account_ids"] == []
        assert r_live_zero.json()["conversations"] == []

        # 4) SSR /inbox marks data-accounts-loaded="1"
        r_ssr = client.get("/inbox", headers=owner_headers)
        assert r_ssr.status_code == 200
        assert 'data-accounts-loaded="1"' in r_ssr.text
    finally:
        app.dependency_overrides.clear()
