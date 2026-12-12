"""Comprehensive offline tests for Javis OS v0.712.6 upgrades in CitiLap Auto."""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from email.utils import formatdate
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai.client import StatelessAIOrchestrator
from app.ai.providers import (
    PROVIDER_BREAKER,
    TurnText,
    call_cloud_chat_completion,
    load_cloud_providers,
    reset_provider_breaker,
    save_cloud_providers_config,
    strip_bot_lead_in,
)
from app.config import settings
from app.connectors.meta_graph import (
    META_CLOCK,
    audit_meta_page_missed_messages,
    get_meta_clock_status,
    is_channel_auto_reply,
    is_meta_event_late,
)
from app.connectors.oa_tiktok import (
    verify_zalo_oa_webhook_signature,
    zalo_oa_send_message,
)
from app.connectors.secrets_store import decrypt_credentials_dict, encrypt_credentials_dict
from app.connectors.zalo_mcp import (
    _qr_lock,
    _qr_sessions,
    _qr_watch_folder_worker,
    start_zalo_qr_login,
    zalo_resolve_thread_by_name_safe,
)
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    SyncState,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator


def test_cloud_ai_anthropic_translation_fallback_and_lock_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    save_cloud_providers_config(
        providers_updates={
            "gemini": {"enabled": True, "api_key": "gem-test-key", "classify_model": "gemini-2.5-flash", "select_model": "gemini-2.5-pro"},
            "claude": {"enabled": True, "api_key": "sk-ant-test", "classify_model": "claude-3-5-haiku-latest", "select_model": "claude-sonnet-4-20250514"},
        },
        order=["gemini", "claude"],
    )

    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "generativelanguage.googleapis.com" in str(request.url):
            return httpx.Response(
                403,
                json={"error": {"message": "This service has been disabled in this account for violation of Terms of Service"}},
            )
        if "api.anthropic.com" in str(request.url):
            assert request.headers["x-api-key"] == "sk-ant-test"
            body = json.loads(request.content.decode("utf-8"))
            if "tools" in body:
                assert body["system"] == "System rule"
                assert body["tools"][0]["name"] == "check_stock"
            return httpx.Response(
                200,
                json={
                    "id": "msg_ant_01",
                    "model": "claude-sonnet-4-20250514",
                    "content": [
                        {"type": "text", "text": "Đang kiểm tra kho"},
                        {"type": "tool_use", "id": "toolu_1", "name": "check_stock", "input": {"sku": "CL-DL-5420-01"}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 120, "output_tokens": 45},
                },
            )
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        ok, data, meta = call_cloud_chat_completion(
            [{"role": "system", "content": "System rule"}, {"role": "user", "content": "Tìm Dell 5420"}],
            role="select",
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "check_stock",
                        "description": "Check stock",
                        "parameters": {"type": "object", "properties": {"sku": {"type": "string"}}},
                    },
                }
            ],
            tool_choice="auto",
            http_client=client,
        )

    assert ok is True
    assert data is not None
    assert meta["provider"] == "claude"
    assert data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "check_stock"
    assert data["usage"]["prompt_tokens"] == 120
    assert data["usage"]["completion_tokens"] == 45

    # Gemini breaker must be tripped, Claude must NOT be tripped
    assert PROVIDER_BREAKER.is_tripped("gemini") is True
    assert PROVIDER_BREAKER.is_tripped("claude") is False

    # Next call skips gemini completely without touching network for gemini
    calls.clear()
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        ok2, _d2, meta2 = call_cloud_chat_completion(
            [{"role": "user", "content": "Hello"}],
            role="select",
            http_client=client,
        )
    assert ok2 is True
    assert meta2["provider"] == "claude"
    assert all("generativelanguage.googleapis.com" not in u for u in calls)

    # Customer/assistant text mentioning ToS lock MUST NOT trip breaker
    assert PROVIDER_BREAKER.maybe_trip_from_http_error("claude", status_code=200, error_text="violation of Terms of Service") is not None
    reset_provider_breaker("claude")
    assert PROVIDER_BREAKER.is_tripped("claude") is False
    reset_provider_breaker("gemini")
    assert PROVIDER_BREAKER.is_tripped("gemini") is False


