"""Focused offline regression tests for Desk-Bridge ctdozlite & Zalo sync."""
from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import event

from app.autosale.inbox_pro import mark_conversation_read
from app.connectors import ctdozlite, zalo_mcp
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    utcnow,
)


def _bind_fake_desk(monkeypatch, db_session, state, *, port: int = 17890) -> str:
    def handle(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "127.0.0.1" and req.url.port == port
        assert req.headers["Authorization"] == "Bearer test-only"
        path = req.url.path
        state["calls"].append((req.method, path, dict(req.url.params)))
        if path == "/api/v1/status":
            if callable(state.get("on_status")):
                state["on_status"](state)
            status_uid = state["status_uid"]
            if callable(status_uid):
                status_uid = status_uid(state)
            body = {
                "ok": True,
                "app": "ctdozlite",
                "logged_in": True,
                "uin": status_uid,
                "display_name": state.get("display_name", "Desk Test"),
                "threads_in_db": len(state["threads"]),
            }
            if state.get("version") is not None:
                body["version"] = state["version"]
            return httpx.Response(200, json=body)
        if path == "/api/v1/threads":
            return httpx.Response(200, json={"threads": state["threads"]})
        if path == "/api/v1/unread":
            if state.get("unread_status", 200) != 200:
                return httpx.Response(state["unread_status"], json={"error": "unread unavailable"})
            return httpx.Response(200, json=state["unread_payload"])
        if path.startswith("/api/v1/threads/") and path.endswith("/messages"):
            tid = path.split("/")[-2]
            state["fetched_threads"].append(tid)
            msgs = state["messages_by_thread"].get(tid, [])
            return httpx.Response(200, json={"thread_id": tid, "messages": msgs})
        if path.startswith("/api/v1/threads/") and path.endswith("/read") and req.method == "POST":
            tid = path.split("/")[-2]
            payload = json.loads(req.content)
            state["read_calls"].append((tid, payload))
            if "read_response_override" in state:
                return httpx.Response(200, json=state["read_response_override"])
            resp_tid = state.get("read_response_tid", tid)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": resp_tid,
                    "msg_id": payload.get("msg_id") or "999",
                    "is_group": bool(payload.get("is_group", False)),
                    "seen_receipt_sent": True,
                },
            )
        if path == "/api/v1/messages/send" and req.method == "POST":
            payload = json.loads(req.content)
            state["sent"].append(payload)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "to_id": payload["to_id"],
                    "response": {"error_code": 0, "data": {"msgId": "88888888"}},
                },
            )
        raise AssertionError(f"Unexpected HTTP request: {req.method} {req.url}")

    monkeypatch.setattr(
        ctdozlite,
        "_client",
        lambda p: httpx.Client(
            base_url=f"http://127.0.0.1:{p}/api/v1/",
            headers={"Authorization": "Bearer test-only"},
            transport=httpx.MockTransport(handle),
        ),
    )
    return ctdozlite.bind(db_session, port, readonly=False)


def _new_state(*, uid: str = "111", version: str | None = "0.2.0-beta") -> dict:
    return {
        "status_uid": uid,
        "version": version,
        "threads": [],
        "unread_payload": {"ok": True, "total_unread": 0, "threads": []},
        "messages_by_thread": {},
        "calls": [],
        "fetched_threads": [],
        "read_calls": [],
        "sent": [],
    }


def test_poll_messages_prioritizes_unread_thread_id_dedups_batch_and_retains_metadata(monkeypatch, db_session):
    state = _new_state(uid="111", version="0.2.0-beta")
    state["threads"] = [{"id": str(1000 + i), "is_group": False, "name": f"Khach {i}"} for i in range(15)]
    state["unread_payload"] = {
        "ok": True,
        "total_unread": 2,
        "threads": [
            {"thread_id": "1000", "unread_count": 1, "last_read_msg_id": "100"},
            {"thread_id": "1014", "unread_count": 1, "last_read_msg_id": "200"},
        ],
    }
    ts_ms = int(utcnow().timestamp() * 1000) - 7200_000
    state["messages_by_thread"]["1014"] = [
        {
            "thread_id": "1014",
            "msg_id": "201",
            "ts": ts_ms,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.text",
            "text": "Rep tin cu",
            "raw_json": json.dumps({"reply_to_id": "199"}),
        },
        {
            "thread_id": "1014",
            "msg_id": "202",
            "ts": ts_ms + 1000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.photo",
            "text": "",
            "replyToId": "201",
            "raw_json": json.dumps({"photo_original_url": "https://photo.zdn.vn/clean.jpg"}),
        },
        {
            "thread_id": "1014",
            "msg_id": "203",
            "ts": ts_ms + 2000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.file",
            "text": "",
            "raw_json": json.dumps({"link_url": "https://files.zdn.vn/bao-gia.pdf", "link_title": "Bao gia.pdf"}),
        },
        {
            "thread_id": "1014",
            "msg_id": "204",
            "ts": ts_ms + 3000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.location",
            "text": "",
            "raw_json": json.dumps({"location": {"lat": 10.7769, "lng": 106.7009, "label": "CitiLap Q1"}}),
        },
        {
            "thread_id": "1014",
            "msg_id": "205",
            "ts": ts_ms + 4000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.photo",
            "text": "Tin da tu huy",
            "raw_json": json.dumps({"vanished": True, "photo_original_url": "https://photo.zdn.vn/leaked.jpg"}),
        },
        {
            "thread_id": "1014",
            "msg_id": "206",
            "ts": ts_ms + 5000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.photo",
            "text": "URL rieng tu",
            "raw_json": json.dumps({"photo_original_url": "http://127.0.0.1/secret.png"}),
        },
        {
            "thread_id": "1014",
            "msg_id": "207",
            "ts": ts_ms + 6000,
            "sender_id": "1014",
            "sender_name": "Lan",
            "is_outgoing": False,
            "msg_type": "chat.photo",
            "text": "IP noi bo",
            "raw_json": json.dumps({"photo_original_url": "https://192.168.1.5/p.jpg"}),
        },
    ]

    cid = _bind_fake_desk(monkeypatch, db_session, state)
    conn = db_session.get(ExternalConnection, cid)
    poll = ctdozlite.poll_messages(conn, history=False)
    assert poll["ok"] is True
    assert poll["partial_read"] is False
    assert poll["unread_watermarks"] == {"1000": "100", "1014": "200"}
    assert state["fetched_threads"].count("1000") == 1
    assert "1014" in state["fetched_threads"]
    assert state["fetched_threads"].count("1014") == 1

    res = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)
    assert res["ok"] is True and res["imported_messages"] == 7
    assert db_session.query(Task).count() == 0

    def _meta(ext_mid: str) -> tuple[Message, MessageContent, dict]:
        m = db_session.query(Message).filter_by(external_msg_id=ext_mid).one()
        mc = db_session.get(MessageContent, m.id)
        return m, mc, json.loads(mc.metadata_json)

    _m1, _mc1, md1 = _meta("201")
    assert md1["reply_to_id"] == "199" and md1["is_historical"] is True

    _m2, mc2, md2 = _meta("202")
    assert md2["reply_to_id"] == "201"
    assert json.loads(mc2.media_urls_json) == ["https://photo.zdn.vn/clean.jpg"]

    m3, mc3, _md3 = _meta("203")
    assert "https://files.zdn.vn/bao-gia.pdf" in m3.content_text
    assert json.loads(mc3.media_urls_json) == ["https://files.zdn.vn/bao-gia.pdf"]

    m4, _mc4, _md4 = _meta("204")
    assert "10.7769, 106.7009" in m4.content_text and "CitiLap Q1" in m4.content_text

    m5, mc5, _md5 = _meta("205")
    assert "leaked.jpg" not in m5.content_text and json.loads(mc5.media_urls_json) == []

    m6, mc6, _md6 = _meta("206")
    assert "127.0.0.1" not in m6.content_text and json.loads(mc6.media_urls_json) == []

    m7, mc7, _md7 = _meta("207")
    assert "192.168.1.5" not in m7.content_text and json.loads(mc7.media_urls_json) == []


