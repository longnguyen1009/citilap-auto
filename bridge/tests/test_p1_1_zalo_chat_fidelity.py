"""P1.1 offline regression tests: anonymized CitiGroup fixture, mentions, quote thumbnail,
rich media & album ordering, preview sanitization (no raw Markdown/JSON), out-of-order
edit/recall/reaction/pin convergence without reviving recalled messages, and ACL/capability gates.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app as fastapi_app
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
from app.core.desk_sync import DeskSyncEvent, ensure_desk_sync_tables
from app.core.message_parity import build_resolved_reply_to, format_message_preview_text
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    fastapi_app.dependency_overrides[get_db] = _override_db
    return TestClient(fastapi_app)


def _seed_zalo_account(db: Session, *, uin: str = "9101100", label: str = "Zalo Long Citilap") -> tuple[Account, ExternalConnection]:
    acc = Account(
        id=f"acc_p11_{uin}",
        name=label,
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conn = ExternalConnection(
        id=f"conn_p11_{uin}",
        connector_type="zalo_ctdozlite",
        label=label,
        external_id=uin,
        account_id=acc.id,
        enabled=True,
        meta_json='{"api_port": 17890, "relay_mode": true, "supports_v2_api": true}',
    )
    db.add_all([acc, conn])
    db.commit()
    return acc, conn


def _create_sale(
    db: Session,
    *,
    username: str,
    account_id: str,
    send: bool = True,
    view_phone: bool = True,
    read_attachments: bool = True,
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
    perms = {
        "view": True,
        "send": send,
        "view_phone": view_phone,
        "read_attachments": read_attachments,
        "assign": True,
        "ai": True,
        "admin": False,
        "export": False,
    }
    policy = DeskUserPolicy(
        user_id=user.id,
        permissions_json=json.dumps(perms),
        account_scope_mode="EXPLICIT",
        policy_version=1,
    )
    db.add_all([user, policy])
    db.flush()
    raw_token = f"tok_{username}_p11"
    db.add(
        DeskSession(
            id=f"sess_{username}",
            user_id=user.id,
            token_sha256=hash_desk_token(raw_token),
            device_label="p11-test",
        )
    )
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
        permissions=perms,
    )
    return raw_token, principal


def test_p11_anonymized_citigroup_fixture_mentions_unknown_upgrade_and_quote_thumbnail_parity(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.1 Bullets 1 & 2: Anonymized CitiGroup fixture checks sender identity, unknown->resolved
    upgrade, mentions parity with phone ACL, and cross-page quote thumbnail with attachment ACL.
    """
    monkeypatch.setattr(settings, "admin_api_token", "p11_master_tok")
    acc, conn = _seed_zalo_account(db_session, uin="9101101")
    base_ts = int(datetime(2026, 12, 26, 9, 15, tzinfo=UTC).timestamp() * 1000)

    res = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "grp_anon_01",
                "threadName": "CitiGroup Anon",
                "threadType": 1,
                "msgId": "61001",
                "cliMsgId": "cli_61001",
                "senderId": "u_nam",
                "senderName": "Anh Nam",
                "msgType": "chat.photo",
                "imageUrl": "https://cdn.example.org/thinkpad_t14.jpg",
                "attachments": [
                    {"url": "https://cdn.example.org/thinkpad_t14.jpg", "kind": "IMAGE", "file_name": "t14.jpg"}
                ],
                "text": "Báo giá **ThinkPad T14** giúp anh",
                "ts": base_ts,
            },
            {
                "threadId": "grp_anon_01",
                "threadName": "CitiGroup Anon",
                "threadType": 1,
                "msgId": "61002",
                "senderId": "",
                "senderName": "Chưa xác định người gửi",
                "text": "Máy còn không shop?",
                "ts": base_ts + 10_000,
            },
            {
                "threadId": "grp_anon_01",
                "threadName": "CitiGroup Anon",
                "threadType": 1,
                "msgId": "61003",
                "senderAvatar": "https://s120-ava-talk.zadn.vn/member/123.jpg",
                "senderId": "123",
                "senderName": "Chị Lan",
                "replyToId": "cli_61001",
                "mentions": [{"uid": "u_nam", "pos": 0, "len": 19, "display_name": "@Anh Nam 0912345678"}],
                "text": "@Anh Nam 0912345678 chốt con này luôn nhé",
                "ts": base_ts + 20_000,
            },
        ],
    )
    assert res["ok"] is True
    assert res["imported_messages"] == 3

    conv = db_session.query(Conversation).filter_by(account_id=acc.id).one()
    admin_hdrs = {"Authorization": "Bearer p11_master_tok"}
    restricted_tok, restricted_principal = _create_sale(
        db_session,
        username="sale_p11_acl",
        account_id=acc.id,
        send=False,
        view_phone=False,
        read_attachments=False,
    )
    sale_hdrs = {"Authorization": f"Bearer {restricted_tok}"}

    client = _make_client(db_session)
    try:
        # Cross-page pagination (limit=2 excludes 61001 from page, yet 61003 resolves quote + thumbnail)
        desk_r = client.get(f"/api/desk/v1/threads/{conv.id}/messages?limit=2&mark_read=false", headers=admin_hdrs)
        web_r = client.get(f"/api/chat/{conv.id}/messages?limit=2", headers=admin_hdrs)
        assert desk_r.status_code == 200 and web_r.status_code == 200
        d_msgs = desk_r.json()["messages"]
        w_msgs = web_r.json()["messages"]

        # Exact semantic parity between Desk & Web
        for dm, wm in zip(d_msgs, w_msgs, strict=True):
            for field in ("id", "external_msg_id", "sender_id", "sender_name", "mentions", "reply_to", "content_kind"):
                assert dm.get(field) == wm.get(field), f"Parity mismatch on {field}: {dm.get(field)!r} vs {wm.get(field)!r}"

        # Unknown sender emits empty sender_name (rendered as 'Chưa xác định người gửi' on UI, never group name)
        assert d_msgs[0]["external_msg_id"] == "61002"
        assert d_msgs[0]["sender_name"] == ""
        assert d_msgs[0]["sender_id"] in (None, "")

        # Quote thumbnail & stripped markdown in quote excerpt
        avatar = "https://s120-ava-talk.zadn.vn/member/123.jpg"
        assert d_msgs[1].get("sender_avatar_url") == avatar
        rt = d_msgs[1]["reply_to"]
        assert rt["sender_name"] == "Anh Nam"
        assert rt["thumbnail_url"] == "https://cdn.example.org/thinkpad_t14.jpg"
        assert "**" not in rt["content_text"]
        assert "https://" not in rt["content_text"]
        assert "ThinkPad T14" in rt["content_text"]
        assert d_msgs[1]["mentions"] == [{"uid": "u_nam", "pos": 0, "len": 19, "display_name": "@Anh Nam 0912345678"}]

        # ACL check: view_phone=False, read_attachments=False, send=False
        s_desk = client.get(f"/api/desk/v1/threads/{conv.id}/messages?limit=2&mark_read=false", headers=sale_hdrs).json()["messages"]
        s_web = client.get(f"/api/chat/{conv.id}/messages?limit=2", headers=sale_hdrs).json()["messages"]
        for s_list in (s_desk, s_web):
            assert avatar not in json.dumps(s_list)
            assert "thumbnail_url" not in s_list[1]["reply_to"]
            assert "0912345678" not in s_list[1]["mentions"][0]["display_name"]
            assert "[SĐT đã ẩn]" in s_list[1]["mentions"][0]["display_name"]
            assert s_list[1]["can_quote"] is False

        # SSE/Sync event redaction also strips thumbnail_url & masks mention phone
        ev_row = (
            db_session.query(DeskSyncEvent)
            .filter(DeskSyncEvent.conversation_id == conv.id, DeskSyncEvent.event_type == "message.created")
            .order_by(DeskSyncEvent.cursor.desc())
            .first()
        )
        assert ev_row is not None
        safe_ev = filter_and_sanitize_sync_event_for_principal(
            db_session,
            {
                "event_type": ev_row.event_type,
                "conversation_id": conv.id,
                "account_id": acc.id,
                "data": json.loads(ev_row.payload_json),
            },
            restricted_principal,
        )
        assert json.loads(ev_row.payload_json).get("sender_avatar_url") == avatar
        assert safe_ev is not None
        assert avatar not in json.dumps(safe_ev)
        assert "thumbnail_url" not in (safe_ev["data"].get("reply_to") or {})
        assert "0912345678" not in safe_ev["data"]["mentions"][0]["display_name"]

        # Late profile update upgrades unknown sender 61002 -> Anh Dũng
        upd = zalo_mcp.sync_zalo_messages_to_inbox(
            db_session,
            connection_id=conn.id,
            allow_desk_push=True,
            raw_messages=[
                {
                    "threadId": "grp_anon_01",
                    "threadName": "CitiGroup Anon",
                    "threadType": 1,
                    "msgId": "61002",
                    "senderId": "456",
                    "senderAvatar": avatar.replace("123.jpg", "456.jpg"),
                    "senderName": "Anh Dũng",
                    "text": "Máy còn không shop?",
                    "ts": base_ts + 10_000,
                }
            ],
        )
        assert upd["enriched_messages"] == 1
        refreshed = client.get(f"/api/desk/v1/threads/{conv.id}/messages?limit=2&mark_read=false", headers=admin_hdrs).json()["messages"]
        assert refreshed[0]["sender_id"] == "456"
        assert refreshed[0]["sender_name"] == "Anh Dũng"
        assert refreshed[0]["sender_avatar_url"] == avatar.replace("123.jpg", "456.jpg")
        zalo_mcp.sync_zalo_messages_to_inbox(
            db_session, connection_id=conn.id, allow_desk_push=True,
            raw_messages=[{
                "threadId": "grp_anon_01", "threadType": 1, "msgId": "61001",
                "senderId": "123", "senderAvatar": avatar, "text": "Ảnh", "ts": base_ts,
            }],
        )
        first = client.get(f"/api/desk/v1/threads/{conv.id}/messages?limit=3&mark_read=false", headers=admin_hdrs).json()["messages"][0]
        assert first["external_msg_id"] == "61001" and first["sender_id"] == "u_nam"
        assert not first.get("sender_avatar_url")
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize("endpoint", ["events", "ensure-thread"])
def test_p11_http_mentions_and_private_thumbnail(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, endpoint: str,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p11_http")
    acc, _ = _seed_zalo_account(db_session, uin="9101108")
    headers = {"Authorization": "Bearer p11_http"}
    mentions = [{"uid": "u1", "pos": 0, "len": 4, "display_name": "@Lan"}]
    item = {
        "threadId": "810001", "threadType": 1, "threadName": "Group",
        "senderAvatar": "https://s120-ava-talk.zadn.vn/member/222.jpg",
        "msgId": "891001", "senderId": "222", "senderName": "Nam",
        "text": "@Lan hello", "mentions": mentions, "ts": 1798272000000,
        "mediaMetadata": {"thumbnail_url": "https://cdn.example.org/a.jpg?sig=fixture-secret", "width": 80},
    }
    body = {"uin": "9101108", "messages": [item]}
    if endpoint == "ensure-thread":
        body.update(thread_id="810001", is_group=True, thread_name="Group")
    client = _make_client(db_session)
    try:
        response = client.post(f"/api/desk/v1/zalo/{endpoint}", json=body, headers=headers)
        assert response.status_code == 200, response.text
        conv = db_session.query(Conversation).filter_by(account_id=acc.id).one()
        msg = db_session.query(Message).filter_by(conversation_id=conv.id).one()
        mc = db_session.get(MessageContent, msg.id)
        assert mc is not None
        info = json.loads(mc.metadata_json or "{}")
        assert info.get("sender_avatar_url") == item["senderAvatar"]
        assert info["mentions"] == mentions
        assert info["media_metadata"] == {"width": 80}
        event = db_session.query(DeskSyncEvent).filter_by(
            conversation_id=conv.id, event_type="message.created",
        ).one()
        assert "fixture-secret" not in event.payload_json
        assert json.loads(event.payload_json)["mentions"] == mentions
        # A legacy row can still contain a signed URL even after ingestion is fixed.
        info["media_metadata"]["thumbnail_url"] = "https://cdn.example.org/old.jpg#sid=fixture-secret"
        mc.metadata_json = json.dumps(info)
        db_session.commit()
        for path in (f"/api/desk/v1/threads/{conv.id}/messages?mark_read=false", f"/api/chat/{conv.id}/messages"):
            result = client.get(path, headers=headers)
            assert result.status_code == 200
            assert "fixture-secret" not in result.text
            row = result.json()["messages"][0]
            assert row["mentions"] == mentions
            assert row["media_metadata"] == {"width": 80}
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p11_rich_media_album_ordering_and_preview_sanitization(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.1 Bullet 3 & T11: Out-of-order album converges by album_index; raw Markdown/JSON never leaks into previews."""
    monkeypatch.setattr(settings, "admin_api_token", "p11_media_tok")
    acc, conn = _seed_zalo_account(db_session, uin="9101102")
    ts_ms = int(datetime(2026, 12, 26, 10, 0, tzinfo=UTC).timestamp() * 1000)

    # Preview helper unit guarantees
    assert format_message_preview_text('{"raw_zalo":1}', content_kind="STICKER") == "😊 Sticker"
    assert format_message_preview_text(
        "Xem **ThinkPad** [Ảnh đính kèm: t14.jpg](https://cdn.example.org/t14.jpg)",
        content_kind="IMAGE",
    ) == "Xem ThinkPad 📷 t14.jpg"
    assert format_message_preview_text(
        "[Tệp đính kèm: baogia.pdf](https://cdn.example.org/baogia.pdf)",
        content_kind="FILE",
    ) == "📎 baogia.pdf"

    # Ingest out-of-order album (2, 0), then late enrichment adds index 1
    zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_media_1",
                "threadName": "Khách Album",
                "msgId": "62001",
                "msgType": "chat.photo",
                "text": "Gửi anh bộ ảnh máy",
                "attachments": [
                    {"url": "https://cdn.example.org/p3.jpg", "kind": "IMAGE", "file_name": "p3.jpg", "album_index": 2},
                    {"url": "https://cdn.example.org/p1.jpg", "kind": "IMAGE", "file_name": "p1.jpg", "album_index": 0},
                ],
                "ts": ts_ms,
            }
        ],
    )
    zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_media_1",
                "threadName": "Khách Album",
                "msgId": "62001",
                "attachments": [
                    {"url": "https://cdn.example.org/p2.jpg", "kind": "IMAGE", "file_name": "p2.jpg", "album_index": 1},
                ],
                "ts": ts_ms,
            }
        ],
    )

    conv = db_session.query(Conversation).filter_by(account_id=acc.id).one()
    hdrs = {"Authorization": "Bearer p11_media_tok"}
    client = _make_client(db_session)
    try:
        desk_msgs = client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=false", headers=hdrs).json()["messages"]
        assert [a["url"] for a in desk_msgs[0]["attachments"]] == [
            "https://cdn.example.org/p1.jpg",
            "https://cdn.example.org/p2.jpg",
            "https://cdn.example.org/p3.jpg",
        ]

        # Thread list previews on both Desk & Web MUST NOT expose raw Markdown URLs
        web_msgs = client.get(f"/api/chat/{conv.id}/messages", headers=hdrs).json()["messages"]
        event = db_session.query(DeskSyncEvent).filter_by(
            conversation_id=conv.id, event_type="message.updated",
        ).order_by(DeskSyncEvent.cursor.desc()).first()
        assert event is not None
        for row in (desk_msgs[0], web_msgs[0], json.loads(event.payload_json)):
            assert [a["album_index"] for a in row["attachments"]] == [0, 1, 2]

        desk_threads = client.get("/api/desk/v1/threads", headers=hdrs).json()["threads"]
        web_live = client.get("/api/inbox/live", headers=hdrs).json()["conversations"]
        d_prev = next(t for t in desk_threads if t["id"] == conv.id)["last_message_text"]
        w_prev = next(c for c in web_live if c["id"] == conv.id)["last_message_text"]
        assert d_prev == w_prev
        assert "https://" not in d_prev
        assert "](" not in d_prev
        assert "Gửi anh bộ ảnh máy" in d_prev
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p11_out_of_order_recall_edit_reaction_pin_merge_without_revival(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.1 Bullet 4: Updates arriving BEFORE original merge by ID and never revive recalled messages."""
    monkeypatch.setattr(settings, "admin_api_token", "p11_ooo_tok")
    acc, conn = _seed_zalo_account(db_session, uin="9101103")
    base_ts = int(datetime(2026, 12, 26, 11, 0, tzinfo=UTC).timestamp() * 1000)

    # 1. Out-of-order RECALL arrives BEFORE original (empty text)
    r_rec = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63001",
                "is_recalled": True,
                "text": "",
                "ts": base_ts + 5000,
            }
        ],
    )
    assert r_rec["imported_messages"] == 1
    assert r_rec["acked_msg_ids"] == ["63001"]
    from app.core.desk_sync import merge_late_message_metadata

    recalled = db_session.query(Message).one()
    before = db_session.query(DeskSyncEvent).count()
    late = merge_late_message_metadata(
        db_session, message=recalled, content_kind="IMAGE", caption_text="late",
        media_urls=["https://cdn.example.org/late.jpg"], call_metadata={"duration_seconds": 5},
        attachments=[{"kind": "IMAGE", "url": "https://cdn.example.org/late.jpg"}],
        p1_metadata={"media_metadata": {"width": 80}, "mentions": [{"uid": "u2"}]},
    )
    assert not late["updated"]
    assert db_session.query(DeskSyncEvent).count() == before

    # Original arrives later with sensitive text, image, and mention -> MUST NOT revive!
    r_orig_after_rec = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63001",
                "senderId": "u_1",
                "senderName": "Anh An",
                "text": "Bí mật không được sống lại",
                "imageUrl": "https://cdn.example.org/secret.jpg",
                "mentions": [{"uid": "u_2", "pos": 0, "len": 5, "display_name": "@Binh"}],
                "ts": base_ts,
            }
        ],
    )
    assert r_orig_after_rec["imported_messages"] == 0
    assert r_orig_after_rec["acked_msg_ids"] == ["63001"]

    # 2. Out-of-order EDIT arrives BEFORE original -> original must NOT overwrite edited text
    zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63002",
                "is_edited": True,
                "edited_at": base_ts + 9000,
                "text": "Giá chuẩn 18.5 triệu",
                "ts": base_ts + 6000,
            }
        ],
    )
    zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63002",
                "senderId": "u_1",
                "senderName": "Anh An",
                "text": "Giá cũ gõ nhầm",
                "ts": base_ts + 6000,
            }
        ],
    )

    # 3. Out-of-order REACTION + PIN arrives BEFORE original (empty text) -> original fills text while keeping reaction+pin
    r_react = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63003",
                "reactions": [{"icon": "❤️", "count": 1, "sender_name": "Long"}],
                "is_pinned": True,
                "text": "",
                "ts": base_ts + 12_000,
            }
        ],
    )
    assert r_react["imported_messages"] == 1
    zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[
            {
                "threadId": "th_ooo",
                "threadName": "CitiGroup OOO",
                "threadType": 1,
                "msgId": "63003",
                "senderId": "u_2",
                "senderName": "Chị Bình",
                "text": "Chốt địa chỉ giao hàng nhé",
                "ts": base_ts + 12_000,
            }
        ],
    )

    conv = db_session.query(Conversation).filter_by(account_id=acc.id).one()
    hdrs = {"Authorization": "Bearer p11_ooo_tok"}
    client = _make_client(db_session)
    try:
        d_msgs = client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=false", headers=hdrs).json()["messages"]
        by_ext = {m["external_msg_id"]: m for m in d_msgs}
        assert len(by_ext) == 3

        # Recalled message never revived, no attachments/mentions, can_quote=False
        m_rec = by_ext["63001"]
        assert m_rec["is_recalled"] is True
        assert m_rec["content_text"] == "[Tin nhắn đã thu hồi]"
        assert m_rec["media_urls"] == []
        assert m_rec["attachments"] == []
        assert "mentions" not in m_rec
        assert m_rec["can_quote"] is False

        # Edited message kept newer text & upgraded sender
        m_ed = by_ext["63002"]
        assert m_ed["is_edited"] is True
        assert m_ed["content_text"] == "Giá chuẩn 18.5 triệu"
        assert m_ed["sender_name"] == "Anh An"

        # Reaction+pin placeholder filled text when original arrived
        m_rp = by_ext["63003"]
        assert m_rp["content_text"] == "Chốt địa chỉ giao hàng nhé"
        assert m_rp["is_pinned"] is True
        assert m_rp["reactions"] == [{"icon": "❤️", "count": 1, "sender_name": "Long"}]
        assert m_rp["sender_name"] == "Chị Bình"
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_p11_reply_thumbnail_rejects_private_or_unallowlisted_media_and_honors_acl_and_recall() -> None:
    """P1.1 review fix: build_resolved_reply_to only emits strictly validated public/allowlisted
    media URLs from filtered media data and suppresses thumbnails when ACL denies or parent is recalled.
    """
    parent_msg = Message(
        id="msg_parent_priv",
        conversation_id="conv_syn",
        account_id="acc_syn",
        channel_type=ChannelType.ZALO.value,
        external_msg_id="70001",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Ảnh kiểm tra",
    )

    # 1. Private/signed URLs, credentialed URLs, traversal/unallowlisted internal paths, and mirrored_cdn_map
    #    MUST all be rejected; no thumbnail_url emitted when no safe candidate exists.
    priv_meta = MessageContent(
        message_id=parent_msg.id,
        content_kind="IMAGE",
        media_urls_json=json.dumps(["https://cdn.example.org/p.jpg?token=tok_secret"]),
        metadata_json=json.dumps(
            {
                "thumbnail_url": "/api/desk/v1/media/../../secret/bytes",
                "media_metadata": {
                    "thumbnail_url": "https://cdn.example.org/thumb.jpg?sig=signed123",
                },
                "mirrored_cdn_map": {"https://cdn.example.org/raw.jpg": "internal_path"},
                "attachments": [
                    {
                        "kind": "IMAGE",
                        "url": "https://user:pass@cdn.example.org/cred.jpg",
                        "desk_url": "/api/media/private/not-allowlisted",
                        "thumb_url": "https://cdn.example.org/t.jpg?zpw_sek=abc",
                    }
                ],
            }
        ),
    )
    rt_priv = build_resolved_reply_to(
        "70001",
        (parent_msg, priv_meta),
        sender_name_resolver=lambda _m, _mc: "Anh Nam",
        can_view_phone=True,
        can_read_attachments=True,
    )
    assert isinstance(rt_priv, dict)
    assert "thumbnail_url" not in rt_priv
    dump_priv = json.dumps(rt_priv, ensure_ascii=False)
    for forbidden in ("tok_secret", "signed123", "user:pass", "zpw_sek", "not-allowlisted", "../"):
        assert forbidden not in dump_priv

    # 2. When a private metadata thumbnail is present alongside an allowlisted Desk media bytes URL,
    #    the private one is rejected and the allowlisted Desk media URL is selected.
    mixed_meta = MessageContent(
        message_id=parent_msg.id,
        content_kind="IMAGE",
        media_urls_json=json.dumps([]),
        metadata_json=json.dumps(
            {
                "thumbnail_url": "https://cdn.example.org/priv.jpg?signature=deadbeef",
                "attachments": [
                    {
                        "kind": "IMAGE",
                        "desk_url": "/api/desk/v1/media/med_abc123/bytes?variant=thumb",
                    }
                ],
            }
        ),
    )
    rt_ok = build_resolved_reply_to(
        "70001",
        (parent_msg, mixed_meta),
        sender_name_resolver=lambda _m, _mc: "Anh Nam",
        can_view_phone=True,
        can_read_attachments=True,
    )
    assert isinstance(rt_ok, dict)
    assert rt_ok["thumbnail_url"] == "/api/desk/v1/media/med_abc123/bytes?variant=thumb"

    # 3. Attachment ACL (can_read_attachments=False) suppresses thumbnail_url even for allowlisted media
    rt_no_att = build_resolved_reply_to(
        "70001",
        (parent_msg, mixed_meta),
        sender_name_resolver=lambda _m, _mc: "Anh Nam",
        can_view_phone=True,
        can_read_attachments=False,
    )
    assert isinstance(rt_no_att, dict)
    assert "thumbnail_url" not in rt_no_att

    # 4. Recalled parent suppresses thumbnail_url and redacts content_text regardless of can_read_attachments
    recalled_meta = MessageContent(
        message_id=parent_msg.id,
        content_kind="IMAGE",
        media_urls_json=json.dumps(["/api/media/files/med_abc123"]),
        metadata_json=json.dumps(
            {
                "is_recalled": True,
                "attachments": [
                    {
                        "kind": "IMAGE",
                        "desk_url": "/api/desk/v1/media/med_abc123/bytes?variant=thumb",
                    }
                ],
            }
        ),
    )
    for allow_att in (True, False):
        rt_rec = build_resolved_reply_to(
            "70001",
            (parent_msg, recalled_meta),
            sender_name_resolver=lambda _m, _mc: "Anh Nam",
            can_view_phone=True,
            can_read_attachments=allow_att,
        )
        assert isinstance(rt_rec, dict)
        assert rt_rec.get("is_recalled") is True
        assert rt_rec["content_text"] == "[Tin nhắn đã thu hồi]"
        assert "thumbnail_url" not in rt_rec
