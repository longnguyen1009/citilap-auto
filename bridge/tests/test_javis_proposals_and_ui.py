"""Offline tests for P1/P2 Javis OS proposals & Javis-inspired UI upgrades in CitiLap Auto."""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.autosale.ai_director import AISalesDirector
from app.autosale.direct_webhooks import (
    execute_direct_webhook,
    upsert_direct_webhook_rule,
)
from app.brain import (
    build_compact_wiki_map,
    ensure_brain_scaffold,
    get_brain_root,
    query_wiki_sections,
)
from app.brain.learner import _collect_recent_citilap_digest
from app.config import settings
from app.connectors.pancake_chat import (
    get_pancake_chat_ai_enabled,
    ingest_pancake_webhook_payload,
    set_pancake_chat_ai_enabled,
)
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    SystemFlag,
    utcnow,
)
from app.notify import notifier
from app.supervisor import detect_available_browser_channel


def test_telegram_tap_buttons_and_webhook_approve_reject(
    db_session, catalog_fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import app as fastapi_app
    from app.api import state as api_state
    from app.db import get_db

    monkeypatch.setattr(settings, "telegram_chat_id", "99881122")
    monkeypatch.setattr(notifier, "chat_id", "99881122")

    director = AISalesDirector(catalog_adapter=catalog_fixture)
    res_cycle = director.run_autonomous_cycle(
        db_session,
        goal="Phân tích kho và đề xuất hành động",
        autonomy_level="ADVISORY",
    )
    assert res_cycle["ok"] is True
    proposed_ids = [d["id"] for d in res_cycle["decisions"] if d["status"] == "PROPOSED"]
    assert len(proposed_ids) >= 1
    dec_id = proposed_ids[0]

    # Verify Telegram payload included inline_keyboard tap buttons
    assert any(
        isinstance(p.get("reply_markup"), dict)
        and "inline_keyboard" in p["reply_markup"]
        and f"director:approve:{dec_id}" in json.dumps(p["reply_markup"])
        for p in notifier.sent_payloads
    )

    def _override_get_db():
        yield db_session

    monkeypatch.setattr(api_state, "catalog_adapter", catalog_fixture)
    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)

        # Stranger chat_id is rejected fail-closed
        r_bad = client.post(
            "/api/webhooks/telegram",
            json={
                "callback_query": {
                    "id": "cq_bad",
                    "from": {"id": "777777"},
                    "message": {"chat": {"id": "777777"}},
                    "data": f"director:approve:{dec_id}",
                }
            },
        )
        assert r_bad.status_code == 403

        # Owner approves via Telegram tap button
        r_ok = client.post(
            "/api/webhooks/telegram",
            json={
                "callback_query": {
                    "id": "cq_ok",
                    "from": {"id": "99881122"},
                    "message": {"chat": {"id": "99881122"}},
                    "data": f"director:approve:{dec_id}",
                }
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        dec_row = db_session.get(AIAgentDecision, dec_id)
        assert dec_row is not None
        assert dec_row.status == "APPROVED"

        # Test reject path on a second PROPOSED decision
        if len(proposed_ids) >= 2:
            dec_id_2 = proposed_ids[1]
            r_rej = client.post(
                "/api/webhooks/telegram",
                json={
                    "callback_query": {
                        "id": "cq_rej",
                        "from": {"id": "99881122"},
                        "message": {"chat": {"id": "99881122"}},
                        "data": f"director:reject:{dec_id_2}",
                    }
                },
            )
            assert r_rej.status_code == 200
            dec_row_2 = db_session.get(AIAgentDecision, dec_id_2)
            assert dec_row_2 is not None
            assert dec_row_2.status == "REJECTED"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_detect_available_browser_channel() -> None:
    info = detect_available_browser_channel()
    assert set(info.keys()) == {"channel", "label", "executable_found"}
    assert info["channel"] in ("chrome", "msedge", None)


def test_pancake_per_chat_ai_toggle(db_session, monkeypatch: pytest.MonkeyPatch) -> None:
    acc = Account(
        id="acc_pk_toggle",
        name="Pancake Toggle",
        persona_id="sale_1",
        channel_type=ChannelType.FANPAGE.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
        created_at=utcnow(),
    )
    db_session.add(acc)
    conn = ExternalConnection(
        id="conn_pk_toggle",
        connector_type="pancake_chat",
        label="Pancake Shop",
        external_id="pk_page_1",
        account_id=acc.id,
        perm_level="full",
        comment_mode="off",
        enabled=True,
        status="CONNECTED",
        home_dir="",
        credentials_encrypted=encrypt_credentials_dict({"page_access_token": "tok_pk"}),
        meta_json="{}",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add(conn)
    db_session.commit()

    import app.autosale.inbox_pro as inbox_pro_mod

    triggered: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        inbox_pro_mod,
        "trigger_ai_for_inbound_conversation",
        lambda db, *, conversation_id, customer_text, event_id=None, commit=True: (
            triggered.append((conversation_id, event_id)) or {"ok": True}
        ),
    )

    thread_key = "pancake:pk_page_1:conv_pk_99"
    assert get_pancake_chat_ai_enabled(thread_key) is True
    set_pancake_chat_ai_enabled(thread_key, False)
    assert get_pancake_chat_ai_enabled(thread_key) is False

    ingest_pancake_webhook_payload(
        db_session,
        {
            "page_id": "pk_page_1",
            "conversation_id": "conv_pk_99",
            "sender": {"id": "cust_1", "name": "Khách Pancake"},
            "message": {"id": "m_pk_off_1", "inserted_at": utcnow().isoformat(), "text": "Còn máy Dell không shop?"},
        },
    )
    assert triggered == []

    # Re-enable AI. Undated history must not trigger an automatic reply.
    set_pancake_chat_ai_enabled(thread_key, True)
    ingest_pancake_webhook_payload(
        db_session,
        {
            "page_id": "pk_page_1",
            "conversation_id": "conv_pk_99",
            "sender": {"id": "cust_1", "name": "Khách Pancake"},
            "message": {"id": "m_pk_on_2", "text": "Alo shop tư vấn giúp mình"},
        },
    )
    assert triggered == []
    ingest_pancake_webhook_payload(
        db_session,
        {
            "page_id": "pk_page_1",
            "conversation_id": "conv_pk_99",
            "sender": {"id": "cust_1", "name": "Khách Pancake"},
            "message": {"id": "m_pk_on_3", "inserted_at": utcnow().isoformat(), "text": "Còn máy Dell không?"},
        },
    )
    assert len(triggered) == 1


def test_direct_webhook_zero_token_execution_and_security(
    db_session, catalog_fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import app as fastapi_app
    from app.api import state as api_state
    from app.db import get_db

    rule = upsert_direct_webhook_rule(
        name="Báo cáo kho từ web",
        tool_name="analyze_catalog_and_demand",
        rule_id="wh_radar_01",
        secret="wh_secret_12345",
        default_args={"days": 7},
    )
    assert rule["ok"] is True

    # Direct function call checks secret & STOP_ALL
    st_bad, _ = execute_direct_webhook(
        db_session,
        rule_id="wh_radar_01",
        provided_secret="wrong",
        payload={},
        catalog_adapter=catalog_fixture,
    )
    assert st_bad == 401

    def _override_get_db():
        yield db_session

    monkeypatch.setattr(api_state, "catalog_adapter", catalog_fixture)
    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)
        res = client.post(
            "/api/webhooks/direct/wh_radar_01",
            headers={"X-CitiLap-Webhook-Secret": "wh_secret_12345"},
            json={"days": 14},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["tokens_used"] == 0
        assert body["tool_name"] == "analyze_catalog_and_demand"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)

    # STOP_ALL blocks direct zalo_oa_send_message
    upsert_direct_webhook_rule(
        name="Gửi Zalo OA",
        tool_name="zalo_oa_send_message",
        rule_id="wh_zoa_01",
        secret="zoa_sec_1",
    )
    flag = db_session.get(SystemFlag, "STOP_ALL")
    assert flag is not None
    flag.value = "TRUE"
    db_session.commit()
    st_stop, body_stop = execute_direct_webhook(
        db_session,
        rule_id="wh_zoa_01",
        provided_secret="zoa_sec_1",
        payload={"user_id": "u1", "message": "Hi"},
        catalog_adapter=catalog_fixture,
    )
    assert st_stop == 200
    assert body_stop["blocked_by_stop_all"] is True
    flag.value = "FALSE"
    db_session.commit()


def test_javis_wiki_recall_map_and_owner_only_learning_guard(db_session) -> None:
    root = get_brain_root("Javis Wiki Test", auto_init=True)
    ensure_brain_scaffold(root)
    (root / "wiki" / "Bao-hanh-Test.md").write_text(
        "# Bảo hành\n\n## Chính sách đổi trả\nBao test 15 ngày 1 đổi 1.\nLink hỏng [[Trang-khong-ton-tai]].\n\n"
        "## Cài đặt phần mềm\nHỗ trợ cài Windows và Office miễn phí trọn đời.\n",
        encoding="utf-8",
    )

    recall = query_wiki_sections(root, "doi tra 15 ngay", max_chars=2400)
    assert recall["ok"] is True
    assert len(recall["matches"]) >= 1
    assert "Bao test 15 ngày" in recall["text"]

    wmap = build_compact_wiki_map(root)
    assert wmap["ok"] is True
    assert wmap["page_count"] >= 1
    assert any("Trang-khong-ton-tai" in b for b in wmap["broken_links"])

    # Owner-only self-learning guard: AI_AUTO-only conversations are ignored, HUMAN_CHATWOOT is kept
    conv_ai = Conversation(
        id="conv_ai_only_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id="acc_fanpage",
        external_thread_id=f"meta_msg:1:{uuid.uuid4().hex[:6]}",
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    conv_human = Conversation(
        id="conv_human_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id="acc_fanpage",
        external_thread_id=f"meta_msg:1:{uuid.uuid4().hex[:6]}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="WON",
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([conv_ai, conv_human])
    db_session.flush()
    db_session.add_all(
        [
            Message(
                id="m_ai_only_c",
                conversation_id=conv_ai.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage",
                external_msg_id="m_ao_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Hỏi laptop AI_ONLY_SHOULD_SKIP",
                created_at=utcnow(),
            ),
            Message(
                id="m_ai_only_b",
                conversation_id=conv_ai.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage",
                external_msg_id="m_ao_2",
                sender_origin=SenderOrigin.AI.value,
                content_text="BOT_DRAFT_SHOULD_NOT_LEARN",
                created_at=utcnow(),
            ),
            Message(
                id="m_hum_c",
                conversation_id=conv_human.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage",
                external_msg_id="m_ho_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Mình chốt Dell 5420 nhé",
                created_at=utcnow(),
            ),
            Message(
                id="m_hum_s",
                conversation_id=conv_human.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage",
                external_msg_id="m_ho_2",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text="Dạ em lên đơn giao ngay cho anh ạ",
                created_at=utcnow(),
            ),
        ]
    )
    db_session.commit()

    digest = _collect_recent_citilap_digest(db_session)
    assert "BOT_DRAFT_SHOULD_NOT_LEARN" not in digest
    assert "Dạ em lên đơn giao ngay cho anh ạ" in digest


def test_javis_ui_theme_toggle_and_needs_you_cards(
    db_session, catalog_fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import app as fastapi_app
    from app.api import state as api_state
    from app.db import get_db

    # Create a PROPOSED decision so AI Hub renders the actionable "Cần bạn quyết định" card
    db_session.add(
        AIAgentDecision(
            id="dec_ui_test_1",
            cycle_id="cyc_ui_1",
            tool_name="draft_proactive_outreach",
            decision_type="PROPOSED_ACTION",
            reasoning="Khách cũ tìm Dell 5420 đang sẵn hàng tại kho",
            payload_json="{}",
            execution_mode="ADVISORY",
            status="PROPOSED",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    def _override_get_db():
        yield db_session

    monkeypatch.setattr(settings, "admin_api_token", "ui-test-token")
    monkeypatch.setattr(api_state, "catalog_adapter", catalog_fixture)
    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)
        headers = {"Authorization": "Bearer ui-test-token"}

        r_home = client.get("/", headers=headers)
        assert r_home.status_code == 200
        assert 'id="theme-toggle-btn"' in r_home.text
        assert "citilap.theme" in r_home.text

        r_hub = client.get("/ai-hub?tab=director", headers=headers)
        assert r_hub.status_code == 200
        assert "Cần bạn quyết định" in r_hub.text
        assert "Duyệt để chạy" in r_hub.text
        assert "/api/ai-director/decisions/dec_ui_test_1/approve" in r_hub.text
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