def test_repeated_live_push_and_historical_poll_overlap_idempotent_and_retains_identity(monkeypatch, db_session):
    state = _new_state(uid="222", version="0.2.0-beta")
    ts_ms = int(utcnow().timestamp() * 1000)
    state["threads"] = [{"id": "333001", "is_group": False, "name": "Anh Huy"}]
    state["unread_payload"] = {
        "ok": True,
        "total_unread": 1,
        "threads": [{"thread_id": "333001", "unread_count": 1, "last_read_msg_id": "500"}],
    }
    state["messages_by_thread"]["333001"] = [
        {
            "thread_id": "333001",
            "msg_id": "501",
            "ts": ts_ms,
            "sender_id": "333001",
            "sender_name": "Anh Huy",
            "is_outgoing": False,
            "msg_type": "chat.photo",
            "text": "",
            "raw_json": json.dumps({"reply_to_id": "499", "photo_original_url": "https://photo.zdn.vn/huy.jpg"}),
        },
        {
            "thread_id": "333001",
            "msg_id": "502",
            "ts": ts_ms + 1000,
            "sender_id": "222",
            "sender_name": "",
            "is_outgoing": True,
            "msg_type": "chat.text",
            "text": "Da em nhan duoc roi anh",
            "raw_json": "{}",
        },
    ]

    cid = _bind_fake_desk(monkeypatch, db_session, state)
    push_batch = [
        {
            "threadId": "333001",
            "threadName": "Anh Huy",
            # Missing threadType MUST default to PERSON
            "msgId": "501",
            "isSelf": False,
            "ts": ts_ms,
            "senderId": "333001",
            "senderName": "Anh Huy",
            "msgType": "chat.photo",
            "replyToId": "499",
            "imageUrl": "https://photo.zdn.vn/huy.jpg",
            "attachments": [{"type": "image", "url": "https://photo.zdn.vn/huy-2.jpg"}],
            "text": "",
        },
        # In-batch duplicate msgId
        {
            "threadId": "333001",
            "msgId": "501",
            "isSelf": False,
            "ts": ts_ms,
            "senderId": "333001",
            "senderName": "Anh Huy",
            "text": "dup",
        },
        # Explicit falsy threadType=0 MUST override stale thread_type="group"
        {
            "threadId": "333001",
            "threadType": 0,
            "thread_type": "group",
            "threadName": "Anh Huy",
            "msgId": "502",
            "isSelf": True,
            "ts": ts_ms + 1000,
            "senderId": "222",
            "senderName": "",
            "text": "Da em nhan duoc roi anh",
        },
    ]

    r1 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session, connection_id=cid, raw_messages=push_batch, history=False, allow_desk_push=True
    )
    assert r1["ok"] is True and r1["imported_messages"] == 2 and r1["deduped_messages"] == 1
    r2 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session, connection_id=cid, raw_messages=push_batch, history=False, allow_desk_push=True
    )
    assert r2["ok"] is True and r2["imported_messages"] == 0 and r2["deduped_messages"] == 3

    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:333001").one()
    ctx = db_session.get(ConversationContext, conv.id)
    assert ctx is not None and ctx.peer_kind == "PERSON" and ctx.provider == "ctdozlite"
    assert conv.customer_name == "Anh Huy"

    m501 = db_session.query(Message).filter_by(external_msg_id="501").one()
    mc501 = db_session.get(MessageContent, m501.id)
    assert json.loads(mc501.metadata_json)["reply_to_id"] == "499"
    assert "https://photo.zdn.vn/huy.jpg" in m501.content_text
    assert "https://photo.zdn.vn/huy-2.jpg" in m501.content_text

    # Own message without senderName MUST NOT inherit customer's name
    m502 = db_session.query(Message).filter_by(external_msg_id="502").one()
    mc502 = db_session.get(MessageContent, m502.id)
    assert mc502.sender_name in (None, "")
    assert m502.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value

    # Mark read in Bridge, then overlap with REST poll still reporting unread -> NO dupes, NO resurfacing
    mark_conversation_read(db_session, conv.id, commit=True)
    r3 = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)
    assert r3["ok"] is True and r3["imported_messages"] == 0 and r3["deduped_messages"] == 2
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 2
    ist = db_session.get(ConversationInboxState, conv.id, populate_existing=True)
    assert ist is not None and ist.is_unread is False
    assert db_session.query(Task).count() == 0


