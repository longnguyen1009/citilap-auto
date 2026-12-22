"""Comprehensive offline test suite for Meta (Pages/Messenger/Ads) & Zalo Agent MCP Connectors."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, issue_csrf_token, issue_session_cookie_value
from app.autosale.ai_director import AISalesDirector
from app.config import settings
from app.connectors import (
    build_zalo_cli_argv,
    check_cmd_safety,
    check_meta_page_health,
    connect_meta_ads,
    connect_meta_page,
    decrypt_credentials_dict,
    encrypt_credentials_dict,
    fb_page_post,
    fb_page_posts,
    get_oauth_result,
    handle_facebook_oauth_callback,
    ingest_meta_webhook_payload,
    interpret_zalo_cli_result,
    meta_ads_read_insights,
    register_zalo_connection_record,
    sanitize_graph_output,
    start_facebook_oauth,
    sync_zalo_messages_to_inbox,
    verify_meta_webhook_signature,
    zalo_send_message,
)
from app.core.engine import set_stop_all
from app.core.models import ChannelType, Conversation, CustomerProfile, ExternalConnection, HandoffState, Message
from app.db import get_db


def _mock_meta_client() -> httpx.Client:
    """In-memory MockTransport simulating Meta Graph API (100% offline)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path.endswith("/9988776655"):
            return httpx.Response(200, json={"id": "9988776655", "name": "CitiLap Meta App"})
        if path.endswith("/debug_token"):
            tok = params.get("input_token", "")
            if tok == "short_user_tok":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "is_valid": True,
                            "type": "USER",
                            "app_id": "9988776655",
                            "scopes": [
                                "pages_show_list",
                                "pages_messaging",
                                "pages_manage_metadata",
                                "pages_read_engagement",
                                "pages_manage_posts",
                            ],
                            "expires_at": 9999999999,
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "is_valid": True,
                        "type": "PAGE",
                        "app_id": "9988776655",
                        "profile_id": "100200300",
                        "scopes": [
                            "pages_messaging",
                            "pages_manage_metadata",
                            "pages_read_engagement",
                            "pages_read_user_content",
                            "pages_manage_engagement",
                            "pages_manage_posts",
                        ],
                        "expires_at": 0,
                    }
                },
            )
        if path.endswith("/oauth/access_token"):
            return httpx.Response(200, json={"access_token": "long_lived_user_tok"})
        if path.endswith("/me/accounts"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "100200300", "name": "CitiLap Official", "category": "Computer Store", "access_token": "perm_page_tok_123"}
                    ]
                },
            )
        if path.endswith("/100200300"):
            return httpx.Response(200, json={"id": "100200300", "name": "CitiLap Official", "access_token": "perm_page_tok_123"})
        if path.endswith("/subscriptions") or path.endswith("/subscribed_apps"):
            if request.method == "POST":
                return httpx.Response(200, json={"success": True})
            return httpx.Response(200, json={"data": [{"id": "9988776655", "subscribed_fields": ["messages", "feed"]}]})
        if path.endswith("/100200300/feed"):
            if request.method == "POST":
                return httpx.Response(200, json={"id": "100200300_987654"})
            return httpx.Response(200, json={"data": [{"id": "100200300_111", "message": "ThinkPad sẵn kho!"}]})
        if path.endswith("/me/adaccounts"):
            return httpx.Response(200, json={"data": [{"account_id": "556677", "name": "CitiLap Ads", "currency": "VND"}]})
        if path.endswith("/act_556677/insights"):
            return httpx.Response(200, json={"data": [{"spend": "1500000", "impressions": "45000", "clicks": "1200", "ctr": "2.67"}]})
        if path.endswith("/act_556677/campaigns"):
            return httpx.Response(200, json={"data": [{"id": "cmp_1", "name": "ThinkPad Sinh Viên", "status": "ACTIVE"}]})
        return httpx.Response(404, json={"error": {"message": f"Unhandled mock path: {path}"}})

    return httpx.Client(transport=httpx.MockTransport(_handler))


def test_secrets_store_fernet_roundtrip_and_graph_sanitizer() -> None:
    raw = {"page_token": "EAAG_super_secret_token_999", "app_secret": "a" * 32}
    enc = encrypt_credentials_dict(raw)
    assert enc.startswith("enc:")
    assert "EAAG_super_secret_token_999" not in enc
    assert decrypt_credentials_dict(enc) == raw

    sanitized = sanitize_graph_output(
        {
            "id": "123",
            "access_token": "SECRET_TOK",
            "url": "https://graph.facebook.com/v25.0/me?fields=id&access_token=LEAKED123",
            "err": "Authorization: Bearer MY_TOKEN_XYZ",
        }
    )
    assert "access_token" not in sanitized
    assert "LEAKED123" not in sanitized["url"]
    assert "MY_TOKEN_XYZ" not in sanitized["err"]


