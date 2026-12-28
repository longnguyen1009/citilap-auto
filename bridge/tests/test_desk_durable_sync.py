"""Offline regression tests for durable mini PC Desk sync, authenticated media storage,
incremental cursor catch-up, idempotency/UNCERTAIN guards, and late-update convergence.
"""
from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.autosale import inbox_pro
from app.config import settings
from app.core.desk_media import MAX_DESK_FILE_UPLOAD_BYTES
from app.core.desk_sync import (
    DeskSyncEvent,
    apply_late_delivery_update,
    apply_late_read_watermark,
    get_latest_sync_cursor,
    merge_late_message_metadata,
)
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    Message,
    MessageContent,
    MessengerMode,
    OutboundDispatch,
    SyncState,
    Task,
    TaskStatus,
    utcnow,
)
from app.core.realtime_bus import reset_in_memory_bus_for_test
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _auth_headers(monkeypatch: pytest.MonkeyPatch, token: str = "desk-sync-test-token") -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", token)
    return {"Authorization": f"Bearer {token}"}


def _png_bytes(color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (12, 12), color=color).save(buf, "PNG")
    return buf.getvalue()


def _pdf_bytes(marker: bytes = b"citilap-quote") -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<<" + marker + b">>\nendobj\n%%EOF\n"