def test_rest_poll_recovers_missed_live_unread_without_resurfacing_or_guessing_by_timestamp(monkeypatch, db_session):
    state = _new_state(uid="333", version="0.2.0-beta")
    now_ms = int(utcnow().timestamp() * 1000)
    old_ms = now_ms - 86_400_000 * 3
    state["threads"] = [
        {"id": "4001", "is_group": False, "name": "Khach A"},
        {"id": "4002", "is_group": False, "name": "Khach B"},
        {"id": "4003", "is_group": False, "name": "Khach C"},
        {"id": "4004", "is_group": False, "name": "Khach D"},
    ]
    state["unread_payload"] = {
        "ok": True,
        "total_unread": 4,
        "threads": [
            # Authoritative watermark (even with old timestamp!)
            {"thread_id": "4001", "unread_count": 1, "last_read_msg_id": "100"},
            # Missing last_read_msg_id -> MUST stay quiet even with fresh timestamp
            {"thread_id": "4002", "unread_count": 1},
            # Authoritative watermark, but newer is_self in same poll supersedes customer msg
            {"thread_id": "4003", "unread_count": 1, "last_read_msg_id": "300"},
            # Authoritative watermark, tested under explicit history=True backfill
            {"thread_id": "4004", "unread_count": 1, "last_read_msg_id": "400"},
        ],
    }
    state["messages_by_thread"] = {
        "4001": [
            {
                "thread_id": "4001", "msg_id": "105", "ts": old_ms, "sender_id": "4001",
                "sender_name": "Khach A", "is_outgoing": False, "msg_type": "chat.text", "text": "Tin cu bi lo",
            },
        ],
        "4002": [
            {
                "thread_id": "4002", "msg_id": "205", "ts": now_ms, "sender_id": "4002",
                "sender_name": "Khach B", "is_outgoing": False, "msg_type": "chat.text", "text": "Khong co moc",
            },
        ],
        "4003": [
            {
                "thread_id": "4003", "msg_id": "305", "ts": now_ms, "sender_id": "4003",
                "sender_name": "Khach C", "is_outgoing": False, "msg_type": "chat.text", "text": "Khach hoi",
            },
            {
                "thread_id": "4003", "msg_id": "306", "ts": now_ms + 1000, "sender_id": "333",
                "sender_name": "Sale", "is_outgoing": True, "msg_type": "chat.text", "text": "Da tra loi",
            },
        ],
        "4004": [],
    }

    cid = _bind_fake_desk(monkeypatch, db_session, state)
    # Force account AI_AUTO to prove REST poll NEVER creates AI tasks
    acc = db_session.get(Account, f"acc_zalo_{state['status_uid']}")
    acc.messenger_mode = MessengerMode.AI_AUTO.value
    db_session.commit()

    # 1. Explicit history=True backfill on 4004 MUST stay quiet even for fresh ts > last_read_msg_id
    state["messages_by_thread"]["4004"] = [
        {
            "thread_id": "4004", "msg_id": "405", "ts": now_ms, "sender_id": "4004",
            "sender_name": "Khach D", "is_outgoing": False, "msg_type": "chat.text", "text": "Backfill moi",
        },
    ]
    res_hist = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=True)
    assert res_hist["ok"] is True
    for tid in ("4001", "4002", "4003", "4004"):
        c = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:{tid}").one()
        st = db_session.get(ConversationInboxState, c.id)
        assert st is None or st.is_unread is False
    assert db_session.query(Task).count() == 0

    # 2. Regular REST poll with a new missed message on 4001 (old ts!), 4002 (no watermark), 4003 (superseded)
    state["messages_by_thread"]["4001"].append({
        "thread_id": "4001", "msg_id": "108", "ts": old_ms + 5000, "sender_id": "4001",
        "sender_name": "Khach A", "is_outgoing": False, "msg_type": "chat.text", "text": "Missed live",
    })
    state["messages_by_thread"]["4002"].append({
        "thread_id": "4002", "msg_id": "208", "ts": now_ms + 5000, "sender_id": "4002",
        "sender_name": "Khach B", "is_outgoing": False, "msg_type": "chat.text", "text": "No watermark fresh",
    })
    state["messages_by_thread"]["4003"].extend([
        {
            "thread_id": "4003", "msg_id": "308", "ts": now_ms + 2000, "sender_id": "4003",
            "sender_name": "Khach C", "is_outgoing": False, "msg_type": "chat.text", "text": "Superseded",
        },
        {
            "thread_id": "4003", "msg_id": "309", "ts": now_ms + 3000, "sender_id": "333",
            "sender_name": "Sale", "is_outgoing": True, "msg_type": "chat.text", "text": "Sale replied",
        },
    ])

    r_poll = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r_poll["ok"] is True and r_poll["imported_messages"] == 4
    assert db_session.query(Task).count() == 0

    c1 = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:4001").one()
    c2 = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:4002").one()
    c3 = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:4003").one()
    m108 = db_session.query(Message).filter_by(external_msg_id="108").one()
    assert json.loads(db_session.get(MessageContent, m108.id).metadata_json)["is_historical"] is True

    st1 = db_session.get(ConversationInboxState, c1.id, populate_existing=True)
    assert st1 is not None and st1.is_unread is True and st1.unread_count == 1
    st2 = db_session.get(ConversationInboxState, c2.id, populate_existing=True)
    assert st2 is None or st2.is_unread is False
    st3 = db_session.get(ConversationInboxState, c3.id, populate_existing=True)
    assert st3 is None or st3.is_unread is False

    # Repeated poll MUST NOT bump unread_count
    r_rep = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r_rep["imported_messages"] == 0
    db_session.refresh(st1)
    assert st1.unread_count == 1

    # Mark read in Bridge while Desk still reports unread -> older gap message (106 < 108) MUST NOT resurface unread
    mark_conversation_read(db_session, c1.id, commit=True)
    state["messages_by_thread"]["4001"].append({
        "thread_id": "4001", "msg_id": "106", "ts": now_ms + 9000, "sender_id": "4001",
        "sender_name": "Khach A", "is_outgoing": False, "msg_type": "chat.text", "text": "Gap backfill",
    })
    r_gap = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r_gap["imported_messages"] == 1
    db_session.refresh(st1)
    assert st1.is_unread is False

    # Legacy v0.1.8 (no /api/v1/unread) MUST stay quiet even for fresh-timestamp messages
    state["version"] = "0.1.8"
    state["messages_by_thread"]["4001"].append({
        "thread_id": "4001", "msg_id": "120", "ts": now_ms + 15000, "sender_id": "4001",
        "sender_name": "Khach A", "is_outgoing": False, "msg_type": "chat.text", "text": "Legacy v1 fresh",
    })
    r_v1 = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r_v1["ok"] is True and r_v1["imported_messages"] == 1
    db_session.refresh(st1)
    assert st1.is_unread is False
    assert db_session.query(Task).count() == 0


