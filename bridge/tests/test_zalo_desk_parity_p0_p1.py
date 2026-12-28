"""Offline P0/P1 regression tests for Zalo/Desk/Web parity, cli_msg_id quote resolution, backfill, ACL & P1 metadata."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_desk_zalo_sync import _bind_fake_desk, _new_state

from app.api import app
from app.connectors import ctdozlite
from app.db import get_db
from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core import desk_sync
from app.core.desk_collab import (
    DeskPrincipal,
    DeskUserPolicy,
    create_desk_user,
    filter_and_sanitize_sync_event_for_principal,
    resolve_user_effective_grants,
)
from app.core.models import (
    Conversation,
    ConversationInboxState,
    ConversationInternalNote,
    CustomerProfile,
    DealPipelineItem,
    DiscoveredPost,
    ExternalConnection,
    FacebookGroup,
    Message,
    MessageContent,
    utcnow,
)


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, raise_server_exceptions=False) as tc:
        yield tc
    app.dependency_overrides.pop(get_db, None)


def _admin_headers(token: str = "test-admin-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_admin(monkeypatch, token: str = "test-admin-token") -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "admin_api_token", token)


def test_p0_sender_media_quote_parity_across_event_desk_and_web(client, db_session, monkeypatch):
    """P0: Group alternating senders, media attachments, and cliMsgId quote parity across event, Desk REST, and Web Chat."""
    _seed_admin(monkeypatch)
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="1001", version="0.2.0-beta"))
    base_ts = int(utcnow().timestamp() * 1000) - 60_000

    # Push 3 messages via POST /api/desk/v1/zalo/events using wire cliMsgId + replyToId referencing cliMsgId
    r = client.post(
        "/api/desk/v1/zalo/events",
        headers=_admin_headers(),
        json={
            "uin": "1001",
            "history": False,
            "messages": [
                {
                    "threadId": "g9001",
                    "threadName": "CitiGroup Test",
                    "threadType": 1,
                    "msgId": "50001",
                    "cliMsgId": "cli_0915",
                    "isSelf": False,
                    "ts": base_ts,
                    "senderId": "u_alice",
                    "senderName": "Alice Nguyen",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/pic1.jpg",
                    "attachments": [{"url": "https://cdn.example.org/pic1.jpg", "kind": "IMAGE", "title": "May 1"}],
                    "text": "Hoi may 09:15",
                },
                {
                    "threadId": "g9001",
                    "threadName": "CitiGroup Test",
                    "threadType": 1,
                    "msgId": "50002",
                    "cliMsgId": "cli_0920",
                    "isSelf": False,
                    "ts": base_ts + 5_000,
                    "senderId": "u_bob",
                    "senderName": "Bob Tran",
                    "msgType": "webchat",
                    "replyToId": "cli_0915",
                    "text": "Tra loi tin 09:15 luc 09:20",
                },
                {
                    "threadId": "g9001",
                    "threadName": "CitiGroup Test",
                    "threadType": 1,
                    "msgId": "50003",
                    "cliMsgId": "cli_0921",
                    "isSelf": False,
                    "ts": base_ts + 10_000,
                    "senderId": "u_alice",
                    "senderName": "Alice Nguyen",
                    "msgType": "webchat",
                    "replyToId": "cli_0920",
                    "text": "Tra loi tiep luc 09:21",
                },
            ],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["imported_messages"] == 3

    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g9001").one()
    m1 = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="50001").one()
    m2 = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="50002").one()

    # 1. Verify message.created sync events carry sender_id, sender_name, attachments, and resolved reply_to object
    sync_res = desk_sync.fetch_desk_sync_events(
        db_session, after_cursor=0, conversation_id=conv.id, event_types=["message.created"]
    )
    ev_by_ext = {ev["data"]["external_msg_id"]: ev["data"] for ev in sync_res["events"]}
    assert ev_by_ext["50001"]["sender_id"] == "u_alice"
    assert ev_by_ext["50001"]["sender_name"] == "Alice Nguyen"
    assert ev_by_ext["50001"]["attachments"][0]["url"] == "https://cdn.example.org/pic1.jpg"
    assert ev_by_ext["50001"]["cli_msg_id"] == "cli_0915"

    assert ev_by_ext["50002"]["sender_id"] == "u_bob"
    assert ev_by_ext["50002"]["sender_name"] == "Bob Tran"
    assert ev_by_ext["50002"]["reply_to"] == {
        "id": m1.id,
        "external_msg_id": "50001",
        "sender_name": "Alice Nguyen",
        "content_text": "Hoi may 09:15 📷 Ảnh Zalo",
        "content_kind": "IMAGE",
        "thumbnail_url": "https://cdn.example.org/pic1.jpg",
    }

    # 2. Verify Desk REST and Web Chat parity WITH cross-page pagination (limit=2 excludes m1 from the page!)
    desk_resp = client.get(
        f"/api/desk/v1/threads/{conv.id}/messages",
        params={"limit": 2, "mark_read": "false"},
        headers=_admin_headers(),
    )
    assert desk_resp.status_code == 200, desk_resp.text
    desk_msgs = desk_resp.json()["messages"]
    assert len(desk_msgs) == 2

    web_resp = client.get(
        f"/api/chat/{conv.id}/messages",
        params={"limit": 2},
        headers=_admin_headers(),
    )
    assert web_resp.status_code == 200, web_resp.text
    web_msgs = web_resp.json()["messages"]
    assert len(web_msgs) == 2

    for dm, wm in zip(desk_msgs, web_msgs, strict=True):
        for field in ("id", "external_msg_id", "sender_id", "sender_name", "content_kind", "content_text", "attachments", "reply_to"):
            assert dm[field] == wm[field], f"Mismatch on {field}: desk={dm[field]!r} web={wm[field]!r}"

    # m2 (09:20) quotes m1 (09:15) even though m1 is on an older page outside limit=2!
    assert desk_msgs[0]["external_msg_id"] == "50002"
    assert desk_msgs[0]["reply_to"] == {
        "id": m1.id,
        "external_msg_id": "50001",
        "sender_name": "Alice Nguyen",
        "content_text": "Hoi may 09:15 📷 Ảnh Zalo",
        "content_kind": "IMAGE",
        "thumbnail_url": "https://cdn.example.org/pic1.jpg",
    }
    # m3 (09:21) quotes m2 (09:20)
    assert desk_msgs[1]["external_msg_id"] == "50003"
    assert desk_msgs[1]["reply_to"] == {
        "id": m2.id,
        "external_msg_id": "50002",
        "sender_name": "Bob Tran",
        "content_text": "Tra loi tin 09:15 luc 09:20",
        "content_kind": "TEXT",
    }


def test_p0_reply_isolation_ambiguity_and_scalar_tolerance(client, db_session, monkeypatch):
    """P0: Two accounts share msg_id, two groups share cli_msg_id; ambiguous matches never pick latest; old scalars tolerated."""
    _seed_admin(monkeypatch)
    cid_a = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="2001", version="0.2.0-beta"), port=17890)
    cid_b = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="2002", version="0.2.0-beta"), port=17891)

    # Account A, Group 1 & Group 2 share cliMsgId "cli_shared"
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid_a,
        allow_desk_push=True,
        raw_messages=[
            {"threadId": "g1", "threadType": 1, "msgId": "700", "cliMsgId": "cli_shared", "senderName": "G1 Alice", "text": "From A-G1"},
            {"threadId": "g2", "threadType": 1, "msgId": "701", "cliMsgId": "cli_shared", "senderName": "G2 Bob", "text": "From A-G2"},
            {"threadId": "g1", "threadType": 1, "msgId": "702", "replyToId": "cli_shared", "senderName": "G1 Carol", "text": "Reply in A-G1"},
            # Unresolved legacy scalar reference
            {"threadId": "g1", "threadType": 1, "msgId": "703", "replyToId": "legacy_missing_999", "senderName": "G1 Dave", "text": "Old scalar"},
        ],
    )
    # Account B, Group 1 has same server msgId "700" and same cliMsgId "cli_shared"
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid_b,
        allow_desk_push=True,
        raw_messages=[
            {"threadId": "g1", "threadType": 1, "msgId": "700", "cliMsgId": "cli_shared", "senderName": "AccB Eve", "text": "From B-G1"},
            {"threadId": "g1", "threadType": 1, "msgId": "802", "replyToId": "700", "senderName": "AccB Frank", "text": "Reply in B-G1"},
        ],
    )

    conv_a_g1 = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid_a}:g1").one()
    conv_b_g1 = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid_b}:g1").one()

    res_a = client.get(f"/api/desk/v1/threads/{conv_a_g1.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    by_ext_a = {m["external_msg_id"]: m for m in res_a["messages"]}
    assert by_ext_a["702"]["reply_to"]["content_text"] == "From A-G1"
    assert by_ext_a["702"]["reply_to"]["sender_name"] == "G1 Alice"
    assert by_ext_a["703"]["reply_to"] == "legacy_missing_999"

    res_b = client.get(f"/api/desk/v1/threads/{conv_b_g1.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    by_ext_b = {m["external_msg_id"]: m for m in res_b["messages"]}
    assert by_ext_b["802"]["reply_to"]["content_text"] == "From B-G1"
    assert by_ext_b["802"]["reply_to"]["sender_name"] == "AccB Eve"

    # Ambiguity test: two DIFFERENT messages in the SAME thread share the same cli_msg_id -> must NOT pick latest!
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid_a,
        allow_desk_push=True,
        raw_messages=[
            {"threadId": "g_ambig", "threadType": 1, "msgId": "901", "cliMsgId": "dup_cli", "senderName": "One", "text": "First"},
            {"threadId": "g_ambig", "threadType": 1, "msgId": "902", "cliMsgId": "dup_cli", "senderName": "Two", "text": "Second"},
            {"threadId": "g_ambig", "threadType": 1, "msgId": "903", "replyToId": "dup_cli", "senderName": "Three", "text": "Ambiguous reply"},
        ],
    )
    conv_ambig = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid_a}:g_ambig").one()
    res_ambig = client.get(f"/api/desk/v1/threads/{conv_ambig.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    by_ext_ambig = {m["external_msg_id"]: m for m in res_ambig["messages"]}
    # Must remain unresolved scalar, NEVER resolved to "Second" or "First"
    assert by_ext_ambig["903"]["reply_to"] == "dup_cli"


def test_p0_readonly_gap_audit_bounded_backfill_and_duplicate_enrichment(db_session, monkeypatch):
    """P0: Read-only gap audit, bounded backfill without unread inflation or AI, and metadata enrichment on duplicates."""
    from app.autosale import inbox_pro

    ai_calls: list[str] = []
    monkeypatch.setattr(inbox_pro, "trigger_ai_for_inbound_conversation", lambda *a, **kw: ai_calls.append("called"))

    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="3001", version="0.2.0-beta"))
    conn = db_session.get(ExternalConnection, cid)
    assert conn is not None

    # Initial live message without senderName or cliMsgId
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g3001", "threadType": 1, "msgId": "1002", "text": "Existing msg", "isSelf": False}],
    )
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g3001").one()
    state = db_session.get(ConversationInboxState, conv.id)
    assert state is not None
    unread_before = state.unread_count

    provider_history = [
        {"thread_id": "g3001", "msg_id": "1001", "is_outgoing": False, "sender_id": "u1", "sender_name": "Member A", "text": "Older gap msg", "raw_json": json.dumps({"cliMsgId": "cli_1001"})},
        {"thread_id": "g3001", "msg_id": "1002", "is_outgoing": False, "sender_id": "u2", "sender_name": "Member B", "text": "Existing msg", "raw_json": json.dumps({"cliMsgId": "cli_1002", "quote": {"cliMsgId": "cli_1001"}})},
    ]

    # 1. Read-only audit must NOT mutate DB
    audit = ctdozlite.audit_thread_history_gaps(
        db_session, conn, thread_id="g3001", provider_messages=provider_history, is_group=True
    )
    assert audit["total_provider"] == 2
    assert audit["matched_by_external_id"] == 1
    assert audit["missing_count"] == 1
    assert audit["missing_external_ids"] == ["1001"]
    assert audit["enrichable_count"] == 1
    assert audit["enrichable_external_ids"] == ["1002"]
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 1

    # 2. Bounded backfill imports missing 1001 and enriches 1002 without unread inflation or AI
    bf1 = ctdozlite.backfill_thread_history(
        db_session, conn, thread_id="g3001", provider_messages=provider_history, thread_name="Group 3001", is_group=True
    )
    db_session.commit()
    assert bf1["imported_messages"] == 1
    assert not ai_calls
    db_session.refresh(state)
    assert state.unread_count == unread_before
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 2

    m1002 = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="1002").one()
    mc1002 = db_session.get(MessageContent, m1002.id)
    assert mc1002 is not None
    assert mc1002.sender_id == "u2"
    assert mc1002.sender_name == "Member B"
    meta1002 = json.loads(mc1002.metadata_json)
    assert meta1002["cli_msg_id"] == "cli_1002"
    assert meta1002["reply_to_id"] == "cli_1001"

    # 3. Rerun is completely idempotent
    bf2 = ctdozlite.backfill_thread_history(
        db_session, conn, thread_id="g3001", provider_messages=provider_history, thread_name="Group 3001", is_group=True
    )
    db_session.commit()
    assert bf2["imported_messages"] == 0
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 2


@pytest.mark.parametrize("thread_type", [0, 1], ids=["person", "group"])
def test_p0_acl_phone_and_attachment_masking_in_quotes_and_events(client, db_session, monkeypatch, thread_type):
    """P0: Restricted Sale principal cannot see phone numbers or private attachment URLs in content, quotes, or events."""
    _seed_admin(monkeypatch)
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="4001", version="0.2.0-beta"))
    conn = db_session.get(ExternalConnection, cid)
    assert conn is not None

    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "g4001",
                "threadType": thread_type,
                "msgId": "4101",
                "cliMsgId": "cli_4101",
                "senderId": "u_cust",
                "senderName": "Khach 0912345678",
                "imageUrl": "https://cdn.example.org/secret-id.jpg",
                "text": "Goi so 0912345678 nhe",
            },
            {
                "threadId": "g4001",
                "threadType": thread_type,
                "msgId": "4102",
                "replyToId": "cli_4101",
                "senderId": "u_staff",
                "senderName": "Sale 0987654321",
                "text": "Da nhan so 0912345678",
            },
        ],
    )
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g4001").one()

    # Seed CRM extras + linked group post with phones & private attachment URLs (including near 110-char boundary)
    grp = FacebookGroup(
        id="grp_acl_4001",
        fb_group_id="fb_grp_acl_4001",
        name="ACL Test Group",
        assigned_account_id=conn.account_id,
    )
    post = DiscoveredPost(
        id="post_acl_4001",
        fb_post_id="fb_post_acl_4001",
        group_id=grp.id,
        assigned_account_id=conn.account_id,
        content_text=(
            "Can mua ThinkPad gap 0912345678 "
            + ("x" * 45)
            + " [Ảnh đính kèm: Post](https://cdn.example.org/secret-post.jpg) "
            + "[Tệp](/api/media/files/med_post_4001)"
        ),
        post_url="https://fb.example.org/groups/4001/posts/1",
    )
    deal = DealPipelineItem(
        id="deal_acl_4001",
        conversation_id=conv.id,
        discovered_post_id=post.id,
        account_id=conn.account_id,
        customer_name="Khach 0912345678",
        stage_key="CONSULTING",
        sku="TP-X1",
    )
    prof = db_session.get(CustomerProfile, conv.id)
    prof_text = (
        "SĐT 0912345678 gửi [Ảnh đính kèm: CCCD](https://cdn.example.org/secret-prof.jpg) "
        "và [Tệp](/api/media/files/med_prof_4001)"
    )
    if prof is None:
        prof = CustomerProfile(
            conversation_id=conv.id,
            account_id=conn.account_id,
            customer_name="Khach 0912345678",
            profile_text=prof_text,
        )
        db_session.add(prof)
    else:
        prof.profile_text = prof_text
    note = ConversationInternalNote(
        id="cnote_acl_4001",
        conversation_id=conv.id,
        author="Sale 0987654321",
        note_text="Gọi 0912345678 xem [Ảnh đính kèm: Bill](https://cdn.example.org/secret-note.jpg)",
    )
    db_session.add(grp)
    db_session.flush()
    db_session.add(post)
    db_session.flush()
    db_session.add_all([deal, note])

    user, _sess, raw_token = create_desk_user(
        db_session,
        username="restricted_sale",
        display_name="Restricted Sale",
        role="SALE",
        allowed_account_ids=[conn.account_id],
        permissions={"view": True, "send": False, "view_phone": False, "read_attachments": False, "ai": False},
        explicit_account_scope=True,
        device_label="Test",
    )
    assert raw_token is not None
    db_session.commit()
    sale_headers = {"Authorization": f"Bearer {raw_token}"}

    # Desk REST check
    desk_r = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=sale_headers)
    assert desk_r.status_code == 200, desk_r.text
    d_json = desk_r.json()
    d_raw = json.dumps(d_json, ensure_ascii=False)
    leaking_keys = [k for k, v in d_json.items() if "0912345678" in json.dumps(v, ensure_ascii=False)]
    assert "0912345678" not in d_raw, f"Phone leaked in Desk REST keys: {leaking_keys}"
    assert "0987654321" not in d_raw
    url_leaking_keys = [k for k, v in d_json.items() if "secret-id.jpg" in json.dumps(v, ensure_ascii=False)]
    assert "https://cdn.example.org/secret-id.jpg" not in d_raw, f"URL leaked in Desk REST keys: {url_leaking_keys}"
    assert "secret-note.jpg" not in d_raw and "secret-prof.jpg" not in d_raw
    assert "med_prof_4001" not in d_raw
    d_by_ext = {m["external_msg_id"]: m for m in d_json["messages"]}
    assert isinstance(d_by_ext["4102"]["reply_to"], dict)
    assert "0912345678" not in d_by_ext["4102"]["reply_to"]["content_text"]
    assert "0912345678" not in d_by_ext["4102"]["reply_to"]["sender_name"]
    assert "secret-id.jpg" not in d_by_ext["4102"]["reply_to"]["content_text"]

    # Web Chat check (with Desk session token)
    web_r = client.get(f"/api/chat/{conv.id}/messages", headers=sale_headers)
    assert web_r.status_code == 200, web_r.text
    w_raw = json.dumps(web_r.json(), ensure_ascii=False)
    assert "0912345678" not in w_raw
    assert "0987654321" not in w_raw
    assert "https://cdn.example.org/secret-id.jpg" not in w_raw

    # Restricted list & search snippets + tags ACL on Web (/api/inbox/live) and Desk (/api/desk/v1/threads)
    live_r = client.get("/api/inbox/live", params={"q": "Goi"}, headers=sale_headers)
    assert live_r.status_code == 200, live_r.text
    live_raw = json.dumps(live_r.json(), ensure_ascii=False)
    assert "0912345678" not in live_raw
    assert "https://cdn.example.org/secret-id.jpg" not in live_raw

    desk_list_r = client.get("/api/desk/v1/threads", params={"q": "Goi"}, headers=sale_headers)
    assert desk_list_r.status_code == 200, desk_list_r.text
    desk_list_raw = json.dumps(desk_list_r.json(), ensure_ascii=False)
    assert "0912345678" not in desk_list_raw
    assert "https://cdn.example.org/secret-id.jpg" not in desk_list_raw

    # Dedicated customer-360 endpoint enforces central ACL (including linked_group_posts[].snippet)
    c360_r = client.get(f"/api/desk/v1/threads/{conv.id}/customer-360", headers=sale_headers)
    assert c360_r.status_code == 200, c360_r.text
    c360_json = c360_r.json()
    c360_raw = json.dumps(c360_json, ensure_ascii=False)
    personal = thread_type == 0
    assert bool(c360_json["linked_group_posts"]) == personal
    assert (d_json["customer_profile"] is not None) == personal
    assert "0912345678" not in c360_raw
    assert "https://cdn.example.org/secret-id.jpg" not in c360_raw
    assert "secret-post.jpg" not in c360_raw
    assert "/api/media/files/med_post_4001" not in c360_raw
    assert "secret-prof.jpg" not in c360_raw
    assert "/api/media/files/med_prof_4001" not in c360_raw

    # Web CRM extras endpoint enforces view_phone=False & read_attachments=False across profile, notes, and customer_360
    crm_r = client.get(f"/api/chat/{conv.id}/crm-extras", headers=sale_headers)
    assert crm_r.status_code == 200, crm_r.text
    crm_json = crm_r.json()
    crm_raw = json.dumps(crm_json, ensure_ascii=False)
    assert bool(crm_json["customer_360"]["linked_group_posts"]) == personal
    assert crm_json["notes"], "Expected internal notes in crm-extras"
    assert crm_json["customer_profile"]["has_profile"] is personal
    for forbidden in (
        "0912345678",
        "0987654321",
        "secret-id.jpg",
        "secret-post.jpg",
        "med_post_4001",
        "secret-prof.jpg",
        "med_prof_4001",
        "secret-note.jpg",
    ):
        assert forbidden not in crm_raw, f"Forbidden token {forbidden!r} leaked in /api/chat/{{id}}/crm-extras"

    # Authorized admin still receives unredacted linked_group_posts and CRM extras (ACL does not break authorized view)
    admin_crm_r = client.get(f"/api/chat/{conv.id}/crm-extras", headers=_admin_headers())
    assert admin_crm_r.status_code == 200, admin_crm_r.text
    admin_crm_raw = json.dumps(admin_crm_r.json(), ensure_ascii=False)
    assert ("secret-prof.jpg" in admin_crm_raw) == personal
    assert "secret-note.jpg" in admin_crm_raw
    assert ("secret-id.jpg" in admin_crm_raw) == personal

    # Internal note helper also enforces ACL when returning refreshed crm-extras
    from app.autosale.inbox_pro import add_conversation_internal_note

    note_extras = add_conversation_internal_note(
        db_session,
        conversation_id=conv.id,
        note_text="Ghi chu 0912345678 [Ảnh đính kèm: Extra](https://cdn.example.org/secret-extra.jpg)",
        author="Sale",
        allowed_account_ids={conn.account_id},
        can_view_phone=False,
        can_read_attachments=False,
    )
    note_extras_raw = json.dumps(note_extras, ensure_ascii=False)
    for forbidden in ("0912345678", "secret-extra.jpg", "secret-note.jpg", "secret-prof.jpg", "secret-post.jpg", "secret-id.jpg"):
        assert forbidden not in note_extras_raw

    # Sync events check via filter_and_sanitize_sync_event_for_principal (including media_metadata & reply_to)
    policy = db_session.get(DeskUserPolicy, user.id)
    allowed_ids, restricted, perms, pver = resolve_user_effective_grants(user, policy)
    principal = DeskPrincipal(
        user.id,
        user.username,
        user.display_name,
        user.role,
        "session",
        allowed_account_ids=allowed_ids,
        account_scope_restricted=restricted,
        permissions=perms,
        policy_version=pver,
    )
    sync_ev = desk_sync.fetch_desk_sync_events(db_session, after_cursor=0, conversation_id=conv.id)
    checked_valid_events = 0
    suppressed_owner_read_events = 0
    for ev in sync_ev["events"]:
        safe = filter_and_sanitize_sync_event_for_principal(db_session, ev, principal)
        if ev.get("event_type") == "read_watermark.updated":
            reader = (ev.get("data") or {}).get("reader_user_id") if isinstance(ev.get("data"), dict) else None
            if reader != principal.user_id:
                assert safe is None, "Owner/shared read_watermark.updated must not be delivered to Sale"
                suppressed_owner_read_events += 1
                continue
        assert safe is not None
        checked_valid_events += 1
        dump = json.dumps(safe, ensure_ascii=False)
        assert "0912345678" not in dump
        assert "https://cdn.example.org/secret-id.jpg" not in dump
    assert checked_valid_events >= 2
    assert suppressed_owner_read_events >= 1

    # Direct SSE media_metadata & reply_to ACL check
    raw_sse = {
        "event_type": "message.created",
        "account_id": conn.account_id,
        "conversation_id": conv.id,
        "data": {
            "content_text": "See [Sticker từ Zalo](https://cdn.example.org/st.webp) and [f](/api/media/files/med_1)",
            "media_metadata": {
                "thumbnail_url": "https://cdn.example.org/secret-thumb.jpg",
                "file_name": "passport_0912345678.pdf",
                "width": 800,
                "height": 600,
            },
            "reply_to": {
                "id": "m1",
                "external_msg_id": "4101",
                "sender_name": "Khach 0912345678",
                "content_text": "Doc [Ảnh đính kèm: A](https://cdn.example.org/priv.jpg)",
                "content_kind": "IMAGE",
            },
        },
    }
    safe_sse = filter_and_sanitize_sync_event_for_principal(db_session, raw_sse, principal)
    assert safe_sse is not None
    sse_dump = json.dumps(safe_sse, ensure_ascii=False)
    assert "secret-thumb.jpg" not in sse_dump
    assert "passport_" not in sse_dump
    assert "0912345678" not in sse_dump
    assert "priv.jpg" not in sse_dump
    assert "st.webp" not in sse_dump
    assert "/api/media/files/med_1" not in sse_dump
    assert safe_sse["data"]["media_metadata"] == {"width": 800, "height": 600}
    assert isinstance(safe_sse["data"]["reply_to"], dict)
    assert safe_sse["data"]["reply_to"]["id"] == "m1"

    from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token

    _, _, writer_token = create_desk_user(
        db_session, username="writer82", display_name="Sale 0987654321", role="SALE",
        allowed_account_ids=[conn.account_id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "read_attachments": False, "ai": True},
        device_label="Offline",
    )
    db_session.commit()
    writer = _admin_headers(writer_token)
    private = "Ghi chú 0912345678 [Ảnh đính kèm: Bill](https://cdn.example.org/hidden.jpg) /api/media/files/bill82"
    created = client.post(f"/api/desk/v1/threads/{conv.id}/notes", headers=writer, json={"note_text": private})
    assert created.status_code == 200
    for token in ("0987654321", "0912345678", "hidden.jpg", "bill82"):
        assert token not in created.text
    assert "Ghi chú" in created.json()["note"]["note_text"]

    csrf = issue_csrf_token("test-admin-token")
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    profile_url = f"/api/chat/{conv.id}/customer-profile"
    refreshes = []

    def fake_refresh(db, *, conversation_id):
        refreshes.append(conversation_id)
        return {"ok": True}

    monkeypatch.setattr("app.brain.customer_profiles.refresh_customer_profile", fake_refresh)
    for index, (action, version) in enumerate([("save", prof.version), ("save", prof.version), ("refresh", None)]):
        saved = client.post(profile_url, headers=writer, data={
            "csrf_token": csrf, "action": action, "profile_text": private, "expected_version": version,
        })
        if not personal:
            assert saved.status_code == 409
            assert db_session.get(CustomerProfile, conv.id, populate_existing=True).profile_text == prof_text
        else:
            assert saved.status_code == 200
            assert saved.json()["ok"]
            if action == "save":
                assert saved.json()["conflict"] == (index == 1)
            assert "Ghi chú" in saved.json()["customer_profile"]["profile_text"]
            for token in ("0912345678", "hidden.jpg", "bill82"):
                assert token not in saved.text
    assert refreshes == ([conv.id] if personal else [])


def test_p1_reactions_edit_recall_pin_media_meta_and_no_invented_state(client, db_session, monkeypatch):
    """P1: Reactions, edit, recall (updating quote too), pin, media_metadata, large album, and no invented state."""
    _seed_admin(monkeypatch)
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="5001", version="0.2.0-beta"))

    # Plain message -> no invented P1 state
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {"threadId": "g5001", "threadType": 1, "msgId": "5101", "cliMsgId": "cli_5101", "senderName": "Plain", "text": "Hello"},
            {"threadId": "g5001", "threadType": 1, "msgId": "5102", "replyToId": "cli_5101", "senderName": "Quoter", "text": "Quoting Hello"},
        ],
    )
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g5001").one()
    r0 = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    m5101 = {m["external_msg_id"]: m for m in r0["messages"]}["5101"]
    for absent_key in ("reactions", "is_edited", "is_recalled", "is_pinned", "media_metadata"):
        assert absent_key not in m5101

    # Replay with explicit P1 reaction, edit, pin, media_metadata
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "g5001",
                "threadType": 1,
                "msgId": "5101",
                "text": "Hello edited",
                "reactions": [{"icon": "❤️", "count": 2}],
                "is_edited": True,
                "edited_at": 1735000001000,
                "is_pinned": True,
                "pinned_at": 1735000002000,
                "mediaMetadata": {"duration_seconds": 12, "width": 1920, "height": 1080},
            }
        ],
    )
    r1 = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    by_ext1 = {m["external_msg_id"]: m for m in r1["messages"]}
    assert by_ext1["5101"]["content_text"] == "Hello edited"
    assert by_ext1["5101"]["reactions"] == [{"icon": "❤️", "count": 2}]
    assert by_ext1["5101"]["is_edited"] is True
    assert by_ext1["5101"]["is_pinned"] is True
    assert by_ext1["5101"]["media_metadata"] == {"duration_seconds": 12, "width": 1920, "height": 1080}
    # Quote reflects edited content
    assert by_ext1["5102"]["reply_to"]["content_text"] == "Hello edited"

    # Now replay recall (vanished: true in raw_json) -> updates message AND quote!
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "g5001",
                "threadType": 1,
                "msgId": "5101",
                "text": "",
                "raw_json": json.dumps({"vanished": True, "recalled_at": 1735000003000}),
            }
        ],
    )
    r2 = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    by_ext2 = {m["external_msg_id"]: m for m in r2["messages"]}
    assert by_ext2["5101"]["is_recalled"] is True
    assert by_ext2["5101"]["content_text"] == "[Tin nhắn đã thu hồi]"
    assert by_ext2["5102"]["reply_to"]["content_text"] == "[Tin nhắn đã thu hồi]"
    assert by_ext2["5102"]["reply_to"]["is_recalled"] is True

    # Web Chat matches Desk REST on P1 fields too
    w2 = client.get(f"/api/chat/{conv.id}/messages", headers=_admin_headers()).json()
    w_by_ext2 = {m["external_msg_id"]: m for m in w2["messages"]}
    assert w_by_ext2["5101"]["is_recalled"] is True
    assert w_by_ext2["5101"]["reactions"] == [{"icon": "❤️", "count": 2}]
    assert w_by_ext2["5102"]["reply_to"]["content_text"] == "[Tin nhắn đã thu hồi]"

    # Large album (>20 items) is not truncated in MessageContent
    big_album = [{"url": f"https://cdn.example.org/img_{i}.jpg", "kind": "IMAGE"} for i in range(25)]
    r_album = client.post(
        "/api/desk/v1/zalo/events",
        headers=_admin_headers(),
        json={
            "uin": "5001",
            "history": True,
            "messages": [
                {
                    "threadId": "g5001",
                    "threadType": 1,
                    "msgId": "5199",
                    "cliMsgId": "cli_5199",
                    "attachments": big_album,
                    "text": "Album 25 anh",
                }
            ],
        },
    )
    assert r_album.status_code == 200, r_album.text
    m5199 = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="5199").one()
    mc5199 = db_session.get(MessageContent, m5199.id)
    assert mc5199 is not None
    assert len(json.loads(mc5199.metadata_json)["attachments"]) == 25
    assert len(json.loads(mc5199.media_urls_json)) == 25

    # Read watermark parity on Desk and Web
    wm = desk_sync.apply_late_read_watermark(
        db_session, conversation_id=conv.id, read_at=utcnow() + timedelta(seconds=5), commit=True
    )
    assert wm["ok"] and wm["updated"]
    d_after = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    w_after = client.get(f"/api/chat/{conv.id}/messages", headers=_admin_headers()).json()
    assert d_after["conversation"]["last_read_at"] == w_after["conversation"]["last_read_at"]
    assert d_after["conversation"]["last_read_at"] is not None


def test_p1_recall_scrubs_media_stale_edit_ignored_and_history_ordering(client, db_session, monkeypatch):
    """Verify recall scrubs caption/media/attachments, stale edit_at does not regress text, and timestamp-less history stays old."""
    from app.autosale.inbox_media import message_media, restricted_text

    _seed_admin(monkeypatch)
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="6001", version="0.2.0-beta"))
    conn = db_session.get(ExternalConnection, cid)
    assert conn is not None

    now_ms = int(utcnow().timestamp() * 1000)
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "g6001",
                "threadName": "CitiGroup",
                "threadType": 1,
                "msgId": "6101",
                "ts": now_ms,
                "imageUrl": "https://cdn.example.org/recalled.jpg",
                "attachments": [{"url": "https://cdn.example.org/recalled.jpg", "kind": "IMAGE", "file_name": "secret.jpg"}],
                "text": "Sensitive caption",
            },
            {
                "threadId": "g6001",
                "threadName": "CitiGroup",
                "threadType": 1,
                "msgId": "6102",
                "ts": now_ms + 2000,
                "text": "Original text",
            },
        ],
    )
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g6001").one()

    # 1. Anonymous group sender never leaks group name "CitiGroup"
    w0 = client.get(f"/api/chat/{conv.id}/messages", headers=_admin_headers()).json()
    d0 = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    assert w0["messages"][0]["sender_name"] == ""
    assert d0["messages"][0]["sender_name"] == ""
    assert w0["messages"][0]["attachments"][0]["name"] == "secret.jpg"
    assert w0["messages"][0]["attachments"][0]["file_name"] == "secret.jpg"

    # 2. Recall scrubs caption_text, media_urls, attachments, and media_metadata
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g6001", "threadType": 1, "msgId": "6101", "raw_json": json.dumps({"vanished": True})}],
    )
    d1 = client.get(f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()).json()
    m6101 = {m["external_msg_id"]: m for m in d1["messages"]}["6101"]
    assert m6101["is_recalled"] is True
    assert m6101["content_text"] == "[Tin nhắn đã thu hồi]"
    assert m6101["caption_text"] == ""
    assert m6101["media_urls"] == []
    assert m6101["attachments"] == []

    # 3. Newer edit applies, older stale edit does NOT overwrite newer text
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g6001", "threadType": 1, "msgId": "6102", "text": "Newer v2", "is_edited": True, "edited_at": 2000}],
    )
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g6001", "threadType": 1, "msgId": "6102", "text": "Stale v1", "is_edited": True, "edited_at": 1000}],
    )
    m6102 = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="6102").one()
    assert m6102.content_text == "Newer v2"

    # 4. Timestamp-less historical backfill does NOT become newest message
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        history=True,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g6001", "threadType": 1, "msgId": "6050", "text": "No-ts old history"}],
    )
    ordered = (
        db_session.query(Message.external_msg_id)
        .filter_by(conversation_id=conv.id)
        .order_by(Message.created_at.asc(), Message.id.asc())
        .all()
    )
    assert ordered[0][0] == "6050"
    assert ordered[-1][0] == "6102"

    # 5. Audit counts are uncapped (>200 missing) while ID list is bounded to 200
    many = [{"thread_id": "g6001", "msg_id": str(7000 + i), "is_outgoing": False, "text": f"hist {i}"} for i in range(250)]
    audit = ctdozlite.audit_thread_history_gaps(db_session, conn, thread_id="g6001", provider_messages=many, is_group=True)
    assert audit["missing_count"] == 250
    assert len(audit["missing_external_ids"]) == 200

    # 6. inbox_media Sticker/Voice ACL fallback and markdown link redaction
    sticker_mc = MessageContent(message_id="m_st", content_kind="STICKER", media_urls_json="[]", metadata_json="{}")
    voice_mc = MessageContent(message_id="m_vo", content_kind="VOICE", media_urls_json="[]", metadata_json="{}")
    _, st_atts, _ = message_media(sticker_mc, False)
    _, vo_atts, _ = message_media(voice_mc, False)
    assert st_atts[0]["access_denied"] is True and st_atts[0]["kind"] == "STICKER"
    assert vo_atts[0]["access_denied"] is True and vo_atts[0]["kind"] == "VOICE"
    assert "secret" not in restricted_text("[Sticker: S](https://cdn.example.org/secret.webp)", False)
    assert "/api/media/files/abc" not in restricted_text("[Doc](/api/media/files/abc)", False)


def test_desk84_authoritative_album_layout_transport_replay_recall_and_acl(client, db_session, monkeypatch):
    """Desk84: album_layout/media_group transport, strict validation, replay/recall, and REST/sync ACL."""
    _seed_admin(monkeypatch)
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="8401", version="0.2.0-beta"))
    conn = db_session.get(ExternalConnection, cid)
    assert conn is not None

    base_ts = int(utcnow().timestamp() * 1000) - 30_000
    r_ev = client.post(
        "/api/desk/v1/zalo/events",
        headers=_admin_headers(),
        json={
            "uin": "8401",
            "messages": [
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8410",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/a0.jpg",
                    "ts": base_ts,
                    "mediaMetadata": {
                        "album_layout": {"id": "1796926849554", "index": 0, "total": 2},
                        "file_name": "bao-gia-0912345678.jpg",
                        "thumbnail_url": "https://cdn.example.org/a0_t.jpg",
                        "sticker_id": "stk_84",
                    },
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8411",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/a1.jpg",
                    "ts": base_ts + 1000,
                    "media_metadata": {
                        "album_layout": {"id": "alb_0912345678", "index": 1, "total": 2},
                    },
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8412",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/bad0.jpg",
                    "ts": base_ts + 2000,
                    "mediaMetadata": {"album_layout": {"id": "0", "index": 0, "total": 2}},
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8413",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/bad1.jpg",
                    "ts": base_ts + 3000,
                    "mediaMetadata": {"album_layout": {"id": "nhóm 1", "index": 0, "total": 2}},
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8414",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/bad2.jpg",
                    "ts": base_ts + 4000,
                    "mediaMetadata": {"album_layout": {"id": "ok_id", "index": 0, "total": 1}},
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8415",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/bad3.jpg",
                    "ts": base_ts + 5000,
                    "mediaMetadata": {"album_layout": {"id": "ok_id", "index": 2, "total": 2}},
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadName": "Group 84",
                    "threadType": 1,
                    "msgId": "8416",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/bad4.jpg",
                    "ts": base_ts + 6000,
                    "mediaMetadata": {"album_layout": {"id": "ok_id", "index": True, "total": 2}},
                    "text": "[Hình ảnh]",
                },
            ],
        },
    )
    assert r_ev.status_code == 200, r_ev.text

    r_ens = client.post(
        "/api/desk/v1/zalo/ensure-thread",
        headers=_admin_headers(),
        json={
            "uin": "8401",
            "thread_id": "g8401",
            "thread_name": "Group 84",
            "is_group": True,
            "messages": [
                {
                    "threadId": "g8401",
                    "threadType": 1,
                    "msgId": "8420",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/e0.jpg",
                    "ts": base_ts + 7000,
                    "media_metadata": {"album_layout": {"id": "ens_84", "index": 0, "total": 2}},
                    "text": "[Hình ảnh]",
                },
                {
                    "threadId": "g8401",
                    "threadType": 1,
                    "msgId": "8421",
                    "senderId": "u1",
                    "senderName": "Mai",
                    "msgType": "chat.photo",
                    "imageUrl": "https://cdn.example.org/e1.jpg",
                    "ts": base_ts + 8000,
                    "raw_json": json.dumps({"media_group": {"id": "raw_84", "index": 1, "total": 3}}),
                    "text": "[Hình ảnh]",
                },
            ],
        },
    )
    assert r_ens.status_code == 200, r_ens.text

    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:g8401").one()
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "g8401",
                "threadType": 1,
                "msgId": "8422",
                "senderId": "u1",
                "senderName": "Mai",
                "msgType": "chat.photo",
                "imageUrl": "https://cdn.example.org/r2.jpg",
                "ts": base_ts + 9000,
                "raw_json": json.dumps({"media_group": {"id": "raw_84", "index": 2, "total": 3}}),
                "text": "[Hình ảnh]",
            },
            {
                "threadId": "g8401",
                "threadType": 1,
                "msgId": "8410",
                "reactions": [{"icon": "❤️", "count": 1}],
                "text": "[Hình ảnh]",
            },
        ],
    )

    desk_full = client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()
    ).json()
    web_full = client.get(f"/api/chat/{conv.id}/messages", headers=_admin_headers()).json()
    d_by = {m["external_msg_id"]: m for m in desk_full["messages"]}
    w_by = {m["external_msg_id"]: m for m in web_full["messages"]}
    assert d_by["8410"]["media_metadata"]["album_layout"] == {"id": "1796926849554", "index": 0, "total": 2}
    assert d_by["8410"]["reactions"] == [{"icon": "❤️", "count": 1}]
    assert w_by["8410"]["media_metadata"]["album_layout"] == {"id": "1796926849554", "index": 0, "total": 2}
    assert d_by["8411"]["media_metadata"]["album_layout"] == {"id": "alb_0912345678", "index": 1, "total": 2}
    assert d_by["8420"]["media_metadata"]["album_layout"] == {"id": "ens_84", "index": 0, "total": 2}
    assert d_by["8421"]["media_metadata"]["album_layout"] == {"id": "raw_84", "index": 1, "total": 3}
    assert d_by["8422"]["media_metadata"]["album_layout"] == {"id": "raw_84", "index": 2, "total": 3}
    for bad_id in ("8412", "8413", "8414", "8415", "8416"):
        assert "media_metadata" not in d_by[bad_id], f"unexpected metadata on {bad_id}: {d_by[bad_id]}"

    _, _, no_media_tok = create_desk_user(
        db_session,
        username="nomedia84",
        display_name="No Media",
        role="SALE",
        allowed_account_ids=[conn.account_id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "view_phone": False, "read_attachments": False, "ai": False},
        device_label="Offline",
    )
    _, _, no_phone_tok = create_desk_user(
        db_session,
        username="nophone84",
        display_name="No Phone",
        role="SALE",
        allowed_account_ids=[conn.account_id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "view_phone": False, "read_attachments": True, "ai": False},
        device_label="Offline",
    )
    db_session.commit()

    nm_msgs = client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers(no_media_tok)
    ).json()["messages"]
    nm_by = {m["external_msg_id"]: m for m in nm_msgs}
    nm_mm = nm_by["8410"].get("media_metadata") or {}
    for stripped in ("album_layout", "file_name", "thumbnail_url", "sticker_id"):
        assert stripped not in nm_mm

    nm_sync_resp = client.get(
        "/api/desk/v1/sync",
        params={"after_cursor": 0, "conversation_id": conv.id},
        headers=_admin_headers(no_media_tok),
    )
    assert nm_sync_resp.status_code == 200, nm_sync_resp.text
    nm_sync = nm_sync_resp.json()["events"]
    nm_sync_by = {ev["data"]["external_msg_id"]: ev["data"] for ev in nm_sync if ev.get("event_type") == "message.created"}
    for stripped in ("album_layout", "file_name", "thumbnail_url", "sticker_id"):
        assert stripped not in (nm_sync_by["8410"].get("media_metadata") or {})

    np_msgs = client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers(no_phone_tok)
    ).json()["messages"]
    np_by = {m["external_msg_id"]: m for m in np_msgs}
    assert np_by["8410"]["media_metadata"]["album_layout"] == {"id": "1796926849554", "index": 0, "total": 2}
    assert "0912345678" not in np_by["8410"]["media_metadata"]["file_name"]
    assert "album_layout" not in (np_by["8411"].get("media_metadata") or {})

    np_sync_resp = client.get(
        "/api/desk/v1/sync",
        params={"after_cursor": 0, "conversation_id": conv.id},
        headers=_admin_headers(no_phone_tok),
    )
    assert np_sync_resp.status_code == 200, np_sync_resp.text
    np_sync = np_sync_resp.json()["events"]
    np_sync_by = {ev["data"]["external_msg_id"]: ev["data"] for ev in np_sync if ev.get("event_type") == "message.created"}
    assert np_sync_by["8410"]["media_metadata"]["album_layout"] == {"id": "1796926849554", "index": 0, "total": 2}
    assert "0912345678" not in json.dumps(np_sync_by["8410"], ensure_ascii=False)
    assert "album_layout" not in (np_sync_by["8411"].get("media_metadata") or {})

    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=cid,
        allow_desk_push=True,
        raw_messages=[{"threadId": "g8401", "threadType": 1, "msgId": "8410", "raw_json": json.dumps({"vanished": True})}],
    )
    recalled = {
        m["external_msg_id"]: m
        for m in client.get(
            f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=_admin_headers()
        ).json()["messages"]
    }["8410"]
    assert recalled["is_recalled"] is True
    assert "media_metadata" not in recalled


def test_native_group_placeholder_replaced_without_overwriting_custom_name(db_session, monkeypatch):
    cid = _bind_fake_desk(monkeypatch, db_session, _new_state(uid="4001", version="0.2.0-beta"))
    for mid, title in enumerate(("Nhóm 12345678", "Nhóm thử nghiệm", "Nhóm 12345678", "Tên mới"), 1):
        sync_zalo_messages_to_inbox(
            db_session, connection_id=cid, allow_desk_push=True,
            raw_messages=[{
                "threadId": "12345678", "threadType": 1, "threadName": title,
                "msgId": str(9000 + mid), "text": "test", "isSelf": False,
            }],
        )
        conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:12345678").one()
        assert conv.customer_name == ("Nhóm 12345678" if mid == 1 else "Nhóm thử nghiệm")
