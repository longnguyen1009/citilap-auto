"""Offline test suite for Javis OS 0.684–0.712 Zalo/Pancake upgrades & Self-Reasoning Chat-Reading Second Brain."""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_session_cookie_value,
)
from app.autosale.ai_director import AISalesDirector
from app.brain import (
    ask_brain_with_reasoning,
    get_brain_root,
    get_reasoning_state,
    list_reasoning_episodes,
    revert_last_learn,
    run_chat_reasoning_cycle,
)
from app.config import settings
from app.connectors import (
    check_pancake_connection_health,
    connect_pancake_chat,
    is_e2ee_ciphertext,
    location_of,
    location_text,
    register_zalo_connection_record,
    sync_pancake_to_inbox_and_kb,
    sync_zalo_messages_to_inbox,
    zalo_rename_thread,
    zalo_send_image,
    zalo_send_message,
)
from app.connectors import zalo_sent_ledger
from app.connectors.pancake_chat import (
    _extract_pancake_ad_context,
    _parse_pancake_timestamp,
    _sync_pancake_tags_to_conversation,
)
from app.connectors.zalo_content import E2EE_PLACEHOLDER, coordinates
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    BrainReasoningEpisode,
    ChannelType,
    Conversation,
    ConversationTagAssignment,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
)
from app.db import get_db


def _make_signal_ciphertext_b64() -> str:
    # Version 0x33 + protobuf key 0x0A + >=40 bytes -> valid Signal-protocol ciphertext shape
    raw = bytes([3, 0x33, 0x0A, 0x20]) + b"\x41" * 48
    return base64.b64encode(raw).decode("ascii")