def test_native_connector_rejects_wrong_uin_invalid_uin_and_cross_account_mark_read(monkeypatch, db_session):
    state = _new_state(uid="444", version="0.2.0-beta")
    state["threads"] = [{"id": "5551", "is_group": False, "name": "Khach 444"}]
    state["messages_by_thread"]["5551"] = [
        {
            "thread_id": "5551", "msg_id": "701", "ts": int(utcnow().timestamp() * 1000),
            "sender_id": "5551", "sender_name": "Khach 444", "is_outgoing": False,
            "msg_type": "chat.text", "text": "Chao",
        }
    ]
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    conn_a = db_session.get(ExternalConnection, cid)
    conv_a = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:5551").one()

    # Create second account + conversation + foreign-connection conversation
    acc_b = Account(
        id="acc_zalo_555",
        name="Zalo B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conv_b = Conversation(
        id="conv_zalo_foreign_b",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_thread_id="zalo:conn_ctdo_555:5552",
        customer_name="Khach B",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    conv_other_conn = Conversation(
        id="conv_zalo_other_conn",
        channel_type=ChannelType.ZALO.value,
        account_id=conn_a.account_id,
        external_thread_id="zalo:conn_deleted_old:5553",
        customer_name="Khach Old Conn",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([acc_b, conv_b, conv_other_conn])
    db_session.commit()

    # 1. Cross-account & foreign connection prefix rejected pre-HTTP (0 calls, no DB mutation)
    state["calls"].clear()
    assert ctdozlite.mark_read(db_session, conn_a, conv_b, msg_id="701") == {
        "ok": False, "error": "CTDOZLITE_INVALID_TARGET",
    }
    assert ctdozlite.mark_read(db_session, conn_a, conv_other_conn, msg_id="701") == {
        "ok": False, "error": "CTDOZLITE_INVALID_TARGET",
    }
    db_session.refresh(conv_b)
    db_session.refresh(conv_other_conn)
    assert conv_other_conn.external_thread_id == "zalo:conn_deleted_old:5553"
    assert state["calls"] == []

    # 2. Non-CONNECTED status and readonly perm_level rejected pre-HTTP by mark_read
    for bad_status in ("ERROR", "DISCONNECTED", "PENDING"):
        conn_a.status = bad_status
        db_session.commit()
        state["calls"].clear()
        assert ctdozlite.mark_read(db_session, conn_a, conv_a, msg_id="701") == {
            "ok": False, "error": "CTDOZLITE_READ_BLOCKED",
        }
        assert state["calls"] == []
    conn_a.status = "CONNECTED"
    conn_a.perm_level = "readonly"
    db_session.commit()
    state["calls"].clear()
    assert ctdozlite.mark_read(db_session, conn_a, conv_a, msg_id="701") == {
        "ok": False, "error": "CTDOZLITE_READ_BLOCKED",
    }
    assert state["calls"] == []

    # Legacy Sale dispatch_text on perm_level="readonly" still works
    assert ctdozlite.dispatch_text(db_session, conn_a, conv_a, "Sale van gui duoc") == {
        "ok": True, "message_id": "88888888",
    }
    conn_a.perm_level = "full"
    db_session.commit()

    # 3. Invalid UINs on conn.external_id rejected pre-HTTP across mark_read, poll_messages, list_unread
    orig_uid = conn_a.external_id
    orig_acc = conn_a.account_id
    for bad_uin in ("", "0", "0123", "bad-uin", "444 ", None):
        conn_a.external_id = bad_uin
        conn_a.account_id = f"acc_zalo_{bad_uin}" if isinstance(bad_uin, str) else orig_acc
        state["calls"].clear()
        assert ctdozlite.mark_read(db_session, conn_a, conv_a, msg_id="701")["ok"] is False
        with pytest.raises(ctdozlite.NativeError):
            ctdozlite.poll_messages(conn_a, history=False)
        assert ctdozlite.list_unread(conn_a)["ok"] is False
        assert state["calls"] == []
    conn_a.external_id = orig_uid
    conn_a.account_id = orig_acc
    db_session.commit()

    # 4. Wrong/invalid UIN returned by Desk /status blocks POST /threads/.../read
    for bad_live_uid in ("999", "", "0", "bad"):
        state["status_uid"] = bad_live_uid
        state["read_calls"].clear()
        res = ctdozlite.mark_read(db_session, conn_a, conv_a, msg_id="701")
        assert res["ok"] is False
        assert state["read_calls"] == []
    state["status_uid"] = "444"

    # 5. Mismatched thread_id in /read 200 response fails closed
    state["read_response_tid"] = "999999"
    assert ctdozlite.mark_read(db_session, conn_a, conv_a, msg_id="701") == {
        "ok": False, "error": "CTDOZLITE_MARK_READ_FAILED",
    }
    state.pop("read_response_tid", None)

    # 6. Mid-poll UIN switch aborts poll_messages and imports 0 messages
    status_seq = iter(["444", "999"])
    state["status_uid"] = lambda _st: next(status_seq)
    state["messages_by_thread"]["5551"].append({
        "thread_id": "5551", "msg_id": "702", "ts": int(utcnow().timestamp() * 1000),
        "sender_id": "5551", "sender_name": "Khach 444", "is_outgoing": False,
        "msg_type": "chat.text", "text": "Khong duoc nhap",
    })
    res_switch = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)
    assert res_switch["ok"] is False
    assert db_session.query(Message).filter_by(external_msg_id="702").count() == 0


def test_sync_zalo_messages_query_volume_bounded_on_repeated_polls(monkeypatch, db_session):
    state = _new_state(uid="666", version="0.2.0-beta")
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    ts_ms = int(utcnow().timestamp() * 1000)

    # Use snake_case msg_id / thread_id keys (no KeyError) across 30 messages / 3 threads
    batch = [
        {
            "thread_id": f"80{idx % 3}",
            "thread_name": f"Khach {idx % 3}",
            "thread_type": 0,
            "msg_id": str(9000 + idx),
            "is_outgoing": idx % 2 == 1,
            "ts": ts_ms + idx * 1000,
            "sender_id": "666" if idx % 2 == 1 else f"80{idx % 3}",
            "sender_name": "" if idx % 2 == 1 else f"Khach {idx % 3}",
            "msg_type": "chat.text",
            "text": f"Tin {idx}",
        }
        for idx in range(30)
    ]

    first = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session, connection_id=cid, raw_messages=batch, history=True, allow_desk_push=True
    )
    assert first["ok"] is True and first["imported_messages"] == 30 and first["deduped_messages"] == 0

    engine = db_session.get_bind()
    sql_statements: list[str] = []

    def _count_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            sql_statements.append(upper.split()[0])

    event.listen(engine, "before_cursor_execute", _count_sql)
    try:
        second = zalo_mcp.sync_zalo_messages_to_inbox(
            db_session, connection_id=cid, raw_messages=batch, history=True, allow_desk_push=True
        )
    finally:
        event.remove(engine, "before_cursor_execute", _count_sql)

    assert second["ok"] is True and second["imported_messages"] == 0 and second["deduped_messages"] == 30
    assert len(sql_statements) <= 8, f"Expected <= 8 SQL statements, got {len(sql_statements)}: {sql_statements}"


