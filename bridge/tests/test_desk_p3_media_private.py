"""Offline P3 tests for Desk media send, Meta account scoping, private reply lifecycle,
Spec-Card catalog truth mismatch, and Zalo outbound echo reconciliation.
"""
from __future__ import annotations

import io
from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import app
from app.api.state import catalog_adapter
from app.catalog.adapter import CatalogItem, CatalogSnapshot, CatalogStatus
from app.config import settings
from app.connectors import meta_graph, zalo_mcp
from app.connectors.secrets_store import encrypt_credentials_dict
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
    OutboundDispatch,
    SenderOrigin,
    SyncState,
    Task,
    TaskStatus,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _auth_headers() -> dict[str, str]:
    token = settings.admin_api_token.strip() or "test-admin-token"
    settings.admin_api_token = token
    return {"Authorization": f"Bearer {token}"}


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(40, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


def test_p3_media_send_meta_and_zalo_e2e_missing_url_and_partial_uncertain(
    db_session: Session, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://media.citilap.test")
    monkeypatch.setattr(settings, "r2_public_base_url", "")
    monkeypatch.setattr(settings, "r2_account_id", "")
    monkeypatch.setattr(settings, "r2_bucket_name", "")

    acc_meta = Account(
        id="acc_p3_meta",
        name="Meta P3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_zalo = Account(
        id="acc_p3_zalo",
        name="Zalo P3",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    db_session.add_all([acc_meta, acc_zalo])
    db_session.flush()
    db_session.add_all([
        ExternalConnection(
            id="conn_p3_meta",
            connector_type="meta_page",
            label="Meta P3",
            external_id="pg_p3_1",
            account_id=acc_meta.id,
            credentials_encrypted=encrypt_credentials_dict({"page_id": "pg_p3_1", "page_token": "tok_p3"}),
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_p3_zalo",
            connector_type="zalo_personal",
            label="Zalo P3",
            external_id="840011",
            account_id=acc_zalo.id,
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        Conversation(
            id="conv_p3_meta",
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc_meta.id,
            external_thread_id="meta_msg:pg_p3_1:psid_101",
            customer_name="Khách Meta",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
        ),
        Conversation(
            id="conv_p3_zalo",
            channel_type=ChannelType.ZALO.value,
            account_id=acc_zalo.id,
            external_thread_id="zalo:conn_p3_zalo:zpeer_101",
            customer_name="Khách Zalo",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
        ),
    ])
    db_session.commit()

    meta_calls: list[tuple[str, str | None]] = []

    def _fake_meta_txt(_db, *, recipient_psid, message, page_ref=None, account_id=None, client=None):
        meta_calls.append(("text", account_id))
        return {"ok": True, "message_id": "mid_txt_1"}

    def _fake_meta_img(_db, *, recipient_psid, image_url, page_ref=None, account_id=None, client=None):
        meta_calls.append(("image", account_id))
        assert image_url.startswith("https://media.citilap.test/api/media/files/")
        return {"ok": True, "message_id": "mid_img_1"}

    zalo_calls: list[str] = []

    def _fake_zalo_txt(_db, *, thread_id, message, thread_type=0, connection_id=None, sender_origin="HUMAN", **_kw):
        zalo_calls.append("text")
        return {"ok": True, "message_id": "z_txt_1"}

    def _fake_zalo_img(
        _db,
        *,
        thread_id,
        image_path,
        thread_type=0,
        connection_id=None,
        sender_origin="HUMAN",
        expected_account_id=None,
    ):
        assert expected_account_id == acc_zalo.id
        zalo_calls.append("image")
        assert image_path.is_file()
        return {"ok": True, "message_id": "z_img_1"}

    monkeypatch.setattr(meta_graph, "fb_page_send_messenger_reply", _fake_meta_txt)
    monkeypatch.setattr(meta_graph, "fb_page_send_messenger_image", _fake_meta_img)
    monkeypatch.setattr(zalo_mcp, "zalo_send_message", _fake_zalo_txt)
    monkeypatch.setattr(zalo_mcp, "zalo_send_image", _fake_zalo_img)

    headers = _auth_headers()
    client = _make_client(db_session)
    orch = AccountWorkerOrchestrator()
    try:
        asset = client.post("/api/desk/v1/media/upload", headers=headers, content=_png_bytes()).json()
        asset_id = asset["id"]

        r_meta = client.post(
            "/api/desk/v1/threads/conv_p3_meta/send",
            headers=headers,
            json={"text": "Ảnh máy Meta", "media_asset_ids": [asset_id], "client_request_id": "m_media_1"},
        )
        assert r_meta.status_code == 200 and r_meta.json()["delivery_status"] == "queued"
        orch.run_account_tick(db_session, account_id=acc_meta.id, only_task_id=r_meta.json()["created_task_id"])
        assert meta_calls == [("text", acc_meta.id), ("image", acc_meta.id)]

        disp_m = db_session.scalar(
            select(OutboundDispatch).where(OutboundDispatch.task_id == r_meta.json()["created_task_id"])
        )
        assert disp_m is not None and disp_m.external_msg_id == "meta_out_mid_txt_1"
        detail_m = client.get("/api/desk/v1/threads/conv_p3_meta/messages", headers=headers).json()
        sent_m = detail_m["messages"][-1]
        assert sent_m["delivery_status"] == "sent"
        assert sent_m["caption_text"] == "Ảnh máy Meta"
        assert sent_m["media_urls"] == [f"/api/media/files/{asset_id}"]

        r_zalo = client.post(
            "/api/desk/v1/threads/conv_p3_zalo/send",
            headers=headers,
            json={"text": "Ảnh máy Zalo", "media_asset_ids": [asset_id], "client_request_id": "z_media_1"},
        )
        assert r_zalo.status_code == 200 and r_zalo.json()["delivery_status"] == "queued"
        orch.run_account_tick(db_session, account_id=acc_zalo.id, only_task_id=r_zalo.json()["created_task_id"])
        assert zalo_calls == ["text", "image"]

        detail_z = client.get("/api/desk/v1/threads/conv_p3_zalo/messages", headers=headers).json()
        sent_z = detail_z["messages"][-1]
        assert sent_z["delivery_status"] == "sent"
        assert sent_z["caption_text"] == "Ảnh máy Zalo"
        assert sent_z["media_urls"] == [f"/api/media/files/{asset_id}"]

        meta_calls.clear()
        monkeypatch.setattr(settings, "meta_oauth_public_base_url", "")
        r_nourl = client.post(
            "/api/desk/v1/threads/conv_p3_meta/send",
            headers=headers,
            json={"text": "Thiếu URL công khai", "media_asset_ids": [asset_id], "client_request_id": "m_media_nourl"},
        )
        assert r_nourl.status_code == 200
        orch.run_account_tick(db_session, account_id=acc_meta.id, only_task_id=r_nourl.json()["created_task_id"])
        t_nourl = db_session.get(Task, r_nourl.json()["created_task_id"])
        assert t_nourl is not None and t_nourl.status == TaskStatus.FAILED.value
        assert "MISSING_PUBLIC_IMAGE_URL" in (t_nourl.error_message or "")
        assert meta_calls == []

        monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://media.citilap.test")

        def _timeout_img(_db, *, recipient_psid, image_url, page_ref=None, account_id=None, client=None):
            return {"ok": False, "uncertain": True, "error": "read timeout"}

        monkeypatch.setattr(meta_graph, "fb_page_send_messenger_image", _timeout_img)
        r_partial = client.post(
            "/api/desk/v1/threads/conv_p3_meta/send",
            headers=headers,
            json={"text": "Gửi text trước ảnh lỗi", "media_asset_ids": [asset_id], "client_request_id": "m_media_partial"},
        )
        orch.run_account_tick(db_session, account_id=acc_meta.id, only_task_id=r_partial.json()["created_task_id"])
        t_partial = db_session.get(Task, r_partial.json()["created_task_id"])
        assert t_partial is not None and t_partial.status == TaskStatus.UNCERTAIN.value

        r_blocked = client.post(
            "/api/desk/v1/threads/conv_p3_meta/send",
            headers=headers,
            json={"text": "Không được gửi đè", "client_request_id": "m_after_uncertain"},
        )
        assert r_blocked.status_code == 409
        db_session.expire_all()
        assert db_session.get(Task, t_partial.id).status == TaskStatus.UNCERTAIN.value
    finally:
        app.dependency_overrides.clear()


def test_p3_media_rejected_on_unsupported_channels_zero_tasks(
    db_session: Session, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")
    accounts = [
        Account(id="acc_u_pk", name="PK", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_u_cmt", name="CMT", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_u_pers", name="PERS", channel_type=ChannelType.PERSONAL.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_u_zl", name="ZL", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value),
    ]
    db_session.add_all(accounts)
    db_session.flush()
    db_session.add_all([
        ExternalConnection(
            id="c_u_pk", connector_type="pancake_chat", label="PK", external_id="pk_pg",
            account_id="acc_u_pk", perm_level="safe", enabled=True, status="CONNECTED",
        ),
        ExternalConnection(
            id="c_u_cmt", connector_type="meta_page", label="CMT", external_id="cmt_pg",
            account_id="acc_u_cmt", perm_level="safe", enabled=True, status="CONNECTED",
        ),
        ExternalConnection(
            id="c_u_zl", connector_type="zalo_ctdozlite", label="ZL", external_id="998877",
            account_id="acc_u_zl", perm_level="safe", enabled=True, status="CONNECTED",
        ),
        Conversation(
            id="conv_u_pk", channel_type=ChannelType.FANPAGE.value, account_id="acc_u_pk",
            external_thread_id="pancake:pk_pg:t1",
        ),
        Conversation(
            id="conv_u_cmt", channel_type=ChannelType.FANPAGE.value, account_id="acc_u_cmt",
            external_thread_id="meta_cmt:cmt_pg:post_1_cmt_1",
        ),
        Conversation(
            id="conv_u_pers", channel_type=ChannelType.PERSONAL.value, account_id="acc_u_pers",
            external_thread_id="pers_thread_1",
        ),
        Conversation(
            id="conv_u_zl", channel_type=ChannelType.ZALO.value, account_id="acc_u_zl",
            external_thread_id="zalo:c_u_zl:peer_z",
        ),
    ])
    db_session.add(
        ConversationContext(conversation_id="conv_u_zl", provider="ctdozlite", native_thread_id="peer_z")
    )
    db_session.commit()

    headers = _auth_headers()
    client = _make_client(db_session)
    try:
        asset = client.post("/api/desk/v1/media/upload", headers=headers, content=_png_bytes()).json()
        for cid, expected_codes in (
            ("conv_u_pk", {403, 422}),
            ("conv_u_cmt", {403, 422}),
            ("conv_u_pers", {403, 422}),
            ("conv_u_zl", {403, 422}),
        ):
            res = client.post(
                f"/api/desk/v1/threads/{cid}/send",
                headers=headers,
                json={"text": "Gửi kèm ảnh", "media_asset_ids": [asset["id"]]},
            )
            assert res.status_code in expected_codes, f"{cid}: {res.status_code} {res.text}"
        assert db_session.query(Task).count() == 0
    finally:
        app.dependency_overrides.clear()


def test_p3_meta_outbound_resolution_is_account_scoped_and_no_label_match(db_session: Session) -> None:
    db_session.add_all([
        Account(id="acc_scope_a", name="A", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_scope_b", name="B", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value),
    ])
    db_session.flush()
    db_session.add_all([
        ExternalConnection(
            id="conn_scope_a",
            connector_type="meta_page",
            label="Shop Laptop A",
            external_id="page_a_id",
            account_id="acc_scope_a",
            credentials_encrypted=encrypt_credentials_dict({"page_id": "page_a_id", "page_token": "tok_a"}),
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_scope_b",
            connector_type="meta_page",
            label="Shop Laptop B",
            external_id="page_b_id",
            account_id="acc_scope_b",
            credentials_encrypted=encrypt_credentials_dict({"page_id": "page_b_id", "page_token": "tok_b"}),
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    db_session.commit()

    conn_ok, _creds, err_ok = meta_graph._resolve_meta_page_conn(db_session, "page_a_id", account_id="acc_scope_a")
    assert err_ok == "" and conn_ok is not None and conn_ok.id == "conn_scope_a"

    conn_wrong, _c2, err_wrong = meta_graph._resolve_meta_page_conn(db_session, "page_b_id", account_id="acc_scope_a")
    assert conn_wrong is None and err_wrong

    conn_lbl, _c3, err_lbl = meta_graph._resolve_meta_page_conn(db_session, "Shop Laptop", account_id="acc_scope_a")
    assert conn_lbl is None and err_lbl

    res_send = meta_graph.fb_page_send_messenger_reply(
        db_session,
        recipient_psid="psid_x",
        message="Test",
        page_ref="page_b_id",
        account_id="acc_scope_a",
    )
    assert res_send["ok"] is False


def test_p3_private_reply_full_lifecycle_retry_uncertain_conn_id_and_stop_all(
    db_session: Session, monkeypatch
) -> None:
    acc = Account(
        id="acc_priv_life",
        name="Fanpage Private",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add(acc)
    db_session.flush()
    conn = ExternalConnection(
        id="conn_priv_life",
        connector_type="meta_page",
        label="Page Private",
        external_id="pg_priv_777",
        account_id=acc.id,
        credentials_encrypted=encrypt_credentials_dict({"page_id": "pg_priv_777", "page_token": "tok_priv"}),
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
    )
    conv_ext = Conversation(
        id="conv_priv_ext",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:pg_priv_777:post1_cmt1",
        customer_name="Khách CMT 1",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    conv_cid = Conversation(
        id="conv_priv_cid",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:conn_priv_life:post2_cmt2",
        customer_name="Khách CMT 2",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    conv_unc = Conversation(
        id="conv_priv_unc",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:pg_priv_777:post3_cmt3",
        customer_name="Khách CMT 3",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add_all([conn, conv_ext, conv_cid, conv_unc])
    db_session.flush()
    t0 = utcnow()
    db_session.add_all([
        Message(
            id="cmt_ext_1", conversation_id=conv_ext.id, channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id, external_msg_id="ext_cmt_1", sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Báo giá ạ", created_at=t0,
        ),
        Message(
            id="cmt_cid_1", conversation_id=conv_cid.id, channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id, external_msg_id="ext_cmt_2", sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Còn hàng không?", created_at=t0,
        ),
        Message(
            id="cmt_unc_1", conversation_id=conv_unc.id, channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id, external_msg_id="ext_cmt_3", sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Ship Hà Nội không?", created_at=t0,
        ),
    ])
    db_session.commit()

    scripted_responses: list[dict[str, Any]] = [
        {"error": {"message": "Meta temporary reject", "code": 100}},
        {"message_id": "mid_priv_ok_1", "recipient_id": "psid_priv_1"},
        {"message_id": "mid_priv_ok_2", "recipient_id": "psid_priv_2"},
        {"_transport_uncertain": True},
    ]
    graph_calls = 0

    def _fake_graph_post(_path, _payload, **_kw):
        nonlocal graph_calls
        graph_calls += 1
        return scripted_responses.pop(0)

    monkeypatch.setattr(meta_graph, "_graph_post", _fake_graph_post)

    headers = _auth_headers()
    client = _make_client(db_session)
    try:
        r_fail = client.post(
            f"/api/desk/v1/threads/{conv_ext.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_ext_1", "text": "Dạ em inbox ạ", "client_request_id": "priv_retry_1"},
        )
        assert r_fail.status_code == 502
        t_failed = db_session.query(Task).filter_by(conversation_id=conv_ext.id).one()
        assert t_failed.status == TaskStatus.FAILED.value

        r_ok = client.post(
            f"/api/desk/v1/threads/{conv_ext.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_ext_1", "text": "Dạ em inbox ạ", "client_request_id": "priv_retry_1"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["delivery_status"] == "sent"
        assert r_ok.json()["external_message_id"] == "mid_priv_ok_1"
        db_session.refresh(conv_ext)
        assert conv_ext.handoff_state == HandoffState.HUMAN_ACTIVE.value
        assert db_session.query(Conversation).filter_by(external_thread_id="meta_msg:pg_priv_777:psid_priv_1").count() == 1

        r_replay = client.post(
            f"/api/desk/v1/threads/{conv_ext.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_ext_1", "text": "Dạ em inbox ạ", "client_request_id": "priv_retry_1"},
        )
        assert r_replay.status_code == 200 and r_replay.json()["action"] == "IDEMPOTENT_REPLAY"
        assert r_replay.json()["delivery_status"] == "sent"

        r_diff = client.post(
            f"/api/desk/v1/threads/{conv_ext.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_ext_1", "text": "Nội dung khác", "client_request_id": "priv_retry_1"},
        )
        assert r_diff.status_code == 409

        r_cid = client.post(
            f"/api/desk/v1/threads/{conv_cid.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_cid_1", "text": "Em gửi qua conn id", "client_request_id": "priv_cid_1"},
        )
        assert r_cid.status_code == 200 and r_cid.json()["external_message_id"] == "mid_priv_ok_2"

        r_unc = client.post(
            f"/api/desk/v1/threads/{conv_unc.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_unc_1", "text": "Check uncertain", "client_request_id": "priv_unc_1"},
        )
        assert r_unc.status_code == 200 and r_unc.json()["delivery_status"] == "uncertain"
        r_unc_replay = client.post(
            f"/api/desk/v1/threads/{conv_unc.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_unc_1", "text": "Check uncertain", "client_request_id": "priv_unc_1"},
        )
        assert r_unc_replay.status_code == 200 and r_unc_replay.json()["delivery_status"] == "uncertain"
        r_unc_block = client.post(
            f"/api/desk/v1/threads/{conv_unc.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_unc_1", "text": "Retry khác", "client_request_id": "priv_unc_2"},
        )
        assert r_unc_block.status_code == 409

        db_session.add(
            Message(
                id="cmt_cid_2", conversation_id=conv_cid.id, channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id, external_msg_id="ext_cmt_2_new", sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Comment mới hơn", created_at=t0 + timedelta(seconds=10),
            )
        )
        db_session.commit()
        r_stale = client.post(
            f"/api/desk/v1/threads/{conv_cid.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_cid_1", "text": "Trả lời comment cũ", "client_request_id": "priv_stale_1"},
        )
        assert r_stale.status_code == 409

        set_stop_all(db_session, True, actor="test")
        r_stop = client.post(
            f"/api/desk/v1/threads/{conv_cid.id}/private-reply",
            headers=headers,
            json={"comment_id": "cmt_cid_2", "text": "STOP", "client_request_id": "priv_stop_1"},
        )
        assert r_stop.status_code == 423
        set_stop_all(db_session, False, actor="test")
        assert graph_calls == 4
    finally:
        app.dependency_overrides.clear()


def test_p3_spec_card_catalog_price_mismatch_blocks_dispatch(
    db_session: Session, monkeypatch, tmp_path
) -> None:
    acc = Account(
        id="acc_spec_mm",
        name="Meta Spec",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add_all([
        ExternalConnection(
            id="conn_spec_mm", connector_type="meta_page", label="Meta Spec", external_id="pg_spec_mm",
            account_id=acc.id, perm_level="safe", enabled=True, status="CONNECTED",
        ),
        Conversation(
            id="conv_spec_mm", channel_type=ChannelType.FANPAGE.value, account_id=acc.id,
            external_thread_id="meta_msg:pg_spec_mm:psid_mm", handoff_state=HandoffState.HUMAN_ACTIVE.value,
        ),
    ])
    db_session.commit()

    item_old = CatalogItem(
        sku="DL-5430", model_name="Dell Latitude 5430", specs_summary="i5-1245U / 16GB / 256GB",
        status=CatalogStatus.CON_HANG.value, price_vnd=12000000,
    )
    item_new = CatalogItem(
        sku="DL-5430", model_name="Dell Latitude 5430", specs_summary="i5-1245U / 16GB / 256GB",
        status=CatalogStatus.CON_HANG.value, price_vnd=13500000,
    )
    snap_holder = {
        "snap": CatalogSnapshot(
            items_by_sku={"DL-5430": item_old}, warnings=[], fetched_at=utcnow(),
            snapshot_version="v1", policy_version="p1",
        )
    }
    monkeypatch.setattr(catalog_adapter, "get_snapshot", lambda now=None, force_refresh=False: snap_holder["snap"])
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "cards"))
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://media.citilap.test")
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")

    sent_called = False

    def _forbid_send(*_args, **_kw):
        nonlocal sent_called
        sent_called = True
        return {"ok": True, "message_id": "should_not_send"}

    monkeypatch.setattr(meta_graph, "fb_page_send_messenger_reply", _forbid_send)
    monkeypatch.setattr(meta_graph, "fb_page_send_messenger_image", _forbid_send)

    headers = _auth_headers()
    client = _make_client(db_session)
    try:
        res = client.post(
            "/api/desk/v1/threads/conv_spec_mm/send-spec-card",
            headers=headers,
            json={"sku": "DL-5430", "client_request_id": "spec_mm_1"},
        )
        assert res.status_code == 200
        task_id = res.json()["created_task_id"]

        snap_holder["snap"] = CatalogSnapshot(
            items_by_sku={"DL-5430": item_new}, warnings=[], fetched_at=utcnow(),
            snapshot_version="v2", policy_version="p1",
        )
        orch = AccountWorkerOrchestrator(catalog_adapter=catalog_adapter)
        orch.run_account_tick(db_session, account_id=acc.id, only_task_id=task_id)
        task = db_session.get(Task, task_id)
        assert task is not None and task.status != TaskStatus.SUCCEEDED.value
        assert sent_called is False
    finally:
        app.dependency_overrides.clear()


def test_p3_zalo_desk_outbound_echo_reconciles_without_duplicate(db_session: Session) -> None:
    acc = Account(
        id="acc_zl_echo",
        name="Zalo Echo",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    db_session.add(acc)
    db_session.flush()
    conn = ExternalConnection(
        id="conn_zl_echo",
        connector_type="zalo_personal",
        label="Zalo Echo",
        external_id="849001",
        account_id=acc.id,
        perm_level="safe",
        enabled=True,
        status="CONNECTED",
    )
    conv = Conversation(
        id="conv_zl_echo",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id="zalo:conn_zl_echo:peer_e1",
        customer_name="Khách Echo",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add_all([conn, conv])
    db_session.flush()
    msg = Message(
        id="msg_local_desk",
        conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_msg_id="m_desk_abc123",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id="cw:desk:Lan:11223344",
        content_text="Dạ em gửi báo giá ạ",
        created_at=utcnow(),
    )
    db_session.add(msg)
    db_session.commit()

    res = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "peer_e1",
                "threadName": "Khách Echo",
                "threadType": 0,
                "msgId": "9988776655",
                "isSelf": True,
                "ts": int(utcnow().timestamp() * 1000),
                "senderId": "849001",
                "senderName": "Lan",
                "msgType": "webchat",
                "text": "Dạ em gửi báo giá ạ",
            }
        ],
    )
    assert res["ok"] is True
    assert res["imported_messages"] == 0
    assert res["deduped_messages"] == 1
    msgs = db_session.query(Message).filter_by(conversation_id=conv.id).all()
    assert len(msgs) == 1
    assert msgs[0].id == "msg_local_desk"
    assert msgs[0].external_msg_id == "9988776655"
