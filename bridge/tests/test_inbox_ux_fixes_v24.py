"""Automated offline verification for Inbox UX & AI fixes (v2.4):
1. Unread & newly messaged conversations jump to the top of /inbox & /api/inbox/live.
2. Mark-read & Pancake-style manual "Đánh dấu chưa đọc" (/mark-unread).
3. Duplicate outbound message elimination on Meta webhook echo & polling.
4. Pillow image compression & resizing on /api/media/upload.
5. AI_AUTO task queueing & AI_DRAFT auto-drafting on inbound messages & handoff switch.
6. Customer name & specific Sale name on message bubbles (/api/chat/{id}/messages).
7. Separate FANPAGE vs PANCAKE channel filters.
8. VietQR bank account configuration via /settings & /api/settings/save.
"""
from __future__ import annotations

import io
from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

import app.api as api_mod
from app.api.auth import CSRF_COOKIE_NAME
from app.autosale.closing_suite import get_vietqr_bank_config
from pathlib import Path
from app.autosale import inbox_pro as inbox_pro_mod
from app.autosale.inbox_pro import (
    ensure_inbox_pro_defaults,
    save_uploaded_media_asset,
)
from app.config import settings
from app.connectors.secrets_store import encrypt_credentials_dict
from app.connectors.meta_graph import ingest_meta_webhook_payload
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    MediaFolder,
    Message,
    MessengerMode,
    OutboundDispatch,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    utcnow,
)
from app.db import get_db


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", "test_v24_token")
    return {"Authorization": "Bearer test_v24_token"}


@pytest.fixture
def api_client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def _get_csrf_token(client: TestClient, headers: dict[str, str]) -> str:
    r = client.get("/inbox", headers=headers)
    assert r.status_code == 200
    tok = client.cookies.get(CSRF_COOKIE_NAME) or ""
    assert tok
    return tok