def test_unread_watermark_lookup_uses_grouped_aggregate_without_full_history_scan(monkeypatch, db_session):
    from datetime import timedelta

    state = _new_state(uid="777", version="0.2.0-beta")
    state["threads"] = [{"id": "7001", "is_group": False, "name": "Khach Hist"}]
    state["unread_payload"] = {
        "ok": True,
        "total_unread": 1,
        "threads": [{"thread_id": "7001", "unread_count": 1, "last_read_msg_id": "900"}],
    }
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    acc_id = f"acc_zalo_{state['status_uid']}"
    base_ts = utcnow() - timedelta(days=2)
    conv = Conversation(
        id="conv_hist_wm",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_id,
        external_thread_id=f"zalo:{cid}:7001",
        customer_name="Khach Hist",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=base_ts,
    )
    db_session.add(conv)
    db_session.flush()
    for i in range(1, 251):
        ext_id = "1000" if i == 250 else ("m_desk_abc" if i == 249 else str(i))
        db_session.add(
            Message(
                id=f"msg_hist_{i}",
                conversation_id=conv.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_id,
                external_msg_id=ext_id,
                sender_origin=SenderOrigin.CUSTOMER.value if i % 2 else SenderOrigin.HUMAN_CHATWOOT.value,
                content_text=f"h{i}",
                created_at=base_ts + timedelta(seconds=i),
            )
        )
    db_session.add(
        Message(
            id="msg_hist_999",
            conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_msg_id="999",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="numeric 999",
            created_at=base_ts + timedelta(seconds=300),
        )
    )
    db_session.commit()
    mark_conversation_read(db_session, conv.id, commit=True)

    # New message 950 is strictly below numeric max 1000 -> MUST stay read (proves numeric, not lex, ordering!)
    state["messages_by_thread"]["7001"] = [
        {
            "thread_id": "7001", "msg_id": "950", "ts": int((base_ts + timedelta(seconds=400)).timestamp() * 1000),
            "sender_id": "7001", "sender_name": "Khach Hist", "is_outgoing": False,
            "msg_type": "chat.text", "text": "Older than 1000",
        }
    ]
    engine = db_session.get_bind()
    captured_sql: list[str] = []

    def _capture(_conn, _cursor, statement, _params, _ctx, _executemany):
        captured_sql.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        res = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert res["ok"] is True and res["imported_messages"] == 1
    ist = db_session.get(ConversationInboxState, conv.id, populate_existing=True)
    assert ist is not None and ist.is_unread is False

    msg_table_selects = [s for s in captured_sql if "FROM messages" in s and "GROUP BY" in s]
    assert msg_table_selects, f"Expected grouped watermark SQL query, got: {captured_sql}"
    unbounded_scans = [
        s for s in captured_sql
        if "FROM messages" in s
        and "conversation_id IN" in s
        and "GROUP BY" not in s
        and "LIMIT" not in s
    ]
    assert unbounded_scans == [], f"Found unbounded full-history message scans: {unbounded_scans}"

    # Verify fallback bounded recent-row path for non-sqlite/postgresql dialects
    monkeypatch.setattr(engine.dialect, "name", "other_sql")
    fb_any, fb_self, fb_any_ts, _fb_self_ts = zalo_mcp._load_prior_message_watermarks(
        db_session, [conv.id], fallback_recent_limit=50
    )
    assert fb_any[conv.id] == "1000"
    assert fb_self[conv.id] == "1000"
    assert fb_any_ts[conv.id] is not None