def _seed_meta_and_zalo(db: Session) -> dict[str, Conversation]:
    acc_meta = Account(
        id="acc_ds_meta",
        name="Meta Durable",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_zalo_v2 = Account(
        id="acc_ds_z2",
        name="Zalo v2",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_zalo_v1 = Account(
        id="acc_ds_z1",
        name="Zalo v1",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_tt = Account(
        id="acc_ds_tt",
        name="TikTok RO",
        channel_type=ChannelType.TIKTOK.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    db.add_all([acc_meta, acc_zalo_v2, acc_zalo_v1, acc_tt])
    db.flush()
    db.add_all([
        ExternalConnection(
            id="conn_ds_meta",
            connector_type="meta_page",
            label="Meta Durable",
            external_id="pg_ds_1",
            account_id=acc_meta.id,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_ds_z2",
            connector_type="zalo_ctdozlite",
            label="Zalo v2",
            external_id="880022",
            account_id=acc_zalo_v2.id,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps({"api_port": 17890, "api_version": "0.2.0-beta", "supports_v2_api": True}),
        ),
        ExternalConnection(
            id="conn_ds_z1",
            connector_type="zalo_ctdozlite",
            label="Zalo v1",
            external_id="880011",
            account_id=acc_zalo_v1.id,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps({"api_port": 17891, "api_version": "0.1.8", "supports_v2_api": False}),
        ),
        ExternalConnection(
            id="conn_ds_tt",
            connector_type="tiktok_business",
            label="TikTok",
            external_id="tt_ds_1",
            account_id=acc_tt.id,
            perm_level="readonly",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    c_meta = Conversation(
        id="conv_ds_meta",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_meta.id,
        external_thread_id="meta_msg:pg_ds_1:psid_ds_1",
        customer_name="Khach Meta DS",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    c_z2 = Conversation(
        id="conv_ds_z2",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_zalo_v2.id,
        external_thread_id="zalo:conn_ds_z2:550022",
        customer_name="Khach Zalo v2",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    c_z1 = Conversation(
        id="conv_ds_z1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_zalo_v1.id,
        external_thread_id="zalo:conn_ds_z1:550011",
        customer_name="Khach Zalo v1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    c_tt = Conversation(
        id="conv_ds_tt",
        channel_type=ChannelType.TIKTOK.value,
        account_id=acc_tt.id,
        external_thread_id="tiktok:tt_ds_1:user_1",
        customer_name="Khach TikTok",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
    )
    db.add_all([c_meta, c_z2, c_z1, c_tt])
    db.flush()
    db.add_all([
        ConversationContext(conversation_id=c_z2.id, provider="ctdozlite", peer_kind="PERSON", native_thread_id="550022"),
        ConversationContext(conversation_id=c_z1.id, provider="ctdozlite", peer_kind="PERSON", native_thread_id="550011"),
    ])
    db.commit()
    return {"meta": c_meta, "zalo_v2": c_z2, "zalo_v1": c_z1, "tiktok": c_tt}


def test_durable_media_storage_config_dir_upload_dedup_auth_and_traversal(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    media_root = (tmp_path / "minipc_media").resolve()
    monkeypatch.setattr(settings, "media_library_dir", str(media_root))
    client = _make_client(db_session)
    try:
        # 1. Fail-closed 503 when ADMIN_API_TOKEN is empty
        monkeypatch.setattr(settings, "admin_api_token", "")
        for method, path in (
            ("GET", "/api/desk/v1/sync"),
            ("GET", "/api/desk/v1/stream?once=true"),
            ("POST", "/api/desk/v1/media/upload-file?filename=a.pdf"),
            ("GET", "/api/desk/v1/media/med_abc/bytes"),
            ("GET", "/api/desk/v1/media/inbound/inb_0123456789abcdef.png"),
        ):
            resp = client.request(method, path)
            assert resp.status_code == 503, f"{method} {path} -> {resp.status_code}"

        # 2. Fail-closed 401 when token is configured but omitted
        headers = _auth_headers(monkeypatch)
        for method, path in (
            ("GET", "/api/desk/v1/sync"),
            ("GET", "/api/desk/v1/stream?once=true"),
            ("POST", "/api/desk/v1/media/upload-file?filename=a.pdf"),
            ("GET", "/api/desk/v1/media/med_abc/bytes"),
            ("GET", "/api/desk/v1/media/inbound/inb_0123456789abcdef.png"),
        ):
            resp = client.request(method, path)
            assert resp.status_code == 401, f"{method} {path} -> {resp.status_code}"

        # 3. Upload PNG via /media/upload and verify stored in configured media_library_dir
        png_raw = _png_bytes()
        r_img = client.post("/api/desk/v1/media/upload", headers=headers, content=png_raw)
        assert r_img.status_code == 200, r_img.text
        img_body = r_img.json()
        assert img_body["url"] == f"/api/media/files/{img_body['id']}"
        assert img_body["desk_url"] == f"/api/desk/v1/media/{img_body['id']}/bytes"
        assert img_body["kind"] == "IMAGE"
        img_row = db_session.get(MediaAsset, img_body["id"])
        assert img_row is not None
        assert (media_root / img_row.file_name).is_file()

        # 4. Upload PDF via /media/upload-file with content-addressed dedup
        pdf_raw = _pdf_bytes(b"dell-latitude-7420")
        pdf_sha = hashlib.sha256(pdf_raw).hexdigest()
        r_pdf1 = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "bao-gia.pdf", "title": "Báo giá 7420"},
            content=pdf_raw,
        )
        assert r_pdf1.status_code == 200, r_pdf1.text
        pdf1 = r_pdf1.json()
        assert pdf1["deduplicated"] is False
        assert pdf1["sha256"] == pdf_sha
        assert pdf1["kind"] == "FILE"
        assert pdf1["mime_type"] == "application/pdf"
        assert (media_root / pdf1["file_name"]).read_bytes() == pdf_raw

        r_pdf2 = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "bao-gia-copy.pdf"},
            content=pdf_raw,
        )
        assert r_pdf2.status_code == 200
        pdf2 = r_pdf2.json()
        assert pdf2["deduplicated"] is True
        assert pdf2["id"] == pdf1["id"]

        # 5. Authenticated byte fetch returns exact bytes + safe security headers
        r_fetch_unauth = client.get(pdf1["desk_url"])
        assert r_fetch_unauth.status_code == 401
        r_fetch_pdf = client.get(pdf1["desk_url"], headers=headers)
        assert r_fetch_pdf.status_code == 200
        assert r_fetch_pdf.content == pdf_raw
        assert r_fetch_pdf.headers["x-content-type-options"] == "nosniff"
        assert "private" in r_fetch_pdf.headers["cache-control"]
        assert r_fetch_pdf.headers["content-disposition"].startswith("attachment;")

        r_fetch_img = client.get(img_body["desk_url"], headers=headers)
        assert r_fetch_img.status_code == 200
        assert r_fetch_img.headers["x-content-type-options"] == "nosniff"
        assert r_fetch_img.headers["content-disposition"].startswith("inline;")

        # 6. Reject spoofed MIME, blocked extensions, empty body, and oversized payload
        r_spoof = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "fake.pdf"},
            content=b"<html><script>alert(1)</script></html>",
        )
        assert r_spoof.status_code == 422

        for bad_name, bad_body in (
            ("payload.exe", b"MZ\x90\x00"),
            ("xss.svg", b"<svg onload=alert(1)></svg>"),
            ("escape.txt", b"hello"),
        ):
            name_param = "../" + bad_name if bad_name == "escape.txt" else bad_name
            r_bad = client.post(
                "/api/desk/v1/media/upload-file",
                headers=headers,
                params={"filename": name_param},
                content=bad_body,
            )
            assert r_bad.status_code == 422, f"{name_param}: {r_bad.status_code}"

        r_empty = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "empty.pdf"},
            content=b"",
        )
        assert r_empty.status_code == 422

        r_big = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "huge.pdf"},
            content=b"%PDF-" + (b"0" * MAX_DESK_FILE_UPLOAD_BYTES),
        )
        assert r_big.status_code == 413

        # 7. Anti-path-traversal on both media byte endpoints
        for bad_id in ("..%2F..%2F.env", "a..b", "bad$id", "x" * 65):
            r_trav = client.get(f"/api/desk/v1/media/{bad_id}/bytes", headers=headers)
            assert r_trav.status_code in (400, 404), f"{bad_id}: {r_trav.status_code}"
        for bad_inb in ("..%2Fsecret.png", "not_valid.png", "inb_0123456789abcdef.exe"):
            r_trav_i = client.get(f"/api/desk/v1/media/inbound/{bad_inb}", headers=headers)
            assert r_trav_i.status_code == 404, f"{bad_inb}: {r_trav_i.status_code}"

        # 8. SSRF protection in inbound media caching + authenticated Desk inbound byte fetch
        for unsafe_url in (
            "http://example.com/a.png",
            "https://127.0.0.1/a.png",
            "https://192.168.1.10/a.png",
            "https://169.254.169.254/latest/meta-data/",
        ):
            cached_bad, err_bad = inbox_pro.cache_inbound_remote_image(unsafe_url)
            assert cached_bad is None and err_bad

        def _mock_transport(req: httpx.Request) -> httpx.Response:
            if req.url.host == "redir.example.com":
                return httpx.Response(302, headers={"location": "https://127.0.0.1/internal.png"})
            return httpx.Response(200, headers={"content-type": "image/png"}, content=png_raw)

        with httpx.Client(transport=httpx.MockTransport(_mock_transport), follow_redirects=False) as mock_cli:
            blocked_redir, redir_err = inbox_pro.cache_inbound_remote_image(
                "https://redir.example.com/start.png", client=mock_cli
            )
            assert blocked_redir is None and redir_err

            cached_ok, ok_err = inbox_pro.cache_inbound_remote_image(
                "https://cdn.example.com/laptop.png", client=mock_cli
            )
            assert cached_ok is not None and not ok_err
            fname = cached_ok.rsplit("/", 1)[-1]
            assert (media_root / "inbound_cache" / fname).is_file()
            assert client.get(f"/api/desk/v1/media/inbound/{fname}").status_code == 401
            r_inb_ok = client.get(f"/api/desk/v1/media/inbound/{fname}", headers=headers)
            assert r_inb_ok.status_code == 200
            assert r_inb_ok.content == png_raw
            assert r_inb_ok.headers["x-content-type-options"] == "nosniff"
    finally:
        app.dependency_overrides.clear()


