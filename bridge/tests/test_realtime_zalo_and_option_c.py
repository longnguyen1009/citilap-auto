"""Offline tests for Realtime SSE Inbox, Zalo Live Push + MCP stdio framing, and Option C Connections."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_session_cookie_value,
)
from app.config import settings
from app.connectors import (
    get_zalo_push_token,
    handle_tiktok_oauth_callback,
    handle_zalo_oa_oauth_callback,
    ingest_tiktok_webhook_payload,
    ingest_zalo_oa_webhook_payload,
    parse_mcp_tool_json,
    register_zalo_connection_record,
    start_tiktok_oauth,
    start_zalo_oa_oauth,
    sync_zalo_messages_to_inbox,
    verify_zalo_push_token,
)
from app.core.models import ChannelType, Conversation, ConversationContext, Message, MessageContent
from app.core.realtime_bus import (
    get_latest_inbox_seq,
    publish_inbox_event,
    subscribe_inbox_events,
    unsubscribe_inbox_events,
)
from app.db import get_db


def _admin_client(db_session: Session, monkeypatch=None) -> tuple[TestClient, str]:
    tok = (settings.admin_api_token or "").strip()
    if not tok:
        tok = "test_admin_token_realtime_123"
        if monkeypatch is not None:
            monkeypatch.setattr(settings, "admin_api_token", tok)
        else:
            settings.admin_api_token = tok

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)
    csrf = issue_csrf_token(tok)
    sess = issue_session_cookie_value(settings.admin_username, tok)
    client.cookies.set(SESSION_COOKIE_NAME, sess)
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    return client, csrf


def test_realtime_inbox_event_bus_and_sse_stream_fail_closed(db_session: Session, monkeypatch) -> None:
    sub_id, q = subscribe_inbox_events()
    try:
        seq = publish_inbox_event(conv_id="conv_sse_1", source="unit_test", imported=2)
        assert seq == get_latest_inbox_seq()
        evt = q.get_nowait()
        assert evt["conv_id"] == "conv_sse_1"
        assert evt["source"] == "unit_test"
        assert evt["imported"] == 2
    finally:
        unsubscribe_inbox_events(sub_id)

    monkeypatch.setattr(settings, "admin_api_token", "test_admin_token_realtime_123")
    app.dependency_overrides.clear()
    with TestClient(app) as anon:
        r_unauth = anon.get("/api/inbox/stream?once=1")
        assert r_unauth.status_code in (401, 403)

    client, _csrf = _admin_client(db_session, monkeypatch)
    try:
        resp = client.get("/api/inbox/stream?once=1")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert '"type": "connected"' in resp.text
    finally:
        app.dependency_overrides.clear()


def test_zalo_push_token_auth_and_mcp_json_parser(db_session: Session, tmp_path, monkeypatch) -> None:
    tok = get_zalo_push_token()
    assert len(tok) >= 16
    assert verify_zalo_push_token(f"Bearer {tok}") is True
    assert verify_zalo_push_token("Bearer wrong_token") is False
    assert verify_zalo_push_token("") is False

    # MCP JSON unwrapping (text array + error handling)
    parsed = parse_mcp_tool_json(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {"type": "text", "text": json.dumps({"messages": [{"msgId": "z1"}], "cursor": 7, "hasMore": False})}
                ]
            },
        }
    )
    assert parsed["cursor"] == 7
    assert parsed["messages"][0]["msgId"] == "z1"

    reg = register_zalo_connection_record(
        db_session,
        label="Zalo Push Test",
        home_dir=str(tmp_path / "zh"),
        own_id="998811",
    )
    assert reg["ok"] is True

    # Inbound image message via sync_zalo_messages_to_inbox + SSE event emitted
    sub_id, q = subscribe_inbox_events()
    try:
        res = sync_zalo_messages_to_inbox(
            db_session,
            connection_id=reg["connection_id"],
            raw_messages=[
                {
                    "threadId": "cust_zalo_88",
                    "threadName": "Anh Nam Laptop",
                    "msgId": "zmsg_img_1",
                    "msgType": "chat.photo",
                    "imageUrl": "https://s120-ava-talk.zadn.vn/demo_photo.jpg",
                    "text": "Gửi shop ảnh máy này nhé",
                    "ts": 1760000000000,
                    "isSelf": False,
                }
            ],
        )
        assert res["ok"] is True
        assert res["imported_messages"] == 1
        sse_evt = q.get_nowait()
        assert sse_evt["source"] == "zalo_personal"
    finally:
        unsubscribe_inbox_events(sub_id)

    conv = db_session.query(Conversation).filter(Conversation.external_thread_id.contains("cust_zalo_88")).first()
    assert conv is not None
    assert conv.customer_name == "Anh Nam Laptop"
    msg = db_session.query(Message).filter(Message.conversation_id == conv.id).first()
    assert msg is not None
    assert "https://s120-ava-talk.zadn.vn/demo_photo.jpg" in msg.content_text

    # POST /api/webhooks/zalo-push fail-closed 401 on wrong token, 200 on valid token
    client, _csrf = _admin_client(db_session, monkeypatch)
    try:
        bad = client.post(
            f"/api/webhooks/zalo-push?conn={reg['connection_id']}",
            headers={"Authorization": "Bearer nope"},
            json={"events": ["messages"]},
        )
        assert bad.status_code == 401

        good = client.post(
            f"/api/webhooks/zalo-push?conn={reg['connection_id']}",
            headers={"Authorization": f"Bearer {tok}"},
            json={"events": ["messages"], "connected": True},
        )
        assert good.status_code == 200
        assert good.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()


def test_option_c_connections_ui_and_zalo_oa_tiktok_oauth_and_webhooks(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "meta_app_id", "1234567890")
    monkeypatch.setattr(settings, "meta_app_secret", "m" * 32)
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://citilap.vn")
    monkeypatch.setattr(settings, "zalo_oa_app_id", "zoa_app_111")
    monkeypatch.setattr(settings, "zalo_oa_app_secret", "z_secret_222")
    monkeypatch.setattr(settings, "tiktok_client_key", "tt_key_333")
    monkeypatch.setattr(settings, "tiktok_client_secret", "tt_sec_444")
    monkeypatch.setattr(
        "app.connectors.meta_graph._graph_get",
        lambda path, params, client=None: {"id": "1234567890", "name": "CitiLap Meta App"},
    )

    client, csrf = _admin_client(db_session, monkeypatch)
    try:
        # 1. Meta Ads tab is removed from /connections UI and ?tab=ads falls back to meta
        r_ads = client.get("/connections?tab=ads")
        assert r_ads.status_code == 200
        assert "Meta Ads — Chỉ đọc" not in r_ads.text
        assert "meta-oauth-ads" not in r_ads.text
        assert "Đã cấu hình App sẵn (.env)" in r_ads.text
        assert "Cấu hình kỹ thuật nâng cao" in r_ads.text

        # 2. Meta OAuth start auto-uses .env defaults when app_id/app_secret omitted
        r_meta = client.post(
            "/api/connections/meta/oauth/start",
            headers={"X-CSRF-Token": csrf},
            json={},
        )
        assert r_meta.status_code == 200
        data_meta = r_meta.json()
        assert data_meta["ok"] is True
        assert "ads_read" not in data_meta["url"]

        # 3. Zalo & TikTok tabs render cleanly
        r_zalo = client.get("/connections?tab=zalo")
        assert r_zalo.status_code == 200
        assert "Zalo OA Chính thức" in r_zalo.text
        assert "zalo-oa-oauth-start-btn" in r_zalo.text

        r_tt = client.get("/connections?tab=tiktok")
        assert r_tt.status_code == 200
        assert "TikTok Business Messaging" in r_tt.text
        assert "Mở tab Pancake Hội thoại" in r_tt.text
    finally:
        app.dependency_overrides.clear()

    # 4. Offline mock HTTP OAuth exchange for Zalo OA & TikTok + webhooks -> Inbox
    def _oa_handler(request: httpx.Request) -> httpx.Response:
        if "oauth.zaloapp.com/v4/oa/access_token" in str(request.url):
            return httpx.Response(200, json={"access_token": "zoa_tok_abc", "refresh_token": "zoa_ref_xyz", "oa_id": "88776655"})
        if "openapi.zalo.me/v2.0/oa/getoa" in str(request.url):
            return httpx.Response(200, json={"error": 0, "data": {"oa_id": "88776655", "name": "CitiLap Official OA"}})
        if "open.tiktokapis.com/v2/oauth/token" in str(request.url):
            return httpx.Response(200, json={"access_token": "tt_tok_abc", "open_id": "tt_open_999", "scope": "biz.message.read"})
        return httpx.Response(404, json={"error": "unhandled"})

    with httpx.Client(transport=httpx.MockTransport(_oa_handler)) as mock_http:
        oa_start = start_zalo_oa_oauth(redirect_uri="https://citilap.vn/api/connections/zalo-oa/oauth/callback")
        assert oa_start["ok"] is True
        oa_cb = handle_zalo_oa_oauth_callback(
            db_session,
            state=oa_start["state"],
            code="oa_code_1",
            client=mock_http,
        )
        assert oa_cb["ok"] is True
        assert oa_cb["label"] == "CitiLap Official OA"

        tt_start = start_tiktok_oauth(redirect_uri="https://citilap.vn/api/connections/tiktok/oauth/callback")
        assert tt_start["ok"] is True
        tt_cb = handle_tiktok_oauth_callback(
            db_session,
            state=tt_start["state"],
            code="tt_code_1",
            client=mock_http,
        )
        assert tt_cb["ok"] is True
        assert tt_cb["open_id"] == "tt_open_999"

    # Webhook ingestion for both Zalo OA and TikTok
    oa_in = ingest_zalo_oa_webhook_payload(
        db_session,
        {
            "event_name": "user_send_text",
            "app_id": "88776655",
            "sender": {"id": "zuser_77"},
            "message": {"msg_id": "m_zoa_1", "text": "Shop còn ThinkPad X1 Carbon Gen 10 không?"},
        },
    )
    assert oa_in["ok"] is True
    assert oa_in["ingested"] == 1

    tt_in = ingest_tiktok_webhook_payload(
        db_session,
        {
            "event_id": "tt_ev_1",
            "content": {"conversation_id": "tt_conv_44", "from_user_id": "tt_u1", "text": "Laptop Dell XPS giá bao nhiêu ạ?"},
        },
    )
    assert tt_in["ok"] is True
    assert tt_in["ingested"] == 1

    assert db_session.query(Conversation).filter(Conversation.channel_type == ChannelType.TIKTOK.value).count() >= 1

    # Both provider routes require authentication before ingestion.
    raw_tt = json.dumps({"event_id": "tt_ev_sig", "content": {"conversation_id": "tt_conv_55", "text": "Alo"}}).encode("utf-8")
    ts = str(int(time.time()))

    def signed_at(stamp: str) -> str:
        digest = hmac.new(b"tt_sec_444", stamp.encode("ascii") + b"." + raw_tt, hashlib.sha256).hexdigest()
        return f"t={stamp},s={digest}"

    sig_tt = signed_at(ts)
    client2, _csrf2 = _admin_client(db_session, monkeypatch)
    try:
        assert client2.post("/api/webhooks/tiktok", content=raw_tt).status_code == 401
        stale = client2.post("/api/webhooks/tiktok", content=raw_tt, headers={"TikTok-Signature": signed_at(str(int(ts) - 301))})
        assert stale.status_code == 401
        assert client2.post("/api/webhooks/zalo-oa", content=b"{}").status_code == 401
        raw_oa = json.dumps(
            {
                "event_name": "user_send_text",
                "app_id": "88776655",
                "timestamp": str(int(ts) * 1000),
                "sender": {"id": "zuser_77"},
                "message": {"msg_id": "oa_signed_fixture", "text": "Signed fixture"},
            }
        ).encode("utf-8")
        mac = hashlib.sha256(b"88776655" + raw_oa + str(int(ts) * 1000).encode() + b"z_secret_222").hexdigest()
        ok_oa = client2.post("/api/webhooks/zalo-oa", content=raw_oa, headers={"X-ZEvent-Signature": f"mac={mac}"})
        assert ok_oa.status_code == 200
        assert ok_oa.json()["ingested"] == 1
        with monkeypatch.context() as m:
            m.setattr(settings, "zalo_oa_app_secret", "")
            m.setattr(settings, "tiktok_client_secret", "")
            assert client2.post("/api/webhooks/zalo-oa", content=b"{}").status_code == 503
            assert client2.post("/api/webhooks/tiktok", content=raw_tt).status_code == 503
        bad_sig = client2.post("/api/webhooks/tiktok", content=raw_tt, headers={"TikTok-Signature": "deadbeef"})
        assert bad_sig.status_code == 401
        ok_sig = client2.post("/api/webhooks/tiktok", content=raw_tt, headers={"TikTok-Signature": sig_tt})
        assert ok_sig.status_code == 200
        assert ok_sig.json()["ingested"] == 1
    finally:
        app.dependency_overrides.clear()


def test_zalo_rollback_replays_cursor(db_session, monkeypatch, tmp_path):
    import threading
    from unittest.mock import Mock

    import pytest

    from app.connectors.zalo_mcp import zalo_live_pool

    cid = register_zalo_connection_record(db_session, label="Cursor", home_dir=str(tmp_path), own_id="98822")["connection_id"]
    client = Mock(epoch=2, since_seq=9, _io_lock=threading.Lock())
    client.call_tool.return_value = {"messages": [{"threadId": "123", "msgId": "evt", "text": "Hi"}], "cursor": 10}
    monkeypatch.setattr(zalo_live_pool, "_get_or_create_client", lambda **kwargs: client)
    monkeypatch.setattr(zalo_live_pool, "_refresh_thread_names", lambda *args, **kw: {})
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    with monkeypatch.context() as patch:
        patch.setattr(db_session, "commit", Mock(side_effect=RuntimeError("disk full")))
        with pytest.raises(RuntimeError, match="disk full"):
            sync_zalo_messages_to_inbox(db_session, connection_id=cid)
        db_session.rollback()
    assert client.since_seq == 9
    assert sync_zalo_messages_to_inbox(db_session, connection_id=cid)["imported_messages"] == 1
    assert client.since_seq == 10
    assert sync_zalo_messages_to_inbox(db_session, connection_id=cid)["imported_messages"] == 0

    client.call_tool.return_value = {"error": "offline", "cursor": 11}
    assert not sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    assert client.since_seq == 10


def test_zalo_history_stored_without_stale_replies(db_session, monkeypatch, tmp_path):
    from time import time
    from unittest.mock import Mock

    from app.autosale import inbox_pro

    trigger = Mock()
    monkeypatch.setattr(inbox_pro, "trigger_ai_for_inbound_conversation", trigger)
    cid = register_zalo_connection_record(db_session, label="History", home_dir=str(tmp_path), own_id="98823")["connection_id"]
    now = time()
    for i, ts in enumerate([now - 7200, "invalid", now + 7200, now, now - 30]):
        msg = {"threadId": str(min(i, 3)), "msgId": str(i+1), "text": "Hi", "ts": ts}
        assert sync_zalo_messages_to_inbox(db_session, connection_id=cid, raw_messages=[msg])["imported_messages"] == 1
        assert trigger.call_count == int(i >= 3)


def test_zalo_group_identity_media_and_group_send_type(db_session, monkeypatch, tmp_path):
    from app.connectors import zalo_mcp

    cid = register_zalo_connection_record(db_session, label="Group", home_dir=str(tmp_path), own_id="98824")["connection_id"]
    synced = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        raw_messages=[
            {
                "threadId": "group-1",
                "threadType": 1,
                "threadName": "Nhóm thanh lý",
                "senderId": "member-1",
                "senderName": "Anh Tuấn",
                "msgId": "group-msg-1",
                "msgType": "image",
                "content": {"title": "Máy đẹp", "href": "https://zdn.vn/one.jpg"},
            },
            {
                "threadId": "group-1",
                "threadType": 1,
                "threadName": "Nhóm thanh lý",
                "senderId": "member-2",
                "senderName": "Chị Lan",
                "msgId": "group-msg-2",
                "attachments": [
                    {"type": "image", "url": "https://cdn.example/1.jpg"},
                    {"type": "image", "url": "https://cdn.example/2.jpg"},
                ],
                "text": "Hai ảnh",
            },
        ],
    )
    assert synced["imported_messages"] == 2
    conv = db_session.query(Conversation).filter(Conversation.external_thread_id == f"zalo:{cid}:group-1").one()
    context = db_session.get(ConversationContext, conv.id)
    assert conv.customer_name == "Nhóm thanh lý"
    assert context is not None and context.peer_kind == "GROUP" and context.thread_type == "1"
    rows = db_session.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.external_msg_id).all()
    metas = {m.external_msg_id: db_session.get(MessageContent, m.id) for m in rows}
    assert metas["group-msg-1"].sender_name == "Anh Tuấn"
    assert metas["group-msg-1"].content_kind == "IMAGE"
    assert metas["group-msg-2"].content_kind == "IMAGE_LIST"

    captured = {}
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(
        zalo_mcp.zalo_live_pool,
        "send_message_live",
        lambda **kwargs: captured.update(kwargs) or {"ok": True, "data": {"msgId": "sent-group-1"}},
    )
    sent = zalo_mcp.zalo_send_message(db_session, thread_id="group-1", thread_type=1, message="Chào nhóm", connection_id=cid)
    assert sent["ok"] is True and captured["thread_type"] == 1