def test_meta_oauth_flow_and_token_wizard_with_health_check(db_session: Session) -> None:
    app_secret = "a" * 32
    with _mock_meta_client() as client:
        # 1. OAuth start -> callback -> result
        started = start_facebook_oauth(
            app_id="9988776655",
            app_secret=app_secret,
            redirect_uri="https://citilap.example.com/api/connections/meta/oauth/callback",
            include_ads=True,
            client=client,
        )
        assert started["ok"] is True
        assert "ads_read" in started["url"]

        cb = handle_facebook_oauth_callback(state=started["state"], code="fb_code_123", client=client)
        assert cb["ok"] is True
        assert cb["pages"][0]["id"] == "100200300"

        polled = get_oauth_result(started["state"])
        assert polled["status"] == "ready"
        assert "user_token" not in polled  # Never leaks token to browser

        # 2. Connect Meta Page (upgrades short user token -> non-expiring page token)
        connected = connect_meta_page(
            db_session,
            page_id="100200300",
            app_id="9988776655",
            app_secret=app_secret,
            token="short_user_tok",
            callback_url="https://citilap.example.com/api/webhooks/meta",
            client=client,
        )
        assert connected["ok"] is True
        assert connected["health"]["healthy"] is True

        # Verify token stored encrypted in DB
        row = db_session.get(ExternalConnection, connected["connection_id"])
        assert row is not None
        assert row.credentials_encrypted.startswith("enc:")
        assert "perm_page_tok_123" not in row.credentials_encrypted

        # 3. Read posts works; write respects STOP_ALL
        posts = fb_page_posts(db_session, client=client)
        assert posts["ok"] is True
        assert len(posts["posts"]) == 1

        set_stop_all(db_session, enabled=True, actor="test")
        blocked_post = fb_page_post(db_session, message="Test post", client=client)
        assert blocked_post["ok"] is False
        assert blocked_post["blocked_by_stop_all"] is True

        set_stop_all(db_session, enabled=False, actor="test")
        ok_post = fb_page_post(db_session, message="Test post", client=client)
        assert ok_post["ok"] is True
        assert ok_post["post_id"] == "100200300_987654"

        # 4. Meta Ads read-only insights
        ads_conn = connect_meta_ads(db_session, label="Ads HN", access_token="ads_tok_123", client=client)
        assert ads_conn["ok"] is True
        insights = meta_ads_read_insights(db_session, date_preset="last_7d", client=client)
        assert insights["ok"] is True
        assert insights["insights"][0]["spend"] == "1500000"
        assert insights["campaigns"][0]["name"] == "ThinkPad Sinh Viên"

        # Health recheck
        hc = check_meta_page_health(db_session, connection_id=connected["connection_id"], client=client)
        assert hc["healthy"] is True


def test_private_reply_checks_page_and_receipt(db_session: Session) -> None:
    from app.connectors.meta_graph import fb_page_private_reply_comment
    from app.core.models import Account

    with _mock_meta_client() as client:
        connect_meta_page(db_session, page_id="100200300", app_id="9988776655",
                          app_secret="b" * 32, token="short_user_tok", client=client)
    conn = db_session.query(ExternalConnection).filter_by(external_id="100200300").one()
    account = db_session.get(Account, conn.account_id)
    calls = []
    responses = iter([
        httpx.Response(503, json={"error": {"message": "busy"}}),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"message_id": "mid", "recipient_id": "rid"}),
    ])

    def post(request):
        assert request.url.path.endswith("/100200300/messages")
        calls.append(json.loads(request.content)["recipient"]["comment_id"])
        return next(responses)

    with httpx.Client(transport=httpx.MockTransport(post)) as client:
        def send(page="100200300", acc=account.id):
            return fb_page_private_reply_comment(db_session, page_ref=page, account_id=acc,
                                                 comment_id="comment", message="test", client=client)

        assert not send(page=conn.label)["ok"]
        assert not send(acc="another")["ok"]
        set_stop_all(db_session, True)
        assert send()["blocked_by_stop_all"]
        set_stop_all(db_session, False)
        account.stop_flag = True
        db_session.commit()
        assert not send()["ok"]
        account.stop_flag = False
        db_session.commit()
        assert not calls
        assert send()["uncertain"]
        assert send()["uncertain"]
        assert send()["message_id"] == "mid"
        assert calls == ["comment"] * 3
        assert db_session.query(Message).filter_by(external_msg_id="mid").one().content_text == "test"


