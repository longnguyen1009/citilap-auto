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

        # Readonly ctdozlite connection still blocks Desk send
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
