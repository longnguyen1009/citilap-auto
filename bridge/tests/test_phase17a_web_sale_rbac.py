"""Phase 17A offline tests: Web Sale session cookie, RBAC matrix, media/SSE scoping, CSRF, and revocation."""
from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SALE_SESSION_COOKIE_NAME, SESSION_COOKIE_NAME
from app.api.routes_ops import inbox_sse_stream_endpoint
from app.autosale.inbox_pro import get_inbound_media_cache_dir
from app.autosale.sales_tools import SalesOrderDraft
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    build_principal_from_user,
    create_desk_user,
    get_ai_cancel_token,
    get_conversation_presence,
    reset_presence_for_test,
    revoke_desk_session,
    update_desk_user_policy,
)
from app.core.desk_media import save_durable_media_blob
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ConversationInternalNote,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.core.realtime_bus import publish_inbox_event
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _tiny_png_bytes(color: tuple[int, int, int] = (12, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _login_web(client: TestClient, username: str, password: str, *, next_url: str = "/") -> Any:
    return client.post(
        "/login",
        data={"username": username, "password": password, "next": next_url},
        follow_redirects=False,
    )


def _seed_two_sales_and_two_accounts(db_session: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db_session)
    now = utcnow()
    acc_a = Account(
        id="acc_zalo_17a_1",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_b = Account(
        id="acc_zalo_17a_2",
        name="Zalo Shop B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn_a = ExternalConnection(
        id="conn_17a_a",
        connector_type="zalo_ctdozlite",
        label="Shop A",
        account_id=acc_a.id,
        external_id="170001",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
    )
    conn_b = ExternalConnection(
        id="conn_17a_b",
        connector_type="zalo_ctdozlite",
        label="Shop B",
        account_id=acc_b.id,
        external_id="170002",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
    )
    conv_a = Conversation(
        id="conv_17a_a",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="zalo:conn_17a_a:170011",
        customer_name="Khach A 0912345678",
        order_code="ORD-0912345678",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    conv_b = Conversation(
        id="conv_17a_b",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_thread_id="zalo:conn_17a_b:170022",
        customer_name="Khach B 0987654321",
        order_code="ORD-0987654321",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    db_session.add_all([acc_a, acc_b, conn_a, conn_b, conv_a, conv_b])
    db_session.flush()

    asset_a, _ka, _da = save_durable_media_blob(
        db_session,
        raw_bytes=_tiny_png_bytes((20, 180, 90)),
        original_filename="shop_a.png",
        content_type="image/png",
        title="Anh Shop A",
    )
    asset_b, _kb, _db = save_durable_media_blob(
        db_session,
        raw_bytes=_tiny_png_bytes((220, 60, 40)),
        original_filename="shop_b.png",
        content_type="image/png",
        title="Anh Shop B",
    )

    inb_dir = get_inbound_media_cache_dir()
    inb_dir.mkdir(parents=True, exist_ok=True)
    inb_b_name = "inb_0123456789abcdef.png"
    inb_b_path = Path(inb_dir) / inb_b_name
    inb_b_path.write_bytes(_tiny_png_bytes((200, 10, 10)))

    msg_a = Message(
        id="msg_17a_a",
        conversation_id=conv_a.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_msg_id="1700001",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="SDT em la 0912345678 nhe shop",
        created_at=now,
    )
    msg_b = Message(
        id="msg_17a_b",
        conversation_id=conv_b.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_msg_id="1700002",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="SDT B 0987654321 gui anh",
        created_at=now,
    )
    db_session.add_all([msg_a, msg_b])
    db_session.flush()

    db_session.add_all(
        [
            MessageContent(
                message_id=msg_a.id,
                content_kind="IMAGE",
                media_urls_json=json.dumps([f"/api/media/files/{asset_a.id}"]),
                caption_text="SDT em la 0912345678",
                sender_name="Khach A 0912345678",
                metadata_json=json.dumps({"attachments": [{
                    "asset_id": asset_a.id, "kind": "IMAGE",
                    "file_name": f"copy-{asset_b.id}-{inb_b_name}.png",
                }]}),
            ),
            MessageContent(
                message_id=msg_b.id,
                content_kind="IMAGE",
                media_urls_json=json.dumps([f"/api/media/files/{asset_b.id}", f"/api/media/inbound/{inb_b_name}"]),
                caption_text="SDT B 0987654321",
                sender_name="Khach B 0987654321",
                metadata_json=json.dumps({"attachments": [{"asset_id": asset_b.id, "kind": "IMAGE"}]}),
            ),
            ConversationInboxState(
                conversation_id=conv_a.id,
                is_unread=True,
                unread_count=1,
                ai_draft_text="Nhap A co sdt 0912345678",
            ),
            ConversationInboxState(
                conversation_id=conv_b.id,
                is_unread=True,
                unread_count=1,
                ai_draft_text="Nhap bi mat B 0987654321",
            ),
        ]
    )
    db_session.commit()

    user_a, sess_a, tok_a = create_desk_user(
        db_session,
        username="sale_17a_a",
        display_name="Sale An",
        role="SALE",
        allowed_account_ids=[acc_a.id],
    )
    update_desk_user_policy(
        db_session,
        user_a.id,
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": False,
            "assign": True,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )

    user_b, sess_b, tok_b = create_desk_user(
        db_session,
        username="sale_17a_b",
        display_name="Sale Binh",
        role="SALE",
        allowed_account_ids=[acc_b.id],
    )
    update_desk_user_policy(
        db_session,
        user_b.id,
        allowed_account_ids=[acc_b.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": True,
            "read_attachments": True,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )

    return {
        "acc_a": acc_a.id,
        "acc_b": acc_b.id,
        "conv_a": conv_a.id,
        "conv_b": conv_b.id,
        "asset_a": asset_a.id,
        "asset_b": asset_b.id,
        "inb_b_name": inb_b_name,
        "inb_b_path": inb_b_path,
        "user_a": user_a,
        "sess_a": sess_a,
        "tok_a": tok_a,
        "user_b": user_b,
        "sess_b": sess_b,
        "tok_b": tok_b,
    }


def _extract_csrf(client: TestClient) -> str:
    return client.cookies.get(CSRF_COOKIE_NAME) or ""


def test_p34_two_sales_share_authorized_original_and_thumb_until_revoked(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_api_token", "offline-master")
    monkeypatch.setattr(settings, "media_library_dir", str(tmp_path / "media"))
    data = _seed_two_sales_and_two_accounts(db_session)
    client = _make_client(db_session)
    a, b = ({"Authorization": f"Bearer {data[k]}"} for k in ("tok_a", "tok_b"))
    asset = data["asset_b"]
    paths = [
        f"/api/desk/v1/media/{asset}/bytes",
        f"/api/desk/v1/media/{asset}/bytes?variant=thumb",
        f"/api/media/files/{asset}",
    ]
    try:
        grants = {"view": True, "send": True, "read_attachments": True}
        update_desk_user_policy(db_session, data["user_a"].id, permissions=grants)
        for path in paths:
            assert client.get(path, headers=a).status_code == 403
        upload = client.post(
            "/api/desk/v1/media/upload-file?filename=duplicate.png",
            headers={**a, "Content-Type": "image/png"}, content=_tiny_png_bytes((220, 60, 40)),
        )
        assert upload.status_code == 403
        assert asset not in upload.text
        update_desk_user_policy(db_session, data["user_a"].id, allowed_account_ids=[data["acc_b"]])
        original = client.get(paths[0], headers=a)
        etag = original.headers["etag"]
        first = client.get(paths[0], headers={**a, "Range": "bytes=0-15"})
        assert first.status_code == 206
        assert first.headers["content-range"] == f"bytes 0-15/{len(original.content)}"
        resume = {"Range": "bytes=16-", "If-Range": etag}
        second = client.get(paths[0], headers={**a, **resume})
        assert second.status_code == 206 and first.content + second.content == original.content
        stale = client.get(paths[0], headers={**a, **resume, "If-Range": '"other"'})
        assert stale.status_code == 200 and stale.content == original.content
        assert client.get(paths[0], headers={**a, "Range": "bytes=9999999-"}).status_code == 416
        for path in paths:
            left, right = (client.get(path, headers=h) for h in (a, b))
            assert left.status_code == right.status_code == 200
            assert left.content == right.content
            assert "no-store" in left.headers["cache-control"]
        update_desk_user_policy(db_session, data["user_a"].id, permissions={"view": True})
        assert client.get(paths[0], headers={**a, **resume}).status_code == 403
        assert client.get(paths[0], headers={**b, **resume}).status_code == 206
        for path in paths:
            assert client.get(path, headers=a).status_code == 403
            assert client.get(path, headers=b).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_p35_same_snapshot_desk_and_web_reply_and_claim(db_session, monkeypatch):
    from app.core.models import AuditLog, Task

    monkeypatch.setattr(settings, "admin_api_token", "p35-offline")
    seeded = _seed_two_sales_and_two_accounts(db_session)
    update_desk_user_policy(
        db_session, seeded["user_b"].id, allowed_account_ids=[seeded["acc_a"]],
        permissions={"view": True, "send": True, "assign": True},
    )
    cid = seeded["conv_a"]
    path = f"/api/desk/v1/threads/{cid}"
    desk = _make_client(db_session)
    web = _make_client(db_session)
    a, b = ({"Authorization": f"Bearer {seeded[key]}"} for key in ("tok_a", "tok_b"))
    try:
        assert _login_web(web, "sale_17a_b", seeded["tok_b"]).status_code == 303
        csrf = _extract_csrf(web)
        first = {"text": "offline", "client_request_id": "p35_a", "expected_context_version": 1,
                 "expected_handoff_version": 1}
        reply = desk.post(path + "/send", headers=a, json=first)
        assert reply.status_code == 200, reply.text
        assert desk.post(path + "/send", headers=a, json=first).status_code == 200
        conv = db_session.get(Conversation, cid, populate_existing=True)
        assert conv.context_version == 2
        hv = conv.handoff_version
        stale = {**first, "client_request_id": "p35_b", "expected_handoff_version": hv}
        assert desk.post(path + "/send", headers=b, json=stale).status_code == 409
        for cv, handoff in [(1, hv), (2, hv - 1)]:
            result = web.post(f"/api/chat/{cid}/human-reply", data={
                "csrf_token": csrf, "reply_text": "stale", "expected_context_version": cv,
                "expected_handoff_version": handoff,
            }, headers={"Accept": "application/json"})
            assert result.status_code == 409, result.text
        assert db_session.query(Task).filter_by(conversation_id=cid).count() == 1
        assert desk.post(path + "/presence", headers=b, json={"state": "typing"}).status_code == 200
        claim = {"expected_handoff_version": hv}
        before = get_ai_cancel_token(cid)
        assert desk.post(path + "/claim", headers=a, json=claim).status_code == 200
        committed = get_ai_cancel_token(cid)
        assert committed > before
        assert desk.post(path + "/claim", headers=b, json=claim).status_code == 409
        assert get_ai_cancel_token(cid) == committed
        log = db_session.query(AuditLog).filter_by(action="desk_conversation_claim").one()
        assert log.actor == seeded["user_a"].id
        assert db_session.get(ConversationAssignment, cid).assigned_user_id == log.actor
        assert desk.post(path + "/send", headers=b, json={
            **stale, "expected_context_version": 2, "expected_handoff_version": hv + 1,
        }).status_code == 409
    finally:
        app.dependency_overrides.clear()
        seeded["inb_b_path"].unlink(missing_ok=True)
        reset_presence_for_test()


def test_p35_simultaneous_sale_replies_and_claims_on_separate_connections(db_session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from sqlalchemy.orm import sessionmaker

    from app.api.routes_desk import (
        DeskClaimRequest,
        DeskSendRequest,
        desk_claim_thread_endpoint,
        desk_send_message_endpoint,
    )
    from app.core.desk_collab import DeskUserPolicy
    from app.core.models import AuditLog, Task

    assert settings.offline_test_mode
    seeded = _seed_two_sales_and_two_accounts(db_session)
    cid = seeded["conv_a"]
    update_desk_user_policy(
        db_session, seeded["user_b"].id, allowed_account_ids=[seeded["acc_a"]],
        permissions={"view": True, "send": True, "assign": True},
    )
    principals = [
        build_principal_from_user(user, db_session.get(DeskUserPolicy, user.id), auth_kind="token")
        for user in (seeded["user_a"], seeded["user_b"])
    ]
    sessions = sessionmaker(db_session.get_bind(), expire_on_commit=False, autoflush=False)
    db_session.commit()

    def race(action):
        barrier = Barrier(2, timeout=10)

        def attempt(who):
            with sessions() as db:
                conv = db.get(Conversation, cid)
                cv, hv = conv.context_version, conv.handoff_version
                barrier.wait()
                try:
                    if action == "send":
                        desk_send_message_endpoint(cid, DeskSendRequest(
                            text="fixture", client_request_id=f"p35_{who.username}",
                            expected_handoff_version=hv, expected_context_version=cv,
                        ), who, db)
                    else:
                        desk_claim_thread_endpoint(cid, DeskClaimRequest(expected_handoff_version=hv), who, db)
                except HTTPException as exc:
                    return exc.status_code
                return 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(attempt, principals))
            assert sorted(statuses) == [200, 409]
            return principals[statuses.index(200)].user_id

    try:
        race("send")
        winner = race("claim")
        db_session.expire_all()
        assert db_session.query(Task).filter_by(conversation_id=cid).count() == 1
        assert db_session.get(ConversationAssignment, cid).assigned_user_id == winner
        assert db_session.get(Conversation, cid).handoff_state == "HUMAN_ACTIVE"
        claim = db_session.query(AuditLog).filter_by(action="desk_conversation_claim").one()
        assert claim.actor == winner and json.loads(claim.details_json)["conversation_id"] == cid
        assert db_session.get(Conversation, cid).handoff_version == 3
    finally:
        seeded["inb_b_path"].unlink(missing_ok=True)


def test_p35_presence_two_tabs_expire_independently():
    from app.core.desk_collab import set_conversation_presence

    def ping(tab, state, now):
        return set_conversation_presence(
            "p35", user_id="sale", display_name="Sale", state=state, client_id=tab, now_mono=now,
        )

    ping("a", "typing", 0)
    assert ping("b", "viewing", 1)[0]["state"] == "typing"
    assert ping("b", "idle", 2)[0]["state"] == "typing"
    assert get_conversation_presence("p35", now_mono=5)[0]["state"] == "viewing"
    assert get_conversation_presence("p35", now_mono=45) == []


def test_p33_shared_source_personal_read_and_stale_ack(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "p33-test-master")
    seeded = _seed_two_sales_and_two_accounts(db_session)
    update_desk_user_policy(db_session, seeded["user_b"].id, allowed_account_ids=[seeded["acc_a"]])
    cid = seeded["conv_a"]
    a, b = ({"Authorization": f"Bearer {seeded[key]}"} for key in ("tok_a", "tok_b"))
    desk = _make_client(db_session)
    web = _make_client(db_session)
    path = f"/api/desk/v1/threads/{cid}"

    def detail(headers):
        return desk.get(path + "/messages?mark_read=true", headers=headers).json()["conversation"]

    def ack(row):
        return {
            "expected_context_version": row["context_version"],
            "last_seen_message_id": row["last_message_id"],
            "expected_unread_version": row["unread_version"],
        }

    try:
        assert _login_web(web, "sale_17a_a", seeded["tok_a"]).status_code == 303
        row = detail(a)
        assert row["is_unread"] and detail(b)["is_unread"]
        first = desk.post(path + "/read", headers=a, json=ack(row))
        assert first.status_code == 200, first.text
        assert first.json()["provider_read_synced"] is False
        assert not web.get("/api/inbox/live").json()["conversations"][0]["is_unread"]
        assert detail(b)["is_unread"]
        assert not desk.get("/api/desk/v1/threads?unread_only=true", headers=a).json()["threads"]
        assert desk.get("/api/desk/v1/threads?bucket=unread", headers=b).json()["threads"]
        assert web.post(f"/api/chat/{cid}/mark-unread", data={"csrf_token": _extract_csrf(web)}).is_success
        assert desk.post(path + "/read", headers=a, json=ack(row)).status_code == 409
        manual = detail(a)
        assert manual["marked_unread_manually"] and not detail(b)["marked_unread_manually"]
        events = desk.get("/api/desk/v1/sync?after_cursor=0", headers=b).json()["events"]
        assert all(ev["source"] != "staff_read" for ev in events)
        assert db_session.get(ConversationInboxState, cid).is_unread
        db_session.add(Message(
            id="p33_late", conversation_id=cid, external_msg_id="p33_late",
            account_id=seeded["acc_a"], channel_type="ZALO", content_text="new",
            sender_origin=SenderOrigin.CUSTOMER.value, created_at=utcnow(),
        ))
        db_session.commit()
        assert desk.post(path + "/read", headers=a, json=ack(manual)).status_code == 409
        assert detail(a)["is_unread"]
        from app.core.desk_sync import get_latest_sync_cursor, merge_late_message_metadata

        checkpoint = get_latest_sync_cursor(db_session)
        msg = db_session.get(Message, "p33_late")
        edit = merge_late_message_metadata(
            db_session, message=msg, edited_text="updated after reconnect",
            p1_metadata={"is_edited": True, "edited_at_ms": 1800000000000}, commit=True,
        )
        assert edit["updated"]
        pages = []
        for headers in (a, b):
            delta = desk.get(f"/api/desk/v1/sync?after_cursor={checkpoint}", headers=headers).json()
            assert [(e["event_type"], e["entity_id"]) for e in delta["events"]] == [
                ("message.updated", "p33_late"),
            ]
            pages.append(desk.get(path + "/messages", headers=headers).json()["messages"])
        pages.append(web.get(f"/api/chat/{cid}/messages").json()["messages"])
        for messages in pages:
            assert [m["id"] for m in messages] == ["msg_17a_a", "p33_late"]
            assert "updated after reconnect" in json.dumps(messages[-1])
    finally:
        app.dependency_overrides.clear()


def test_phase17a_login_logout_and_admin_isolation(db_session: Session, monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "master-secret-17a")
    reset_presence_for_test()
    seeded = _seed_two_sales_and_two_accounts(db_session)
    client = _make_client(db_session)
    try:
        # Sale A logs in with username + ctk_ token, even requesting next=/settings -> forced to /inbox
        resp_login = _login_web(client, "sale_17a_a", seeded["tok_a"], next_url="/settings")
        assert resp_login.status_code == 303
        assert resp_login.headers["location"] == "/inbox"
        assert SALE_SESSION_COOKIE_NAME in resp_login.cookies
        assert SESSION_COOKIE_NAME not in resp_login.cookies
        csrf = _extract_csrf(client)
        assert csrf

        # Browser navigation to admin pages redirects safely to /inbox
        for path in ("/", "/settings", "/accounts", "/system"):
            r_html = client.get(path, headers={"Accept": "text/html"}, follow_redirects=False)
            assert r_html.status_code == 303, f"expected redirect on {path}, got {r_html.status_code}"
            assert r_html.headers["location"].startswith("/inbox")

        # API/non-HTML access to admin endpoints strictly fails with 401
        r_api = client.get("/settings", headers={"Accept": "application/json"}, follow_redirects=False)
        assert r_api.status_code == 401
        r_stop = client.post(
            "/api/system/stop-all",
            data={"enabled": "true", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_stop.status_code == 401

        # Logout clears sale cookie and blocks /inbox again
        r_out = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        assert r_out.status_code == 303
        assert r_out.headers["location"] == "/login"
        r_after = client.get("/inbox", headers={"Accept": "application/json"})
        assert r_after.status_code == 401
    finally:
        seeded["inb_b_path"].unlink(missing_ok=True)
        app.dependency_overrides.clear()


def test_phase17a_two_sale_read_matrix_media_and_saved_views(db_session: Session, monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "master-secret-17a")
    reset_presence_for_test()
    seeded = _seed_two_sales_and_two_accounts(db_session)

    client_a = _make_client(db_session)
    client_b = _make_client(db_session)
    try:
        assert _login_web(client_a, "sale_17a_a", seeded["tok_a"]).status_code == 303
        csrf_a = _extract_csrf(client_a)

        # HTML /inbox for Sale A: sees only acc_a, hides admin nav, masks phones, no Cache-Control leak
        r_html_a = client_a.get("/inbox")
        assert r_html_a.status_code == 200
        assert "no-store" in (r_html_a.headers.get("cache-control") or "")
        assert "Sale An" in r_html_a.text
        assert "conv_17a_a" in r_html_a.text
        assert "conv_17a_b" not in r_html_a.text
        assert "0912345678" not in r_html_a.text
        assert "[SĐT đã ẩn]" in r_html_a.text
        assert "href=\"/settings\"" not in r_html_a.text
        assert "stop-all-dialog" not in r_html_a.text

        # Live list for Sale A
        live_a = client_a.get("/api/inbox/live")
        assert live_a.status_code == 200
        live_a_json = live_a.json()
        assert [c["id"] for c in live_a_json["conversations"]] == [seeded["conv_a"]]
        assert "0912345678" not in json.dumps(live_a_json, ensure_ascii=False)

        # Phone-like search denied cleanly for view_phone=False
        live_phone_q = client_a.get("/api/inbox/live?q=0912345678")
        assert live_phone_q.status_code == 200
        assert live_phone_q.json()["conversations"] == []

        # Sale A denied cross-account reads (403)
        assert client_a.get(f"/api/chat/{seeded['conv_b']}/messages").status_code == 403
        assert client_a.get(f"/api/chat/{seeded['conv_b']}/crm-extras").status_code == 403
        assert client_a.get(f"/api/chat/{seeded['conv_b']}/sales-context").status_code == 403
        assert client_a.get(f"/api/media/files/{seeded['asset_a']}").status_code == 403  # read_attachments=False
        assert client_a.get(f"/api/media/files/{seeded['asset_b']}").status_code == 403
        assert client_a.get(f"/api/media/inbound/{seeded['inb_b_name']}").status_code == 403
        assert client_a.get("/api/media/library").status_code == 403

        # Sale A messages redact phone and hide attachments
        msg_a = client_a.get(f"/api/chat/{seeded['conv_a']}/messages")
        assert msg_a.status_code == 200
        msg_a_json = msg_a.json()
        assert "0912345678" not in json.dumps(msg_a_json, ensure_ascii=False)
        assert msg_a_json["messages"][0]["media_urls"] == []
        assert msg_a_json["messages"][0]["attachments"][0]["access_denied"] is True

        # Saved views isolated per Sale
        sv_a = client_a.post(
            "/api/inbox/saved-views",
            json={"name": "Bo loc An", "filters": {"bucket": "unread"}, "csrf_token": csrf_a},
            headers={"X-CSRF-Token": csrf_a},
        )
        assert sv_a.status_code == 200

        # Login Sale B (view_phone=True, read_attachments=True, ai=False, assign=False)
        assert _login_web(client_b, "sale_17a_b", seeded["tok_b"]).status_code == 303
        csrf_b = _extract_csrf(client_b)

        live_b = client_b.get("/api/inbox/live")
        assert live_b.status_code == 200
        live_b_json = live_b.json()
        assert [c["id"] for c in live_b_json["conversations"]] == [seeded["conv_b"]]
        assert live_b_json["conversations"][0]["ai_draft_text"] == ""
        assert "0987654321" in live_b_json["conversations"][0]["customer_name"]

        # Sale B can access own media and inbound image, blocked from asset_a
        r_mb = client_b.get(f"/api/media/files/{seeded['asset_b']}")
        assert r_mb.status_code == 200
        assert "no-store" in (r_mb.headers.get("cache-control") or "")
        assert client_b.get(f"/api/media/inbound/{seeded['inb_b_name']}").status_code == 200
        assert client_b.get(f"/api/media/files/{seeded['asset_a']}").status_code == 403

        # Sale B cannot see Sale A's saved views
        sv_b = client_b.get("/api/inbox/saved-views")
        assert sv_b.status_code == 200
        assert sv_b.json()["views"] == []

        # Sale B blocked from AI & assign mutations (403)
        assert (
            client_b.post(
                f"/api/chat/{seeded['conv_b']}/ai-suggest",
                data={"csrf_token": csrf_b, "instruction": "bao gia"},
            ).status_code
            == 403
        )
        assert (
            client_b.post(
                "/api/inbox/bulk-assign",
                json={
                    "items": [{"conversation_id": seeded["conv_b"], "expected_handoff_version": 1}],
                    "target_user_id": "__self__",
                    "confirmed": True,
                    "csrf_token": csrf_b,
                },
                headers={"X-CSRF-Token": csrf_b},
            ).status_code
            == 403
        )
    finally:
        seeded["inb_b_path"].unlink(missing_ok=True)
        app.dependency_overrides.clear()


def test_phase17a_mutations_csrf_attribution_typing_yield_and_order_draft(
    db_session: Session, monkeypatch: Any
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "master-secret-17a")
    reset_presence_for_test()
    seeded = _seed_two_sales_and_two_accounts(db_session)
    client_a = _make_client(db_session)
    try:
        assert _login_web(client_a, "sale_17a_a", seeded["tok_a"]).status_code == 303
        csrf_a = _extract_csrf(client_a)

        # Missing CSRF rejected
        r_nocsrf = client_a.post(
            f"/api/chat/{seeded['conv_a']}/human-reply",
            data={"reply_text": "hello"},
            headers={"Accept": "application/json"},
        )
        assert r_nocsrf.status_code == 403

        # Cross-account send rejected
        r_cross = client_a.post(
            f"/api/chat/{seeded['conv_b']}/human-reply",
            data={"reply_text": "hello", "csrf_token": csrf_a},
            headers={"Accept": "application/json"},
        )
        assert r_cross.status_code == 403

        forged = client_a.post(
            f"/api/chat/{seeded['conv_a']}/human-reply",
            data={"reply_text": "[Ảnh đính kèm: x](/api/media/files/foreign)", "csrf_token": csrf_a},
            headers={"Accept": "application/json"},
        )
        assert forged.status_code == 422

        # Spoofed sender_name is overwritten by Sale An + KPI attribution recorded
        r_send = client_a.post(
            f"/api/chat/{seeded['conv_a']}/human-reply",
            data={
                "reply_text": "Chao anh, em ho tro minh nhe!",
                "sender_name": "Chu Shop Gia Mao",
                "csrf_token": csrf_a,
            },
            headers={"Accept": "application/json"},
        )
        assert r_send.status_code == 200
        from app.core.models import Task

        queued = db_session.get(Task, r_send.json()["created_task_id"])
        assert queued
        body = json.loads(queued.payload_json)
        assert body["submitted_by_user_id"] == seeded["user_a"].id
        assert body["submitted_by_session_id"] == seeded["sess_a"].id
        sent_msg = db_session.get(Message, r_send.json()["message_id"])
        assert sent_msg is not None
        assert "Sale An" in (sent_msg.source_id or "")
        assert "Gia Mao" not in (sent_msg.source_id or "")

        asgn_a = db_session.get(ConversationAssignment, seeded["conv_a"])
        assert asgn_a is not None
        assert int(asgn_a.human_message_count or 0) >= 1

        # Note uses server-authoritative author name
        r_note = client_a.post(
            f"/api/chat/{seeded['conv_a']}/notes",
            data={"note_text": "Khach hen chieu qua", "author": "Gia Mao", "csrf_token": csrf_a},
        )
        assert r_note.status_code == 200
        note_row = (
            db_session.query(ConversationInternalNote)
            .filter(ConversationInternalNote.conversation_id == seeded["conv_a"])
            .order_by(ConversationInternalNote.created_at.desc())
            .first()
        )
        assert note_row is not None
        assert note_row.author == "Sale An"

        # Heartbeat propagates into Desk live presence (typing)
        r_hb = client_a.post(
            f"/api/chat/{seeded['conv_a']}/heartbeat",
            data={"tab_id": "tab_1", "viewer_label": "Gia Mao", "is_typing": "true", "csrf_token": csrf_a},
        )
        assert r_hb.status_code == 200
        pres = get_conversation_presence(seeded["conv_a"])
        assert any(p["display_name"] == "Sale An" and p["state"] == "typing" for p in pres)

        # Order draft created under Sale An's real user_id (not usr_master_owner)
        from app.api.state import catalog_adapter

        sellable = catalog_adapter.get_sellable_items(limit=1)
        assert sellable
        r_draft = client_a.post(
            f"/api/chat/{seeded['conv_a']}/order-drafts",
            data={"sku": sellable[0].sku, "quantity": "1", "csrf_token": csrf_a},
        )
        assert r_draft.status_code == 200
        draft_id = r_draft.json()["draft"]["id"]
        draft_row = db_session.get(SalesOrderDraft, draft_id)
        assert draft_row is not None
        assert draft_row.created_by_user_id == seeded["user_a"].id

        # Cross-account order draft rejected
        assert (
            client_a.post(
                f"/api/chat/{seeded['conv_b']}/order-drafts",
                data={"sku": sellable[0].sku, "quantity": "1", "csrf_token": csrf_a},
            ).status_code
            == 403
        )
    finally:
        seeded["inb_b_path"].unlink(missing_ok=True)
        app.dependency_overrides.clear()


def test_phase17a_sse_scoping_and_instant_revocation(db_session: Session, monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "master-secret-17a")
    reset_presence_for_test()
    seeded = _seed_two_sales_and_two_accounts(db_session)
    client_a = _make_client(db_session)
    try:
        assert _login_web(client_a, "sale_17a_a", seeded["tok_a"]).status_code == 303
        # SSE once=true returns connected event cleanly
        r_sse = client_a.get("/api/inbox/stream?once=true")
        assert r_sse.status_code == 200
        assert "connected" in r_sse.text

        # Direct async check: stream skips acc_b event, emits acc_a event (masked), closes with auth_revoked
        principal_a = build_principal_from_user(
            seeded["user_a"],
            db_session.get(__import__("app.core.desk_collab", fromlist=["DeskUserPolicy"]).DeskUserPolicy, seeded["user_a"].id),
            auth_kind="desk_sale_cookie",
            session_id=seeded["sess_a"].id,
        )

        async def _drive_stream() -> list[dict[str, Any]]:
            from app.db import SessionLocal as _SL

            # Ensure SSE revalidation reads our test DB session
            import app.api.routes_ops as _rops

            orig_sl = _rops.SessionLocal

            class _NonClosingCtx:
                def __enter__(self_inner):
                    return db_session

                def __exit__(self_inner, *args: Any):
                    return False

            _rops.SessionLocal = lambda: _NonClosingCtx()  # type: ignore[assignment]
            try:
                stream_resp = inbox_sse_stream_endpoint(once=False, principal=principal_a)
                it = stream_resp.body_iterator
                events: list[dict[str, Any]] = []
                # 1) connected
                first_chunk = await it.__anext__()
                first_txt = first_chunk.decode() if isinstance(first_chunk, bytes) else first_chunk
                events.append(json.loads(re.sub(r"^data:\s*", "", first_txt.strip())))

                # 2) publish event for acc_b (must be filtered out) then acc_a (must arrive masked)
                publish_inbox_event(
                    conv_id=seeded["conv_b"],
                    source="test",
                    event_type="message.created",
                    imported=1,
                    sync_event={
                        "cursor": 10,
                        "event_type": "message.created",
                        "conversation_id": seeded["conv_b"],
                        "account_id": seeded["acc_b"],
                        "data": {"text": "secret 0987654321"},
                    },
                )
                publish_inbox_event(
                    conv_id=seeded["conv_a"],
                    source="test",
                    event_type="message.created",
                    imported=1,
                    sync_event={
                        "cursor": 11,
                        "event_type": "message.created",
                        "conversation_id": seeded["conv_a"],
                        "account_id": seeded["acc_a"],
                        "data": {"text": "hello 0912345678"},
                    },
                )
                second_chunk = await asyncio.wait_for(it.__anext__(), timeout=2.0)
                second_txt = second_chunk.decode() if isinstance(second_chunk, bytes) else second_chunk
                events.append(json.loads(re.sub(r"^data:\s*", "", second_txt.strip())))

                # 3) revoke session -> auth.changed wakes stream -> emits auth_revoked and terminates
                revoke_desk_session(db_session, seeded["sess_a"].id)
                third_chunk = await asyncio.wait_for(it.__anext__(), timeout=2.0)
                third_txt = third_chunk.decode() if isinstance(third_chunk, bytes) else third_chunk
                events.append(json.loads(re.sub(r"^data:\s*", "", third_txt.strip())))
                return events
            finally:
                _rops.SessionLocal = orig_sl
                _ = _SL

        evts = asyncio.run(_drive_stream())
        assert evts[0]["type"] == "connected"
        assert evts[1]["conv_id"] == seeded["conv_a"]
        assert "0912345678" not in json.dumps(evts[1], ensure_ascii=False)
        assert evts[2]["type"] == "auth_revoked"

        # Immediately after revoke, HTTP calls fail closed with 401
        assert client_a.get("/api/inbox/live").status_code == 401
        assert client_a.get("/inbox", headers={"Accept": "application/json"}).status_code == 401
    finally:
        seeded["inb_b_path"].unlink(missing_ok=True)
        app.dependency_overrides.clear()


def test_p3_no_send_cannot_self_claim_web_or_desk(db_session, monkeypatch):
    from app.core.models import AuditLog

    monkeypatch.setattr(settings, "admin_api_token", "p3-offline")
    seeded = _seed_two_sales_and_two_accounts(db_session)
    cid = seeded["conv_a"]
    desk = _make_client(db_session)
    web = _make_client(db_session)
    try:
        update_desk_user_policy(
            db_session, seeded["user_a"].id, allowed_account_ids=[seeded["acc_a"]],
            permissions={"view": True, "send": False, "assign": True},
        )
        assert _login_web(web, "sale_17a_a", seeded["tok_a"]).status_code == 303
        csrf = _extract_csrf(web)
        before = get_ai_cancel_token(cid)
        web_result = web.post(f"/api/chat/{cid}/assign-sale", data={
            "csrf_token": csrf, "target_user_id": "__self__", "expected_handoff_version": 1,
        }, headers={"Accept": "application/json"})
        desk_result = desk.post(f"/api/desk/v1/threads/{cid}/claim",
                                headers={"Authorization": f"Bearer {seeded['tok_a']}"},
                                json={"expected_handoff_version": 1})
        assert [web_result.status_code, desk_result.status_code] == [403, 403]
        assert web_result.json()["detail"] == desk_result.json()["detail"] == "PERMISSION_DENIED:send"
        assert get_ai_cancel_token(cid) == before
        assert db_session.get(Conversation, cid, populate_existing=True).handoff_version == 1
        assert db_session.query(AuditLog).filter_by(action="desk_conversation_claim").count() == 0
    finally:
        app.dependency_overrides.clear()
        seeded["inb_b_path"].unlink(missing_ok=True)
        reset_presence_for_test()