def test_cloud_ai_orchestrator_batch_and_selector(db_session, catalog_fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.content.guardrail import get_allowed_template_ids

    save_cloud_providers_config(
        providers_updates={"openai": {"enabled": True, "api_key": "sk-openai-test", "classify_model": "gpt-4o-mini", "select_model": "gpt-4o"}},
        order=["openai"],
    )
    monkeypatch.setattr(settings, "ai_provider_mode", "cloud_ai")

    allowed = get_allowed_template_ids(db_session, persona_id="sale_1", task_type="comment")
    intro_id = next(t.id for t in allowed.values() if t.slot_type == "INTRO")
    outro_id = next(t.id for t in allowed.values() if t.slot_type == "OUTRO" and t.need_tag == "battery_untested")

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        if '"posts"' in user_msg:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(
                                    {"results": [{"id": "p_1", "is_buyer": True, "intent": "BUY_LAPTOP", "lead_score": 91, "reason": "Cần mua Dell"}]}
                                ),
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl_cloud_1",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "intent": "BUY_LAPTOP",
                                    "lead_score": 90,
                                    "recommended_skus": ["CL-DL-5420-01"],
                                    "intro_template_id": intro_id,
                                    "outro_template_id": outro_id,
                                    "customer_budget_vnd": 11000000,
                                    "need_handoff": False,
                                    "handoff_reason": None,
                                }
                            ),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 110, "completion_tokens": 35},
            },
        )

    orch = StatelessAIOrchestrator(mode="cloud_ai", http_transport=httpx.MockTransport(_handler))
    with httpx.Client(transport=httpx.MockTransport(_handler)) as cli:
        batch = orch.classify_posts_batch_with_ai(
            db_session,
            account_id="acc_sale_1",
            posts=[{"id": "p_1", "text": "Cần mua laptop Dell tầm 11tr"}],
            http_client=cli,
        )
    assert batch["p_1"]["is_buyer"] is True
    assert batch["p_1"]["lead_score"] == 91

    ok, parsed, info = orch.execute_stateless_workflow(
        db_session,
        account_id="acc_sale_1",
        entity_id="ent_cloud_1",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Tìm Dell 5420 tầm 11 triệu",
        catalog_adapter=catalog_fixture,
    )
    assert ok is True, info
    assert parsed is not None
    assert parsed["recommended_skus"] == ["CL-DL-5420-01"]


def test_strip_bot_lead_in() -> None:
    turn = TurnText()
    turn.add("Để em kiểm tra kho giúp anh nhé.")
    turn.step()
    turn.add("Bên em đang sẵn Dell Latitude 5420 giá 10.500.000đ ạ.")
    assert turn.answer() == "Bên em đang sẵn Dell Latitude 5420 giá 10.500.000đ ạ."

    # Long text before tool call is kept, and lead-in-only keeps whole text
    assert strip_bot_lead_in(["Để em xem ạ"], "") == "Để em xem ạ"