def test_rest_poll_snapshot_prevents_unread_inflation_on_out_of_order_gap_109_106_and_repeats(monkeypatch, db_session):
    state = _new_state(uid="778", version="0.2.0-beta")
    now_ms = int(utcnow().timestamp() * 1000)
    state["threads"] = [
        {"id": "8101", "is_group": False, "name": "Read At 108"},
        {"id": "8102", "is_group": False, "name": "Unread At 108"},
        {"id": "8103", "is_group": False, "name": "Brand New"},
    ]
    state["unread_payload"] = {
        "ok": True,
        "total_unread": 3,
        "threads": [
            {"thread_id": "8101", "unread_count": 1, "last_read_msg_id": "1100"},
            {"thread_id": "8102", "unread_count": 1, "last_read_msg_id": "2100"},
            {"thread_id": "8103", "unread_count": 1, "last_read_msg_id": "3100"},
        ],
    }
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    acc_id = f"acc_zalo_{state['status_uid']}"

    def _seed_conv(tid: str, seed_mid: str, *, is_unread: bool) -> Conversation:
        conv = Conversation(
            id=f"conv_gap_{tid}",
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_thread_id=f"zalo:{cid}:{tid}",
            customer_name=f"Khach {tid}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        db_session.add(conv)
        db_session.flush()
        db_session.add(
            Message(
                id=f"msg_seed_{tid}_{seed_mid}",
                conversation_id=conv.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_id,
                external_msg_id=seed_mid,
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=f"Seed {seed_mid}",
                created_at=utcnow(),
            )
        )
        db_session.flush()
        db_session.add(
            ConversationInboxState(
                conversation_id=conv.id,
                is_unread=is_unread,
                unread_count=1 if is_unread else 0,
                updated_at=utcnow(),
            )
        )
        return conv

    c_read = _seed_conv("8101", "1108", is_unread=False)
    c_unread = _seed_conv("8102", "2108", is_unread=True)
    db_session.commit()

    def _gap_pair(tid: str, base: int) -> list[dict]:
        return [
            {
                "thread_id": tid, "msg_id": str(base + 109), "ts": now_ms, "sender_id": tid,
                "sender_name": "K", "is_outgoing": False, "msg_type": "chat.text", "text": f"Newest {base + 109}",
            },
            {
                "thread_id": tid, "msg_id": str(base + 106), "ts": now_ms + 1000, "sender_id": tid,
                "sender_name": "K", "is_outgoing": False, "msg_type": "chat.text", "text": f"Older gap {base + 106}",
            },
        ]

    state["messages_by_thread"] = {
        "8101": _gap_pair("8101", 1000),
        "8102": _gap_pair("8102", 2000),
        "8103": _gap_pair("8103", 3000),
    }

    r1 = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r1["ok"] is True and r1["imported_messages"] == 6
    c_new = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:8103").one()

    st_read = db_session.get(ConversationInboxState, c_read.id, populate_existing=True)
    st_unread = db_session.get(ConversationInboxState, c_unread.id, populate_existing=True)
    st_new = db_session.get(ConversationInboxState, c_new.id, populate_existing=True)
    assert st_read is not None and st_read.is_unread is True and st_read.unread_count == 1
    assert st_unread is not None and st_unread.is_unread is True and st_unread.unread_count == 2
    assert st_new is not None and st_new.is_unread is True and st_new.unread_count == 1

    # Repeated poll MUST NOT inflate any unread_count
    r2 = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert r2["ok"] is True and r2["imported_messages"] == 0
    assert db_session.get(ConversationInboxState, c_read.id, populate_existing=True).unread_count == 1
    assert db_session.get(ConversationInboxState, c_unread.id, populate_existing=True).unread_count == 2
    assert db_session.get(ConversationInboxState, c_new.id, populate_existing=True).unread_count == 1


def test_native_attachment_kinds_photo_thumb_full_links_and_location_lon(monkeypatch, db_session):
    state = _new_state(uid="779", version="0.2.0-beta")
    ts_ms = int(utcnow().timestamp() * 1000) - 3600_000
    state["threads"] = [{"id": "9101", "is_group": False, "name": "Media Test"}]
    state["messages_by_thread"]["9101"] = [
        {
            "thread_id": "9101", "msg_id": "1001", "ts": ts_ms, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.file", "text": "",
            "raw_json": json.dumps({
                "link_url": "https://files.zdn.vn/bao-gia.pdf",
                "link_title": "bao-gia.pdf",
                "link_thumb": "https://thumb.zdn.vn/file-thumb.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1002", "ts": ts_ms + 1000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.voice", "text": "",
            "raw_json": json.dumps({
                "link_url": "https://voice.zdn.vn/v.m4a",
                "link_thumb": "https://thumb.zdn.vn/voice-thumb.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1003", "ts": ts_ms + 2000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.video.msg", "text": "",
            "raw_json": json.dumps({
                "link_url": "https://video.zdn.vn/clip.mp4",
                "link_thumb": "https://thumb.zdn.vn/video-thumb.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1004", "ts": ts_ms + 3000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.photo", "text": "",
            "raw_json": json.dumps({
                "photo_original_url": "https://photo.zdn.vn/full.jpg",
                "link_url": "https://photo.zdn.vn/alt.jpg",
                "link_thumb": "https://thumb.zdn.vn/photo-thumb.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1005", "ts": ts_ms + 4000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.photo", "text": "",
            "raw_json": json.dumps({
                "link_url": "https://photo.zdn.vn/link-full.jpg",
                "link_thumb": "https://thumb.zdn.vn/link-thumb.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1006", "ts": ts_ms + 5000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.recommended", "text": "",
            "raw_json": json.dumps({
                "link_url": "https://citilap.vn/laptop-thinkpad",
                "link_title": "ThinkPad T14",
                "link_thumb": "https://thumb.zdn.vn/link-card.jpg",
            }),
        },
        {
            "thread_id": "9101", "msg_id": "1007", "ts": ts_ms + 6000, "sender_id": "9101", "sender_name": "M",
            "is_outgoing": False, "msg_type": "chat.location", "text": "",
            "raw_json": json.dumps({
                "location": {
                    "lat": 10.7769,
                    "lon": 106.7009,
                    "label": "CitiLap Q1",
                    "address": "12 Nguyen Hue",
                    "thumb_url": "https://maps.zdn.vn/t.jpg",
                },
            }),
        },
    ]
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    res = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)
    assert res["ok"] is True and res["imported_messages"] == 7

    def _row(ext_mid: str) -> tuple[Message, MessageContent, dict]:
        m = db_session.query(Message).filter_by(external_msg_id=ext_mid).one()
        mc = db_session.get(MessageContent, m.id)
        return m, mc, json.loads(mc.metadata_json)

    m_file, mc_file, md_file = _row("1001")
    assert mc_file.content_kind == "FILE"
    assert "[Tệp đính kèm]" in m_file.content_text and "[Ảnh đính kèm" not in m_file.content_text
    assert json.loads(mc_file.media_urls_json) == ["https://files.zdn.vn/bao-gia.pdf"]
    assert md_file["thumbnail_url"] == "https://thumb.zdn.vn/file-thumb.jpg"

    m_voice, mc_voice, _md_voice = _row("1002")
    assert mc_voice.content_kind == "AUDIO"
    assert "[Tin nhắn thoại từ Zalo]" in m_voice.content_text and "[Ảnh đính kèm" not in m_voice.content_text
    assert json.loads(mc_voice.media_urls_json) == ["https://voice.zdn.vn/v.m4a"]

    m_video, mc_video, md_video = _row("1003")
    assert mc_video.content_kind == "VIDEO"
    assert "[Video đính kèm]" in m_video.content_text and "[Ảnh đính kèm" not in m_video.content_text
    assert json.loads(mc_video.media_urls_json) == ["https://video.zdn.vn/clip.mp4"]
    assert md_video["thumbnail_url"] == "https://thumb.zdn.vn/video-thumb.jpg"

    _m_p1, mc_p1, md_p1 = _row("1004")
    assert mc_p1.content_kind == "IMAGE"
    assert json.loads(mc_p1.media_urls_json) == ["https://photo.zdn.vn/full.jpg"]
    assert md_p1["thumbnail_url"] == "https://thumb.zdn.vn/photo-thumb.jpg"

    _m_p2, mc_p2, md_p2 = _row("1005")
    assert mc_p2.content_kind == "IMAGE"
    assert json.loads(mc_p2.media_urls_json) == ["https://photo.zdn.vn/link-full.jpg"]
    assert md_p2["thumbnail_url"] == "https://thumb.zdn.vn/link-thumb.jpg"

    m_link, mc_link, md_link = _row("1006")
    assert mc_link.content_kind == "LINK"
    assert "[Ảnh đính kèm" not in m_link.content_text
    assert json.loads(mc_link.media_urls_json) == ["https://citilap.vn/laptop-thinkpad"]
    assert md_link["thumbnail_url"] == "https://thumb.zdn.vn/link-card.jpg"

    m_loc, mc_loc, md_loc = _row("1007")
    assert mc_loc.content_kind == "LOCATION"
    assert "10.7769, 106.7009" in m_loc.content_text and "CitiLap Q1" in m_loc.content_text
    assert md_loc["thumbnail_url"] == "https://maps.zdn.vn/t.jpg"


def test_mark_read_fails_closed_on_empty_thread_id_stale_conv_and_account_lock(monkeypatch, db_session):
    from datetime import timedelta

    from sqlalchemy.orm import sessionmaker

    state = _new_state(uid="780", version="0.2.0-beta")
    state["threads"] = [{"id": "9201", "is_group": False, "name": "Lock Test"}]
    state["messages_by_thread"]["9201"] = [
        {
            "thread_id": "9201", "msg_id": "2001", "ts": int(utcnow().timestamp() * 1000),
            "sender_id": "9201", "sender_name": "Lock Test", "is_outgoing": False,
            "msg_type": "chat.text", "text": "Hi",
        }
    ]
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    conn = db_session.get(ExternalConnection, cid)
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:9201").one()

    # 1. Empty / whitespace / null / missing thread_id in /read 200 response fails closed
    for bad_resp in (
        {"ok": True, "thread_id": "", "msg_id": "2001"},
        {"ok": True, "thread_id": "   ", "msg_id": "2001"},
        {"ok": True, "thread_id": None, "msg_id": "2001"},
        {"ok": True, "msg_id": "2001"},
    ):
        state["read_response_override"] = bad_resp
        assert ctdozlite.mark_read(db_session, conn, conv, msg_id="2001") == {
            "ok": False, "error": "CTDOZLITE_MARK_READ_FAILED",
        }
    state.pop("read_response_override", None)

    # 2. Active AccountLock held by another worker -> blocked with 0 HTTP calls
    lk = db_session.get(AccountLock, conv.account_id, populate_existing=True)
    if lk is None:
        lk = AccountLock(
            account_id=conv.account_id,
            lock_owner="other_worker",
            lock_generation=5,
            lock_until=utcnow() + timedelta(seconds=60),
            updated_at=utcnow(),
        )
        db_session.add(lk)
    else:
        lk.lock_owner = "other_worker"
        lk.lock_generation = max(5, int(lk.lock_generation or 0) + 1)
        lk.lock_until = utcnow() + timedelta(seconds=60)
        lk.updated_at = utcnow()
    db_session.commit()
    state["calls"].clear()
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="2001") == {
        "ok": False, "error": "CTDOZLITE_READ_BLOCKED",
    }
    assert state["calls"] == []

    # 3. Expired AccountLock with unfenced previous owner -> blocked with 0 HTTP calls
    lk = db_session.get(AccountLock, conv.account_id)
    lk.lock_until = utcnow() - timedelta(seconds=10)
    db_session.commit()
    state["calls"].clear()
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="2001") == {
        "ok": False, "error": "CTDOZLITE_READ_BLOCKED",
    }
    assert state["calls"] == []

    # Clear previous owner so mark_read can acquire and cleanly release AccountLock
    lk.lock_owner = None
    db_session.commit()
    state["calls"].clear()
    ok_res = ctdozlite.mark_read(db_session, conn, conv, msg_id="2001")
    assert ok_res["ok"] is True and ok_res["thread_id"] == "9201"
    lk_after = db_session.get(AccountLock, conv.account_id, populate_existing=True)
    assert lk_after is not None and lk_after.lock_owner is None

    # 4. Concurrent Conversation mutation during /status blocks POST /read
    other_factory = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False, expire_on_commit=False)

    def _mutate_conv(_st):
        with other_factory() as other:
            row = other.get(Conversation, conv.id)
            row.external_thread_id = f"zalo:{cid}:999999"
            other.commit()

    state["on_status"] = _mutate_conv
    state["read_calls"].clear()
    res_stale = ctdozlite.mark_read(db_session, conn, conv, msg_id="2001")
    state.pop("on_status", None)
    assert res_stale == {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
    assert state["read_calls"] == []
    lk_final = db_session.get(AccountLock, conv.account_id, populate_existing=True)
    assert lk_final is not None and lk_final.lock_owner is None


def test_poll_messages_unread_error_marks_partial_and_empty_items_validates_uin_before_offset(monkeypatch, db_session):
    state = _new_state(uid="781", version="0.2.0-beta")
    state["threads"] = [{"id": str(9300 + i), "is_group": False, "name": f"T{i}"} for i in range(15)]
    cid = _bind_fake_desk(monkeypatch, db_session, state)
    conn = db_session.get(ExternalConnection, cid)
    conn.last_synced_at = None
    db_session.commit()

    # 1. /unread HTTP 500 -> partial_read=True and sync_zalo_messages_to_inbox does NOT advance last_synced_at
    state["unread_status"] = 500
    poll_err = ctdozlite.poll_messages(conn, history=False)
    assert poll_err["ok"] is True and poll_err["partial_read"] is True
    assert poll_err["unread_watermarks"] == {}
    res_err = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert res_err["ok"] is True and res_err["partial_read"] is True
    db_session.refresh(conn)
    assert conn.last_synced_at is None
    state["unread_status"] = 200

    # 2. Empty items with UIN switch on trailing /status MUST abort and NOT advance offset or last_synced_at
    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.2.0-beta", "supports_v2_api": True, "offset": 0})
    db_session.commit()
    seq = iter(["781", "999"])
    state["status_uid"] = lambda _st: next(seq)
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.poll_messages(conn, history=False)
    assert json.loads(conn.meta_json).get("offset", 0) == 0

    seq2 = iter(["781", "999"])
    state["status_uid"] = lambda _st: next(seq2)
    res_abort = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert res_abort["ok"] is False
    db_session.refresh(conn)
    assert json.loads(conn.meta_json).get("offset", 0) == 0
    assert conn.last_synced_at is None

    # 3. Empty items with consistent UIN executes 2 /status checks AND advances offset to 12
    state["status_uid"] = "781"
    state["calls"].clear()
    res_ok = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid, history=False)
    assert res_ok["ok"] is True and res_ok["imported_messages"] == 0 and res_ok["partial_read"] is False
    status_calls = [c for c in state["calls"] if c[1] == "/api/v1/status"]
    assert len(status_calls) == 2
    db_session.refresh(conn)
    assert json.loads(conn.meta_json)["offset"] == 12
    assert conn.last_synced_at is not None


def test_local_desk_launcher_never_persists_admin_token_and_preserves_user_config(monkeypatch, tmp_path, caplog):
    import hashlib
    import logging

    fake_admin_token = "fake-admin-secret-only-for-test"
    monkeypatch.setattr(ctdozlite.settings, "connectors_state_dir", str(tmp_path))
    monkeypatch.setattr(ctdozlite.settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite.settings, "admin_api_token", fake_admin_token)
    # Simulate the Windows branch without changing pathlib's process-global OS.
    class _WindowsOs:
        name = "nt"

        def __getattr__(self, name):
            return getattr(__import__("os"), name)

    monkeypatch.setattr(ctdozlite, "os", _WindowsOs())
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda port: False)
    monkeypatch.setattr(ctdozlite, "_allow_set_foreground_window", lambda: None)

    fake_fork = tmp_path / "citilap-desk.exe"
    fake_fork.write_bytes(b"desk-fork")
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_fork,))

    from app.connectors import ctdozlite_supervisor as _sup

    def _refused(*_a, **_kw):
        raise ConnectionRefusedError("offline test port free")

    monkeypatch.setattr(_sup.socket, "create_connection", _refused)
    launches: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))

    # 1. Fresh local fork launch passes token only via per-child env, never disk/argv/logs.
    with caplog.at_level(logging.DEBUG):
        assert ctdozlite.start(17890, bridge_url="http://127.0.0.1:8080/") is True

    argv, kw = launches[-1]
    assert kw["env"]["CITILAP_BRIDGE_TOKEN"] == fake_admin_token
    assert kw["env"]["CITILAP_BRIDGE_URL"] == "http://127.0.0.1:8080"
    assert "ADMIN_API_TOKEN" not in kw["env"]
    assert fake_admin_token not in " ".join(argv)
    assert kw["env"]["CTDOZLITE_API_TOKEN"] not in " ".join(argv)
    assert fake_admin_token not in caplog.text

    home_17890 = tmp_path / "ctdozlite" / "17890"
    assert {p.name for p in home_17890.iterdir()} == {"api.key", "citilap_desk_config.json"}
    cfg_17890 = home_17890 / "citilap_desk_config.json"
    parsed_fresh = json.loads(cfg_17890.read_text(encoding="utf-8"))
    assert parsed_fresh == {"base_url": "http://127.0.0.1:8080", "sender_name": "Sale CitiLap"}
    assert "api_token" not in parsed_fresh
    for fpath in tmp_path.rglob("*"):
        if fpath.is_file():
            assert fake_admin_token.encode("utf-8") not in fpath.read_bytes()

    # 2a. Full user-managed config is preserved verbatim (no overwrite with admin_api_token).
    full_user_cfg = {
        "base_url": "https://user-bridge.example",
        "sender_name": "Lan Sale",
        "api_token": "user-manual-saved-tok",
        "custom_flag": True,
    }
    raw_full = json.dumps(full_user_cfg, ensure_ascii=False, indent=2)
    cfg_17890.write_text(raw_full, encoding="utf-8")
    assert ctdozlite.start(17890, bridge_url="http://127.0.0.1:9999") is True
    assert cfg_17890.read_text(encoding="utf-8") == raw_full

    # 2b. Missing defaults never trigger a rewrite of user-managed settings.
    raw_partial = b'{"sender_name":"Minh", "custom_key":42}\r\n'
    cfg_17890.write_bytes(raw_partial)
    assert ctdozlite.start(17890, bridge_url="http://127.0.0.1:8080") is True
    assert cfg_17890.read_bytes() == raw_partial

    # 2c. Corrupt user-managed config is left untouched (no silent data removal).
    corrupt_raw = "{not valid json"
    cfg_17890.write_text(corrupt_raw, encoding="utf-8")
    assert ctdozlite.start(17890, bridge_url="http://127.0.0.1:8080") is True
    assert cfg_17890.read_text(encoding="utf-8") == corrupt_raw

    # 2d. Never pass URL credentials through to Desk or redirect a token to a fallback host.
    cfg_17890.unlink()
    before = len(launches)
    for url in (
        "https://user:password@bridge.example",
        "https://bridge.example/?api_token=secret",
        "https://bridge.example/#access_token=secret",
        f"https://bridge.example/{fake_admin_token}",
        f"https://bridge.example/{fake_admin_token.replace('-', '%2D')}",
        f"https://bridge.example/{kw['env']['CTDOZLITE_API_TOKEN']}",
    ):
        with pytest.raises(ctdozlite.NativeError, match="Địa chỉ Bridge không hợp lệ"):
            ctdozlite.start(17890, bridge_url=url)
    assert len(launches) == before
    assert not cfg_17890.exists()
    assert fake_admin_token not in caplog.text

    # 3a. Popen failure on fresh port cleans up newly created config and persists no admin token.
    def _boom_popen(*_args, **_kw):
        raise OSError("launch failed")

    monkeypatch.setattr(ctdozlite.subprocess, "Popen", _boom_popen)
    home_17891 = tmp_path / "ctdozlite" / "17891"
    cfg_17891 = home_17891 / "citilap_desk_config.json"
    with pytest.raises(OSError, match="launch failed"):
        ctdozlite.start(17891, bridge_url="http://127.0.0.1:8080")
    assert not cfg_17891.exists()
    for fpath in home_17891.rglob("*"):
        if fpath.is_file():
            assert fake_admin_token.encode("utf-8") not in fpath.read_bytes()

    # 3b. Popen failure with pre-existing user config preserves that file.
    user_raw_17891 = json.dumps({"base_url": "http://127.0.0.1:8080", "sender_name": "Keep Me"})
    cfg_17891.write_text(user_raw_17891, encoding="utf-8")
    with pytest.raises(OSError, match="launch failed"):
        ctdozlite.start(17891, bridge_url="http://127.0.0.1:8080")
    assert cfg_17891.read_text(encoding="utf-8") == user_raw_17891

    # A user can replace the newly created file while Popen is running.
    def _replace_then_fail(*_args, **_kw):
        cfg_17891.replace(cfg_17890)
        raise OSError("launch failed")

    monkeypatch.setattr(ctdozlite.subprocess, "Popen", _replace_then_fail)
    with pytest.raises(OSError, match="launch failed"):
        ctdozlite.start(17890)
    assert cfg_17890.read_text(encoding="utf-8") == user_raw_17891

    # 3c. Focusing an existing window does not create citilap_desk_config.json.
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda port: port == 17892)
    assert ctdozlite.start(17892, bridge_url="http://127.0.0.1:8080") is False
    assert not (tmp_path / "ctdozlite" / "17892" / "citilap_desk_config.json").exists()

    # 4. Upstream non-local binary gets no Bridge env vars and no config file.
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda port: False)
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", ())
    upstream_bin = tmp_path / "ctdozlite" / "ctdozlite-0.1.8.exe"
    upstream_bin.write_bytes(b"upstream-fixture")
    monkeypatch.setattr(ctdozlite, "SHA256", hashlib.sha256(b"upstream-fixture").hexdigest())
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))
    assert ctdozlite.start(17893, bridge_url="http://127.0.0.1:8080") is True
    _up_argv, up_kw = launches[-1]
    assert "CITILAP_BRIDGE_TOKEN" not in up_kw["env"]
    assert "CITILAP_BRIDGE_URL" not in up_kw["env"]
    assert not (tmp_path / "ctdozlite" / "17893" / "citilap_desk_config.json").exists()