def test_channel_capabilities_text_image_file_and_fail_closed_file_send(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "media_library_dir", str((tmp_path / "media").resolve()))
    convs = _seed_meta_and_zalo(db_session)
    headers = _auth_headers(monkeypatch)
    client = _make_client(db_session)
    try:
        # Verify capability flags exposed accurately per channel
        c_meta = client.get(f"/api/desk/v1/threads/{convs['meta'].id}/messages", headers=headers).json()["conversation"]
        c_z2 = client.get(f"/api/desk/v1/threads/{convs['zalo_v2'].id}/messages", headers=headers).json()["conversation"]
        c_z1 = client.get(f"/api/desk/v1/threads/{convs['zalo_v1'].id}/messages", headers=headers).json()["conversation"]
        c_tt = client.get(f"/api/desk/v1/threads/{convs['tiktok'].id}/messages", headers=headers).json()["conversation"]

        assert (c_meta["capabilities"]["send_text"], c_meta["capabilities"]["send_image"], c_meta["capabilities"]["send_file"]) == (True, True, False)
        assert (c_z2["capabilities"]["send_text"], c_z2["capabilities"]["send_image"], c_z2["capabilities"]["send_file"]) == (True, True, True)
        assert (c_z1["capabilities"]["send_text"], c_z1["capabilities"]["send_image"], c_z1["capabilities"]["send_file"]) == (True, False, False)
        assert (c_tt["capabilities"]["send_text"], c_tt["capabilities"]["send_image"], c_tt["capabilities"]["send_file"]) == (False, False, False)

        # Upload PDF file
        pdf = client.post(
            "/api/desk/v1/media/upload-file",
            headers=headers,
            params={"filename": "spec-sheet.pdf", "title": "Spec Sheet"},
            content=_pdf_bytes(b"spec-sheet"),
        ).json()

        # Sending file on Meta Fanpage MUST fail closed (0 tasks created)
        r_meta_file = client.post(
            f"/api/desk/v1/threads/{convs['meta'].id}/send",
            headers=headers,
            json={"text": "Gui PDF", "media_asset_ids": [pdf["id"]], "client_request_id": "meta_pdf_1"},
        )
        assert r_meta_file.status_code == 403
        assert db_session.query(Task).count() == 0

        # Sending file on Zalo ctdozlite v1 MUST fail closed (existing route returns 422 before capability check)
        r_z1_file = client.post(
            f"/api/desk/v1/threads/{convs['zalo_v1'].id}/send",
            headers=headers,
            json={"text": "Gui PDF", "media_asset_ids": [pdf["id"]], "client_request_id": "z1_pdf_1"},
        )
        assert r_z1_file.status_code in (403, 422)
        assert db_session.query(Task).count() == 0

        # Sending file on Zalo ctdozlite v2 succeeds and persists structured FILE metadata
        r_z2_file = client.post(
            f"/api/desk/v1/threads/{convs['zalo_v2'].id}/send",
            headers=headers,
            json={"text": "Em gui bao gia PDF", "media_asset_ids": [pdf["id"]], "client_request_id": "z2_pdf_1"},
        )
        assert r_z2_file.status_code == 200, r_z2_file.text
        assert r_z2_file.json()["delivery_status"] == "queued"
        queued = db_session.get(Task, r_z2_file.json()["created_task_id"])
        assert queued
        body = json.loads(queued.payload_json)
        assert body["desk_media_ids"] == [pdf["id"]]
        assert body["desk_caption"] == "Em gui bao gia PDF"

        detail = client.get(f"/api/desk/v1/threads/{convs['zalo_v2'].id}/messages", headers=headers).json()
        msg_row = detail["messages"][-1]
        assert msg_row["content_kind"] == "FILE"
        assert msg_row["attachments"][0]["asset_id"] == pdf["id"]
        assert msg_row["attachments"][0]["mime_type"] == "application/pdf"
        assert msg_row["attachments"][0]["desk_url"] == pdf["desk_url"]
    finally:
        app.dependency_overrides.clear()