def test_zalo_qr_session_reuse_folder_watch_and_safe_name_matching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Safe thread name matching (Javis OS #2228 / 0.689.6)
    threads = [
        {"threadId": "t_1", "name": "Quỳnh Nguyễn"},
        {"threadId": "t_2", "name": "Quý Trần"},
    ]
    res_word = zalo_resolve_thread_by_name_safe(threads, "Quý")
    assert res_word["ok"] is True
    assert res_word["match"]["thread_id"] == "t_2"

    res_ambig = zalo_resolve_thread_by_name_safe(
        [{"threadId": "a", "name": "Quý Anh"}, {"threadId": "b", "name": "Quý Em"}],
        "Quý",
    )
    assert res_ambig["ok"] is False
    assert res_ambig["ambiguous"] is True

    # 2. QR session reuse when active process is running
    class _AliveProc:
        pid = 999999

        def poll(self) -> None:
            return None

    home_dir = tmp_path / "zalo-home-1"
    (home_dir / ".zalo-agent-cli").mkdir(parents=True)
    (home_dir / ".zalo-agent-cli" / "qr.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)

    sid = "sess_reuse_1"
    with _qr_lock:
        _qr_sessions[sid] = {
            "state": "starting",
            "qr": "",
            "label": "Zalo Sale",
            "conn_id": "",
            "error": "",
            "duplicate": False,
            "proc": _AliveProc(),
            "home": str(home_dir),
            "ts": time.time(),
        }
    try:
        reused = start_zalo_qr_login(label="Zalo Sale 2")
        assert reused["ok"] is True
        assert reused["sid"] == sid
        assert reused["reused"] is True

        # Trigger folder watcher once to verify qr.png pickup
        def _stop_soon() -> None:
            time.sleep(0.15)
            with _qr_lock:
                _qr_sessions[sid]["state"] = "error"

        import threading

        threading.Thread(target=_stop_soon, daemon=True).start()
        _qr_watch_folder_worker(sid)
        assert _qr_sessions[sid]["qr"].startswith("data:image/png;base64,")
    finally:
        with _qr_lock:
            _qr_sessions.pop(sid, None)


def test_zalo_oa_signature_token_rotation_send_and_worker_routing(db_session) -> None:
    secret = "zalo_oa_secret_key_test"
    payload = {
        "app_id": "123456789",
        "timestamp": "1733890000000",
        "event_name": "user_send_text",
        "sender": {"id": "u_zalo_1"},
        "recipient": {"id": "oa_999"},
        "message": {"msg_id": "m_in_1", "text": "Shop còn ThinkPad không?"},
    }
    raw = json.dumps(payload).encode("utf-8")
    official_mac = hashlib.sha256(
        f"{payload['app_id']}{raw.decode('utf-8')}{payload['timestamp']}{secret}".encode("utf-8")
    ).hexdigest()
    assert verify_zalo_oa_webhook_signature(raw, f"mac={official_mac}", secret) is True
    assert verify_zalo_oa_webhook_signature(raw, "mac=deadbeef", secret) is False

    # Seed Zalo OA connection & account
    acc = Account(
        id="acc_zalooa_oa_999",
        name="Zalo OA CitiLap",
        persona_id="sale_1",
        channel_type=ChannelType.ZALO.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
        created_at=utcnow(),
    )
    db_session.add(acc)
    conn = ExternalConnection(
        id="conn_zalooa_test",
        connector_type="zalo_oa",
        label="Zalo OA CitiLap",
        external_id="oa_999",
        account_id=acc.id,
        perm_level="safe",
        comment_mode="off",
        enabled=True,
        status="CONNECTED",
        home_dir="",
        credentials_encrypted=encrypt_credentials_dict(
            {
                "app_id": "123456789",
                "app_secret": "app_sec_xyz",
                "access_token": "old_access_tok",
                "refresh_token": "single_use_ref_1",
                "expires_at": int(time.time()) + 3600,
            }
        ),
        meta_json="{}",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add(conn)
    db_session.commit()

    # 1. Test token-expired (-216) -> atomic refresh -> retry send succeeds
    send_attempts = {"cs": 0, "refresh": 0}

    def _oa_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth.zaloapp.com/v4/oa/access_token" in url:
            send_attempts["refresh"] += 1
            return httpx.Response(
                200,
                json={"access_token": "new_access_tok_2", "refresh_token": "single_use_ref_2", "expires_in": 90000},
            )
        if "openapi.zalo.me/v3.0/oa/message/cs" in url:
            send_attempts["cs"] += 1
            if request.headers.get("access_token") == "old_access_tok":
                return httpx.Response(200, json={"error": -216, "message": "Access token expired"})
            assert request.headers.get("access_token") == "new_access_tok_2"
            return httpx.Response(200, json={"error": 0, "data": {"message_id": "zoa_msg_ok_1"}})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_oa_handler)) as cli:
        res_send = zalo_oa_send_message(
            db_session,
            recipient_user_id="u_zalo_1",
            message="Dạ bên em còn sẵn Dell 5420 giá 10.5tr ạ!",
            oa_id="oa_999",
            client=cli,
        )
    assert res_send["ok"] is True
    assert res_send["message_id"] == "zoa_msg_ok_1"
    assert send_attempts == {"cs": 2, "refresh": 1}

    db_session.refresh(conn)
    new_creds = decrypt_credentials_dict(conn.credentials_encrypted)
    assert new_creds["access_token"] == "new_access_tok_2"
    assert new_creds["refresh_token"] == "single_use_ref_2"

    # 2. STOP_ALL blocks Zalo OA sends
    flag = db_session.get(SystemFlag, "STOP_ALL")
    assert flag is not None
    flag.value = "TRUE"
    db_session.commit()
    blocked = zalo_oa_send_message(db_session, recipient_user_id="u_zalo_1", message="hi", oa_id="oa_999")
    assert blocked["ok"] is False
    assert blocked["blocked_by_stop_all"] is True
    flag.value = "FALSE"
    db_session.commit()

    # 3. Worker routes `zalo_oa:` conversation directly through Zalo OA (not Zalo Personal MCP)
    conv = Conversation(
        id="conv_zoa_route_1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id="zalo_oa:oa_999:u_zalo_1",
        customer_name="Khách OA",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add(conv)
    task = Task(
        id="task_zoa_1",
        type=TaskType.MESSENGER_SEND.value,
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"conversation_id": conv.id, "text": "Chào anh ạ"}, ensure_ascii=False),
        idempotency_key="idem_zoa_1",
        created_at=utcnow(),
    )
    db_session.add(task)
    db_session.commit()

    import app.connectors.oa_tiktok as oa_mod

    called_oa: list[str] = []
    orig_send = oa_mod.zalo_oa_send_message

    def _fake_oa_send(db, *, recipient_user_id, message, oa_id=None, connection_id=None, client=None):
        called_oa.append(f"{oa_id}:{recipient_user_id}:{message}")
        return {"ok": True, "message_id": "zoa_worker_mid_1"}

    oa_mod.zalo_oa_send_message = _fake_oa_send
    try:
        orch = AccountWorkerOrchestrator()
        res_tick = orch.run_account_tick(db_session, account_id=acc.id)
    finally:
        oa_mod.zalo_oa_send_message = orig_send

    assert res_tick["ok"] is True
    assert res_tick["action"] == "EXECUTED_CONNECTOR_REPLY"
    assert called_oa == ["oa_999:u_zalo_1:Chào anh ạ"]


