"""Offline tests for CitiLap Desk Omnichannel API (`/api/desk/v1/*`) and Desk binary resolution."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api import app
from app.api.state import catalog_adapter
from app.autosale.inbox_pro import mark_conversation_unread, save_conversation_ai_draft
from app.catalog.adapter import CatalogItem, CatalogStatus
from app.connectors import ctdozlite, zalo_mcp
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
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


def _make_client(db_session):
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _auth_headers() -> dict[str, str]:
    from app.config import settings

    token = settings.admin_api_token.strip() or "test-admin-token"
    settings.admin_api_token = token
    return {"Authorization": f"Bearer {token}"}


def test_desk_auth_bootstrap_and_stream(db_session):
    headers = _auth_headers()
    client = _make_client(db_session)
    try:
        # Fail-closed without token
        assert client.get("/api/desk/v1/bootstrap").status_code == 401

        res = client.get("/api/desk/v1/bootstrap", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["protocol_version"] == "desk-v1"
        assert len(body["preset_tags"]) >= 5
        assert len(body["quick_replies"]) >= 4

        sse = client.get("/api/desk/v1/stream?once=true", headers=headers)
        assert sse.status_code == 200
        assert "desk_sse_init" in sse.text
    finally:
        app.dependency_overrides.clear()


def test_desk_threads_messages_send_handoff_tags_notes(db_session):
    headers = _auth_headers()
    acc = Account(
        id="acc_meta_desk1",
        name="CitiLap Fanpage",
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
        created_at=utcnow(),
    )
    conv = Conversation(
        id="conv_desk_fp1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta:page1:cust1",
        customer_name="Nguyen Van A",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    msg = Message(
        id="msg_desk_1",
        conversation_id=conv.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_msg_id="ext_desk_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Shop còn ThinkPad T14 không ạ?",
        created_at=utcnow(),
    )
    pending_ai = Task(
        id="task_ai_pending_1",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="idem_ai_pending_1",
        payload_json='{"text":"draft"}',
        created_at=utcnow(),
    )
    acc.channel_type = ChannelType.FANPAGE.value
    db_session.add(ExternalConnection(id="conn_1", connector_type="meta_page", external_id="page1", account_id=acc.id))
    db_session.add_all([acc, conv, msg, pending_ai])
    db_session.commit()
    mark_conversation_unread(db_session, conv.id, commit=True)
    save_conversation_ai_draft(db_session, conv.id, draft_text="Dạ bên em còn ThinkPad T14 sẵn hàng ạ!", commit=True)

    client = _make_client(db_session)
    try:
        # List threads with unread filter
        r_list = client.get("/api/desk/v1/threads?channel=FANPAGE&unread_only=true", headers=headers)
        assert r_list.status_code == 200
        threads = r_list.json()["threads"]
        assert len(threads) == 1
        assert threads[0]["id"] == conv.id
        assert threads[0]["ai_draft_text"].startswith("Dạ bên em còn")

        # Tag add + tag filter
        r_tag = client.post(
            f"/api/desk/v1/threads/{conv.id}/tags",
            headers=headers,
            json={"action": "add", "tag_key": "hen-qua-shop"},
        )
        assert r_tag.status_code == 200
        assert any(t["key"] == "hen-qua-shop" for t in r_tag.json()["tags"])

        r_tag_filter = client.get("/api/desk/v1/threads?tag=hen-qua-shop", headers=headers)
        assert [t["id"] for t in r_tag_filter.json()["threads"]] == [conv.id]

        # Internal note
        r_note = client.post(
            f"/api/desk/v1/threads/{conv.id}/notes",
            headers=headers,
            json={"note_text": "Khách hẹn 5h chiều qua test máy", "author": "Minh Sale"},
        )
        assert r_note.status_code == 200
        assert r_note.json()["note"]["author"] == "Minh Sale"

        # Fetch messages + mark_read
        r_msgs = client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=true", headers=headers)
        assert r_msgs.status_code == 200
        detail = r_msgs.json()
        assert len(detail["messages"]) == 1
        assert len(detail["notes"]) == 1
        assert detail["conversation"]["is_unread"] is False

        # Handoff to HUMAN_ACTIVE cancels pending AI task
        r_ho = client.post(
            f"/api/desk/v1/threads/{conv.id}/handoff",
            headers=headers,
            json={"state": "HUMAN_ACTIVE", "expected_handoff_version": detail["conversation"]["handoff_version"]},
        )
        assert r_ho.status_code == 200
        assert r_ho.json()["handoff_state"] == "HUMAN_ACTIVE"
        db_session.refresh(pending_ai)
        assert pending_ai.status == TaskStatus.CANCELLED_STALE.value

        # STOP_ALL blocks outbound send with HTTP 423
        set_stop_all(db_session, True, actor="test")
        r_blocked = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Chào anh", "sender_name": "Minh"},
        )
        assert r_blocked.status_code == 423
        set_stop_all(db_session, False, actor="test")

        # Takeover blocks AI approval but still permits a human reply.
        stale = client.post(f"/api/desk/v1/threads/{conv.id}/send", headers=headers,
                            json={"text":"Nháp cũ", "approve_draft":True})
        assert stale.status_code == 409
        r_send = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Dạ mời anh ghé shop test ThinkPad T14 ạ!", "sender_name": "Minh"},
        )
        assert r_send.status_code == 200
        assert r_send.json()["ok"] is True
        assert r_send.json()["created_task_id"] is not None

        r_after = client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=headers).json()
        assert r_after["conversation"]["ai_draft_text"] == ""
        assert len(r_after["messages"]) == 2
    finally:
        app.dependency_overrides.clear()


def test_desk_catalog_truth_guardrail_and_spec_card(db_session, monkeypatch, tmp_path):
    headers = _auth_headers()
    acc = Account(
        id="acc_meta_desk2",
        name="CitiLap Page 2",
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conv = Conversation(
        id="conv_desk_fp2",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta:page2:cust2",
        customer_name="Tran Thi B",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    acc.channel_type = ChannelType.FANPAGE.value
    db_session.add(ExternalConnection(id="conn_2", connector_type="meta_page", external_id="page2", account_id=acc.id))
    db_session.add_all([acc, conv])
    db_session.commit()

    in_stock = CatalogItem(
        sku="TP-T14-G3",
        model_name="ThinkPad T14 Gen 3",
        specs_summary="Core i5-1245U · 16GB · 512GB NVMe · Iris Xe · 14 FHD+",
        status=CatalogStatus.CON_HANG.value,
        price_vnd=14500000,
    )
    sold_out = CatalogItem(
        sku="TP-X1-SOLD",
        model_name="ThinkPad X1 Sold",
        specs_summary="Core i7 · 16GB · 512GB",
        status=CatalogStatus.HET_HANG.value,
        price_vnd=21000000,
    )
    from app.catalog.adapter import CatalogSnapshot

    snap = CatalogSnapshot(
        items_by_sku={"TP-T14-G3": in_stock, "TP-X1-SOLD": sold_out},
        warnings=[],
        fetched_at=utcnow(),
        snapshot_version="v_test",
        policy_version="p_test",
    )
    monkeypatch.setattr(catalog_adapter, "get_snapshot", lambda now=None, force_refresh=False: snap)
    from app.config import settings

    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path))
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")

    client = _make_client(db_session)
    try:
        r_search = client.get("/api/desk/v1/catalog/search?q=thinkpad", headers=headers)
        assert r_search.status_code == 200
        assert [i["sku"] for i in r_search.json()["items"]] == ["TP-T14-G3"]

        # Non-CON_HANG SKU must be rejected (Truth Guardrail)
        r_sold = client.post(
            f"/api/desk/v1/threads/{conv.id}/send-spec-card",
            headers=headers,
            json={"sku": "TP-X1-SOLD"},
        )
        assert r_sold.status_code == 422

        # CON_HANG SKU generates verified PNG Spec-Card and queues message with exact catalog price
        r_ok = client.post(
            f"/api/desk/v1/threads/{conv.id}/send-spec-card",
            headers=headers,
            json={"sku": "TP-T14-G3", "persona_id": "sale_1", "sender_name": "Lan", "client_request_id":"card_1"},
        )
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert data["price_vnd"] == 14500000
        assert Path(data["spec_card_path"]).is_file()
        task = db_session.get(Task, data["created_task_id"])
        assert "/api/media/files/" in task.payload_json and "TP-T14-G3" in task.catalog_snapshot_json
        again = client.post(f"/api/desk/v1/threads/{conv.id}/send-spec-card", headers=headers,
                            json={"sku":"TP-T14-G3", "sender_name":"Lan", "client_request_id":"card_1"})
        assert again.json()["created_task_id"] == task.id and db_session.query(Task).count() == 1
    finally:
        app.dependency_overrides.clear()


def test_desk_zalo_realtime_push_and_binary_resolution(db_session, monkeypatch, tmp_path):
    headers = _auth_headers()
    acc = Account(
        id="acc_zalo_888999",
        name="Zalo Sale Desk",
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id="conn_ctdo_888999",
        connector_type="zalo_ctdozlite",
        label="Zalo Sale Desk",
        account_id=acc.id,
        external_id="888999",
        perm_level="readonly",
        enabled=True,
        status="CONNECTED",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc, conn])
    db_session.commit()

    # Existing guard without allow_desk_push stays intact
    direct = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id, raw_messages=[])
    assert direct["ok"] is False and direct["error"] == "CTDOZLITE_REST_ONLY"

    client = _make_client(db_session)
    try:
        payload = {
            "uin": "888999",
            "messages": [
                {
                    "threadId": "777666",
                    "threadName": "Khach Zalo Push",
                    "threadType": 0,
                    "msgId": "zpush_001",
                    "isSelf": False,
                    "ts": int(utcnow().timestamp() * 1000),
                    "senderId": "777666",
                    "senderName": "Khach Zalo Push",
                    "msgType": "webchat",
                    "text": "Chào shop, mình hỏi Dell Latitude 7420",
                }
            ],
        }
        r1 = client.post("/api/desk/v1/zalo/events", headers=headers, json=payload)
        assert r1.status_code == 200
        assert r1.json()["imported_messages"] == 1

        # Idempotent dedup on duplicate push
        r2 = client.post("/api/desk/v1/zalo/events", headers=headers, json=payload)
        assert r2.status_code == 200
        assert r2.json()["imported_messages"] == 0

        conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:777666").one()
        assert db_session.get(ConversationContext, conv.id).provider == "ctdozlite"

        # Disabled ctdozlite connection blocks Desk send; legacy perm_level="readonly" does not block Sale
        conn.enabled = False
        db_session.commit()
        r_ro = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Xin chào"},
        )
        assert r_ro.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # Binary resolution prefers local Desk fork when present
    fake_fork = tmp_path / "ctdozlite.exe"
    fake_fork.write_bytes(b"desk")
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_fork,))
    resolved, is_fork = ctdozlite.resolve_desk_binary(tmp_path / "17890")
    assert is_fork is True and resolved == fake_fork


def test_desk_outcome_private_reply_and_media_library(db_session, monkeypatch, tmp_path):
    from app.api import routes_ops
    from app.core.models import MediaAsset, MediaFolder

    headers = _auth_headers()
    acc = Account(
        id="acc_meta_desk3",
        name="CitiLap Page 3",
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conv = Conversation(
        id="conv_desk_cmt1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:conn_meta_1:post_123_cmt_456",
        customer_name="Le Van C",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    folder = MediaFolder(
        id="fld_test_desk",
        name="Test ThinkPad",
        slug="test-thinkpad",
        color="#f59e0b",
        sort_order=1,
        created_at=utcnow(),
    )
    img_file = tmp_path / "t14.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    asset = MediaAsset(
        id="ast_test_desk_1",
        folder_id=folder.id,
        sku="TP-T14-G3",
        title="ThinkPad T14 Ảnh Thật",
        file_name="t14.png",
        mime_type="image/png",
        width=800,
        height=600,
        size_bytes=8,
        sha256_hex="abc123",
        created_at=utcnow(),
    )
    acc.channel_type = ChannelType.FANPAGE.value
    db_session.add(ExternalConnection(id="conn_3", connector_type="meta_page", external_id="conn_meta_1", account_id=acc.id))
    db_session.add_all([acc, conv, folder])
    db_session.flush()
    db_session.add(asset)
    db_session.commit()

    monkeypatch.setattr(
        routes_ops,
        "_send_private_comment_reply",
        lambda db, c, cmt_id, conn_id, text: {"ok": True, "message_id": "mid_priv_999"},
    )
    from app.api import routes_desk

    monkeypatch.setattr(routes_desk, "resolve_media_asset_path", lambda db, mid: (asset, img_file))

    client = _make_client(db_session)
    try:
        # Outcome tagging (WON + order code)
        r_out = client.post(
            f"/api/desk/v1/threads/{conv.id}/outcome",
            headers=headers,
            json={"outcome": "WON", "order_code": "CL-2026-009"},
        )
        assert r_out.status_code == 200
        assert r_out.json()["lead_outcome"] == "WON"
        assert r_out.json()["order_code"] == "CL-2026-009"

        # Media folders & assets
        r_fld = client.get("/api/desk/v1/media/folders", headers=headers)
        assert r_fld.status_code == 200
        assert any(f["id"] == folder.id for f in r_fld.json()["folders"])

        r_ast = client.get(f"/api/desk/v1/media/assets?folder_id={folder.id}", headers=headers)
        assert r_ast.status_code == 200
        assert [a["id"] for a in r_ast.json()["assets"]] == [asset.id]

        # Send with media_asset_ids
        r_media_send = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Gửi anh ảnh thật máy ạ", "media_asset_ids": [asset.id]},
        )
        # The Meta comment transport sends text only. Never silently strip an image.
        assert r_media_send.status_code == 403
        assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0

        db_session.add(Message(id="comment_1", external_msg_id="external_1", conversation_id=conv.id,
                               channel_type=conv.channel_type, account_id=acc.id, sender_origin="CUSTOMER"))
        db_session.commit()
        # Private reply from Fanpage comment
        r_priv = client.post(
            f"/api/desk/v1/threads/{conv.id}/private-reply",
            headers=headers,
            json={"comment_id": "comment_1", "text": "Chào anh, em inbox riêng báo giá ThinkPad T14 ạ!", "sender_name": "Lan"},
        )
        assert r_priv.status_code == 200
        assert r_priv.json()["delivery_status"] == "sent"
        assert r_priv.json()["external_message_id"] == "mid_priv_999"
    finally:
        app.dependency_overrides.clear()


def test_desk_zalo_ensure_thread_and_orphan_migration(db_session):
    import json

    from app.core.models import MessageContent

    headers = _auth_headers()
    acc = Account(
        id="acc_zalo_777555",
        name="Zalo Sale 777555",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id="conn_ctdo_777555",
        connector_type="zalo_ctdozlite",
        label="Zalo Sale 777555",
        account_id=acc.id,
        external_id="777555",
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc, conn])
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 404 when no enabled ctdozlite connection exists for uin
        r_404 = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "999888", "thread_id": "123456"},
        )
        assert r_404.status_code == 404

        # 422 on invalid uin or invalid thread_id
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "0123", "thread_id": "123456"},
        ).status_code == 422
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "777555", "thread_id": "group_123", "is_group": False},
        ).status_code == 422

        # Creates canonical conversation + context and imports history with 0 AI tasks
        ts_ms = int(utcnow().timestamp() * 1000)
        r_create = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={
                "uin": "777555",
                "thread_id": "444333",
                "thread_name": "Anh Minh Khách Mới",
                "is_group": False,
                "messages": [
                    {
                        "msgId": "hist_msg_1",
                        "isSelf": False,
                        "ts": ts_ms - 5000,
                        "senderId": "444333",
                        "senderName": "Anh Minh",
                        "text": "Shop còn X1 Carbon không?",
                    },
                    {
                        "msg_id": "hist_msg_2",
                        "is_outgoing": True,
                        "ts": ts_ms,
                        "sender_name": "Sale CitiLap",
                        "text": "Dạ bên em sẵn hàng ạ!",
                    },
                ],
            },
        )
        assert r_create.status_code == 200, r_create.text
        body = r_create.json()
        assert body["ok"] is True
        assert body["imported_messages"] == 2
        conv = db_session.get(Conversation, body["conversation_id"])
        assert conv is not None
        assert conv.external_thread_id == f"zalo:{conn.id}:444333"
        ctx = db_session.get(ConversationContext, conv.id)
        assert ctx is not None and ctx.provider == "ctdozlite"
        assert ctx.peer_kind == "PERSON" and ctx.thread_type == "user"
        assert db_session.query(Task).count() == 0

        thread = body["thread"]
        assert thread["id"] == conv.id
        assert thread["account_id"] == acc.id
        assert thread["account_name"] == "Zalo Sale 777555"
        assert thread["peer_kind"] == "PERSON"
        assert thread["handoff_label"]
        assert thread["capabilities"]["send_text"] is True
        assert thread["send_block_reason"] == ""
        assert len(body["messages"]) == 2
        assert body["tags"] == [] and body["notes"] == []
        for m in db_session.query(Message).filter_by(conversation_id=conv.id).all():
            mc = db_session.get(MessageContent, m.id)
            assert mc is not None and json.loads(mc.metadata_json)["is_historical"] is True

        # PAUSED account reports capabilities.send_text == False and accurate block reason
        acc.status = AccountStatus.PAUSED.value
        db_session.commit()
        r_paused = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "777555", "thread_id": "444333", "is_group": False},
        )
        assert r_paused.status_code == 200
        assert r_paused.json()["thread"]["capabilities"]["send_text"] is False
        assert r_paused.json()["thread"]["send_block_reason"]
        acc.status = AccountStatus.ACTIVE.value
        db_session.commit()

        # STOP_ALL reports capabilities.send_text == False and accurate block reason
        set_stop_all(db_session, True, actor="test")
        r_stopped = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "777555", "thread_id": "444333", "is_group": False},
        )
        assert r_stopped.status_code == 200
        assert r_stopped.json()["thread"]["capabilities"]["send_text"] is False
        assert r_stopped.json()["thread"]["send_block_reason"]
        set_stop_all(db_session, False, actor="test")

        # Orphaned legacy conversation zalo:conn_old:{tid} migrates in-place without duplicate
        orphan = Conversation(
            id="conv_zalo_orphan_grp",
            channel_type=ChannelType.ZALO.value,
            account_id=acc.id,
            external_thread_id="zalo:conn_old_deleted:555666",
            customer_name="Nhóm Legacy",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        db_session.add(orphan)
        db_session.flush()
        db_session.add(
            Message(
                id="msg_orphan_1",
                conversation_id=orphan.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc.id,
                external_msg_id="ext_orphan_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tin nhắn cũ trước khi nâng cấp",
                created_at=utcnow(),
            )
        )
        db_session.commit()

        r_mig = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "777555", "thread_id": "555666", "thread_name": "Nhóm Mới", "is_group": True},
        )
        assert r_mig.status_code == 200, r_mig.text
        mig = r_mig.json()
        assert mig["conversation_id"] == orphan.id
        assert db_session.query(Conversation).filter_by(account_id=acc.id).count() == 2
        db_session.refresh(orphan)
        assert orphan.external_thread_id == f"zalo:{conn.id}:555666"
        mig_ctx = db_session.get(ConversationContext, orphan.id)
        assert mig_ctx is not None and mig_ctx.provider == "ctdozlite"
        assert mig_ctx.peer_kind == "GROUP" and mig_ctx.thread_type == "group"
        assert [m["id"] for m in mig["messages"]] == ["msg_orphan_1"]
    finally:
        app.dependency_overrides.clear()


def test_desk_send_dispatches_connector_human_task_immediately(db_session, monkeypatch):
    from app.api import routes_desk
    from app.config import settings

    acc = Account(
        id="acc_zalo_666444",
        name="Zalo Dispatch",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id="conn_ctdo_666444",
        connector_type="zalo_ctdozlite",
        label="Zalo Dispatch",
        account_id=acc.id,
        external_id="666444",
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    conv = Conversation(
        id="conv_zalo_disp_1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id=f"zalo:{conn.id}:123123",
        customer_name="Khách Dispatch",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    ctx = ConversationContext(
        conversation_id=conv.id,
        peer_kind="PERSON",
        thread_type="user",
        native_thread_id="123123",
        display_name="Khách Dispatch",
        provider="ctdozlite",
    )
    db_session.add_all([acc, conn, conv, ctx])
    db_session.commit()

    dispatched: list[tuple[str, str]] = []
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(
        routes_desk.worker_manager,
        "dispatch_connector_human_task",
        lambda account_id, task_id: dispatched.append((account_id, task_id)) or True,
    )
    req = routes_desk.DeskSendRequest(text="Chào anh ngay lập tức!", client_request_id="disp_now_1")
    res = routes_desk._dispatch_desk_send(db_session, conv.id, req, routes_desk._request_digest(req))
    assert res["ok"] is True
    assert dispatched == [(acc.id, res["created_task_id"])]


def test_desk_zalo_ensure_thread_auth_bounds_readonly_truncation_and_multi_orphan(db_session, monkeypatch):
    from app.config import settings

    headers = _auth_headers()
    acc = Account(
        id="acc_zalo_555444",
        name="Zalo Edge Cases",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id="conn_ctdo_555444",
        connector_type="zalo_ctdozlite",
        label="Zalo Edge Cases",
        account_id=acc.id,
        external_id="555444",
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc, conn])
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 1. Fail-closed auth: 401 without/wrong token, 503 when admin_api_token is empty
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            json={"uin": "555444", "thread_id": "111222"},
        ).status_code == 401
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers={"Authorization": "Bearer wrong-token"},
            json={"uin": "555444", "thread_id": "111222"},
        ).status_code == 401
        monkeypatch.setattr(settings, "admin_api_token", "")
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "111222"},
        ).status_code == 503
        monkeypatch.setattr(settings, "admin_api_token", headers["Authorization"].split(" ", 1)[1])

        # 2. Field-length bounds reject oversized text/senderName with 422
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={
                "uin": "555444",
                "thread_id": "111222",
                "messages": [{"msgId": "m_big_1", "text": "x" * 16001}],
            },
        ).status_code == 422
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={
                "uin": "555444",
                "thread_id": "111222",
                "messages": [{"msgId": "m_big_2", "senderName": "n" * 257, "text": "hi"}],
            },
        ).status_code == 422

        # 3. History must preserve the complete batch beyond the legacy 60-message window.
        base_ts = int(utcnow().timestamp() * 1000) - 100_000
        batch = [
            {
                "msgId": f"bulk_{i:03d}",
                "isSelf": False,
                "ts": base_ts + i * 1000,
                "senderId": "111222",
                "senderName": "Khach Bulk",
                "text": f"Tin {i}",
            }
            for i in range(75)
        ]
        r_bulk = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "111222", "messages": batch},
        )
        assert r_bulk.status_code == 200, r_bulk.text
        assert r_bulk.json()["imported_messages"] == len(batch)
        assert client.post(
            "/api/desk/v1/zalo/ensure-thread", headers=headers,
            json={"uin": "555444", "thread_id": "111222", "messages": [batch[0]] * 501},
        ).status_code == 422
        assert db_session.query(Task).count() == 0
        imported_ids = {
            m.external_msg_id
            for m in db_session.query(Message).filter_by(conversation_id=r_bulk.json()["conversation_id"]).all()
        }
        assert {item["msgId"] for item in batch} <= imported_ids

        # 4. Legacy perm_level="readonly" still allows Sale send_text=True; stop_flag=True blocks send_text=False
        conn.perm_level = "readonly"
        db_session.commit()
        r_ro = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "111222"},
        )
        assert r_ro.status_code == 200
        assert r_ro.json()["thread"]["capabilities"]["send_text"] is True
        assert r_ro.json()["thread"]["send_block_reason"] == ""
        conn.perm_level = "full"
        acc.stop_flag = True
        db_session.commit()
        r_stop = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "111222"},
        )
        assert r_stop.status_code == 200
        assert r_stop.json()["thread"]["capabilities"]["send_text"] is False
        assert r_stop.json()["thread"]["send_block_reason"]
        acc.stop_flag = False
        db_session.commit()

        # 5. Multi-orphan non-migration leaves both orphans intact and creates a fresh canonical row
        orphan_a = Conversation(
            id="conv_multi_orphan_a",
            channel_type=ChannelType.ZALO.value,
            account_id=acc.id,
            external_thread_id="zalo:conn_old_a:888999",
            customer_name="Orphan A",
            created_at=utcnow(),
        )
        orphan_b = Conversation(
            id="conv_multi_orphan_b",
            channel_type=ChannelType.ZALO.value,
            account_id=acc.id,
            external_thread_id="zalo:conn_old_b:888999",
            customer_name="Orphan B",
            created_at=utcnow(),
        )
        db_session.add_all([orphan_a, orphan_b])
        db_session.commit()

        r_multi = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "888999", "thread_name": "Fresh Canonical"},
        )
        assert r_multi.status_code == 200, r_multi.text
        fresh_id = r_multi.json()["conversation_id"]
        assert fresh_id not in {orphan_a.id, orphan_b.id}
        db_session.refresh(orphan_a)
        db_session.refresh(orphan_b)
        assert orphan_a.external_thread_id == "zalo:conn_old_a:888999"
        assert orphan_b.external_thread_id == "zalo:conn_old_b:888999"
        assert db_session.get(Conversation, fresh_id).external_thread_id == f"zalo:{conn.id}:888999"

        # 6. 409 on ambiguous uin (two enabled zalo_ctdozlite connections sharing external_id)
        conn_dup = ExternalConnection(
            id="conn_ctdo_555444_dup",
            connector_type="zalo_ctdozlite",
            label="Dup",
            account_id=acc.id,
            external_id="555444",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db_session.add(conn_dup)
        db_session.commit()
        r_409 = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=headers,
            json={"uin": "555444", "thread_id": "111222"},
        )
        assert r_409.status_code == 409

        # 7. Auto-bind endpoint & in-Desk UNCERTAIN task unlock
        db_session.delete(conn_dup)
        db_session.commit()
        r_ab = client.post(
            "/api/desk/v1/zalo/auto-bind",
            headers=headers,
            json={"uin": "555444", "display_name": "Long Zalo", "api_port": 17890, "version": "0.2.0-beta"},
        )
        assert r_ab.status_code == 200 and r_ab.json()["ok"] is True
        assert r_ab.json()["perm_level"] == "full"

        stuck = Task(
            id="tsk_stuck_desk_1",
            account_id=acc.id,
            conversation_id=fresh_id,
            origin="HUMAN",
            type="MESSENGER_SEND",
            status="UNCERTAIN",
            idempotency_key="stuck_desk_1",
            payload_json='{"text":"hello"}',
            error_message="Worker crashed while SENDING",
        )
        db_session.add(stuck)
        db_session.commit()

        d_locked = client.get(f"/api/desk/v1/threads/{fresh_id}/messages", headers=headers).json()["conversation"]
        assert d_locked["previous_send_uncertain"] is True

        r_unlock = client.post(
            f"/api/desk/v1/threads/{fresh_id}/resolve-uncertain",
            headers=headers,
            json={
                "task_id": "tsk_stuck_desk_1",
                "expected_status": "UNCERTAIN",
                "resolution": "CANCELLED_STALE",
                "actor_name": "Long Sale",
            },
        )
        assert r_unlock.status_code == 200 and r_unlock.json()["ok"] is True
        assert r_unlock.json()["has_unresolved_send"] is False
        assert r_unlock.json()["previous_send_uncertain"] is False
    finally:
        app.dependency_overrides.clear()