def test_durable_cursor_catchup_across_bus_reset_and_cursor_gap_resync(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    convs = _seed_meta_and_zalo(db_session)
    conv_id = convs["meta"].id
    headers = _auth_headers(monkeypatch)
    client = _make_client(db_session)
    try:
        start_cursor = get_latest_sync_cursor(db_session)

        r_send = client.post(
            f"/api/desk/v1/threads/{conv_id}/send",
            headers=headers,
            json={"text": "Tin 1", "client_request_id": "cur_send_1"},
        )
        assert r_send.status_code == 200
        task_id = r_send.json()["created_task_id"]

        r_tag = client.post(
            f"/api/desk/v1/threads/{conv_id}/tags",
            headers=headers,
            json={"action": "add", "tag_key": "hen-qua-shop"},
        )
        assert r_tag.status_code == 200
        mid_cursor = r_tag.json()["sync_cursor"]
        assert mid_cursor > start_cursor

        # Simulate full Bridge restart (in-memory realtime_bus wiped)
        reset_in_memory_bus_for_test()

        r_note = client.post(
            f"/api/desk/v1/threads/{conv_id}/notes",
            headers=headers,
            json={"note_text": "Sau restart van noi cursor", "author": "Sale A"},
        )
        assert r_note.status_code == 200
        after_restart_cursor = r_note.json()["sync_cursor"]
        assert after_restart_cursor > mid_cursor

        # Incremental catch-up via /api/desk/v1/sync, /api/desk/v1/events, and /api/desk/sync
        for path in ("/api/desk/v1/sync", "/api/desk/v1/events", "/api/desk/sync", "/api/desk/events"):
            res = client.get(path, headers=headers, params={"after_cursor": start_cursor})
            assert res.status_code == 200, path
            body = res.json()
            assert body["resync_required"] is False
            cursors = [e["cursor"] for e in body["events"]]
            assert cursors == sorted(cursors) and cursors[-1] == after_restart_cursor
            event_types = [e["event_type"] for e in body["events"]]
            assert "message.created" in event_types
            assert "delivery.updated" in event_types
            assert "thread.updated" in event_types

        # SSE catch-up via after_cursor & Last-Event-ID
        r_sse_q = client.get(
            "/api/desk/v1/stream",
            headers=headers,
            params={"once": "true", "after_cursor": mid_cursor},
        )
        assert r_sse_q.status_code == 200
        assert f"id: {after_restart_cursor}" in r_sse_q.text
        assert '"type": "connected"' in r_sse_q.text
        assert '"type": "sync_event"' in r_sse_q.text
        assert "desk_note" in r_sse_q.text

        r_sse_h = client.get(
            "/api/desk/stream",
            headers={**headers, "Last-Event-ID": str(mid_cursor)},
            params={"once": "true"},
        )
        assert r_sse_h.status_code == 200
        assert '"type": "sync_event"' in r_sse_h.text
        assert task_id is not None

        # Retention pruning -> stale cursor triggers clean resync_required on both REST and SSE
        monkeypatch.setattr(settings, "desk_sync_event_retention", 10)
        for idx in range(15):
            r_t = client.post(
                f"/api/desk/v1/threads/{conv_id}/notes",
                headers=headers,
                json={"note_text": f"Note {idx}", "author": "Sale"},
            )
            assert r_t.status_code == 200

        stale_sync = client.get("/api/desk/v1/sync", headers=headers, params={"after_cursor": 1}).json()
        assert stale_sync["resync_required"] is True
        assert stale_sync["resync_reason"] == "CURSOR_PRUNED_BEHIND_RETENTION"
        assert stale_sync["events"] == []

        stale_sse = client.get(
            "/api/desk/v1/stream",
            headers={**headers, "Last-Event-ID": "1"},
            params={"once": "true"},
        )
        assert '"type": "resync"' in stale_sse.text
        assert '"resync_required": true' in stale_sse.text
        assert "CURSOR_PRUNED_BEHIND_RETENTION" in stale_sse.text

        # Ahead cursor triggers resync_required
        ahead_sync = client.get("/api/desk/v1/sync", headers=headers, params={"after_cursor": 999999}).json()
        assert ahead_sync["resync_required"] is True
        assert ahead_sync["resync_reason"] == "CURSOR_AHEAD_OF_SERVER"

        # Bootstrap exposes durable cursor metadata (read-only)
        boot = client.get("/api/desk/v1/bootstrap", headers=headers).json()
        assert boot["latest_cursor"] == stale_sync["latest_cursor"]
        assert boot["pruned_through_cursor"] > 0
        assert boot["sync_retention_limit"] == 10
        assert "upload_file" in boot["media_endpoints"]
    finally:
        app.dependency_overrides.clear()


def test_outbound_idempotency_digest_mismatch_uncertain_and_safety_guards(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    convs = _seed_meta_and_zalo(db_session)
    conv = convs["meta"]
    headers = _auth_headers(monkeypatch)
    client = _make_client(db_session)
    try:
        payload = {"text": "Chao anh em tu van ThinkPad", "client_request_id": "idem_ds_01"}
        r1 = client.post(f"/api/desk/v1/threads/{conv.id}/send", headers=headers, json=payload)
        assert r1.status_code == 200
        t1_id = r1.json()["created_task_id"]
        assert r1.json()["client_request_id"] == "idem_ds_01"

        # Duplicate replay -> same task, zero duplicate messages
        r2 = client.post(f"/api/desk/v1/threads/{conv.id}/send", headers=headers, json=payload)
        assert r2.status_code == 200
        assert r2.json()["action"] == "IDEMPOTENT_REPLAY"
        assert r2.json()["created_task_id"] == t1_id
        assert db_session.query(Task).count() == 1
        assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 1

        # Conflicting digest -> HTTP 409
        r_diff = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Noi dung khac", "client_request_id": "idem_ds_01"},
        )
        assert r_diff.status_code == 409

        # Transition task to UNCERTAIN via real engine lease/authorize/complete
        lock = acquire_account_lock(db_session, conv.account_id, "wrk_ds", ttl_seconds=60)
        assert lock is not None
        leased = lease_next_task(db_session, conv.account_id, "wrk_ds", lease_seconds=60)
        assert leased is not None and leased.task_id == t1_id
        ok_auth, auth_reason = authorize_dispatch(
            db_session,
            task_id=t1_id,
            worker_id="wrk_ds",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock.lock_generation,
        )
        assert ok_auth is True, auth_reason
        complete_task_dispatch(
            db_session,
            task_id=t1_id,
            outcome=TaskStatus.UNCERTAIN,
            error_message="Simulated network timeout",
            worker_id="wrk_ds",
            task_lease_generation=leased.lease_generation,
            account_lock_generation=lock.lock_generation,
        )

        # UNCERTAIN replay returns uncertain (never retries) and new send is blocked 409
        r_rep_unc = client.post(f"/api/desk/v1/threads/{conv.id}/send", headers=headers, json=payload)
        assert r_rep_unc.status_code == 200
        assert r_rep_unc.json()["delivery_status"] == "uncertain"
        r_new_unc = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Thu gui lai", "client_request_id": "idem_ds_02"},
        )
        assert r_new_unc.status_code == 409
        det_unc = client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=headers).json()["conversation"]
        assert det_unc["capabilities"]["send_text"] is False
        assert det_unc["capabilities"]["send_image"] is False
        assert det_unc["capabilities"]["send_file"] is False

        # Resolve task cleanly to test STOP_ALL / stop_flag / PAUSED / HUMAN_ACTIVE guards
        t_row = db_session.get(Task, t1_id)
        assert t_row is not None
        t_row.status = TaskStatus.FAILED.value
        disp = db_session.query(OutboundDispatch).filter_by(task_id=t1_id).one()
        disp.delivery_status = "failed"
        db_session.commit()

        set_stop_all(db_session, True, actor="test")
        assert client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Blocked by STOP_ALL", "client_request_id": "idem_ds_stop"},
        ).status_code == 423
        set_stop_all(db_session, False, actor="test")

        acc = db_session.get(Account, conv.account_id)
        assert acc is not None
        acc.stop_flag = True
        db_session.commit()
        assert client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Blocked by stop_flag", "client_request_id": "idem_ds_accstop"},
        ).status_code == 403

        acc.stop_flag = False
        acc.status = AccountStatus.PAUSED.value
        db_session.commit()
        assert client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Blocked by PAUSED", "client_request_id": "idem_ds_paused"},
        ).status_code == 403

        acc.status = AccountStatus.ACTIVE.value
        db_session.commit()
        # HUMAN_ACTIVE conversation blocks approve_draft
        assert client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=headers,
            json={"text": "Draft", "approve_draft": True, "client_request_id": "idem_ds_draft"},
        ).status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_late_updates_converge_deterministically_without_duplicates_or_regression(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    convs = _seed_meta_and_zalo(db_session)
    c_meta = convs["meta"]
    c_z2 = convs["zalo_v2"]
    headers = _auth_headers(monkeypatch)
    client = _make_client(db_session)
    try:
        # 1. Out-of-order delivery status convergence
        r_send = client.post(
            f"/api/desk/v1/threads/{c_meta.id}/send",
            headers=headers,
            json={"text": "Test delivery", "client_request_id": "late_dlv_1"},
        )
        tid = r_send.json()["created_task_id"]
        assert apply_late_delivery_update(db_session, task_id=tid, delivery_status="sending", commit=True)["updated"] is True
        # Missing receipt rejected for sent
        assert apply_late_delivery_update(db_session, task_id=tid, delivery_status="sent", external_msg_id="", commit=True)["ok"] is False
        assert apply_late_delivery_update(db_session, task_id=tid, delivery_status="sent", external_msg_id="mid_ok_99", commit=True)["updated"] is True
        # Duplicate sent is idempotent no-op
        dup_sent = apply_late_delivery_update(db_session, task_id=tid, delivery_status="sent", external_msg_id="mid_ok_99", commit=True)
        assert dup_sent["ok"] is True and dup_sent["updated"] is False
        # Conflicting receipt rejected
        assert apply_late_delivery_update(db_session, task_id=tid, delivery_status="sent", external_msg_id="mid_other", commit=True)["ok"] is False
        # Late regressions ignored
        for stale_st in ("queued", "sending", "uncertain", "failed", "cancelled"):
            res_stale = apply_late_delivery_update(db_session, task_id=tid, delivery_status=stale_st, commit=True)
            assert res_stale["ok"] is True and res_stale["updated"] is False
        disp = db_session.query(OutboundDispatch).filter_by(task_id=tid).one()
        assert disp.delivery_status == "sent" and disp.external_msg_id == "mid_ok_99"

        # 2. Late attachment & call metadata convergence on Zalo push without duplicating Message
        t0_ms = int(datetime(2026, 12, 20, 10, 0, tzinfo=UTC).timestamp() * 1000)
        push_base = {
            "uin": "880022",
            "messages": [
                {
                    "threadId": "550022",
                    "threadName": "Khach Zalo v2",
                    "threadType": 0,
                    "msgId": "z_enrich_100",
                    "isSelf": False,
                    "ts": t0_ms,
                    "senderId": "550022",
                    "senderName": "Khach Zalo v2",
                    "msgType": "webchat",
                    "text": "Cuoc goi va anh",
                }
            ],
        }
        assert client.post("/api/desk/v1/zalo/events", headers=headers, json=push_base).json()["imported_messages"] == 1

        push_late = {
            "uin": "880022",
            "messages": [
                {
                    "threadId": "550022",
                    "threadName": "Khach Zalo v2",
                    "threadType": 0,
                    "msgId": "z_enrich_100",
                    "isSelf": False,
                    "ts": t0_ms,
                    "senderId": "550022",
                    "senderName": "Khach Zalo v2",
                    "msgType": "chat.call",
                    "attachments": [
                        {"remote_id": "att_1", "kind": "IMAGE", "url": "https://photo.zdn.vn/late.jpg", "title": "Mat may"}
                    ],
                    "callMetadata": {"status": "completed", "duration_seconds": 120, "direction": "inbound"},
                    "text": "",
                }
            ],
        }
        r_late = client.post("/api/desk/v1/zalo/events", headers=headers, json=push_late).json()
        assert r_late["imported_messages"] == 0
        assert r_late["enriched_messages"] == 1
        assert db_session.query(Message).filter_by(conversation_id=c_z2.id, external_msg_id="z_enrich_100").count() == 1

        msg_row = db_session.query(Message).filter_by(conversation_id=c_z2.id, external_msg_id="z_enrich_100").one()
        # Late stale regression (ringing, 0s, empty caption) must NOT regress completed/120s or wipe attachment
        reg_res = merge_late_message_metadata(
            db_session,
            message=msg_row,
            content_kind="TEXT",
            call_metadata={"status": "ringing", "duration_seconds": 0},
            caption_text="",
            commit=True,
        )
        assert reg_res["updated"] is False
        # Re-pushing identical enrichment is a no-op
        r_noop = client.post("/api/desk/v1/zalo/events", headers=headers, json=push_late).json()
        assert r_noop["imported_messages"] == 0 and r_noop["enriched_messages"] == 0

        detail_z = client.get(f"/api/desk/v1/threads/{c_z2.id}/messages", headers=headers).json()
        m_out = detail_z["messages"][-1]
        assert m_out["content_kind"] == "CALL"
        assert m_out["call_metadata"]["status"] == "completed"
        assert m_out["call_metadata"]["duration_seconds"] == 120
        assert m_out["attachments"][0]["url"] == "https://photo.zdn.vn/late.jpg"
        assert m_out["caption_text"] == "Cuoc goi va anh"
        assert db_session.query(MessageContent).filter_by(message_id=msg_row.id).count() == 1

        # 3. Read/unread watermark multi-client sync & late watermark convergence
        r_unread = client.post(f"/api/desk/v1/threads/{c_z2.id}/unread", headers=headers)
        assert r_unread.status_code == 200 and r_unread.json()["is_unread"] is True
        cur_unread = r_unread.json()["sync_cursor"]

        # Late read watermark older than manual unread must NOT clear unread
        old_ts = utcnow() - timedelta(minutes=10)
        stale_wm = apply_late_read_watermark(db_session, conversation_id=c_z2.id, read_at=old_ts, commit=True)
        assert stale_wm["ok"] is True and stale_wm["updated"] is False
        assert db_session.get(ConversationInboxState, c_z2.id).is_unread is True

        # Newer read watermark advances cleanly and emits read_watermark.updated event
        fresh_wm = apply_late_read_watermark(
            db_session,
            conversation_id=c_z2.id,
            read_at=utcnow() + timedelta(seconds=1),
            last_seen_message_id=msg_row.id,
            commit=True,
        )
        assert fresh_wm["ok"] is True and fresh_wm["updated"] is True
        assert db_session.get(ConversationInboxState, c_z2.id).is_unread is False

        # Repeating older watermark after newer read is ignored
        older_again = apply_late_read_watermark(db_session, conversation_id=c_z2.id, read_at=old_ts, commit=True)
        assert older_again["ok"] is True and older_again["updated"] is False

        # Both unread and read watermark updates are persisted in durable sync event log
        wm_events = client.get(
            "/api/desk/v1/sync",
            headers=headers,
            params={"after_cursor": cur_unread - 1, "event_types": "read_watermark.updated"},
        ).json()["events"]
        assert len(wm_events) >= 2
        assert wm_events[-1]["data"]["is_unread"] is False
        assert db_session.query(DeskSyncEvent).count() >= len(wm_events)
    finally:
        app.dependency_overrides.clear()