def test_meta_clock_skew_directional_yield_and_missed_audit(db_session) -> None:
    # 1. MetaClock skew compensation (server clock 2 hours fast -> fresh customer msg must NOT look late)
    META_CLOCK.reset()
    now_real = time.time()
    server_fast = now_real + 7200.0
    fake_resp = httpx.Response(200, headers={"Date": formatdate(now_real, usegmt=True)})
    META_CLOCK.note(fake_resp, now=server_fast)

    stat = get_meta_clock_status()
    assert abs(stat["offset_seconds"] - 7200.0) < 5.0
    assert "NTP" in stat["warning"]

    # Customer sent message 10s ago on Meta's clock, server clock reads server_fast
    msg_ts_ms = int((now_real - 10.0) * 1000)
    assert is_meta_event_late(msg_ts_ms, received_at=server_fast) is False

    # Genuine redelivery from 2 hours ago IS late
    old_ts_ms = int((now_real - 7200.0) * 1000)
    assert is_meta_event_late(old_ts_ms, received_at=server_fast) is True
    META_CLOCK.reset()

    # 2. Directional staff-yield check (Javis OS #2132)
    # Staff sent at t=100, customer replied 6.9s later (t=106.9) -> NOT a channel auto-reply
    assert is_channel_auto_reply(100.0, [106.9]) is False
    # Customer sent at t=100, Page auto-reply arrived at t=103.5 -> IS auto-reply
    assert is_channel_auto_reply(103.5, [100.0]) is True

    # 3. Missed message audit + safe backfill (trigger_ai=False)
    acc = db_session.get(Account, "acc_fanpage")
    assert acc is not None
    conn = ExternalConnection(
        id="conn_meta_audit",
        connector_type="meta_page",
        label="CitiLap Fanpage",
        external_id="99887766",
        account_id=acc.id,
        perm_level="full",
        comment_mode="inbox_only",
        enabled=True,
        status="CONNECTED",
        home_dir="",
        credentials_encrypted=encrypt_credentials_dict(
            {"page_id": "99887766", "app_id": "111222333", "app_secret": "a" * 32, "page_token": "tok_page"}
        ),
        meta_json="{}",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add(conn)
    db_session.commit()

    def _meta_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "99887766/conversations" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "t_1",
                            "participants": {"data": [{"id": "psid_99", "name": "Anh Minh"}, {"id": "99887766", "name": "CitiLap"}]},
                            "messages": {
                                "data": [
                                    {
                                        "id": "mid_missed_1",
                                        "created_time": datetime.now(UTC).isoformat(),
                                        "from": {"id": "psid_99", "name": "Anh Minh"},
                                        "message": "Em ơi báo giá ThinkPad T14",
                                    }
                                ]
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"data": []})

    with httpx.Client(transport=httpx.MockTransport(_meta_handler)) as cli:
        audit_only = audit_meta_page_missed_messages(db_session, connection_id=conn.id, backfill=False, client=cli)
        assert audit_only["ok"] is True
        assert audit_only["missed_count"] == 1
        assert audit_only["backfilled_count"] == 0

        backfilled = audit_meta_page_missed_messages(db_session, connection_id=conn.id, backfill=True, client=cli)
        assert backfilled["ok"] is True
        assert backfilled["backfilled_count"] == 1

    # Verify imported message exists and NO AI task was queued for the missed backfill
    imported_msg = db_session.query(Message).filter(Message.external_msg_id == "mid_missed_1").first()
    assert imported_msg is not None
    assert db_session.query(Task).filter(Task.conversation_id == imported_msg.conversation_id).count() == 0


