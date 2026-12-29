"""P0.1 offline regression tests: sender_name parity, preview_only/ACL/replay/recall,
deferred profile refresh + ACK timing, concurrent batches, per-item ACK, T05, and T09-ACK-loss.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api import app as fastapi_app
from app.brain import customer_profiles
from app.config import settings
from app.connectors import zalo_mcp
from app.core.desk_collab import (
    DeskPrincipal,
    DeskSession,
    DeskUser,
    DeskUserPolicy,
    filter_and_sanitize_sync_event_for_principal,
    hash_desk_token,
)
from app.core.desk_sync import (
    DeskSyncEvent,
    ensure_desk_sync_tables,
    merge_late_message_metadata,
)
from app.core.engine import lease_next_task, mark_crashed_sending_tasks_uncertain
from app.core.message_parity import (
    build_message_sync_payload,
    extract_reply_preview_from_payload,
)
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import get_db


def _make_client_for_session(db_session: Session) -> TestClient:
    def _override_get_db():
        yield db_session

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    return TestClient(fastapi_app)


def _seed_zalo_env(
    db: Session,
    *,
    uin: str = "9012345",
    account_name: str = "Zalo Long Citilap",
) -> tuple[Account, ExternalConnection]:
    acc = Account(
        id=f"acc_zalo_{uin}",
        name=account_name,
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conn = ExternalConnection(
        id=f"conn_zalo_{uin}",
        connector_type="zalo_ctdozlite",
        label=account_name,
        external_id=uin,
        account_id=acc.id,
        enabled=True,
        meta_json='{"api_port": 17890, "relay_mode": true}',
    )
    db.add_all([acc, conn])
    db.commit()
    return acc, conn


def _create_restricted_sale_token(
    db: Session,
    *,
    username: str,
    account_id: str,
    view_phone: bool,
    read_attachments: bool,
) -> tuple[str, DeskPrincipal]:
    ensure_desk_sync_tables(db)
    user = DeskUser(
        id=f"usr_{username}",
        username=username,
        display_name=f"Sale {username}",
        role="SALE",
        allowed_accounts_json=json.dumps([account_id]),
        is_active=True,
    )
    policy = DeskUserPolicy(
        user_id=user.id,
        permissions_json=json.dumps(
            {
                "view": True,
                "send": True,
                "view_phone": view_phone,
                "read_attachments": read_attachments,
                "assign": True,
                "ai": True,
                "admin": False,
                "export": False,
            }
        ),
        account_scope_mode="EXPLICIT",
        policy_version=1,
    )
    db.add_all([user, policy])
    db.flush()
    raw_token = f"tok_{username}_p01"
    sess = DeskSession(
        id=f"sess_{username}",
        user_id=user.id,
        token_sha256=hash_desk_token(raw_token),
        device_label="p01-test",
    )
    db.add(sess)
    db.commit()
    principal = DeskPrincipal(
        user_id=user.id,
        username=user.username,
        display_name=user.display_name,
        role="SALE",
        auth_kind="desk_bearer_token",
        is_master_token=False,
        allowed_account_ids=(account_id,),
        account_scope_restricted=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": view_phone,
            "read_attachments": read_attachments,
            "assign": True,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )
    return raw_token, principal


def test_p1_avatar_host_push_sale_access_and_refresh(db_session: Session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "offline-avatar")
    acc, _ = _seed_zalo_env(db_session, uin="9010021", account_name="Avatar P1")
    client = _make_client_for_session(db_session)
    url = "https://s120-ava-talk.zadn.vn/group/1.jpg"
    newer = url.replace("1.jpg", "2.jpg")
    try:
        updates = [
            (None, ""), (url, url), ("https://s120-ava-talk.zadn.vn.evil.invalid/avatar.jpg", url),
            (newer, newer), (None, newer), (newer + "?token=ignored", newer),
            ("https://s120-ava-talk.zadn.vn/default", ""), (url, url),
        ]
        for i, (avatar, expected) in enumerate(updates):
            item = dict(threadId="50001", threadType=1, threadName="Demo" if i < 2 else "Renamed",
                        groupAvatar=avatar, msgId=f"9010{i}", text="Test", senderName="Member")
            if i in (0, 4):
                item["memberCount"] = 25 + i
            response = client.post("/api/desk/v1/zalo/events", headers={"X-Admin-Token": "offline-avatar"},
                                   json={"uin": "9010021", "messages": [item]})
            assert response.status_code == 200, response.text
            assert response.json()["acked_msg_ids"] == [item["msgId"]]
            row = client.get("/api/desk/v1/threads", headers={"X-Admin-Token": "offline-avatar"}).json()["threads"][0]
            assert row["avatar_url"] == expected
            assert row["member_count"] == (25 if i < 4 else 29)
            assert row["customer_name"] == item["threadName"]
        ensure = "/api/desk/v1/zalo/ensure-thread"
        payload = {"uin": "9010021", "thread_id": "50001", "is_group": True, "thread_name": "Renamed"}
        host = client.post(ensure, headers={"X-Admin-Token": "offline-avatar"}, json=payload)
        assert host.status_code == 200, host.text
        assert host.json()["thread"]["avatar_url"] == url
        for allowed in (True, False):
            token, _ = _create_restricted_sale_token(
                db_session, username=f"avatar_{allowed}", account_id=acc.id, view_phone=False, read_attachments=allowed,
            )
            headers = {"Authorization": f"Bearer {token}"}
            assert client.post(ensure, headers=headers, json=payload).status_code == 403
            page = client.get("/api/desk/v1/threads", headers=headers).json()
            detail = client.get(f"/api/desk/v1/threads/{row['id']}/messages", headers=headers).json()
            for conv in (page["threads"][0], detail["conversation"]):
                assert conv["avatar_url"] == (url if allowed else "")
        item.update(threadId="50002", threadType=0, msgId="90109", groupAvatar=url)
        admin = {"X-Admin-Token": "offline-avatar"}
        response = client.post("/api/desk/v1/zalo/events", headers=admin,
                               json={"uin": "9010021", "messages": [item]})
        assert response.json()["acked_msg_ids"] == ["90109"]
        rows = client.get("/api/desk/v1/threads", headers=admin).json()["threads"]
        assert {r["peer_kind"]: r["avatar_url"] for r in rows} == {"GROUP": url, "PERSON": ""}
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p1_same_scope_three_pages_counts_order_and_group_identity(db_session: Session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "offline-p1-scope")
    acc, conn = _seed_zalo_env(db_session, uin="9010019", account_name="Demo P1")
    hidden, _ = _seed_zalo_env(db_session, uin="9010020", account_name="Hidden P1")
    token, _ = _create_restricted_sale_token(
        db_session, username="p1_list", account_id=acc.id, view_phone=False, read_attachments=True,
    )
    base = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(136):
        # Tie timestamps across both page boundaries. The newest row is out of scope.
        stamp = base + timedelta(seconds=i // 2)
        aid = acc.id if i < 135 else hidden.id
        cid = f"p1_{i:03}"
        tid = str(50000 + i)
        db_session.add(Conversation(
            id=cid, account_id=aid, channel_type="ZALO", external_thread_id=f"zalo:{conn.id}:{tid}",
            source_tag=f"src:zalo:{conn.id}", customer_name=f"Group {i}",
            handoff_state="HUMAN_ACTIVE", sync_state="READY", created_at=stamp,
        ))
        db_session.flush()
        db_session.add_all([
            ConversationContext(conversation_id=cid, native_thread_id=tid, peer_kind="GROUP",
                                thread_type="GROUP", provider="ctdozlite",
                                evidence_json=json.dumps({"groupAvatar": f"https://s120-ava-talk.zadn.vn/group/{i}.jpg"})),
            ConversationInboxState(conversation_id=cid, is_unread=i % 3 == 0,
                                   unread_count=2 if i % 3 == 0 else 0),
            Message(id=f"m_{i}", conversation_id=cid, account_id=aid, channel_type="ZALO",
                    external_msg_id=tid, sender_origin="CUSTOMER", content_text=f"Text {i}", created_at=stamp),
        ])
        db_session.flush()
        db_session.add(MessageContent(message_id=f"m_{i}", content_kind="TEXT", sender_name=f"Member {i}"))
    db_session.commit()
    client = _make_client_for_session(db_session)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        rows = []
        cursor = ""
        for size in (60, 60, 15):
            response = client.get("/api/desk/v1/threads", headers=headers, params={"cursor": cursor})
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["total"] == 135
            assert page["who_counts"] == dict(all=135, you=45, owner=90, ai=0, log=0, unread=90)
            assert page["filter_counts"]["unread"] == 45
            assert page["account_counts"] == {acc.id: 135}
            assert page["channel_counts"]["ZALO"] == 135
            assert len(page["threads"]) == size
            rows.extend(page["threads"])
            cursor = page["next_cursor"]
            assert page["has_more"] == bool(cursor) == (size == 60)
        for i, row in enumerate(reversed(rows)):
            assert row["id"] == f"p1_{i:03}"
            assert row["account_id"] == acc.id
            assert row["peer_kind"] == "GROUP"
            assert row["avatar_url"] == f"https://s120-ava-talk.zadn.vn/group/{i}.jpg"
            assert row["last_sender_name"] == f"Member {i}"
            assert row["last_sender_origin"] == "CUSTOMER"
            assert row["source_refs"]["badge_text"] == "Zalo · Demo P1 · UIN 9010019"
            assert row["is_unread"] == (i % 3 == 0)
            assert row["who"] == ("you" if i % 3 == 0 else "owner")
        refresh = client.get("/api/desk/v1/threads", headers=headers, params={"limit": 135}).json()
        assert [t["id"] for t in refresh["threads"]] == [t["id"] for t in rows]
        assert refresh["has_more"] is False
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p01_sender_name_parity_across_desk_web_realtime_and_lists(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4.1: Reproduces old outgoing messages ('CitiLap' vs 'Zalo Long Citilap') and verifies
    strict parity across Desk REST, Web REST, realtime sync payload, and thread list endpoints.
    """
    monkeypatch.setattr(settings, "admin_api_token", "p01_master_tok")
    acc, conn = _seed_zalo_env(db_session, uin="9010001", account_name="Zalo Long Citilap")
    base_ts = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)

    conv = Conversation(
        id="conv_p01_group",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id=f"zalo:{conn.id}:grp_citigroup",
        customer_name="CitiGroup",
        source_tag=f"src:zalo:{conn.id}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=4,
        sync_state=SyncState.READY.value,
        created_at=base_ts,
    )
    ctx = ConversationContext(
        conversation_id=conv.id,
        peer_kind="GROUP",
        thread_type="GROUP",
        native_thread_id="grp_citigroup",
        display_name="CitiGroup",
        provider="zalo_ctdozlite",
    )
    db_session.add_all([conv, ctx])
    db_session.flush()

    # 1. Old outgoing message with NO meta.sender_name (previously 'CitiLap' on Desk vs 'Zalo Long Citilap' on Web)
    m_old_out_1 = Message(
        id="m_old_out_1",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="7001",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id="zalo_import:7001",
        content_text="Dạ shop kiểm tra kho ngay ạ",
        created_at=base_ts + timedelta(seconds=10),
    )
    # 2. Outgoing message with cw:desk Sale identity
    m_old_out_2 = Message(
        id="m_old_out_2",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="7002",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id="cw:desk:Long Sale:a1b2c3d4",
        content_text="Máy còn sẵn tại 105 Láng Hạ",
        created_at=base_ts + timedelta(seconds=20),
    )
    # 3. AI message (must keep 'Trợ lý AI' even when account_name exists)
    m_ai = Message(
        id="m_ai_1",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="7003",
        sender_origin=SenderOrigin.AI.value,
        source_id="ai:auto:1",
        content_text="Gợi ý cấu hình ThinkPad",
        created_at=base_ts + timedelta(seconds=30),
    )
    # 4. Customer message with placeholder 'Thành viên nhóm' replying to m_old_out_1
    m_cust = Message(
        id="m_cust_1",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="7004",
        sender_origin=SenderOrigin.CUSTOMER.value,
        source_id="zalo_import:7004",
        content_text="Ok anh nhé",
        created_at=base_ts + timedelta(seconds=40),
    )
    # 5. Latest outgoing message with generic 'Sale' in source_id -> falls back to account_name
    m_last_out = Message(
        id="m_last_out",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="7005",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id="cw:desk:Sale:deadbeef",
        content_text="Cảm ơn anh",
        created_at=base_ts + timedelta(seconds=50),
    )
    db_session.add_all([m_old_out_1, m_old_out_2, m_ai, m_cust, m_last_out])
    db_session.flush()

    mc_cust = MessageContent(
        message_id=m_cust.id,
        content_kind="TEXT",
        sender_id=None,
        sender_name="Thành viên nhóm",
        metadata_json=json.dumps({"reply_to_id": "7001"}),
    )
    mc_ai = MessageContent(
        message_id=m_ai.id,
        content_kind="TEXT",
        sender_id=None,
        sender_name="Zalo Long Citilap",
        metadata_json="{}",
    )
    db_session.add_all([mc_cust, mc_ai])
    db_session.commit()

    headers = {"X-Admin-Token": "p01_master_tok"}
    client = _make_client_for_session(db_session)
    try:
        desk_resp = client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=false", headers=headers)
        web_resp = client.get(f"/api/chat/{conv.id}/messages?mark_read=false", headers=headers)
        assert desk_resp.status_code == 200
        assert web_resp.status_code == 200

        desk_msgs = desk_resp.json()["messages"]
        web_msgs = web_resp.json()["messages"]
        assert [m["id"] for m in desk_msgs] == [m["id"] for m in web_msgs]
        assert [m["sender_name"] for m in desk_msgs] == [m["sender_name"] for m in web_msgs]
        assert [m["content_text"] for m in desk_msgs] == [m["content_text"] for m in web_msgs]
        assert [m["reply_to"] for m in desk_msgs] == [m["reply_to"] for m in web_msgs]

        expected_names = ["Zalo Long Citilap", "Long Sale", "Trợ lý AI", "", "Zalo Long Citilap"]
        assert [m["sender_name"] for m in desk_msgs] == expected_names
        assert desk_msgs[3]["reply_to"]["sender_name"] == "Zalo Long Citilap"
        assert web_msgs[3]["reply_to"]["sender_name"] == "Zalo Long Citilap"

        # Verify realtime payload matches
        for msg_obj, expected in zip(
            [m_old_out_1, m_old_out_2, m_ai, m_cust, m_last_out],
            expected_names,
            strict=True,
        ):
            mc_obj = db_session.get(MessageContent, msg_obj.id)
            rt_payload = build_message_sync_payload(
                db_session,
                msg=msg_obj,
                meta=mc_obj,
                conv=conv,
                context=ctx,
                account_name=acc.name,
            )
            assert rt_payload["sender_name"] == expected

        # Verify list endpoints emit identical last_sender_name
        desk_threads = client.get("/api/desk/v1/threads", headers=headers).json()["threads"]
        web_live = client.get("/api/inbox/live", headers=headers).json()["conversations"]
        desk_row = next(t for t in desk_threads if t["id"] == conv.id)
        web_row = next(c for c in web_live if c["id"] == conv.id)
        assert desk_row["last_sender_name"] == "Zalo Long Citilap"
        assert web_row["last_sender_name"] == "Zalo Long Citilap"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p01_reply_preview_quote_extraction_replay_recall_and_acl(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4.2: Tests raw_json quote preview extraction, sanitization, replay enrichment,
    recall scrubbing, and view_phone=False / read_attachments=False ACL on REST + sync/SSE.
    """
    monkeypatch.setattr(settings, "admin_api_token", "p01_master_tok")
    acc, conn = _seed_zalo_env(db_session, uin="9010002", account_name="Zalo Long Citilap")

    # 1. Extraction from raw_json.quote with URL/markdown/numeric sender sanitization
    extracted = extract_reply_preview_from_payload(
        {
            "msgId": "8001",
            "replyToId": "missing_parent_8000",
            "raw_json": json.dumps(
                {
                    "quote": {
                        "globalMsgId": "missing_parent_8000",
                        "fromD": "Anh Thắng 0987654321",
                        "msg": "Gọi 0987654321 xem máy https://private.zdn.vn/secret.jpg [link](https://evil.test)",
                    }
                }
            ),
        }
    )
    assert extracted is not None
    assert extracted["sender_name"] == "Anh Thắng 0987654321"
    assert "https://" not in extracted["content_text"]
    assert "secret.jpg" not in extracted["content_text"]
    assert "Gọi 0987654321 xem máy" in extracted["content_text"]

    # Numeric-only sender becomes empty; raw JSON content is rejected
    assert (
        extract_reply_preview_from_payload(
            {
                "replyToId": "missing_1",
                "reply_to_sender": "123456789",
                "reply_to_text": '{"raw":"wire"}',
            }
        )
        is None
    )

    # 2. Initial ingest WITHOUT preview, then replay WITH raw_json.quote preview -> enriches cleanly
    ts_ms = int(datetime(2026, 12, 26, 9, 20, tzinfo=UTC).timestamp() * 1000)
    r1 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "grp_p01_prev",
                "threadName": "CitiGroup",
                "threadType": 1,
                "msgId": "8100",
                "senderId": "u_vuong",
                "senderName": "Vương Phan",
                "replyToId": "missing_parent_7999",
                "text": "Ok chốt đơn này nhé",
                "ts": ts_ms,
            }
        ],
        allow_desk_push=True,
    )
    assert r1["ok"] is True
    assert r1["imported_messages"] == 1

    conv = db_session.query(Conversation).filter(Conversation.account_id == acc.id).one()
    ist_before = db_session.get(ConversationInboxState, conv.id)
    unread_before = ist_before.unread_count if ist_before else 0

    r2 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "grp_p01_prev",
                "threadName": "CitiGroup",
                "threadType": 1,
                "msgId": "8100",
                "senderId": "u_vuong",
                "senderName": "Vương Phan",
                "replyToId": "missing_parent_7999",
                "raw_json": json.dumps(
                    {
                        "quote": {
                            "globalMsgId": "missing_parent_7999",
                            "fromD": "Thắng 0912345678",
                            "msg": "Khách số 0912345678 hỏi ThinkPad",
                        }
                    }
                ),
                "text": "Ok chốt đơn này nhé",
                "ts": ts_ms,
            }
        ],
        allow_desk_push=True,
    )
    assert r2["ok"] is True
    assert r2["imported_messages"] == 0
    assert r2["enriched_messages"] == 1
    assert db_session.query(Message).filter(Message.conversation_id == conv.id).count() == 1
    ist_after = db_session.get(ConversationInboxState, conv.id)
    assert (ist_after.unread_count if ist_after else 0) == unread_before
    upd_events = (
        db_session.query(DeskSyncEvent)
        .filter(DeskSyncEvent.conversation_id == conv.id, DeskSyncEvent.event_type == "message.updated")
        .all()
    )
    assert len(upd_events) >= 1

    # 3. ACL check: view_phone=False & read_attachments=False on Desk REST, Web REST, and sync/SSE
    sale_tok, sale_principal = _create_restricted_sale_token(
        db_session,
        username="sale_p01_acl",
        account_id=acc.id,
        view_phone=False,
        read_attachments=False,
    )
    client = _make_client_for_session(db_session)
    try:
        sale_headers = {"Authorization": f"Bearer {sale_tok}"}
        d_msg = client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=false", headers=sale_headers).json()["messages"][0]
        w_msg = client.get(f"/api/chat/{conv.id}/messages?mark_read=false", headers=sale_headers).json()["messages"][0]
        for msg_payload in (d_msg, w_msg):
            rt = msg_payload["reply_to"]
            assert isinstance(rt, dict)
            assert rt["preview_only"] is True
            assert "id" not in rt
            assert "0912345678" not in rt["sender_name"]
            assert "0912345678" not in rt["content_text"]
            assert "[SĐT đã ẩn]" in rt["content_text"]

        # Sync/SSE event sanitization preserves preview_only and redacts phone
        ev_dict = {
            "event_type": "message.updated",
            "conversation_id": conv.id,
            "account_id": acc.id,
            "data": json.loads(upd_events[-1].payload_json),
        }
        sanitized = filter_and_sanitize_sync_event_for_principal(db_session, ev_dict, sale_principal)
        assert sanitized is not None
        rt_ev = sanitized["data"]["reply_to"]
        assert rt_ev["preview_only"] is True
        assert "0912345678" not in rt_ev["content_text"]
        assert "[SĐT đã ẩn]" in rt_ev["content_text"]
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)

    # 4. Recall scrubs reply_to_preview and refuses re-adding it via late extra_metadata
    msg_row = db_session.query(Message).filter(Message.conversation_id == conv.id).one()
    merge_late_message_metadata(
        db_session,
        message=msg_row,
        p1_metadata={"is_recalled": True},
        extra_metadata={"reply_to_preview": {"sender_name": "Thắng", "content_text": "Leaked"}},
        commit=True,
    )
    mc_row = db_session.get(MessageContent, msg_row.id)
    assert mc_row is not None
    stored_meta = json.loads(mc_row.metadata_json or "{}")
    assert "reply_to_preview" not in stored_meta
    assert stored_meta.get("is_recalled") is True


def test_p01_zalo_events_deferred_profile_refresh_and_ack_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4.3: Verifies /api/desk/v1/zalo/events commits & returns timing_ms without being blocked
    by slow refresh_customer_profile, makes zero external AI/HTTP calls, and survives bg errors.
    """
    monkeypatch.setattr(settings, "admin_api_token", "p01_timing_tok")
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-key")

    db_file = tmp_path / "p01_deferred.sqlite"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    ensure_desk_sync_tables(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionLocal() as seed_db:
        _seed_zalo_env(seed_db, uin="9010003", account_name="Zalo Timing")

    def _forbid_network(*args, **kwargs):
        raise AssertionError("No external AI/HTTP call allowed during /zalo/events")

    monkeypatch.setattr(customer_profiles, "_summarize_profile_via_9router", _forbid_network)
    monkeypatch.setattr(httpx, "Client", _forbid_network)

    bg_events: list[str] = []
    real_refresh = customer_profiles.refresh_customer_profile

    def _tracked_refresh(db, *, conversation_id: str, on_sync: bool = False, local_only: bool = False):
        time.sleep(1.5)
        bg_events.append(f"bg_start:{conversation_id}:local_only={local_only}")
        return real_refresh(db, conversation_id=conversation_id, on_sync=on_sync, local_only=local_only)

    monkeypatch.setattr(customer_profiles, "refresh_customer_profile", _tracked_refresh)

    def _override_db():
        with SessionLocal() as s:
            yield s

    fastapi_app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(fastapi_app)
        resp = client.post(
            "/api/desk/v1/zalo/events",
            headers={"X-Admin-Token": "p01_timing_tok"},
            json={
                "uin": "9010003",
                "messages": [
                    {
                        "threadId": "cust_t1",
                        "threadName": "Anh Nam",
                        "msgId": "91001",
                        "text": "Shop báo giá Dell XPS tầm 18 triệu nhé",
                        "ts": int(datetime(2026, 12, 26, 10, 0, tzinfo=UTC).timestamp() * 1000),
                    }
                ],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["imported_messages"] == 1
        assert body["acked_msg_ids"] == ["91001"]
        assert body["rejected_items"] == []
        assert "profile_refresh_conv_ids" not in body
        timing = body["timing_ms"]
        assert set(timing.keys()) >= {"lock_wait_ms", "tx_hold_ms", "commit_ms", "total_ms"}
        assert all(isinstance(timing[k], (int, float)) and timing[k] >= 0.0 for k in timing)
        assert timing["total_ms"] < 1000.0, f"HTTP ACK must not wait on 1.5s profile refresh: {timing}"
        assert len(bg_events) == 1 and "local_only=True" in bg_events[0]

        # Even if deferred profile refresh raises, the committed message is NOT lost
        def _failing_refresh(*args, **kwargs):
            raise RuntimeError("simulated profile refresh crash")

        monkeypatch.setattr(customer_profiles, "refresh_customer_profile", _failing_refresh)
        resp2 = client.post(
            "/api/desk/v1/zalo/events",
            headers={"X-Admin-Token": "p01_timing_tok"},
            json={
                "uin": "9010003",
                "messages": [
                    {
                        "threadId": "cust_t1",
                        "threadName": "Anh Nam",
                        "msgId": "91002",
                        "text": "Có bảo hành 12 tháng không?",
                        "ts": int(datetime(2026, 12, 26, 10, 1, tzinfo=UTC).timestamp() * 1000),
                    }
                ],
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["acked_msg_ids"] == ["91002"]
        with SessionLocal() as verify_db:
            assert verify_db.query(Message).filter(Message.external_msg_id == "91002").count() == 1
            assert verify_db.query(CustomerProfile).count() == 1
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_p01_concurrent_batches_per_item_ack_t05_and_t09_uncertain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4.3/4.4: Tests T04 concurrent batches, per-item acked_msg_ids + rejected_items,
    T05 identical text with different msg_ids + echo reconciliation, and T09 SENDING->UNCERTAIN.
    """
    monkeypatch.setattr(settings, "admin_api_token", "p01_t04_tok")
    db_file = tmp_path / "p01_concurrent.sqlite"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    ensure_desk_sync_tables(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionLocal() as seed_db:
        acc, conn = _seed_zalo_env(seed_db, uin="9010004", account_name="Zalo Concurrent")
        conn_id = conn.id
        acc_id = acc.id

    # 1. T04: Two concurrent batches on same account with overlapping msg_id.
    # SQLite ignores FOR UPDATE; serialize via a test-level write lock to emulate PG FOR UPDATE
    # while still exercising real multi-threaded sessions, timing_ms, dedup, and unread accuracy.
    sqlite_tx_lock = threading.Lock()
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[Exception] = []
    base_ms = int(datetime(2026, 12, 26, 11, 0, tzinfo=UTC).timestamp() * 1000)

    def _run_batch(batch_msgs: list[dict]) -> None:
        try:
            barrier.wait(timeout=5.0)
            with sqlite_tx_lock, SessionLocal() as s:
                res = zalo_mcp.sync_zalo_messages_to_inbox(
                    s,
                    connection_id=conn_id,
                    raw_messages=batch_msgs,
                    allow_desk_push=True,
                    defer_profile_refresh=True,
                )
                results.append(res)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(
        target=_run_batch,
        args=(
            [
                {"threadId": "th_c1", "msgId": "c_1", "text": "Batch 1 msg 1", "ts": base_ms + 1000},
                {"threadId": "th_c1", "msgId": "c_shared", "text": "Shared msg", "ts": base_ms + 2000},
            ],
        ),
    )
    t2 = threading.Thread(
        target=_run_batch,
        args=(
            [
                {"threadId": "th_c1", "msgId": "c_shared", "text": "Shared msg", "ts": base_ms + 2000},
                {"threadId": "th_c1", "msgId": "c_2", "text": "Batch 2 msg 2", "ts": base_ms + 3000},
            ],
        ),
    )
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not errors
    assert len(results) == 2
    assert all(r["ok"] is True for r in results)

    with SessionLocal() as verify_db:
        msgs = verify_db.query(Message).filter(Message.account_id == acc_id).all()
        assert sorted(m.external_msg_id for m in msgs) == ["c_1", "c_2", "c_shared"]
        conv = verify_db.query(Conversation).filter(Conversation.account_id == acc_id).one()
        ist = verify_db.get(ConversationInboxState, conv.id)
        assert ist is not None and ist.unread_count == 3

        # 2. Per-item acked_msg_ids & rejected_items (MISSING_REQUIRED_ID, EMPTY_CONTENT, OWNER_MISMATCH)
        partial = zalo_mcp.sync_zalo_messages_to_inbox(
            verify_db,
            connection_id=conn_id,
            raw_messages=[
                {"threadId": "th_c1", "msgId": "c_valid_4", "text": "Valid msg", "ts": base_ms + 4000},
                {"threadId": "", "msgId": "c_bad_tid", "text": "No thread"},
                {"threadId": "th_c1", "msgId": "c_empty", "text": ""},
                {"threadId": "th_other", "msgId": "c_1", "text": "Wrong thread replay"},
            ],
            allow_desk_push=True,
            defer_profile_refresh=True,
        )
        assert partial["acked_msg_ids"] == ["c_valid_4"]
        rej_by_mid = {item["msg_id"]: item["reason"] for item in partial["rejected_items"]}
        assert rej_by_mid["c_bad_tid"] == "MISSING_REQUIRED_ID"
        assert rej_by_mid["c_empty"] == "EMPTY_CONTENT"
        assert rej_by_mid["c_1"] == "OWNER_MISMATCH"

        # 3. T05: Two identical text messages with different msg_ids keep both records & reconcile echoes
        local_echo_1 = Message(
            id="m_local_echo_1",
            conversation_id=conv.id,
            account_id=acc_id,
            channel_type=ChannelType.ZALO.value,
            external_msg_id="m_desk_echo_1",
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            content_text="Dạ em gửi báo giá ạ",
            created_at=utcnow(),
        )
        local_echo_2 = Message(
            id="m_local_echo_2",
            conversation_id=conv.id,
            account_id=acc_id,
            channel_type=ChannelType.ZALO.value,
            external_msg_id="m_desk_echo_2",
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            content_text="Dạ em gửi báo giá ạ",
            created_at=utcnow() + timedelta(seconds=1),
        )
        verify_db.add_all([local_echo_1, local_echo_2])
        verify_db.commit()

        t05_res = zalo_mcp.sync_zalo_messages_to_inbox(
            verify_db,
            connection_id=conn_id,
            raw_messages=[
                {
                    "threadId": "th_c1",
                    "msgId": "z_echo_101",
                    "isSelf": True,
                    "text": "Dạ em gửi báo giá ạ",
                    "ts": base_ms + 5000,
                },
                {
                    "threadId": "th_c1",
                    "msgId": "z_echo_102",
                    "isSelf": True,
                    "text": "Dạ em gửi báo giá ạ",
                    "ts": base_ms + 6000,
                },
            ],
            allow_desk_push=True,
            defer_profile_refresh=True,
        )
        assert sorted(t05_res["acked_msg_ids"]) == ["z_echo_101", "z_echo_102"]
        echo_rows = (
            verify_db.query(Message)
            .filter(
                Message.conversation_id == conv.id,
                Message.content_text == "Dạ em gửi báo giá ạ",
            )
            .all()
        )
        assert len(echo_rows) == 2
        assert sorted(r.external_msg_id for r in echo_rows) == ["z_echo_101", "z_echo_102"]

        # 4. T09-ACK-loss: Outbound SENDING -> UNCERTAIN is never auto-retried
        t_out = Task(
            id="task_p01_uncertain",
            account_id=acc_id,
            conversation_id=conv.id,
            type=TaskType.MESSENGER_SEND.value,
            origin=TaskOrigin.HUMAN.value,
            idempotency_key="idem_p01_uncertain",
            status=TaskStatus.SENDING.value,
            payload_json=json.dumps({"text": "Chốt đơn"}),
            created_at=utcnow(),
        )
        verify_db.add(t_out)
        verify_db.commit()
        changed = mark_crashed_sending_tasks_uncertain(verify_db)
        assert changed >= 1
        verify_db.refresh(t_out)
        assert t_out.status == TaskStatus.UNCERTAIN.value
        assert lease_next_task(verify_db, acc_id, "worker_test") is None

    engine.dispose()


def test_p01_review_m1_m2_stale_echo_window_and_disjoint_ack_reject(
    db_session: Session,
) -> None:
    """M1 & M2: Verifies 180s window on T05 fallback and strict disjointness between
    acked_msg_ids and rejected_items when a batch has colliding msg_ids across threads.
    """
    acc, conn = _seed_zalo_env(db_session, uin="9010005", account_name="Zalo M1M2")
    now = utcnow()

    # Seed conversation & an already-bound recent echo + an EXPIRED (>180s) unbound m_desk_* row
    r0 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "th_m1",
                "msgId": "z_bound_1",
                "isSelf": True,
                "text": "Dạ shop còn hàng ạ",
                "ts": int(now.timestamp() * 1000),
            }
        ],
        allow_desk_push=True,
        defer_profile_refresh=True,
    )
    assert r0["acked_msg_ids"] == ["z_bound_1"]
    conv = db_session.query(Conversation).filter(Conversation.account_id == acc.id).one()

    stale_local = Message(
        id="m_stale_local_300s",
        conversation_id=conv.id,
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_msg_id="m_desk_stale_300s",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        content_text="Dạ shop còn hàng ạ",
        created_at=now - timedelta(seconds=300),
    )
    db_session.add(stale_local)
    db_session.commit()

    # M1: New echo with identical text must NOT hijack the 300s-old m_desk_stale_300s record
    r1 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "th_m1",
                "msgId": "z_new_echo_2",
                "isSelf": True,
                "text": "Dạ shop còn hàng ạ",
                "ts": int((now + timedelta(seconds=2)).timestamp() * 1000),
            }
        ],
        allow_desk_push=True,
        defer_profile_refresh=True,
    )
    assert r1["acked_msg_ids"] == ["z_new_echo_2"]
    db_session.refresh(stale_local)
    assert stale_local.external_msg_id == "m_desk_stale_300s", "Stale >180s m_desk_* must not be hijacked"
    assert db_session.query(Message).filter(Message.external_msg_id == "z_new_echo_2").count() == 1

    # M2: Colliding msg_id across two different threads in the SAME batch (both orderings)
    r2 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {"threadId": "th_m1", "msgId": "dup_mid_1", "text": "Valid first", "ts": int(now.timestamp() * 1000)},
            {"threadId": "th_wrong", "msgId": "dup_mid_1", "text": "Wrong thread second", "ts": int(now.timestamp() * 1000)},
        ],
        allow_desk_push=True,
        defer_profile_refresh=True,
    )
    assert "dup_mid_1" in r2["acked_msg_ids"]
    assert set(r2["acked_msg_ids"]).isdisjoint({item["msg_id"] for item in r2["rejected_items"]})

    # Reverse ordering: wrong thread first, valid owner second for an existing msg_id
    r3 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {"threadId": "th_wrong", "msgId": "dup_mid_1", "text": "Wrong thread first", "ts": int(now.timestamp() * 1000)},
            {"threadId": "th_m1", "msgId": "dup_mid_1", "text": "Valid owner second", "ts": int(now.timestamp() * 1000)},
        ],
        allow_desk_push=True,
        defer_profile_refresh=True,
    )
    assert "dup_mid_1" in r3["acked_msg_ids"]
    assert set(r3["acked_msg_ids"]).isdisjoint({item["msg_id"] for item in r3["rejected_items"]})


def test_p01_review_m4_asgi_response_body_flushes_before_deferred_profile_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M4: Proves at the raw ASGI layer that `http.response.body` (more_body=False) is sent
    strictly BEFORE the deferred `refresh_customer_profile` background task starts.
    """
    import asyncio

    monkeypatch.setattr(settings, "admin_api_token", "p01_asgi_tok")
    db_file = tmp_path / "p01_asgi.sqlite"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    ensure_desk_sync_tables(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionLocal() as seed_db:
        _seed_zalo_env(seed_db, uin="9010006", account_name="Zalo ASGI")

    timestamps: dict[str, float] = {}
    real_refresh = customer_profiles.refresh_customer_profile

    def _delayed_refresh(db, *, conversation_id: str, on_sync: bool = False, local_only: bool = False):
        timestamps["profile_refresh_started_at"] = time.perf_counter()
        time.sleep(0.4)
        return real_refresh(db, conversation_id=conversation_id, on_sync=on_sync, local_only=local_only)

    monkeypatch.setattr(customer_profiles, "refresh_customer_profile", _delayed_refresh)

    def _override_db():
        with SessionLocal() as s:
            yield s

    fastapi_app.dependency_overrides[get_db] = _override_db
    try:
        req_body = json.dumps(
            {
                "uin": "9010006",
                "messages": [
                    {
                        "threadId": "th_asgi_1",
                        "threadName": "Khach ASGI",
                        "msgId": "asgi_m1",
                        "text": "Hỏi giá ThinkPad X1",
                        "ts": int(datetime(2026, 12, 26, 13, 0, tzinfo=UTC).timestamp() * 1000),
                    }
                ],
            }
        ).encode("utf-8")

        async def _invoke_asgi() -> tuple[int, dict]:
            sent_body_chunks: list[bytes] = []
            status_code = 0
            body_delivered = False

            async def receive():
                nonlocal body_delivered
                if not body_delivered:
                    body_delivered = True
                    return {"type": "http.request", "body": req_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                elif message["type"] == "http.response.body":
                    sent_body_chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        timestamps["response_body_sent_at"] = time.perf_counter()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/desk/v1/zalo/events",
                "raw_path": b"/api/desk/v1/zalo/events",
                "query_string": b"",
                "headers": [
                    (b"host", b"127.0.0.1:8080"),
                    (b"content-type", b"application/json"),
                    (b"x-admin-token", b"p01_asgi_tok"),
                ],
                "client": ("127.0.0.1", 54321),
                "server": ("127.0.0.1", 8080),
            }
            timestamps["req_started_at"] = time.perf_counter()
            await fastapi_app(scope, receive, send)
            return status_code, json.loads(b"".join(sent_body_chunks).decode("utf-8"))

        status_code, payload = asyncio.run(_invoke_asgi())
        assert status_code == 200
        assert payload["ok"] is True
        assert payload["acked_msg_ids"] == ["asgi_m1"]
        assert "response_body_sent_at" in timestamps
        assert "profile_refresh_started_at" in timestamps
        assert (
            timestamps["response_body_sent_at"] <= timestamps["profile_refresh_started_at"]
        ), f"HTTP ACK must finish before deferred profile refresh starts: {timestamps}"
        ack_elapsed = timestamps["response_body_sent_at"] - timestamps["req_started_at"]
        assert ack_elapsed < 0.35, f"HTTP ACK ({ack_elapsed:.3f}s) was blocked by 0.4s profile refresh"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
        engine.dispose()