def test_meta_webhook_signature_messenger_echo_and_comments_ingestion(db_session: Session) -> None:
    app_secret = "b" * 32
    with _mock_meta_client() as client:
        connect_meta_page(
            db_session,
            page_id="100200300",
            app_id="9988776655",
            app_secret=app_secret,
            token="short_user_tok",
            client=client,
        )

    payload = {
        "object": "page",
        "entry": [
            {
                "id": "100200300",
                "messaging": [
                    {
                        "sender": {"id": "psid_cust_99"},
                        "recipient": {"id": "100200300"},
                        "message": {"mid": "m_in_1", "text": "Em cần tìm ThinkPad tầm 11 triệu học CNTT"},
                    },
                    {
                        "sender": {"id": "100200300"},
                        "recipient": {"id": "psid_cust_99"},
                        "message": {"mid": "m_echo_1", "text": "Chào em, anh Sale đang hỗ trợ trực tiếp nhé!", "is_echo": True},
                    },
                ],
                "changes": [
                    {
                        "field": "feed",
                        "value": {
                            "item": "comment",
                            "verb": "add",
                            "comment_id": "cmt_555",
                            "post_id": "100200300_111",
                            "message": "Máy này còn hàng Hà Nội không shop?",
                            "from": {"id": "user_88", "name": "Hoàng Nam"},
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")
    good_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    assert verify_meta_webhook_signature(raw, good_sig, app_secret) is True
    assert verify_meta_webhook_signature(raw, "sha256=deadbeef", app_secret) is False

    res = ingest_meta_webhook_payload(db_session, payload)
    assert res["ingested_messages"] == 2
    assert res["ingested_comments"] == 1
    assert res["human_takeovers"] == 1

    # Verify Messenger thread transitioned to HUMAN_ACTIVE on Sale echo & CustomerProfile created
    msg_conv = db_session.query(Conversation).filter(Conversation.external_thread_id == "meta_msg:100200300:psid_cust_99").one()
    assert msg_conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    prof = db_session.get(CustomerProfile, msg_conv.id)
    assert prof is not None and "ThinkPad" in prof.profile_text

    # Verify Fanpage comment ingested as separate conversation
    cmt_conv = db_session.query(Conversation).filter(Conversation.external_thread_id.like("meta_cmt:100200300:%")).one()
    assert "Hoàng Nam" in (cmt_conv.customer_name or "")


def test_zalo_agent_mcp_dedup_cli_safety_inbox_sync_and_stop_all(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home1 = tmp_path / "zalo_home_1"
    (home1 / ".zalo-agent-cli").mkdir(parents=True)
    (home1 / ".zalo-agent-cli" / "accounts.json").write_text(
        json.dumps({"accounts": [{"ownId": "zalo_uid_001"}]}), encoding="utf-8"
    )

    c1 = register_zalo_connection_record(db_session, label="Zalo Sale 1", home_dir=str(home1), own_id="zalo_uid_001")
    assert c1["ok"] is True

    # Scanning the exact same Zalo account into a second home MUST be blocked (anti-socket-eviction)
    home2 = tmp_path / "zalo_home_2"
    (home2 / ".zalo-agent-cli").mkdir(parents=True)
    (home2 / ".zalo-agent-cli" / "accounts.json").write_text(
        json.dumps({"accounts": [{"ownId": "zalo_uid_001"}]}), encoding="utf-8"
    )
    dup = register_zalo_connection_record(db_session, label="Zalo Sale 1 Dup", home_dir=str(home2), own_id="zalo_uid_001")
    assert dup["ok"] is False
    assert dup.get("duplicate") is True

    # CLI argument safety (leading dash guard + cmd.exe metacharacter rejection)
    assert check_cmd_safety(["cmd.exe", "/c", "npx.cmd", "msg", "Họp & chốt"]) is not None
    assert check_cmd_safety(["node", "npx-cli.js", "-y", "pkg", "Họp & chốt"]) is None
    argv = build_zalo_cli_argv(["msg", "send"], positionals=["uid_1", "- giảm 10%"], options=["-t", "0"])
    if argv is not None:
        assert "--" in argv

    # CLI output interpreter catches exit-0 silent failures
    ok_bad, _, err_bad = interpret_zalo_cli_result(0, "", "✗ Zalo rejected")
    assert ok_bad is False and "rejected" in err_bad
    ok_good, data_good, _ = interpret_zalo_cli_result(0, 'noise\n{"ok":true,"msgId":"999"}', "")
    assert ok_good is True and data_good["msgId"] == "999"

    # Sync Zalo messages directly into CitiLap Inbox + CustomerProfile
    synced = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=c1["connection_id"],
        raw_messages=[
            {"threadId": "z_cust_77", "msgId": "zm_1", "senderName": "Anh Tuấn", "content": "Bên shop còn Dell Latitude tầm 10 triệu không?"},
            {"threadId": "z_cust_77", "msgId": "zm_2", "senderName": "Sale 1", "content": "Dạ bên em sẵn hàng anh ạ!", "isSelf": True},
        ],
    )
    assert synced["ok"] is True
    assert synced["imported_messages"] == 2
    z_conv = db_session.query(Conversation).filter(Conversation.channel_type == ChannelType.ZALO.value).one()
    assert db_session.query(Message).filter(Message.conversation_id == z_conv.id).count() == 2

    # STOP_ALL blocks Zalo outbound sends
    set_stop_all(db_session, enabled=True, actor="test")
    blocked_send = zalo_send_message(db_session, thread_id="z_cust_77", message="Chào anh!", connection_id=c1["connection_id"])
    assert blocked_send["ok"] is False
    assert blocked_send["blocked_by_stop_all"] is True

    # Mock CLI send when STOP_ALL is off
    set_stop_all(db_session, enabled=False, actor="test")
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.run_zalo_cli_command",
        lambda *args, **kwargs: (True, {"msgId": "sent_ok_1"}, ""),
    )
    sent_ok = zalo_send_message(db_session, thread_id="z_cust_77", message="Chào anh!", connection_id=c1["connection_id"])
    assert sent_ok["ok"] is True


def test_ai_director_meta_zalo_tools_and_connections_web_ui(
    db_session: Session,
    catalog_fixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test_conn_admin_token_12345")
    director = AISalesDirector(catalog_adapter=catalog_fixture)

    # Seed one Zalo connection
    z_home = tmp_path / "z_dir_home"
    z_home.mkdir()
    register_zalo_connection_record(db_session, label="Zalo Director Test", home_dir=str(z_home), own_id="z_dir_1")

    # AI Director readonly tools work in SEMI_AUTO
    r_pages = director.execute_tool(db_session, tool_name="meta_list_pages", arguments={}, autonomy_level="SEMI_AUTO")
    assert r_pages["ok"] is True
    r_zalo = director.execute_tool(
        db_session,
        tool_name="zalo_read_inbox_or_threads",
        arguments={"mode": "connections"},
        autonomy_level="SEMI_AUTO",
    )
    assert r_zalo["ok"] is True
    assert r_zalo["connections_count"] == 1

    # AI Director write tools respect STOP_ALL
    set_stop_all(db_session, enabled=True, actor="test")
    r_blocked = director.execute_tool(
        db_session,
        tool_name="zalo_send_message_safe",
        arguments={"thread_id": "t1", "message": "Hi"},
        autonomy_level="FULL_AUTO",
    )
    assert r_blocked["ok"] is False and r_blocked["blocked_by_stop_all"] is True

    # HTTP /connections UI + Meta Webhook GET verify + Privacy Policy page
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        csrf = issue_csrf_token(settings.admin_api_token)
        sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.cookies.set(SESSION_COOKIE_NAME, sess)

        for tab in ("meta", "ads", "zalo"):
            resp = client.get(f"/connections?tab={tab}", headers={"Accept": "text/html"})
            assert resp.status_code == 200
            assert "Kết nối" in resp.text

        # Public privacy policy page for Meta App Live mode
        priv = client.get("/api/connections/meta/privacy")
        assert priv.status_code == 200
        assert "Chính sách Quyền riêng tư" in priv.text

        # Meta Webhook GET challenge verification
        ok_ver = client.get(
            f"/api/webhooks/meta?hub.mode=subscribe&hub.verify_token={settings.meta_webhook_verify_token}&hub.challenge=CHALLENGE_OK"
        )
        assert ok_ver.status_code == 200
        assert ok_ver.text == "CHALLENGE_OK"

        bad_ver = client.get("/api/webhooks/meta?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=NO")
        assert bad_ver.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_meta_messenger_human_agent_7day_fallback_and_multipart_image_upload(db_session, tmp_path):
    """Human Sale replies retry 24h window rejections (2018278/#10) with HUMAN_AGENT tag; AI never uses HUMAN_AGENT."""
    from app.connectors.meta_graph import (
        connect_meta_page,
        fb_page_send_messenger_image,
        fb_page_send_messenger_reply,
    )

    calls: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/oauth/access_token" in url:
            return httpx.Response(200, json={"access_token": "LONG_USER_TOK"})
        if "/debug_token" in url:
            return httpx.Response(
                200,
                json={"data": {"is_valid": True, "type": "PAGE", "scopes": ["pages_messaging", "pages_manage_metadata", "pages_read_engagement"]}},
            )
        if request.url.path.endswith("/1263399453516317") and request.method == "GET":
            return httpx.Response(200, json={"id": "1263399453516317", "name": "CitiLap Ultrabook", "access_token": "PAGE_TOK_1"})
        if "/subscribed_apps" in url:
            return httpx.Response(200, json={"success": True, "data": [{"id": "111222333"}]})
        if "/subscriptions" in url:
            return httpx.Response(200, json={"success": True, "data": [{"object": "page", "active": True}]})
        if request.url.path.endswith("/1263399453516317/messages"):
            ctype = request.headers.get("content-type", "")
            raw = request.content.decode("utf-8", errors="replace")
            if "multipart/form-data" in ctype:
                is_tag = 'name="tag"' in raw and "HUMAN_AGENT" in raw
                calls.append({"kind": "multipart", "human_agent": is_tag})
                if not is_tag:
                    return httpx.Response(
                        400,
                        json={"error": {"code": 10, "error_subcode": 2018278, "message": "(#10) Outside 24h window"}},
                    )
                return httpx.Response(200, json={"recipient_id": "29122101337432311", "message_id": "m_img_7d_ok"})
            body = json.loads(raw)
            is_tag = body.get("messaging_type") == "MESSAGE_TAG" and body.get("tag") == "HUMAN_AGENT"
            calls.append({"kind": "json", "body": body, "human_agent": is_tag})
            if not is_tag:
                return httpx.Response(
                    400,
                    json={"error": {"code": 10, "error_subcode": 2018278, "message": "(#10) Outside 24h window"}},
                )
            return httpx.Response(200, json={"recipient_id": "29122101337432311", "message_id": "m_txt_7d_ok"})
        return httpx.Response(200, json={"data": []})

    with httpx.Client(transport=httpx.MockTransport(_handler)) as cli:
        c_res = connect_meta_page(
            db_session,
            page_id="1263399453516317",
            app_id="111222333",
            app_secret="a" * 32,
            token="PAGE_TOK_1",
            callback_url="https://auto.citilap.vn/api/webhooks/meta",
            client=cli,
        )
        assert c_res["ok"] is True

        # 1. AI reply (use_human_agent_tag=False) MUST NOT retry with HUMAN_AGENT
        calls.clear()
        ai_res = fb_page_send_messenger_reply(
            db_session,
            recipient_psid="29122101337432311",
            message="AI auto reply",
            page_ref="1263399453516317",
            use_human_agent_tag=False,
            client=cli,
        )
        assert ai_res["ok"] is False
        assert len(calls) == 1 and calls[0]["human_agent"] is False

        # 2. Human Sale reply (use_human_agent_tag=True) retries once with HUMAN_AGENT and succeeds!
        calls.clear()
        hum_res = fb_page_send_messenger_reply(
            db_session,
            recipient_psid="29122101337432311",
            message="hello bạn ?",
            page_ref="1263399453516317",
            use_human_agent_tag=True,
            client=cli,
        )
        assert hum_res["ok"] is True and hum_res["message_id"] == "m_txt_7d_ok"
        assert [c["human_agent"] for c in calls] == [False, True]

        # 3. Direct multipart local image upload (without R2/Tunnel HTTPS URL) + HUMAN_AGENT 7d fallback!
        calls.clear()
        local_png = tmp_path / "spec_card_1346.png"
        local_png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        img_res = fb_page_send_messenger_image(
            db_session,
            recipient_psid="29122101337432311",
            image_url="",
            image_path=local_png,
            page_ref="1263399453516317",
            use_human_agent_tag=True,
            client=cli,
        )
        assert img_res["ok"] is True and img_res["message_id"] == "m_img_7d_ok"
        assert [c["kind"] for c in calls] == ["multipart", "multipart"]
        assert [c["human_agent"] for c in calls] == [False, True]