def test_desk_config_exclusive_create(tmp_path, monkeypatch):
    monkeypatch.setattr(ctdozlite.settings, "admin_api_token", "test-only")
    cfg = tmp_path / "citilap_desk_config.json"
    url = "https://bridge.example/desk/"
    cfg.mkdir()
    assert not ctdozlite._write_local_desk_config(tmp_path, url)
    assert cfg.is_dir()
    cfg.rmdir()

    # Simulate another writer winning after any path checks.
    original_open = ctdozlite.os.open

    def create_first(path, flags, mode):
        cfg.write_bytes(b'{"custom":true}')
        return original_open(path, flags, mode)

    monkeypatch.setattr(ctdozlite.os, "open", create_first)
    assert not ctdozlite._write_local_desk_config(tmp_path, url)
    assert cfg.read_bytes() == b'{"custom":true}'


def test_desk_config_rejects_dangling_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(ctdozlite.settings, "admin_api_token", "test-only")
    cfg = tmp_path / "citilap_desk_config.json"
    target = tmp_path / "other.json"
    try:
        cfg.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows without SeCreateSymbolicLinkPrivilege still exercises the refusal.
        monkeypatch.setattr(type(cfg), "is_symlink", lambda path: path == cfg)
    assert not ctdozlite._write_local_desk_config(tmp_path, "http://localhost:8080")
    assert cfg.is_symlink() and not cfg.exists() and not target.exists()
