"""P0.4E offline acceptance integration regressions (A11-A16, F01-F07, F09, cross-package A-D, docs/93 checks)."""
from __future__ import annotations

import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
    issue_session_cookie_value,
)
from app.autosale.inbox_pro import get_inbound_media_cache_dir, mark_conversation_unread
from app.config import settings
from app.core.desk_collab import (
    create_desk_user,
    update_desk_user_policy,
)
from app.core.desk_media import save_durable_media_blob
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import mark_crashed_sending_tasks_uncertain
from app.core.inbox_backfill import (
    BackfillPage,
    inventory_connection_inbox_metadata,
    run_connection_metadata_backfill,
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
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskStatus,
    TaskType,
)
from app.db import get_db

BASE_STAMP = datetime(2026, 12, 24, 9, 0, 0, tzinfo=UTC)


def _make_client(
    *,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> TestClient:
    """Create an isolated TestClient with its own cookie jar per principal (no per-request cookie ambiguity)."""
    return TestClient(app, cookies=cookies or {}, headers=headers or {})


def _tiny_png_bytes(color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (6, 6), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _sale_web_cookies_and_csrf(session_id: str) -> tuple[dict[str, str], dict[str, str]]:
    csrf = issue_csrf_token(settings.admin_api_token)
    cookies = {
        SALE_SESSION_COOKIE_NAME: issue_sale_session_cookie_value(session_id, settings.admin_api_token),
        CSRF_COOKIE_NAME: csrf,
    }
    return cookies, {"X-CSRF-Token": csrf}


def _host_web_cookies_and_csrf() -> tuple[dict[str, str], dict[str, str]]:
    csrf = issue_csrf_token(settings.admin_api_token)
    cookies = {
        SESSION_COOKIE_NAME: issue_session_cookie_value(settings.admin_api_token),
        CSRF_COOKIE_NAME: csrf,
    }
    return cookies, {"X-CSRF-Token": csrf}


def _seed_host_and_two_sales(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    acc_a = Account(
        id="acc_zalo_990001",
        name="Zalo Nick A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_b = Account(
        id="acc_zalo_990002",
        name="Zalo Nick B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn_a = ExternalConnection(
        id="conn_p04e_a",
        connector_type="zalo_ctdozlite",
        label="Nick A",
        account_id=acc_a.id,
        external_id="990001",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({
            "own_id": "990001",
            "version": "0.2.0",
            "supports_v2_api": True,
            "relay_mode": True,
        }),
    )
    conn_b = ExternalConnection(
        id="conn_p04e_b",
        connector_type="zalo_ctdozlite",
        label="Nick B",
        account_id=acc_b.id,
        external_id="990002",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({
            "own_id": "990002",
            "version": "0.2.0",
            "supports_v2_api": True,
            "relay_mode": True,
        }),
    )
    db.add_all([acc_a, acc_b, conn_a, conn_b])
    db.flush()

    # F01: Same recipient thread ID "778899" on both Account A and Account B!
    conv_a = Conversation(
        id="conv_p04e_a",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id=f"zalo:{conn_a.id}:778899",
        customer_name="Khach A 0909888777",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=2,
        sync_state=SyncState.READY.value,
    )
    conv_b = Conversation(
        id="conv_p04e_b",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_thread_id=f"zalo:{conn_b.id}:778899",
        customer_name="Khach B Bi Mat",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=2,
        sync_state=SyncState.READY.value,
    )
    db.add_all([conv_a, conv_b])
    db.flush()

    db.add_all([
        ConversationContext(
            conversation_id=conv_a.id, peer_kind="PERSON", thread_type="0",
            native_thread_id="778899", display_name="Khach A 0909888777", provider="ctdozlite",
            evidence_json="{}", updated_at=BASE_STAMP,
        ),
        ConversationContext(
            conversation_id=conv_b.id, peer_kind="PERSON", thread_type="0",
            native_thread_id="778899", display_name="Khach B Bi Mat", provider="ctdozlite",
            evidence_json="{}", updated_at=BASE_STAMP,
        ),
        ConversationInboxState(
            conversation_id=conv_a.id, is_unread=True, unread_count=2,
            ai_draft_text="Gọi lại khách số 0909888777 nhé",
        ),
    ])

    # Inbound cached image + durable MediaAsset referenced in conv_a and quoted by reply message.
    inb_name = "inb_" + "e" * 16 + ".png"
    inb_dir = get_inbound_media_cache_dir()
    inb_dir.mkdir(parents=True, exist_ok=True)
    (inb_dir / inb_name).write_bytes(_tiny_png_bytes((10, 180, 90)))
    asset, _, _ = save_durable_media_blob(
        db,
        raw_bytes=_tiny_png_bytes((200, 50, 50)),
        original_filename="p04e_spec.png",
        content_type="image/png",
        commit=True,
    )

    m_a1 = Message(
        id="m_p04e_a1", account_id=acc_a.id, conversation_id=conv_a.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_p04e_a1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Mình cần điện thoại liên hệ 0909888777",
        created_at=BASE_STAMP,
    )
    m_a2 = Message(
        id="m_p04e_a2", account_id=acc_a.id, conversation_id=conv_a.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_p04e_a2",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Trích dẫn ảnh cũ",
        created_at=BASE_STAMP + timedelta(seconds=5),
    )
    m_b1 = Message(
        id="m_p04e_b1", account_id=acc_b.id, conversation_id=conv_b.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_p04e_b1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Tin mật riêng của Nick B",
        created_at=BASE_STAMP + timedelta(seconds=10),
    )
    db.add_all([m_a1, m_a2, m_b1])
    db.flush()
    db.add_all([
        MessageContent(
            message_id=m_a1.id, content_kind="IMAGE",
            media_urls_json=json.dumps([
                f"/api/media/inbound/{inb_name}",
                f"/api/desk/v1/media/{asset.id}/bytes",
                f"/api/media/files/{asset.id}",
            ]),
            caption_text=m_a1.content_text,
            metadata_json=json.dumps({"sender_name": "Khach A 0909888777"}),
        ),
        MessageContent(
            message_id=m_a2.id, content_kind="TEXT",
            media_urls_json="[]",
            caption_text=m_a2.content_text,
            metadata_json=json.dumps({
                "reply_to_msg_id": "ext_p04e_a1",
                "quote": {
                    "globalMsgId": "ext_p04e_a1",
                    "msg": "Mình cần điện thoại liên hệ 0909888777",
                    "thumb": f"/api/media/inbound/{inb_name}",
                },
            }),
        ),
        MessageContent(
            message_id=m_b1.id, content_kind="TEXT",
            media_urls_json="[]",
            caption_text=m_b1.content_text,
            metadata_json="{}",
        ),
    ])

    sale_a, sess_a, tok_a = create_desk_user(
        db,
        username="p04e_sale_a",
        display_name="Sale A",
        role="SALE",
        allowed_account_ids=[acc_a.id, acc_b.id],
        explicit_account_scope=True,
        permissions={
            "view": True, "send": True, "read_attachments": True,
            "view_phone": True,
        },
    )
    sale_b, sess_b, tok_b = create_desk_user(
        db,
        username="p04e_sale_b",
        display_name="Sale B",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={
            "view": True, "send": True, "read_attachments": False,
            "view_phone": False,
        },
    )
    host_relay_user, host_relay_sess, host_relay_tok = create_desk_user(
        db,
        username="p04e_host_relay",
        display_name="Host Relay",
        role="OWNER",
        allowed_account_ids=[acc_a.id, acc_b.id],
        explicit_account_scope=True,
        permissions={
            "view": True, "send": True, "read_attachments": True,
            "view_phone": True,
        },
    )
    db.commit()
    return {
        "acc_a": acc_a, "acc_b": acc_b,
        "conn_a": conn_a, "conn_b": conn_b,
        "conv_a": conv_a, "conv_b": conv_b,
        "m_a1": m_a1, "m_a2": m_a2, "m_b1": m_b1,
        "inb_name": inb_name, "asset_id": asset.id,
        "sale_a": sale_a, "sess_a": sess_a, "tok_a": tok_a,
        "sale_b": sale_b, "sess_b": sess_b, "tok_b": tok_b,
        "host_relay_user": host_relay_user, "host_relay_sess": host_relay_sess, "host_relay_tok": host_relay_tok,
    }


def test_p04e_multisale_host_acl_same_recipient_unread_search_and_revocation(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
):
    """F01, A14, A16/F06, M1/M2: Separate principal clients, same recipient ID, independent unread, no mark-read on search, Host+Sale private no-store media, mid-session revocation incl around."""
    monkeypatch.setattr(settings, "admin_api_token", "p04e-host-secret-token")
    data = _seed_host_and_two_sales(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    sale_a_cookies, sale_a_csrf = _sale_web_cookies_and_csrf(data["sess_a"].id)
    sale_b_cookies, sale_b_csrf = _sale_web_cookies_and_csrf(data["sess_b"].id)

    host_client = _make_client(headers={"Authorization": f"Bearer {settings.admin_api_token}"})
    sale_a_desk = _make_client(headers={"Authorization": f"Bearer {data['tok_a']}"})
    sale_b_desk = _make_client(headers={"Authorization": f"Bearer {data['tok_b']}"})
    sale_a_web = _make_client(cookies=sale_a_cookies)
    sale_b_web = _make_client(cookies=sale_b_cookies)
    try:
        conv_a_id = data["conv_a"].id
        conv_b_id = data["conv_b"].id
        inb_name = data["inb_name"]
        asset_id = data["asset_id"]

        # 1. F01: Same recipient ID across Nick A and Nick B — Sale B cannot access Nick B (403); Nick A never leaks Nick B text.
        r_b_allowed = sale_b_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages")
        assert r_b_allowed.status_code == 200
        assert "Tin mật riêng của Nick B" not in r_b_allowed.text
        assert "0909888777" not in r_b_allowed.text  # phone masked for Sale B!

        assert sale_b_desk.get(f"/api/desk/v1/threads/{conv_b_id}/messages").status_code == 403
        assert sale_b_web.get(f"/api/chat/{conv_b_id}/messages").status_code == 403
        assert sale_b_web.get(f"/api/chat/{conv_b_id}/messages/around/{data['m_b1'].id}").status_code == 403
        assert sale_b_web.post(
            f"/api/chat/{conv_b_id}/messages/search",
            json={"query": "Nick B"},
            headers=sale_b_csrf,
        ).status_code == 403

        # 2. A14: Search & around-ID NEVER mark unread conversations as read; Sale A & Sale B have independent read markers.
        mark_conversation_unread(db_session, conv_a_id, commit=True)

        r_search = sale_a_web.post(
            f"/api/chat/{conv_a_id}/messages/search",
            json={"query": "dien thoai"},
            headers=sale_a_csrf,
        )
        assert r_search.status_code == 200
        assert "no-store" in r_search.headers.get("cache-control", "").lower()
        assert len(r_search.json()["messages"]) == 1

        r_around = sale_a_web.get(f"/api/chat/{conv_a_id}/messages/around/{data['m_a1'].id}")
        assert r_around.status_code == 200
        assert "no-store" in r_around.headers.get("cache-control", "").lower()

        # Both Sale A and Sale B STILL see conv_a as unread after search + around!
        assert sale_a_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]["is_unread"] is True
        assert sale_b_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]["is_unread"] is True

        # Sale A marks conv_a read -> Sale A sees is_unread=False, Sale B STILL sees is_unread=True!
        sa_conv_before = sale_a_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]
        r_mark = sale_a_desk.post(
            f"/api/desk/v1/threads/{conv_a_id}/read",
            json={
                "expected_context_version": sa_conv_before["context_version"],
                "expected_unread_version": sa_conv_before["unread_version"],
                "last_seen_message_id": data["m_a2"].id,
            },
        )
        assert r_mark.status_code == 200, r_mark.text
        assert sale_a_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]["is_unread"] is False
        assert sale_b_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]["is_unread"] is True

        # 3. A16 / F06 / M1: All 3 media routes enforce ACL AND return private, no-store for BOTH Host and Sale!
        for media_url, sale_ok_client, sale_deny_client in (
            (f"/api/media/inbound/{inb_name}", sale_a_web, sale_b_web),
            (f"/api/media/files/{asset_id}", sale_a_web, sale_b_web),
            (f"/api/desk/v1/media/{asset_id}/bytes", sale_a_desk, sale_b_desk),
        ):
            r_ok = sale_ok_client.get(media_url)
            assert r_ok.status_code == 200, f"Sale A expected 200 on {media_url}"
            assert "private" in r_ok.headers.get("cache-control", "").lower()
            assert "no-store" in r_ok.headers.get("cache-control", "").lower()
            assert r_ok.headers.get("x-content-type-options", "").lower() == "nosniff"

            r_deny = sale_deny_client.get(media_url)
            assert r_deny.status_code == 403, f"Sale B expected 403 on {media_url}"

            r_host = host_client.get(media_url)
            assert r_host.status_code == 200, f"Host expected 200 on {media_url}"
            assert "private" in r_host.headers.get("cache-control", "").lower()
            assert "no-store" in r_host.headers.get("cache-control", "").lower()
            assert "immutable" not in r_host.headers.get("cache-control", "").lower()
            assert r_host.headers.get("x-content-type-options", "").lower() == "nosniff"

        # 4. Mid-session revocation of Sale A's read_attachments & view_phone!
        update_desk_user_policy(
            db_session,
            data["sale_a"].id,
            permissions={
                "view": True, "send": True, "read_attachments": False,
                "view_phone": False,
            },
        )
        db_session.commit()

        # All 3 cached/media endpoints immediately return 403 for Sale A!
        assert sale_a_web.get(f"/api/media/inbound/{inb_name}").status_code == 403
        assert sale_a_web.get(f"/api/media/files/{asset_id}").status_code == 403
        assert sale_a_desk.get(f"/api/desk/v1/media/{asset_id}/bytes").status_code == 403

        # Desk history, Web history, around-ID (M2), and search all mask phone & strip media/quoted thumbnail!
        for resp in (
            sale_a_desk.get(f"/api/desk/v1/threads/{conv_a_id}/messages"),
            sale_a_web.get(f"/api/chat/{conv_a_id}/messages"),
            sale_a_web.get(f"/api/chat/{conv_a_id}/messages/around/{data['m_a1'].id}"),
        ):
            assert resp.status_code == 200
            assert "0909888777" not in resp.text
            assert inb_name not in resp.text
            assert asset_id not in resp.text

        r_search_phone = sale_a_web.post(
            f"/api/chat/{conv_a_id}/messages/search",
            json={"query": "0909888777"},
            headers=sale_a_csrf,
        )
        assert r_search_phone.status_code == 200
        assert r_search_phone.json()["messages"] == []
    finally:
        for c in (host_client, sale_a_desk, sale_b_desk, sale_a_web, sale_b_web):
            c.close()
        app.dependency_overrides.pop(get_db, None)