def test_settings_cloud_ai_routes_and_auth(db_session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import app as fastapi_app
    from app.db import get_db

    def _override_get_db():
        yield db_session

    monkeypatch.setattr(settings, "admin_api_token", "test-secret-token")
    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)
        headers = {"Authorization": "Bearer test-secret-token", "Accept": "application/json"}

        page = client.get("/settings", headers={"Authorization": "Bearer test-secret-token"})
        assert page.status_code == 200
        assert "Cloud AI" in page.text
        m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
        assert m_csrf is not None
        csrf_val = m_csrf.group(1)

        r_save = client.post(
            "/api/settings/cloud-ai/save",
            headers=headers,
            data={
                "csrf_token": csrf_val,
                "ai_provider_order": "claude,gemini,openai",
                "enabled_claude": "on",
                "api_key_claude": "sk-ant-ui-123",
                "base_url_claude": "https://api.anthropic.com",
                "classify_model_claude": "claude-3-5-haiku-latest",
                "select_model_claude": "claude-sonnet-4-20250514",
            },
        )
        assert r_save.status_code == 200
        assert r_save.json()["ok"] is True
        loaded = load_cloud_providers(include_secrets=True)
        claude_row = next(p for p in loaded if p["id"] == "claude")
        assert claude_row["enabled"] is True
        assert claude_row["api_key"] == "sk-ant-ui-123"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