def test_zalo_v116_sent_ledger_e2ee_location_sticker_and_rename(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zalo_sent_ledger.clear()
    assert "v1.16.0" in settings.zalo_cli_package

    home = tmp_path / "zalo_home"
    (home / ".zalo-agent-cli").mkdir(parents=True)
    (home / ".zalo-agent-cli" / "accounts.json").write_text(
        json.dumps({"accounts": [{"ownId": "z_own_101"}]}), encoding="utf-8"
    )
    reg = register_zalo_connection_record(db_session, label="Zalo Pro", home_dir=str(home), own_id="z_own_101")
    assert reg["ok"] is True
    conn_id = reg["connection_id"]
    acc = db_session.get(Account, reg["account_id"])
    assert acc is not None
    acc.messenger_mode = MessengerMode.AI_AUTO.value
    db_session.commit()

    # 1. E2EE Signal ciphertext detection & placeholder (does NOT trigger AI reply)
    cipher = _make_signal_ciphertext_b64()
    assert is_e2ee_ciphertext(cipher) is True
    assert is_e2ee_ciphertext("Xin chào shop, bên mình còn ThinkPad không?") is False

    # 2. Shared location parsing + price-in-title non-coordinate guard
    assert coordinates(["Kho 12.500, 30.000d"]) is None
    assert coordinates(['{"latitude":10776900,"longitude":106700900}']) is None
    loc = location_of(
        {
            "type": "chat.location.new",
            "content": {"title": "12 Nguyễn Huệ, Q1", "params": {"latitude": 10.7769, "longitude": 106.7009}},
        }
    )
    assert loc is not None and loc["lat"] == 10.7769 and loc["lng"] == 106.7009
    loc_line = location_text(loc)
    assert "10.7769, 106.7009" in loc_line and "google.com/maps?q=10.7769,106.7009" in loc_line

    # 3. Sync E2EE + Location + Raw Sticker + isSelf name fix
    synced = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_id,
        raw_messages=[
            {"threadId": "cust_t1", "msgId": "m_e2ee", "senderName": "Chị Hoa", "content": cipher},
            {
                "threadId": "cust_t1",
                "msgId": "m_loc",
                "senderName": "Chị Hoa",
                "type": "chat.location.new",
                "text": "12 Nguyễn Huệ",
                "attachment": {"type": "chat.location.new", "url": "https://maps.google.com/?q=10.7769,106.7009"},
            },
            {
                "threadId": "cust_t1",
                "msgId": "m_stk",
                "senderName": "Chị Hoa",
                "type": "chat.sticker",
                "content": '[chat.sticker: {"id":23037}]',
            },
        ],
    )
    assert synced["ok"] is True and synced["imported_messages"] == 3
    conv = db_session.query(Conversation).filter(Conversation.external_thread_id == f"zalo:{conn_id}:cust_t1").one()
    assert conv.customer_name == "Chị Hoa"
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    msgs = db_session.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id.asc()).all()
    texts = [m.content_text for m in msgs]
    assert E2EE_PLACEHOLDER in texts
    assert any("10.7769, 106.7009" in t for t in texts)
    assert "[Sticker từ Zalo]" in texts
    assert all("23037" not in t for t in texts)

    # 4. Zalo Sent Ledger: definite failed send forgets; AI send echo does NOT flip to HUMAN_ACTIVE; real phone reply DOES
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.run_zalo_cli_command",
        lambda *args, **kwargs: (False, None, "Zalo từ chối thao tác: invalid thread"),
    )
    fail_res = zalo_send_message(db_session, thread_id="cust_t1", message="Tin thất bại", connection_id=conn_id)
    assert fail_res["ok"] is False
    assert fail_res.get("uncertain") is False
    assert zalo_sent_ledger.pending_count() == 0

    long_ai_msg = "Dạ bên em sẵn Dell Latitude pin khỏe 5h, bảo hành 6 tháng, hỗ trợ đồng kiểm tận nơi anh nhé!"
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.run_zalo_cli_command",
        lambda *args, **kwargs: (True, {"msgId": "z_out_ai_1"}, ""),
    )
    ok_ai = zalo_send_message(
        db_session,
        thread_id="cust_t1",
        message=long_ai_msg,
        connection_id=conn_id,
        sender_origin="AI",
    )
    assert ok_ai["ok"] is True and ok_ai["message_id"] == "z_out_ai_1"

    # Echo returns truncated/tagged AND before worker reconciled local Message — ledger must absorb it as AI!
    echo_sync = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_id,
        raw_messages=[
            {
                "threadId": "cust_t1",
                "msgId": "z_out_ai_1",
                "senderName": "Tên Nick Sale",
                "threadName": "Chị Hoa",
                "content": f"@Chị Hoa {long_ai_msg[:60]}",
                "isSelf": True,
            }
        ],
    )
    assert echo_sync["ok"] is True
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert conv.customer_name == "Chị Hoa"  # Never overwritten by own senderName
    echo_row = db_session.query(Message).filter(Message.external_msg_id == "z_out_ai_1").one()
    assert echo_row.sender_origin == SenderOrigin.AI.value

    # Image send also uses ledger
    img_file = tmp_path / "card.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    ok_img = zalo_send_image(db_session, thread_id="cust_t1", image_path=img_file, connection_id=conn_id, sender_origin="AI")
    assert ok_img["ok"] is True
    img_echo = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_id,
        raw_messages=[
            {
                "threadId": "cust_t1",
                "msgId": "z_img_echo_9",
                "isSelf": True,
                "msgType": "chat.photo",
                "content": {"href": "https://f-zdn.zdn.vn/photo.jpg"},
            }
        ],
    )
    assert img_echo["ok"] is True
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value

    # Real phone reply (NOT in ledger) MUST cancel AI / trigger yield or HUMAN_ACTIVE
    phone_sync = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_id,
        raw_messages=[
            {"threadId": "cust_t1", "msgId": "z_phone_real", "isSelf": True, "content": "Chị ghé 123 Cầu Giấy nhé"},
        ],
    )
    assert phone_sync["ok"] is True
    phone_row = db_session.query(Message).filter(Message.external_msg_id == "z_phone_real").one()
    assert phone_row.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value

    # 5. zalo_rename_thread + STOP_ALL + readonly guard
    captured_cmds: list[tuple[list[str], list[str]]] = []

    def _mock_cli(home_dir, subcommand, positionals=None, options=None, **kwargs):
        captured_cmds.append((list(subcommand), list(positionals or [])))
        return True, {"ok": True}, ""

    monkeypatch.setattr("app.connectors.zalo_mcp.run_zalo_cli_command", _mock_cli)
    ren_ok = zalo_rename_thread(db_session, thread_id="cust_t1", name="Chị Hoa - Khách VIP", is_group=False, connection_id=conn_id)
    assert ren_ok["ok"] is True
    assert captured_cmds[-1] == (["friend", "alias"], ["cust_t1", "Chị Hoa - Khách VIP"])
    db_session.refresh(conv)
    assert conv.customer_name == "Chị Hoa - Khách VIP"

    set_stop_all(db_session, True, actor="test")
    ren_stop = zalo_rename_thread(db_session, thread_id="cust_t1", name="Blocked", connection_id=conn_id)
    assert ren_stop["ok"] is False and ren_stop.get("blocked_by_stop_all") is True
    set_stop_all(db_session, False, actor="test")