def test_p04e_h2_f07_real_lease_fencing_uncertain_no_re_lease_and_genuine_receipt(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
):
    """H2/F07: Real Bridge outbound-lease, outbound-complete genuine receipt, crash->UNCERTAIN via mark_crashed_sending_tasks_uncertain, no re-lease on reconnect, distinct request blocked while UNCERTAIN."""
    monkeypatch.setattr(settings, "admin_api_token", "p04e-host-secret-token")
    data = _seed_host_and_two_sales(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    sale_a_client = _make_client(headers={"Authorization": f"Bearer {data['tok_a']}"})
    host_relay = _make_client(headers={"Authorization": f"Bearer {data['host_relay_tok']}"})
    host_admin = _make_client(headers={"Authorization": f"Bearer {settings.admin_api_token}"})
    try:
        conv_a = db_session.get(Conversation, data["conv_a"].id)
        assert conv_a is not None
        conv_a_id = conv_a.id
        uin = "990001"
        send_url = f"/api/inbox/v2/conversations/{conv_a_id}/messages"

        # Bind relay via real Bridge auto-bind endpoint so outbound-lease honors account & relay ownership.
        bound = host_relay.post(
            "/api/desk/v1/zalo/auto-bind",
            json={
                "uin": uin,
                "api_port": 17891,
                "relay_mode": True,
                "display_name": "Nick A Relay",
                "version": "0.2.0-beta",
            },
        )
        assert bound.status_code == 200, bound.text

        # Fake channel connector counter (0 network calls, real Bridge lease commands only).
        channel_executions: list[dict[str, Any]] = []

        def fake_channel_send(leased_cmd: dict[str, Any], *, drop_ack: bool = False) -> dict[str, Any]:
            channel_executions.append({"task_id": leased_cmd["task_id"], "gen": leased_cmd["task_lease_generation"]})
            receipt = {
                "uin": uin,
                "task_id": leased_cmd["task_id"],
                "worker_id": leased_cmd["worker_id"],
                "task_lease_generation": leased_cmd["task_lease_generation"],
                "account_lock_generation": leased_cmd["account_lock_generation"],
                "outcome": "SUCCEEDED",
                "external_msg_id": f"fake_zalo_ext_{len(channel_executions)}",
            }
            if drop_ack:
                return receipt
            return receipt

        # Part 1: Same request_id reused -> 1 task; real outbound-lease + genuine outbound-complete receipt -> sent!
        body1 = {
            "request_id": "p04e_req_genuine_001",
            "text": "Tin 1 có biên nhận thật từ fake connector",
            "expected_context_version": conv_a.context_version,
            "expected_handoff_version": conv_a.handoff_version,
        }
        r1a = sale_a_client.post(send_url, json=body1)
        r1b = sale_a_client.post(send_url, json=body1)
        assert r1a.status_code == 200 and r1b.status_code == 200
        task1_id = r1a.json()["created_task_id"]
        assert r1b.json()["created_task_id"] == task1_id
        assert db_session.query(Task).filter(Task.type == TaskType.MESSENGER_SEND.value).count() == 1

        lease1 = host_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin})
        assert lease1.status_code == 200 and lease1.json()["leased"] is not None, lease1.text
        cmd1 = lease1.json()["leased"]
        assert cmd1["task_id"] == task1_id
        receipt1 = fake_channel_send(cmd1, drop_ack=False)
        assert len(channel_executions) == 1

        done1 = host_relay.post("/api/desk/v1/zalo/outbound-complete", json=receipt1)
        assert done1.status_code == 200 and done1.json()["status"] == "SUCCEEDED"
        # Duplicate outbound-complete is rejected (409)!
        assert host_relay.post("/api/desk/v1/zalo/outbound-complete", json=receipt1).status_code == 409
        op1 = sale_a_client.get(f"/api/inbox/v2/operations/{task1_id}")
        assert op1.status_code == 200 and op1.json()["delivery_status"] == "sent"

        # Part 2: Lost ACK via real Bridge recovery (mark_crashed_sending_tasks_uncertain), NOT manual Task.status edit!
        conv_a_fresh = sale_a_client.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]
        body2 = {
            "request_id": "p04e_req_lost_ack_002",
            "text": "Tin 2 mất ACK sau khi gửi",
            "expected_context_version": conv_a_fresh["context_version"],
            "expected_handoff_version": conv_a_fresh["handoff_version"],
        }
        r2 = sale_a_client.post(send_url, json=body2)
        assert r2.status_code == 200, r2.text
        task2_id = r2.json()["created_task_id"]

        lease2 = host_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin})
        assert lease2.status_code == 200 and lease2.json()["leased"] is not None, lease2.text
        cmd2 = lease2.json()["leased"]
        assert cmd2["task_id"] == task2_id
        dropped_receipt2 = fake_channel_send(cmd2, drop_ack=True)
        assert len(channel_executions) == 2

        # Bridge restarts/recovers crashed SENDING task using real engine function -> UNCERTAIN!
        assert mark_crashed_sending_tasks_uncertain(db_session) >= 1
        assert db_session.get(Task, task2_id, populate_existing=True).status == TaskStatus.UNCERTAIN.value

        # Late outbound-complete from stale lease generation is rejected (409)!
        assert host_relay.post("/api/desk/v1/zalo/outbound-complete", json=dropped_receipt2).status_code == 409

        # Reconnect / fresh relay client MUST NOT re-lease the UNCERTAIN task!
        with _make_client(headers={"Authorization": f"Bearer {data['host_relay_tok']}"}) as reconnected_relay:
            re_lease = reconnected_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin})
            assert re_lease.status_code == 200
            assert re_lease.json()["leased"] is None
        assert len(channel_executions) == 2  # ZERO automatic resend!

        # Operation status reports uncertain and Desk gates send_text=False.
        assert sale_a_client.get(f"/api/inbox/v2/operations/{task2_id}").json()["delivery_status"] == "uncertain"
        assert sale_a_client.get(f"/api/desk/v1/threads/{conv_a_id}/messages").json()["conversation"]["capabilities"]["send_text"] is False

        # Re-submitting SAME request_id returns same task_id without creating a duplicate task.
        r2_dup = sale_a_client.post(send_url, json=body2)
        assert r2_dup.status_code == 200 and r2_dup.json()["created_task_id"] == task2_id

        # Submitting a DISTINCT new request_id while UNCERTAIN is rejected (409)!
        body3 = {
            "request_id": "p04e_req_distinct_while_uncertain_003",
            "text": "Tin 3 bị chặn khi tin 2 đang UNCERTAIN",
            "expected_context_version": conv_a_fresh["context_version"],
            "expected_handoff_version": conv_a_fresh["handoff_version"],
        }
        r3_blocked = sale_a_client.post(send_url, json=body3)
        assert r3_blocked.status_code == 409, f"Expected 409 for distinct send while UNCERTAIN, got {r3_blocked.status_code}"
        assert len(channel_executions) == 2

        # Audited manual owner/admin override (NOT automatic connector receipt): Sale 403, missing ID 422, Host with ID 200.
        assert sale_a_client.post(
            f"/api/desk/v1/threads/{conv_a_id}/resolve-uncertain",
            json={
                "task_id": task2_id,
                "expected_status": "UNCERTAIN",
                "resolution": "SUCCEEDED",
                "external_msg_id": dropped_receipt2["external_msg_id"],
                "note": "Sale cannot self-override",
            },
        ).status_code == 403
        assert host_admin.post(
            f"/api/desk/v1/threads/{conv_a_id}/resolve-uncertain",
            json={
                "task_id": task2_id,
                "expected_status": "UNCERTAIN",
                "resolution": "SUCCEEDED",
                "external_msg_id": "",
                "note": "Missing external_msg_id must fail",
            },
        ).status_code == 422
        r_override = host_admin.post(
            f"/api/desk/v1/threads/{conv_a_id}/resolve-uncertain",
            json={
                "task_id": task2_id,
                "expected_status": "UNCERTAIN",
                "resolution": "SUCCEEDED",
                "external_msg_id": dropped_receipt2["external_msg_id"],
                "note": "Manual admin reconciliation after checking channel",
            },
        )
        assert r_override.status_code == 200, r_override.text
        assert sale_a_client.get(f"/api/inbox/v2/operations/{task2_id}").json()["delivery_status"] == "sent"
        assert len(channel_executions) == 2
    finally:
        for c in (sale_a_client, host_relay, host_admin):
            c.close()
        app.dependency_overrides.pop(get_db, None)


