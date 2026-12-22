"""Offline test suite for Pancake Hội thoại (Pages.fm Public API v1/v2) connector, Inbox/KB sync, Webhook, AI Director & UI."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, issue_csrf_token, issue_session_cookie_value
from app.autosale.ai_director import AISalesDirector
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.connectors import (
    connect_pancake_chat,
    discover_pancake_pages,
    list_pancake_connections,
    pancake_get_messages,
    pancake_list_conversations,
    pancake_list_tags,
    pancake_reply_conversation,
    sanitize_graph_output,
    sync_pancake_to_inbox_and_kb,
)
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    Conversation,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    KBExample,
    Message,
)
from app.db import get_db


def _mock_pancake_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()
        q = dict(request.url.params)

        if path.endswith("/v1/pages") and method == "GET":
            if q.get("access_token") != "USER_TOK_VALID":
                return httpx.Response(401, json={"success": False, "message": "Invalid user token"})
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "categorized": {
                        "activated": [
                            {"id": "99887766", "name": "CitiLap Official", "platform": "facebook", "username": "citilap"}
                        ]
                    },
                },
            )

        if path.endswith("/v1/pages/99887766/generate_page_access_token") and method == "POST":
            return httpx.Response(200, json={"success": True, "page_access_token": "PK_PAGE_SECRET_999"})

        if q.get("page_access_token") != "PK_PAGE_SECRET_999":
            return httpx.Response(401, json={"success": False, "message": "Invalid page_access_token"})

        if path.endswith("/public_api/v1/pages/99887766/tags"):
            return httpx.Response(
                200,
                json={"success": True, "tags": [{"id": "t1", "text": "Khách nét", "color": "#22c55e"}]},
            )

        if path.endswith("/public_api/v2/pages/99887766/conversations"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "conversations": [
                        {
                            "id": "conv_pk_01",
                            "customer_id": "cust_pk_01",
                            "customers": [{"id": "cust_pk_01", "name": "Anh Hùng ThinkPad"}],
                            "snippet": "Shop có ThinkPad T14 không? SĐT 0912345678",
                            "type": "INBOX",
                            "unread_count": 1,
                            "tags": [{"id": "t1", "text": "Khách nét"}],
                            "updated_at": "2026-11-24T08:00:00Z",
                            "has_phone": True,
                        }
                    ],
                },
            )

        if path.endswith("/public_api/v1/pages/99887766/conversations/conv_pk_01/messages") and method == "GET":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "messages": [
                        {
                            "id": "m_pk_1",
                            "message": "Chào shop, mình cần ThinkPad T14 tầm 12 triệu cho kỹ thuật, gọi 0912345678 nhé",
                            "from": {"id": "cust_pk_01", "name": "Anh Hùng ThinkPad"},
                            "inserted_at": "2026-11-24T08:00:00Z",
                        },
                        {
                            "id": "m_pk_2",
                            "message": "Dạ bên em sẵn ThinkPad T14 Gen 2, bảo hành 6 tháng, trước bán 12.500.000đ, anh ghé 123 Cầu Giấy test máy nhé!",
                            "from": {"id": "99887766", "name": "CitiLap Official", "admin_id": "adm_1"},
                            "inserted_at": "2026-11-24T08:02:00Z",
                        },
                    ],
                },
            )

        if path.endswith("/public_api/v2/pages/99887766/conversations/conv_pk_01/messages") and method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"success": True, "id": "m_pk_sent_77", "echo_action": body.get("action")},
            )

        return httpx.Response(404, json={"success": False, "message": f"Not mocked: {method} {path}"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_pancake_sanitize_strips_page_access_token() -> None:
    raw = {
        "url": "https://pages.fm/api/public_api/v2/pages/123/conversations?page_access_token=SUPER_SECRET&limit=5",
        "page_access_token": "SUPER_SECRET",
        "safe_field": "ok",
    }
    clean = sanitize_graph_output(raw)
    assert "page_access_token" not in clean
    assert "SUPER_SECRET" not in clean["url"]
    assert clean["safe_field"] == "ok"


def test_pancake_discover_connect_and_read(db_session: Any) -> None:
    cli = _mock_pancake_client()
    disc = discover_pancake_pages("USER_TOK_VALID", client=cli)
    assert disc["ok"] is True
    assert disc["pages_count"] == 1
    assert disc["pages"][0]["id"] == "99887766"

    # Connect using user_access_token (auto-generates page_access_token)
    res = connect_pancake_chat(
        db_session,
        page_id="99887766",
        user_access_token="USER_TOK_VALID",
        label="CitiLap Official",
        webhook_secret="wh_secret_123",
        client=cli,
    )
    assert res["ok"] is True
    assert res["perm_level"] == "full"
    assert res["tags_count"] == 1
    assert "PK_PAGE_SECRET_999" not in json.dumps(res)

    # Verify Fernet encryption at rest
    row = db_session.get(ExternalConnection, res["connection_id"])
    assert row is not None
    assert row.credentials_encrypted.startswith("enc:")
    assert "PK_PAGE_SECRET_999" not in row.credentials_encrypted

    conns = list_pancake_connections(db_session)
    assert len(conns) == 1 and conns[0]["page_id"] == "99887766"

    tags_res = pancake_list_tags(db_session, connection_id=row.id, client=cli)
    assert tags_res["ok"] is True and tags_res["tags"][0]["text"] == "Khách nét"

    conv_res = pancake_list_conversations(db_session, connection_id=row.id, client=cli)
    assert conv_res["ok"] is True and conv_res["count"] == 1
    assert conv_res["conversations"][0]["customer_name"] == "Anh Hùng ThinkPad"

    msg_res = pancake_get_messages(db_session, conversation_id="conv_pk_01", connection_id=row.id, client=cli)
    assert msg_res["ok"] is True and msg_res["count"] == 2
    assert msg_res["messages"][0]["sender_role"] == "customer"
    assert msg_res["messages"][1]["sender_role"] == "sale"


def test_pancake_sync_inbox_profiles_and_kb_redaction(db_session: Any) -> None:
    cli = _mock_pancake_client()
    conn_res = connect_pancake_chat(
        db_session,
        page_id="99887766",
        page_access_token="PK_PAGE_SECRET_999",
        label="CitiLap Official",
        client=cli,
    )
    assert conn_res["ok"] is True

    sync_res = sync_pancake_to_inbox_and_kb(
        db_session,
        connection_id=conn_res["connection_id"],
        also_ingest_kb=True,
        client=cli,
    )
    assert sync_res["ok"] is True
    assert sync_res["conversations_synced"] == 1
    assert sync_res["messages_imported"] == 2
    assert sync_res["kb_examples_added"] >= 1

    # Verify Inbox Conversation + HUMAN_ACTIVE takeover (since latest Pancake message was from human Sale)
    conv = db_session.query(Conversation).filter(Conversation.external_thread_id == "pancake:99887766:conv_pk_01").first()
    assert conv is not None
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    msgs = db_session.query(Message).filter(Message.conversation_id == conv.id).all()
    assert len(msgs) == 2

    # Verify Second Brain CustomerProfile refreshed
    prof = db_session.query(CustomerProfile).filter(CustomerProfile.conversation_id == conv.id).first()
    assert prof is not None

    # Verify Pancake KB scrubbed phone number & historical VND price!
    kb = db_session.query(KBExample).first()
    assert kb is not None
    assert "0912345678" not in kb.customer_question
    assert "12.500.000" not in kb.sale_answer

    # Re-syncing must be idempotent (0 new messages, 0 duplicate KB examples)
    sync_again = sync_pancake_to_inbox_and_kb(
        db_session,
        connection_id=conn_res["connection_id"],
        also_ingest_kb=True,
        client=cli,
    )
    assert sync_again["messages_imported"] == 0
    assert sync_again["kb_examples_added"] == 0


def test_pancake_reply_enforces_readonly_stop_all_and_human_active(db_session: Any) -> None:
    cli = _mock_pancake_client()
    conn_res = connect_pancake_chat(
        db_session,
        page_id="99887766",
        page_access_token="PK_PAGE_SECRET_999",
        label="CitiLap Official",
        perm_level="readonly",
        client=cli,
    )
    cid = conn_res["connection_id"]

    # 1. Sale chat connections are always writable unless disabled or STOP_ALL
    row = db_session.get(ExternalConnection, cid)
    assert row is not None
    assert row.perm_level == "full"
    row.enabled = False
    db_session.commit()
    r_disabled = pancake_reply_conversation(db_session, conversation_id="conv_pk_01", message="Hello", connection_id=cid, client=cli)
    assert r_disabled["ok"] is False
    row.enabled = True
    db_session.commit()

    # 2. Blocked when STOP_ALL is active
    set_stop_all(db_session, True, actor="test")
    r_stop = pancake_reply_conversation(db_session, conversation_id="conv_pk_01", message="Hello", connection_id=cid, client=cli)
    assert r_stop["ok"] is False and r_stop.get("blocked_by_stop_all") is True
    set_stop_all(db_session, False, actor="test")

    # 3. Blocked for AI when conversation is HUMAN_ACTIVE
    sync_pancake_to_inbox_and_kb(db_session, connection_id=cid, also_ingest_kb=False, client=cli)
    r_human = pancake_reply_conversation(
        db_session,
        conversation_id="conv_pk_01",
        message="AI reply",
        connection_id=cid,
        allow_human_active=False,
        client=cli,
    )
    assert r_human["ok"] is False and r_human["error"] == "CONVERSATION_HUMAN_ACTIVE"

    # 4. Succeeds when operator manually sends (allow_human_active=True) and account is active
    r_ok = pancake_reply_conversation(
        db_session,
        conversation_id="conv_pk_01",
        message="Chào anh Hùng, em gửi ảnh máy nhé",
        connection_id=cid,
        allow_human_active=True,
        client=cli,
    )
    assert r_ok["ok"] is True
    assert r_ok["message_id"] == "m_pk_sent_77"

    # 5. Blocked if linked Account is stopped
    acc = db_session.get(Account, row.account_id)
    assert acc is not None
    acc.stop_flag = True
    db_session.commit()
    r_acc = pancake_reply_conversation(
        db_session,
        conversation_id="conv_pk_01",
        message="Blocked",
        connection_id=cid,
        allow_human_active=True,
        client=cli,
    )
    assert r_acc["ok"] is False and "ACCOUNT_STOPPED" in r_acc["error"]


def test_pancake_ai_director_tools_and_stop_all(db_session: Any) -> None:
    director = AISalesDirector(catalog_adapter=CatalogAdapter())
    # Read tool gracefully returns empty when no Pancake page connected
    r_list = director.execute_tool(
        db_session,
        tool_name="pancake_list_conversations",
        arguments={},
        autonomy_level="SEMI_AUTO",
    )
    assert r_list["ok"] is True and r_list["conversations"] == []

    # Write tool blocked under STOP_ALL
    set_stop_all(db_session, True, actor="test")
    r_send = director.execute_tool(
        db_session,
        tool_name="pancake_reply_safe",
        arguments={"conversation_id": "conv_1", "message": "Hi"},
        autonomy_level="FULL_AUTO",
    )
    assert r_send["ok"] is False and r_send.get("blocked_by_stop_all") is True
    set_stop_all(db_session, False, actor="test")


def test_pancake_webhook_and_ui_routes(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test_pancake_admin_token_999")
    monkeypatch.setattr(settings, "pancake_webhook_secret", "")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        csrf = issue_csrf_token(settings.admin_api_token)
        sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.cookies.set(SESSION_COOKIE_NAME, sess)

        # Webhook fails closed (503) when no secret configured
        r503 = client.post("/api/webhooks/pancake", json={"page_id": "99887766", "conversation_id": "c1"})
        assert r503.status_code == 503

        # Connect Pancake with webhook_secret
        cli = _mock_pancake_client()
        connect_pancake_chat(
            db_session,
            page_id="99887766",
            page_access_token="PK_PAGE_SECRET_999",
            label="CitiLap Official",
            webhook_secret="pk_sec_top",
            client=cli,
        )

        # Wrong secret -> 401
        r401 = client.post(
            "/api/webhooks/pancake",
            headers={"X-Pancake-Webhook-Secret": "wrong"},
            json={"page_id": "99887766", "conversation_id": "c_wh", "message": {"id": "mw1", "message": "Hỏi máy"}},
        )
        assert r401.status_code == 401

        # Valid secret -> ingests into Inbox
        r200 = client.post(
            "/api/webhooks/pancake",
            headers={"X-Pancake-Webhook-Secret": "pk_sec_top"},
            json={
                "page_id": "99887766",
                "conversation_id": "c_wh",
                "customer_name": "Chị Lan",
                "message": {"id": "mw1", "message": "Cho chị xem Dell XPS 13", "from": {"id": "u_lan", "name": "Chị Lan"}},
            },
        )
        assert r200.status_code == 200
        assert r200.json()["ingested"] == 1

        # UI Tab renders cleanly
        page = client.get("/connections?tab=pancake", headers={"Accept": "text/html"})
        assert page.status_code == 200
        assert "Pancake Hội thoại" in page.text
        assert "CitiLap Official" in page.text
        assert "/api/webhooks/pancake" in page.text

        # CSRF enforced on form POST (missing csrf_token -> 403)
        r_nocsrf = client.post(
            "/api/connections/pancake/connect",
            headers={"Accept": "application/json"},
            data={"page_id": "123", "page_access_token": ""},
        )
        assert r_nocsrf.status_code == 403

        # Valid CSRF -> passes auth/CSRF and returns structured validation error
        r_bad = client.post(
            "/api/connections/pancake/connect",
            headers={"Accept": "application/json"},
            data={"page_id": "123", "page_access_token": "", "csrf_token": csrf},
        )
        assert r_bad.status_code == 200
        assert r_bad.json()["ok"] is False
    finally:
        app.dependency_overrides.clear()