def test_inbox_unread_jump_to_top_and_mark_unread_toggle(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    now = utcnow()
    acc = Account(
        id="acc_meta_test1",
        name="Fanpage CitiLap Ultrabook",
        channel_type=ChannelType.FANPAGE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add(acc)
    c_old = Conversation(
        id="conv_old_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:111:u1",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(hours=3),
    )
    c_new = Conversation(
        id="conv_new_2",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:111:u2",
        customer_name="Minh Anh",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(hours=1),
    )
    db_session.add_all([c_old, c_new])
    db_session.add_all(
        [
            Message(
                id="m_old_1",
                conversation_id=c_old.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_msg_id="ext_old_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop ơi tư vấn máy cũ",
                created_at=now - timedelta(hours=2),
            ),
            Message(
                id="m_new_1",
                conversation_id=c_new.id,
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_msg_id="ext_new_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Em cần máy văn phòng",
                created_at=now - timedelta(minutes=10),
            ),
        ]
    )
    db_session.commit()

    # Initially c_new is newer -> first
    r0 = api_client.get("/api/inbox/live?order=unread", headers=admin_headers)
    assert r0.status_code == 200
    ids0 = [x["id"] for x in r0.json()["conversations"]]
    assert ids0[:2] == [c_new.id, c_old.id]

    # Mark c_old as unread via Pancake-style button -> c_old jumps to top!
    csrf = _get_csrf_token(api_client, admin_headers)
    r_un = api_client.post(
        f"/api/chat/{c_old.id}/mark-unread",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_un.status_code == 200
    assert r_un.json()["is_unread"] is True

    r1 = api_client.get("/api/inbox/live?order=unread", headers=admin_headers)
    convs1 = r1.json()["conversations"]
    assert convs1[0]["id"] == c_old.id
    assert convs1[0]["is_unread"] is True

    # Mark c_old as read -> c_new returns to top
    r_rd = api_client.post(
        f"/api/chat/{c_old.id}/mark-read",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_rd.status_code == 200
    assert r_rd.json()["is_unread"] is False
    r2 = api_client.get("/api/inbox/live?order=unread", headers=admin_headers)
    assert r2.json()["conversations"][0]["id"] == c_new.id


def test_meta_webhook_echo_does_not_duplicate_human_reply(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    page_id = "99887766"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap",
        channel_type=ChannelType.FANPAGE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add(acc)
    conn = ExternalConnection(
        id="conn_meta_dedup",
        connector_type="meta_page",
        label="Fanpage CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": page_id, "page_token": "tok_test"}),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    conv = Conversation(
        id="conv_dedup_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:psid_123",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([conn, conv])
    db_session.commit()

    csrf = _get_csrf_token(api_client, admin_headers)
    reply_txt = "Honor Magicbook x14 plus 2025 giá chuẩn kho 18.850.000đ"
    r_send = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={"csrf_token": csrf, "reply_text": reply_txt, "sender_name": "Sale Minh"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_send.status_code == 200

    # Offline worker receipt links this echo to the exact dispatch.
    dispatch = db_session.query(OutboundDispatch).filter_by(task_id=r_send.json()["created_task_id"]).one()
    dispatch.external_msg_id = "meta_out_m_real_meta_echo_001"
    dispatch.delivery_status = "sent"
    db_session.commit()
    payload = {
        "object": "page",
        "entry": [
            {
                "id": page_id,
                "messaging": [
                    {
                        "sender": {"id": page_id},
                        "recipient": {"id": "psid_123"},
                        "message": {
                            "mid": "m_real_meta_echo_001",
                            "text": reply_txt,
                            "is_echo": True,
                        },
                    }
                ],
            }
        ],
    }
    res_wh = ingest_meta_webhook_payload(db_session, payload)
    assert res_wh["ok"] is True
    assert res_wh["ingested_messages"] == 0

    msgs = db_session.query(Message).filter(Message.conversation_id == conv.id).all()
    assert len(msgs) == 1
    assert msgs[0].external_msg_id == "m_real_meta_echo_001"

    # Also verify /messages returns customer name & specific Sale name ("Sale Minh")
    r_msgs = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_msgs.status_code == 200
    body = r_msgs.json()
    assert body["messages"][0]["sender_name"] == "Sale Minh"


def test_image_upload_compresses_large_png(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(inbox_pro_mod, "MEDIA_LIBRARY_DIR", (tmp_path / "media_library").resolve())
    ensure_inbox_pro_defaults(db_session)
    folder = db_session.query(MediaFolder).first()
    assert folder is not None

    # Create a large 2400x1800 noisy/gradient opaque PNG (>250KB)
    img = Image.new("RGB", (2400, 1800))
    px = img.load()
    assert px is not None
    for y in range(0, 1800, 2):
        for x in range(0, 2400, 2):
            val = ((x * 7 + y * 13) % 256, (x * 3 + y * 5) % 256, (x + y) % 256)
            px[x, y] = val
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw_png = buf.getvalue()
    assert len(raw_png) > 250 * 1024

    asset = save_uploaded_media_asset(
        db_session,
        folder_id=folder.id,
        raw_bytes=raw_png,
        original_filename="laptop-photo.png",
    )
    assert max(asset.width, asset.height) <= 1600
    assert asset.size_bytes < len(raw_png)
    assert asset.mime_type == "image/jpeg"


def test_ai_auto_and_ai_draft_trigger_on_handoff_switch(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc = Account(
        id="acc_meta_ai1",
        name="Fanpage CitiLap AI",
        channel_type=ChannelType.FANPAGE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conv = Conversation(
        id="conv_ai_mode_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:555:u99",
        customer_name="Khách Cần Laptop",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv])
    db_session.add(
        Message(
            id="m_cust_ai1",
            conversation_id=conv.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_msg_id="ext_ai_in_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Shop có ThinkPad văn phòng tầm 15 triệu không ạ?",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    csrf = _get_csrf_token(api_client, admin_headers)
    # 1. Switch to AI_DRAFT -> generates draft immediately without queueing send task
    r_draft = api_client.post(
        f"/api/chat/{conv.id}/set-handoff",
        data={"csrf_token": csrf, "handoff_state": HandoffState.AI_DRAFT.value,
              "expected_handoff_version": conv.handoff_version},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_draft.status_code == 200
    assert r_draft.json()["handoff_state"] == HandoffState.AI_DRAFT.value
    assert r_draft.json()["ai_action"] == "AI_DRAFT_GENERATED"
    assert len(r_draft.json()["ai_draft_text"]) > 10

    # Verify draft is persisted and returned by /messages
    r_m = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_m.json()["conversation"]["ai_draft_text"] == r_draft.json()["ai_draft_text"]
    assert r_m.json()["messages"][0]["sender_name"] == "Khách Cần Laptop"

    # 2. Explicitly enable AI_AUTO at account level, then switch conversation to AI_AUTO -> queues AI MESSENGER_SEND task
    acc.messenger_mode = MessengerMode.AI_AUTO.value
    db_session.commit()
    r_auto = api_client.post(
        f"/api/chat/{conv.id}/set-handoff",
        data={"csrf_token": csrf, "handoff_state": HandoffState.AI_AUTO.value,
              "expected_handoff_version": r_m.json()["conversation"]["handoff_version"]},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_auto.status_code == 200
    assert r_auto.json()["ai_action"] == "AI_AUTO_TASK_QUEUED"
    db_session.refresh(acc)
    assert acc.messenger_mode == MessengerMode.AI_AUTO.value
    ai_tasks = db_session.query(Task).filter(Task.conversation_id == conv.id, Task.origin == TaskOrigin.AI.value).all()
    assert len(ai_tasks) == 1

    url = f"/api/chat/{conv.id}/set-handoff"
    headers = {**admin_headers, "Accept": "application/json"}
    old = r_auto.json()["handoff_version"]
    form = {"csrf_token": csrf, "expected_handoff_version": old}
    takeover = api_client.post(url, data={**form, "handoff_state": "HUMAN_ACTIVE"}, headers=headers)
    assert takeover.status_code == 200 and takeover.json()["handoff_version"] == old + 1
    for state in ("AI_AUTO", "AI_DRAFT", "WAITING_HUMAN"):
        stale = api_client.post(url, data={**form, "handoff_state": state}, headers=headers)
        assert stale.status_code == 409
    assert api_client.post(url, data={"csrf_token": csrf, "handoff_state": "AI_AUTO"}, headers=headers).status_code == 422
    db_session.refresh(conv)
    db_session.refresh(ai_tasks[0])
    assert (conv.handoff_state, conv.handoff_version) == ("HUMAN_ACTIVE", old + 1)
    assert ai_tasks[0].status == "CANCELLED_STALE"
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 1
    for status, warn in [("SENDING", True), ("UNCERTAIN", True), ("QUARANTINED_RESTORE", True), ("SUCCEEDED", False)]:
        ai_tasks[0].status = status
        db_session.commit()
        view = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
        assert view["conversation"]["has_unresolved_send"] is warn


def test_health_endpoint_stays_200_when_google_sheets_unconfigured(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.api.state as state_mod

    monkeypatch.setattr(state_mod.catalog_adapter, "get_snapshot", lambda: (_ for _ in ()).throw(ValueError("Google Sheets spreadsheet_id is not configured")))
    r = api_client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["catalog_stale"] is True
    assert "Google Sheets" in body.get("catalog_error", "")


def test_fanpage_and_pancake_channel_filters_separated_and_vietqr_settings(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.api.routes_ops as ops_mod

    monkeypatch.setattr(ops_mod, "_upsert_env_file", lambda *_a, **_kw: None)
    acc_fp = Account(id="acc_meta_fp1", name="Fanpage A", channel_type=ChannelType.FANPAGE.value)
    acc_pk = Account(id="acc_pancake_pk1", name="Pancake A", channel_type=ChannelType.FANPAGE.value)
    db_session.add_all([acc_fp, acc_pk])
    c_fp = Conversation(
        id="conv_fp_only",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_fp.id,
        external_thread_id="meta_msg:1:a",
        customer_name="Khách Fanpage",
        created_at=utcnow(),
    )
    c_pk = Conversation(
        id="conv_pk_only",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_pk.id,
        external_thread_id="pancake:1:b",
        customer_name="Khách Pancake",
        created_at=utcnow(),
    )
    db_session.add_all([c_fp, c_pk])
    db_session.commit()

    r_fp = api_client.get("/api/inbox/live?channel=FANPAGE", headers=admin_headers)
    assert [x["id"] for x in r_fp.json()["conversations"]] == [c_fp.id]

    r_pk = api_client.get("/api/inbox/live?channel=PANCAKE", headers=admin_headers)
    assert [x["id"] for x in r_pk.json()["conversations"]] == [c_pk.id]

    # Verify /settings renders VietQR section & /api/settings/save persists bank account
    r_set = api_client.get("/settings", headers=admin_headers)
    assert r_set.status_code == 200
    assert "vietqr_account_no" in r_set.text

    csrf = _get_csrf_token(api_client, admin_headers)
    r_save = api_client.post(
        "/api/settings/save",
        data={
            "csrf_token": csrf,
            "vietqr_bank_bin": "970422",
            "vietqr_account_no": "0899188186",
            "vietqr_account_name": "CITILAP STORE",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_save.status_code == 200
    cfg = get_vietqr_bank_config(db_session)
    assert cfg["bank_bin"] == "970422"
    assert cfg["account_no"] == "0899188186"
    assert cfg["account_name"] == "CITILAP STORE"