def test_p04e_cross_package_a_to_d_backfill_visible_in_web_and_desk_plus_ssr_member_count(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
):
    """Cross-package A-D integration + M1 SSR member_count (known vs unknown fallback) + intentional zalo_ctdozlite quote disabled."""
    monkeypatch.setattr(settings, "admin_api_token", "p04e-host-secret-token")
    ensure_desk_sync_tables(db_session)

    acc = Account(
        id="acc_p04e_ad", name="Zalo A-D", channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value, messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conn = ExternalConnection(
        id="conn_p04e_ad", connector_type="zalo_ctdozlite", label="Nick A-D",
        account_id=acc.id, external_id="991100", perm_level="full", enabled=True, status="CONNECTED",
        meta_json=json.dumps({"own_id": "991100", "version": "0.2.0", "supports_v2_api": True}),
    )
    db_session.add_all([acc, conn])
    db_session.flush()

    conv = Conversation(
        id="conv_p04e_grp", channel_type=ChannelType.ZALO.value, account_id=acc.id,
        external_thread_id=f"zalo:{conn.id}:88551", customer_name="Biệt danh CRM A-D",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, handoff_version=1, context_version=1,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(ConversationContext(
        conversation_id=conv.id, peer_kind="GROUP", thread_type="1",
        native_thread_id="88551", display_name="Nhóm 88551", provider="ctdozlite",
        evidence_json="{}", updated_at=BASE_STAMP,
    ))

    msgs = [
        Message(
            id=f"m_ad_{i}", account_id=acc.id, conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value, external_msg_id=f"ext_ad_{i}",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="[Hình ảnh]",
            created_at=BASE_STAMP + timedelta(seconds=i),
        )
        for i in range(4)
    ]
    m_txt = Message(
        id="m_ad_txt", account_id=acc.id, conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_ad_txt",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Hỏi máy điện thoại ThinkPad",
        created_at=BASE_STAMP + timedelta(seconds=10),
    )
    m_rec = Message(
        id="m_ad_rec", account_id=acc.id, conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_ad_rec",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="điện thoại đã thu hồi",
        created_at=BASE_STAMP + timedelta(seconds=11),
    )
    db_session.add_all([*msgs, m_txt, m_rec])
    db_session.flush()
    for m in msgs:
        db_session.add(MessageContent(
            message_id=m.id, content_kind="IMAGE",
            media_urls_json=json.dumps(["https://s120-ava-talk.zadn.vn/photo.jpg"]),
            metadata_json="{}",
        ))
    db_session.add_all([
        MessageContent(message_id=m_txt.id, content_kind="TEXT", media_urls_json="[]", metadata_json="{}"),
        MessageContent(
            message_id=m_rec.id, content_kind="RECALLED", media_urls_json="[]",
            metadata_json=json.dumps({"is_recalled": True}),
        ),
    ])
    _sale, sess, tok = create_desk_user(
        db_session,
        username="p04e_ad_sale",
        display_name="Sale A-D",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True},
    )
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    sale_cookies, sale_csrf = _sale_web_cookies_and_csrf(sess.id)
    sale_desk = _make_client(headers={"Authorization": f"Bearer {tok}"})
    sale_web = _make_client(cookies=sale_cookies)
    try:
        # Before backfill: unknown member_count stays hidden in /inbox SSR (never invented!).
        ssr_before = sale_web.get("/inbox")
        assert ssr_before.status_code == 200
        assert "no-store" in ssr_before.headers.get("cache-control", "").lower()
        assert '<span id="pk-group-count" class="badge badge-info" hidden>' in ssr_before.text
        assert "thành viên</span>" not in ssr_before.text

        # Step 1 (D inventory): confirms placeholder + missing count/avatar before backfill.
        inv = inventory_connection_inbox_metadata(db_session, conn.id)
        assert inv.groups_missing_official_count == 1
        assert inv.groups_missing_avatar == 1

        # Step 2 (D backfill): repairs group source title, official count=25, avatar, and 4 album slots (3,1,0,2).
        fresh_ms = int((BASE_STAMP + timedelta(hours=2)).timestamp() * 1000)
        avatar_url = "https://s120-ava-talk.zadn.vn/group/88551.jpg"
        bf = run_connection_metadata_backfill(
            db_session,
            conn.id,
            lambda _c, _s: BackfillPage(
                items=[
                    {"kind": "group", "thread_id": "88551", "thread_name": "Nhóm Nguồn Đã Bù", "member_count": 25, "group_avatar": avatar_url, "observed_at_ms": fresh_ms},
                    {"kind": "album", "thread_id": "88551", "external_msg_id": "ext_ad_0", "sender_id": "uid_author_1", "album_layout": {"id": "alb_ad_1", "index": 3, "total": 4}, "observed_at_ms": fresh_ms},
                    {"kind": "album", "thread_id": "88551", "external_msg_id": "ext_ad_1", "sender_id": "uid_author_1", "album_layout": {"id": "alb_ad_1", "index": 1, "total": 4}, "observed_at_ms": fresh_ms},
                    {"kind": "album", "thread_id": "88551", "external_msg_id": "ext_ad_2", "sender_id": "uid_author_1", "album_layout": {"id": "alb_ad_1", "index": 0, "total": 4}, "observed_at_ms": fresh_ms},
                    {"kind": "album", "thread_id": "88551", "external_msg_id": "ext_ad_3", "sender_id": "uid_author_1", "album_layout": {"id": "alb_ad_1", "index": 2, "total": 4}, "observed_at_ms": fresh_ms},
                ],
                has_more=False,
            ),
            dry_run=False,
        )
        assert bf.status == "COMPLETED"
        assert bf.groups_updated == 1 and bf.albums_updated == 4

        # Step 3 (A/B/C surfaces): verify repaired metadata visible in BOTH Web and Desk APIs + SSR!
        desk_resp = sale_desk.get(f"/api/desk/v1/threads/{conv.id}/messages")
        assert desk_resp.status_code == 200, desk_resp.text
        dj = desk_resp.json()
        assert dj["conversation"]["member_count"] == 25
        assert dj["conversation"]["customer_name"] == "Nhóm Nguồn Đã Bù"
        assert dj["conversation"]["crm_alias"] == "Biệt danh CRM A-D"
        assert dj["conversation"]["avatar_url"] == avatar_url
        # Intentional fail-closed guardrail: unsupported outbound quote stays disabled on zalo_ctdozlite.
        assert dj["conversation"]["capabilities"]["quote"] is False
        assert all(m["can_quote"] is False for m in dj["messages"])
        alb_msgs = [m for m in dj["messages"] if m["id"].startswith("m_ad_") and m["id"][-1].isdigit()]
        assert len(alb_msgs) == 4
        assert all((m.get("media_metadata") or {}).get("album_layout", {}).get("id") == "alb_ad_1" for m in alb_msgs)

        web_msg = sale_web.get(f"/api/chat/{conv.id}/messages")
        assert web_msg.status_code == 200
        assert "no-store" in web_msg.headers.get("cache-control", "").lower()
        assert web_msg.json()["conversation"]["member_count"] == 25
        assert web_msg.json()["conversation"]["customer_name"] == "Nhóm Nguồn Đã Bù"
        assert web_msg.json()["conversation"]["crm_alias"] == "Biệt danh CRM A-D"

        web_search = sale_web.post(
            f"/api/chat/{conv.id}/messages/search",
            json={"query": "dien thoai"},
            headers=sale_csrf,
        )
        assert web_search.status_code == 200
        assert [m["id"] for m in web_search.json()["messages"]] == ["m_ad_txt"]

        web_around = sale_web.get(f"/api/chat/{conv.id}/messages/around/m_ad_txt")
        assert web_around.status_code == 200
        assert web_around.json()["around_message_id"] == "m_ad_txt"
        assert any(m["id"] == "m_ad_txt" for m in web_around.json()["messages"])

        # M1 positive SSR check: /inbox SSR now renders "25 thành viên" directly without waiting for JS!
        ssr_after = sale_web.get("/inbox")
        assert ssr_after.status_code == 200
        assert "no-store" in ssr_after.headers.get("cache-control", "").lower()
        assert '<span id="pk-group-count" class="badge badge-info" >25 thành viên</span>' in ssr_after.text
    finally:
        sale_desk.close()
        sale_web.close()
        app.dependency_overrides.pop(get_db, None)


def test_p04e_h1_web_browser_same_tab_multisale_draft_isolation_reload_and_access_loss(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
):
    """H1 / A15 offline Chrome: SAME tab/context Sale A -> Sale B -> back, reload persistence, legacy key purge, 500 preserves draft, 403 clears draft & blocks stale callbacks."""
    chromium_path = os.environ.get("P03_CHROMIUM_PATH", "").strip()
    if not chromium_path or not Path(chromium_path).is_file():
        pytest.skip("P03_CHROMIUM_PATH not set to installed Chromium/Chrome binary")
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "admin_api_token", "p04e-host-secret-token")
    data = _seed_host_and_two_sales(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    sale_a_cookies, sale_a_csrf = _sale_web_cookies_and_csrf(data["sess_a"].id)
    sale_b_cookies, sale_b_csrf = _sale_web_cookies_and_csrf(data["sess_b"].id)
    sale_a_web = _make_client(cookies=sale_a_cookies)
    sale_b_web = _make_client(cookies=sale_b_cookies)
    base_url = "http://p04e.local"

    state: dict[str, Any] = {
        "active": "sale_a",
        "force_500_conv": False,
        "force_403_conv": False,
    }

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chromium_path, headless=True)
            try:
                # Single shared browser context & tab (reproduces shared workstation Sale A -> Sale B switch!)
                ctx = browser.new_context()

                def _route_handler(route):
                    url = route.request.url
                    if not url.startswith(base_url):
                        route.abort()
                        return
                    path = url[len(base_url) :]
                    if path.startswith("/api/inbox/stream") or path.startswith("/api/events"):
                        route.fulfill(status=200, content_type="text/event-stream", body=": ok\n\n")
                        return
                    if path.startswith(f"/api/chat/{data['conv_a'].id}/messages"):
                        if state["force_500_conv"]:
                            route.fulfill(status=500, content_type="application/json", body='{"detail":"transient"}')
                            return
                        if state["force_403_conv"]:
                            route.fulfill(status=403, content_type="application/json", body='{"detail":"FORBIDDEN"}')
                            return
                    active_client = sale_a_web if state["active"] == "sale_a" else sale_b_web
                    active_csrf = sale_a_csrf if state["active"] == "sale_a" else sale_b_csrf
                    method = route.request.method.upper()
                    headers = active_csrf if method != "GET" else {}
                    post_data = route.request.post_data
                    if method == "GET":
                        resp = active_client.get(path)
                    else:
                        resp = active_client.request(
                            method, path, headers=headers,
                            content=post_data.encode("utf-8") if post_data else None,
                        )
                    route.fulfill(
                        status=resp.status_code,
                        content_type=resp.headers.get("content-type", "text/html"),
                        body=resp.content,
                    )

                ctx.route("**/*", _route_handler)
                page = ctx.new_page()

                # 1. Seed legacy unscoped key before first load -> boot must discard it!
                page.goto(f"{base_url}/inbox", wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", timeout=10000)
                page.evaluate(
                    """(cid) => {
                        window.sessionStorage.setItem('citilap_inbox_drafts_v1', JSON.stringify({
                            v: 1, drafts: { [cid]: { text: 'LEGACY_UNSCOPED_LEAK', media: [] } }
                        }));
                    }""",
                    data["conv_a"].id,
                )
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", timeout=10000)
                assert page.evaluate("() => window.sessionStorage.getItem('citilap_inbox_drafts_v1')") is None
                assert page.locator("#pk-live-reply-input").input_value() == ""

                # 2. Sale A types sensitive draft on conv_a, switches to conv_b (isolated!), back to conv_a (preserved!), and reloads (preserved!).
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(250)
                secret_draft = "SECRET_DRAFT_SALE_A_0909888777"
                page.locator("#pk-live-reply-input").fill(secret_draft)
                page.locator("#pk-live-reply-input").dispatch_event("input")

                page.locator(f"[data-conv-account-id='{data['acc_b'].id}']").first.click()
                page.wait_for_timeout(250)
                assert page.locator("#pk-live-reply-input").input_value() == ""

                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(250)
                assert page.locator("#pk-live-reply-input").input_value() == secret_draft

                # Reload as SAME user (Sale A) -> allowed draft is preserved!
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", timeout=10000)
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(250)
                assert page.locator("#pk-live-reply-input").input_value() == secret_draft

                # 3. SAME TAB/CONTEXT switch to Sale B on the SAME conversation (conv_a)!
                state["active"] = "sale_b"
                page.goto(f"{base_url}/inbox", wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", timeout=10000)
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(250)
                assert page.locator("#pk-live-reply-input").input_value() == ""
                # Storage must contain ZERO Sale A draft text and ZERO legacy unscoped key!
                all_storage = page.evaluate("() => JSON.stringify(Object.entries(window.sessionStorage))")
                assert secret_draft not in all_storage
                assert '"citilap_inbox_drafts_v1"' not in all_storage

                # 4. Switch BACK to Sale A in same tab -> purged draft does not resurrect; new draft survives 500 but is cleared on 403!
                state["active"] = "sale_a"
                page.goto(f"{base_url}/inbox", wait_until="domcontentloaded")
                page.wait_for_selector("#pk-live-reply-input", timeout=10000)
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(250)
                assert page.locator("#pk-live-reply-input").input_value() == ""

                fresh_draft = "Nháp mới của Sale A sau khi đăng nhập lại"
                page.locator("#pk-live-reply-input").fill(fresh_draft)
                page.locator("#pk-live-reply-input").dispatch_event("input")

                # Transient 500 (non-auth error) MUST preserve allowed draft!
                state["force_500_conv"] = True
                page.locator(f"[data-conv-account-id='{data['acc_b'].id}']").first.click()
                page.wait_for_timeout(200)
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(300)
                assert page.locator("#pk-live-reply-input").input_value() == fresh_draft

                # Real 403 access loss clears DOM + storage draft and blocks stale re-save!
                state["force_500_conv"] = False
                state["force_403_conv"] = True
                page.locator(f"[data-conv-account-id='{data['acc_b'].id}']").first.click()
                page.wait_for_timeout(200)
                page.locator(f"[data-conv-account-id='{data['acc_a'].id}']").first.click()
                page.wait_for_timeout(350)
                assert page.locator("#pk-live-reply-input").input_value() == ""
                storage_after_403 = page.evaluate("() => JSON.stringify(Object.entries(window.sessionStorage))")
                assert fresh_draft not in storage_after_403
            finally:
                browser.close()
    finally:
        sale_a_web.close()
        sale_b_web.close()
        app.dependency_overrides.pop(get_db, None)