def test_pancake_health_ad_context_tags_timestamps_and_ai_echo(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        q = dict(request.url.params)
        if q.get("page_access_token") == "BAD_TOKEN":
            return httpx.Response(401, json={"success": False, "message": "Token expired"})
        if path.endswith("/public_api/v1/pages/556677/tags"):
            return httpx.Response(
                200,
                json={"success": True, "tags": [{"id": "t1", "text": "Khách Nét", "color": "#22c55e"}]},
            )
        if path.endswith("/public_api/v2/pages/556677/conversations"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "conversations": [
                        {
                            "id": "pk_c_99",
                            "customer_id": "cu_99",
                            "customers": [{"id": "cu_99", "name": "Anh Minh"}],
                            "platform": "facebook",
                            "tags": [{"id": "t1", "text": "Khách Nét", "color": "#22c55e"}],
                            "ads_context_data": {"ad_title": "Laptop Sinh Viên Giá Tốt", "post_id": "556677_101"},
                            "ad_id": "ad_888",
                            "updated_at": "2026-12-01T10:00:00Z",
                        }
                    ],
                },
            )
        if path.endswith("/public_api/v1/pages/556677/conversations/pk_c_99/messages"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "messages": [
                        {
                            "id": "m_cust_1",
                            "message": "Máy này pin ổn không shop?",
                            "from": {"id": "cu_99", "name": "Anh Minh"},
                            "inserted_at": "2026-12-01T10:01:00Z",
                        },
                        {
                            "id": "m_ai_echo_1",
                            "message": "Dạ pin test thực tế tầm 5h anh ạ!",
                            "from": {"id": "556677", "name": "CitiLap", "admin_id": "bot"},
                            "inserted_at": "2026-12-01T10:02:00Z",
                        },
                    ],
                },
            )
        return httpx.Response(404, json={"success": False})

    cli = httpx.Client(transport=httpx.MockTransport(handler))

    # 1. Pre-connect health check (valid + bad token)
    raw_ok = check_pancake_connection_health(db_session, page_id="556677", page_access_token="GOOD_TOKEN", client=cli)
    assert raw_ok["ok"] is True and raw_ok["tags_count"] == 1 and raw_ok["sample_conversations"] == 1
    raw_bad = check_pancake_connection_health(db_session, page_id="556677", page_access_token="BAD_TOKEN", client=cli)
    assert raw_bad["ok"] is False and "expired" in raw_bad["error"].lower()

    # 2. Ad context & timestamp parser
    ad_note, ad_id = _extract_pancake_ad_context(
        {"ads_context_data": {"ad_title": "Sale ThinkPad"}, "ad_id": "ad_123"}
    )
    assert "Sale ThinkPad" in ad_note and ad_id == "ad_123"
    ts = _parse_pancake_timestamp("2026-12-01T10:01:00Z")
    assert ts == datetime(2026, 12, 1, 10, 1, 0, tzinfo=UTC)

    # 3. Connect & pre-seed an AI outbound message so sync recognises it as AI echo (NOT human takeover)
    conn_res = connect_pancake_chat(
        db_session,
        page_id="556677",
        page_access_token="GOOD_TOKEN",
        label="CitiLap Pancake",
        client=cli,
    )
    assert conn_res["ok"] is True
    cid = conn_res["connection_id"]
    acc_id = conn_res["account_id"]

    saved_chk = check_pancake_connection_health(db_session, connection_id=cid, client=cli)
    assert saved_chk["ok"] is True and saved_chk["healthy"] is True

    pre_conv = Conversation(
        id="conv_pk_pre",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_id,
        external_thread_id="pancake:556677:pk_c_99",
        customer_name="Anh Minh",
        source_tag="src:pancake:556677",
        handoff_state=HandoffState.AI_AUTO.value,
    )
    db_session.add(pre_conv)
    db_session.flush()
    db_session.add(
        Message(
            id="m_ai_local_pk",
            conversation_id=pre_conv.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc_id,
            external_msg_id="m_ai_echo_1",
            sender_origin=SenderOrigin.AI.value,
            content_text="Dạ pin test thực tế tầm 5h anh ạ!",
        )
    )
    db_session.commit()

    sync_res = sync_pancake_to_inbox_and_kb(db_session, connection_id=cid, also_ingest_kb=False, client=cli)
    assert sync_res["ok"] is True
    db_session.refresh(pre_conv)
    # AI echo did NOT hijack AI_AUTO into HUMAN_ACTIVE!
    assert pre_conv.handoff_state == HandoffState.AI_AUTO.value

    # Tag synced idempotently
    tags = db_session.query(ConversationTagAssignment).filter(ConversationTagAssignment.conversation_id == pre_conv.id).all()
    assert len(tags) == 1 and tags[0].tag_label == "Khách Nét"
    assert _sync_pancake_tags_to_conversation(db_session, conversation_id=pre_conv.id, tag_names=["Khách Nét"]) == 0

    # Chronological message timestamp preserved
    cust_msg = db_session.query(Message).filter(Message.source_id == "pancake:556677:m_cust_1").one()
    assert cust_msg.created_at.replace(tzinfo=UTC) == datetime(2026, 12, 1, 10, 1, 0, tzinfo=UTC)

    # HTTP route check for Pancake check & Zalo rename (CSRF enforced)
    monkeypatch.setattr(settings, "admin_api_token", "test_pk_zl_token_123")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        csrf = issue_csrf_token(settings.admin_api_token)
        sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.cookies.set(SESSION_COOKIE_NAME, sess)

        r_no_csrf = client.post(f"/api/connections/pancake/{cid}/check", headers={"Accept": "application/json"})
        assert r_no_csrf.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_self_reasoning_chat_brain_ai_director_and_ui(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_fixture: Any,
) -> None:
    monkeypatch.setattr(settings, "brains_dir", str(tmp_path / "brains"))
    monkeypatch.setattr(settings, "default_brain_name", "CitiLap Reasoning")
    monkeypatch.setattr(settings, "admin_api_token", "test_brain_reason_token_999")

    acc = Account(
        id="acc_reason_1",
        name="Sale Thảo",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    db_session.add(acc)
    db_session.flush()

    # 1. WON chat with PII + price + human takeover after AI
    c_won = Conversation(
        id="conv_r_won",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id="zalo:c1:u_won",
        customer_name="Bạn Nam",
        lead_outcome="WON",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    # 2. LOST chat with price objection
    c_lost = Conversation(
        id="conv_r_lost",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="pk:u_lost",
        customer_name="Anh Bình",
        lead_outcome="LOST",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    # 3. Pure AI monologue (MUST be skipped by anti-self-poisoning)
    c_ai_only = Conversation(
        id="conv_r_ai_only",
        channel_type=ChannelType.PERSONAL.value,
        account_id=acc.id,
        external_thread_id="fb:ai_only",
        customer_name="Bot Test",
        handoff_state=HandoffState.AI_AUTO.value,
    )
    db_session.add_all([c_won, c_lost, c_ai_only])
    db_session.flush()

    db_session.add_all(
        [
            Message(
                id="mr_1",
                conversation_id=c_won.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc.id,
                external_msg_id="emr_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop ơi ThinkPad giá 12.500.000đ hơi cao, pin có chai không? Gọi 0988777666 nhé",
            ),
            Message(
                id="mr_2",
                conversation_id=c_won.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc.id,
                external_msg_id="emr_2",
                sender_origin=SenderOrigin.AI.value,
                content_text="Dạ máy đẹp pin tốt ạ.",
            ),
            Message(
                id="mr_3",
                conversation_id=c_won.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc.id,
                external_msg_id="emr_3",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text="Em quay video test pin thực tế gửi anh, máy nguyên zin bảo hành 6 tháng và ship COD cho đồng kiểm ạ!",
            ),
            Message(
                id="mr_4",
                conversation_id=c_lost.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_msg_id="emr_4",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Giá cao quá shop ơi, bên khác bán rẻ hơn rồi",
            ),
            Message(
                id="mr_ai_only",
                conversation_id=c_ai_only.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id=acc.id,
                external_msg_id="emr_ai",
                sender_origin=SenderOrigin.AI.value,
                content_text="AI tự nói một mình không có khách.",
            ),
        ]
    )
    db_session.commit()

    b_root = get_brain_root(None, auto_init=True)

    # Cycle 1: reads 2 real chats (skips AI-only), scrubs PII/price, writes vault & commits
    r1 = run_chat_reasoning_cycle(db_session, b_root, limit_conversations=10, reason="test_cycle_1")
    assert r1["ok"] is True
    assert r1["status"] == "COMPLETED"
    assert r1["conversations_scanned"] == 2
    assert r1["commit"] is not None
    assert len(r1["hypotheses"]) >= 2
    assert len(r1["contradictions"]) >= 1  # giá & ngân sách appears in both WON and LOST

    # Verify Truth Guardrail: NO phone number and NO raw VND price leaked into any written file
    for rel in r1["written_paths"]:
        content = (b_root / rel).read_text(encoding="utf-8")
        assert "0988777666" not in content
        assert "12.500.000" not in content
        assert "AI tự nói một mình" not in content

    assert (b_root / "wiki" / "Ban-do-Phan-doi-Khach-hang.md").is_file()
    state = get_reasoning_state(b_root)
    assert state["total_episodes"] == 1
    assert state["total_conversations_read"] == 2

    # Cycle 2 (no new messages): incremental cursor skips all -> NO_NEW_DATA
    r2 = run_chat_reasoning_cycle(db_session, b_root, limit_conversations=10, reason="test_cycle_2")
    assert r2["ok"] is True
    assert r2["status"] == "NO_NEW_DATA"
    assert r2["conversations_scanned"] == 0

    # Add 1 new message -> Cycle 3 wakes up and reads ONLY the updated conversation
    db_session.add(
        Message(
            id="mr_5",
            conversation_id=c_lost.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_msg_id="emr_5",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Có hỗ trợ trả góp qua thẻ tín dụng không shop?",
        )
    )
    db_session.commit()
    r3 = run_chat_reasoning_cycle(db_session, b_root, limit_conversations=10, reason="test_cycle_3")
    assert r3["ok"] is True and r3["status"] == "COMPLETED" and r3["conversations_scanned"] == 1

    episodes = list_reasoning_episodes(db_session, brain_name=b_root.name, limit=10)
    assert len(episodes) == 3
    assert db_session.query(BrainReasoningEpisode).count() == 3

    # Grounded Q&A
    qa = ask_brain_with_reasoning(db_session, b_root, question="Khách chê giá cao và hỏi pin thì chốt sao?")
    assert qa["ok"] is True
    assert "Truth Guardrail" in qa["answer"]
    assert qa["episodes_used"] >= 1

    # 1-tap Git undo reverts the latest reasoning commit cleanly
    undo = revert_last_learn(b_root)
    assert undo["ok"] is True

    # AI Director tools
    director = AISalesDirector(catalog_adapter=catalog_fixture)
    t_reason = director.execute_tool(
        db_session,
        tool_name="run_brain_chat_reasoning",
        arguments={"limit_conversations": 10, "rescan_all": True},
        autonomy_level="SEMI_AUTO",
    )
    assert t_reason["ok"] is True and t_reason["conversations_scanned"] == 2
    t_ask = director.execute_tool(
        db_session,
        tool_name="ask_brain_reasoning",
        arguments={"question": "Cách xử lý khách hỏi bảo hành và ship COD?"},
        autonomy_level="SEMI_AUTO",
    )
    assert t_ask["ok"] is True and len(t_ask["answer"]) > 20

    # HTTP UI & API endpoints + CSRF enforcement
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        csrf = issue_csrf_token(settings.admin_api_token)
        sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client.cookies.set(SESSION_COOKIE_NAME, sess)

        page = client.get("/brain?tab=reason", headers={"Accept": "text/html"})
        assert page.status_code == 200
        assert "Bộ não Tự Suy Luận" in page.text

        r_eps = client.get("/api/brain/reason/episodes")
        assert r_eps.status_code == 200 and r_eps.json()["ok"] is True

        r_nocsrf = client.post("/api/brain/reason/ask", data={"question": "test"})
        assert r_nocsrf.status_code == 403

        r_ask = client.post(
            "/api/brain/reason/ask",
            headers={"Accept": "application/json"},
            data={"question": "Khách hỏi trả góp thì sao?", "csrf_token": csrf},
        )
        assert r_ask.status_code == 200 and r_ask.json()["ok"] is True

        r_run = client.post(
            "/api/brain/reason/run",
            headers={"Accept": "application/json"},
            data={"limit_conversations": "5", "rescan_all": "true", "csrf_token": csrf},
        )
        assert r_run.status_code == 200 and r_run.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()
