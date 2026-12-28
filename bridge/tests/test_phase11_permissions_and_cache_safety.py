"""Phase 11 offline tests: Granular RBAC, strict account/media/search/SSE scoping, live SSE revocation & versioned takeover."""
from __future__ import annotations

import asyncio
import io
import json
import re

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.api.routes_desk import desk_sse_stream_endpoint
from app.config import settings
from app.core.desk_collab import (
    DeskUser,
    DeskUserPolicy,
    authenticate_desk_principal,
    create_desk_user,
    reset_presence_for_test,
    revoke_desk_session,
    update_desk_user_policy,
)
from app.core.desk_media import save_durable_media_blob
from app.core.desk_sync import ensure_desk_sync_tables, record_desk_sync_event
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ConversationInternalNote,
    CustomerProfile,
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


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(12, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _seed_two_accounts_with_media_and_phones(db_session: Session) -> dict[str, str]:
    ensure_desk_sync_tables(db_session)
    acc_a = Account(
        id="acc_zalo_100011",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_b = Account(
        id="acc_zalo_200022",
        name="Zalo Shop B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn_a = ExternalConnection(
        id="conn_p11_a",
        connector_type="zalo_ctdozlite",
        label="Shop A",
        account_id=acc_a.id,
        external_id="100011",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"api_port": 17890, "relay_mode": True}),
    )
    conn_b = ExternalConnection(
        id="conn_p11_b",
        connector_type="zalo_ctdozlite",
        label="Shop B",
        account_id=acc_b.id,
        external_id="200022",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"api_port": 17891, "relay_mode": True}),
    )
    conv_a = Conversation(
        id="conv_p11_a",
        account_id=acc_a.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo:conn_p11_a:77001122",
        customer_name="Anh Nam 0912345678",
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        handoff_version=1,
        context_version=1,
    )
    conv_b = Conversation(
        id="conv_p11_b",
        account_id=acc_b.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo:conn_p11_b:88002233",
        customer_name="Chi Hoa 0987654321",
        handoff_state=HandoffState.WAITING_HUMAN.value,
        sync_state=SyncState.READY.value,
        handoff_version=1,
        context_version=1,
    )
    db_session.add_all([acc_a, acc_b, conn_a, conn_b, conv_a, conv_b])
    db_session.flush()

    asset_a, _, _ = save_durable_media_blob(
        db_session,
        raw_bytes=_tiny_png_bytes(),
        original_filename="photo_a.png",
        title="Ảnh khách A",
    )
    # Distinct bytes so SHA-256 dedup creates a separate asset for B
    buf_b = io.BytesIO()
    Image.new("RGB", (4, 4), color=(220, 30, 30)).save(buf_b, format="PNG")
    asset_b, _, _ = save_durable_media_blob(
        db_session,
        raw_bytes=buf_b.getvalue(),
        original_filename="photo_b.png",
        title="Ảnh khách B",
    )

    msg_a = Message(
        id="msg_p11_a1",
        conversation_id=conv_a.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_msg_id="ext_p11_a1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Gọi cho anh số 0912345678 nhé shop, từ khóa ALPHA_ONLY",
        created_at=utcnow(),
    )
    mc_a = MessageContent(
        message_id=msg_a.id,
        content_kind="IMAGE",
        sender_name="Anh Nam 0912345678",
        media_urls_json=json.dumps([f"/api/desk/v1/media/{asset_a.id}/bytes"]),
        metadata_json=json.dumps({"attachments": [{"asset_id": asset_a.id, "desk_url": f"/api/desk/v1/media/{asset_a.id}/bytes"}]}),
    )
    msg_b = Message(
        id="msg_p11_b1",
        conversation_id=conv_b.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_msg_id="ext_p11_b1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Số chị 0987654321, từ khóa BETA_SECRET",
        created_at=utcnow(),
    )
    mc_b = MessageContent(
        message_id=msg_b.id,
        content_kind="IMAGE",
        sender_name="Chi Hoa 0987654321",
        media_urls_json=json.dumps([f"/api/desk/v1/media/{asset_b.id}/bytes"]),
        metadata_json=json.dumps({"attachments": [{"asset_id": asset_b.id, "desk_url": f"/api/desk/v1/media/{asset_b.id}/bytes"}]}),
    )
    ist_a = ConversationInboxState(
        conversation_id=conv_a.id,
        is_unread=True,
        unread_count=1,
        ai_draft_text="Dạ em gọi 0912345678 tư vấn ThinkPad ạ!",
        ai_draft_context_version=1,
    )
    note_a = ConversationInternalNote(
        id="note_p11_a1",
        conversation_id=conv_a.id,
        author="Owner",
        note_text="Ghi chú nội bộ: gọi 0912345678 trước 5h",
        created_at=utcnow(),
    )
    prof_a = CustomerProfile(
        conversation_id=conv_a.id,
        account_id=acc_a.id,
        customer_name="Anh Nam 0912345678",
        profile_text="SĐT: 0912345678 - quan tâm ThinkPad",
        version=1,
        updated_by="Owner",
    )
    db_session.add_all([msg_a, mc_a, msg_b, mc_b, ist_a, note_a, prof_a])
    db_session.commit()
    return {
        "acc_a": acc_a.id,
        "acc_b": acc_b.id,
        "conv_a": conv_a.id,
        "conv_b": conv_b.id,
        "asset_a": asset_a.id,
        "asset_b": asset_b.id,
    }


def test_disjoint_principals_and_granular_permissions_enforced(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    # Principal A: restricted to acc_a, view-only (no send, no phone, no attachments, no assign, no ai, no export, no admin)
    _, _, tok_a_ro = create_desk_user(
        db_session,
        username="sale_a_readonly",
        display_name="Sale A ReadOnly",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "view_phone": False,
            "read_attachments": False,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )
    # Principal B: restricted to acc_b, full sale rights + export (still no admin)
    _, _, tok_b_full = create_desk_user(
        db_session,
        username="sale_b_full",
        display_name="Sale B Full",
        role="SALE",
        allowed_account_ids=[ids["acc_b"]],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": True,
            "read_attachments": True,
            "assign": True,
            "ai": True,
            "admin": False,
            "export": True,
        },
    )
    assert tok_a_ro and tok_b_full

    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {tok_a_ro}"}
    h_b = {"Authorization": f"Bearer {tok_b_full}"}
    try:
        # 1. Bootstrap & Health are strictly scoped per principal
        boot_a = client.get("/api/desk/v1/bootstrap", headers=h_a).json()
        assert [a["id"] for a in boot_a["accounts"]] == [ids["acc_a"]]
        assert [c["account_id"] for c in boot_a["connections"]] == [ids["acc_a"]]
        assert boot_a["current_user"]["permissions"]["send"] is False
        assert boot_a["current_user"]["grants_fingerprint"]

        health_a = client.get("/api/desk/v1/health", headers=h_a).json()
        assert [c["id"] for c in health_a["connections"]] == ["conn_p11_a"]
        health_b = client.get("/api/desk/v1/health", headers=h_b).json()
        assert [c["id"] for c in health_b["connections"]] == ["conn_p11_b"]

        # 2. Thread listing, counts, and indirect search cannot leak other accounts or phones
        threads_a = client.get("/api/desk/v1/threads", headers=h_a).json()
        assert threads_a["total"] == 1
        assert threads_a["who_counts"]["all"] == 1
        assert [t["id"] for t in threads_a["threads"]] == [ids["conv_a"]]
        t0 = threads_a["threads"][0]
        assert "0912345678" not in t0["customer_name"]
        assert "0912345678" not in t0["last_message_text"]
        assert "[SĐT đã ẩn]" in t0["last_message_text"]
        assert t0["ai_draft_text"] == ""
        assert t0["capabilities"]["send_text"] is False

        # Indirect search for secret keyword in acc_b yields 0 for Sale A
        search_b_from_a = client.get("/api/desk/v1/threads?q=BETA_SECRET", headers=h_a).json()
        assert search_b_from_a["total"] == 0
        assert search_b_from_a["threads"] == []

        # Phone search blocked when view_phone=False
        search_phone_from_a = client.get("/api/desk/v1/threads?q=0912345678", headers=h_a).json()
        assert search_phone_from_a["total"] == 0
        assert search_phone_from_a["threads"] == []

        # 3. Messages endpoint redacts phone, AI draft, and attachment URLs for Sale A; blocks acc_b
        assert client.get(f"/api/desk/v1/threads/{ids['conv_b']}/messages", headers=h_a).status_code == 403
        msg_a_res = client.get(f"/api/desk/v1/threads/{ids['conv_a']}/messages", headers=h_a)
        assert msg_a_res.status_code == 200
        body_a = msg_a_res.json()
        assert "0912345678" not in json.dumps(body_a, ensure_ascii=False)
        assert body_a["conversation"]["ai_draft_text"] == ""
        assert body_a["messages"][0]["media_urls"] == []
        assert body_a["messages"][0]["attachments"][0]["access_denied"] is True

        # 4. Granular operation denials for view-only Sale A
        tag_a = f"/api/desk/v1/threads/{ids['conv_a']}/tags"
        tag_b = f"/api/desk/v1/threads/{ids['conv_b']}/tags"
        preset = boot_a["preset_tags"][0]
        tag = {"tag_key": preset["key"], "tag_label": preset["label"], "tag_color": preset["color"]}
        for action in ("add", "remove"):
            payload = {**tag, "action": action}
            assert client.post(tag_a, headers=h_a, json=payload).status_code == 403
            assert client.post(tag_a, headers=h_b, json=payload).status_code == 403
            result = client.post(tag_b, headers=h_b, json=payload)
            assert result.status_code == 200
            assert (preset in result.json()["tags"]) == (action == "add")
        assert client.post(f"/api/desk/v1/threads/{ids['conv_a']}/send", headers=h_a, json={"text": "Hi"}).status_code == 403
        assert client.post(f"/api/desk/v1/threads/{ids['conv_a']}/notes", headers=h_a, json={"note_text": "Note"}).status_code == 403
        assert client.post(f"/api/desk/v1/threads/{ids['conv_a']}/claim", headers=h_a, json={"expected_handoff_version": 1}).status_code == 403
        assert client.post(
            f"/api/desk/v1/threads/{ids['conv_a']}/handoff",
            headers=h_a,
            json={"expected_handoff_version": 1, "state": "AI_AUTO"},
        ).status_code == 403
        assert client.get(f"/api/desk/v1/media/{ids['asset_a']}/bytes", headers=h_a).status_code == 403
        assert client.get("/api/desk/v1/media/assets", headers=h_a).status_code == 403
        assert client.get("/api/desk/v1/export/threads", headers=h_a).status_code == 403
        assert client.get("/api/desk/v1/admin/users", headers=h_a).status_code == 403

        # 5. Cross-account media & export isolation for Sale B (has read_attachments=True, export=True, allowed=[acc_b])
        assert client.get(f"/api/desk/v1/media/{ids['asset_b']}/bytes", headers=h_b).status_code == 200
        assert client.get(f"/api/desk/v1/media/{ids['asset_a']}/bytes", headers=h_b).status_code == 403
        export_b = client.get("/api/desk/v1/export/threads", headers=h_b)
        assert export_b.status_code == 200
        assert [r["id"] for r in export_b.json()["rows"]] == [ids["conv_b"]]
        assert client.get(f"/api/desk/v1/export/threads?account_id={ids['acc_a']}", headers=h_b).status_code == 403
        assert client.get("/api/desk/v1/admin/users", headers=h_b).status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_malformed_and_explicit_empty_acl_never_widen_and_legacy_preserved(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    # 1. Malformed allowed_accounts_json fails closed (0 accounts)
    u_mal, _, tok_mal = create_desk_user(
        db_session,
        username="sale_malformed_acl",
        display_name="Sale Malformed",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
    )
    db_user = db_session.get(DeskUser, u_mal.id)
    assert db_user is not None
    db_user.allowed_accounts_json = "{not-a-json-list"
    db_session.commit()

    # 2. Explicit empty allowed_account_ids fails closed (0 accounts)
    _, _, tok_empty = create_desk_user(
        db_session,
        username="sale_explicit_empty",
        display_name="Sale Empty Explicit",
        role="SALE",
        allowed_account_ids=[],
        explicit_account_scope=True,
    )

    # 3. Malformed permissions_json fails closed (even view denied -> 403)
    u_badp, _, tok_badp = create_desk_user(
        db_session,
        username="sale_malformed_perms",
        display_name="Sale Bad Perms",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
        permissions={"view": True},
    )
    pol = db_session.get(DeskUserPolicy, u_badp.id)
    assert pol is not None
    pol.permissions_json = '{"view": "yes"}'
    db_session.commit()

    # 4. Legacy user (no DeskUserPolicy row, valid "[]") preserves legacy unrestricted sale view
    _, _, tok_legacy = create_desk_user(
        db_session,
        username="sale_legacy_unrestricted",
        display_name="Sale Legacy",
        role="SALE",
    )

    assert tok_mal and tok_empty and tok_badp and tok_legacy
    client = _make_client(db_session)
    try:
        # Malformed ACL -> cannot read acc_a or acc_b, threads=0
        h_mal = {"Authorization": f"Bearer {tok_mal}"}
        assert client.get(f"/api/desk/v1/threads/{ids['conv_a']}/messages", headers=h_mal).status_code == 403
        assert client.get("/api/desk/v1/threads", headers=h_mal).json()["total"] == 0

        # Explicit empty ACL -> cannot read acc_a or acc_b, threads=0
        h_emp = {"Authorization": f"Bearer {tok_empty}"}
        assert client.get(f"/api/desk/v1/threads/{ids['conv_a']}/messages", headers=h_emp).status_code == 403
        assert client.get("/api/desk/v1/threads", headers=h_emp).json()["total"] == 0

        # Malformed permissions_json -> even /threads returns 403
        h_bp = {"Authorization": f"Bearer {tok_badp}"}
        assert client.get("/api/desk/v1/threads", headers=h_bp).status_code == 403

        # Legacy unrestricted Sale -> sees both acc_a and acc_b
        h_leg = {"Authorization": f"Bearer {tok_legacy}"}
        assert client.get("/api/desk/v1/threads", headers=h_leg).json()["total"] == 2
        assert client.get("/api/desk/v1/admin/users", headers=h_leg).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("policy_change", [False, True])
def test_accountless_sync_events_guarded_and_open_sse_revocation_leaks_zero_data(
    policy_change: bool,
    replay: bool,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    user_a, sess_a, tok_a = create_desk_user(
        db_session,
        username="sale_sse_a",
        display_name="Sale SSE A",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    assert sess_a and tok_a

    # Record an account-less global event and an acc_b event
    record_desk_sync_event(
        db_session,
        event_type="system.updated",
        account_id=None,
        conversation_id=None,
        source="global_admin_op",
        payload={"secret": "GLOBAL_ADMIN_ONLY"},
        commit=True,
        defer_broadcast=False,
    )
    record_desk_sync_event(
        db_session,
        event_type="message.created",
        account_id=ids["acc_b"],
        conversation_id=ids["conv_b"],
        source="zalo",
        payload={"content_text": "SECRET_ACC_B_MSG"},
        commit=True,
        defer_broadcast=False,
    )
    record_desk_sync_event(
        db_session,
        event_type="message.created",
        account_id=ids["acc_a"],
        conversation_id=ids["conv_a"],
        source="zalo",
        payload={"content_text": "VISIBLE_ACC_A_MSG"},
        commit=True,
        defer_broadcast=False,
    )

    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {tok_a}"}
    try:
        # /sync guards account-less and acc_b events
        sync_res = client.get("/api/desk/v1/sync?after_cursor=0", headers=h_a)
        assert sync_res.status_code == 200
        raw_sync = json.dumps(sync_res.json(), ensure_ascii=False)
        assert "VISIBLE_ACC_A_MSG" in raw_sync
        assert "GLOBAL_ADMIN_ONLY" not in raw_sync
        assert "SECRET_ACC_B_MSG" not in raw_sync
        assert client.get(f"/api/desk/v1/sync?conversation_id={ids['conv_b']}", headers=h_a).status_code == 403

        # Open live SSE stream -> revoke session -> emit event on acc_a -> must receive auth_revoked and ZERO data!
        async def _run_sse_revocation() -> list[str]:
            from starlette.requests import Request as StarletteRequest

            req = StarletteRequest(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/desk/v1/stream",
                    "headers": [(b"authorization", f"Bearer {tok_a}".encode("utf-8"))],
                    "query_string": b"",
                }
            )
            principal = authenticate_desk_principal(req, db_session, is_mutation=False)
            resp = desk_sse_stream_endpoint(
                once=False, after_cursor=0 if replay else None, principal=principal, db=db_session,
            )
            gen = resp.body_iterator
            frames: list[str] = []
            # 1. Read initial connected frame
            first = await gen.__anext__()
            frames.append(first if isinstance(first, str) else first.decode("utf-8"))

            # 2. Revoke the session while SSE stream is open, then publish a sensitive acc_a event
            if policy_change:
                update_desk_user_policy(db_session, user_a.id, allowed_account_ids=[ids["acc_b"]])
            else:
                revoke_desk_session(db_session, sess_a.id)
            publish_inbox_event(
                conv_id=ids["conv_a"],
                source="zalo",
                event_type="message.created",
                imported=1,
                cursor=9999,
                sync_event={
                    "cursor": 9999,
                    "event_type": "message.created",
                    "conversation_id": ids["conv_a"],
                    "account_id": ids["acc_a"],
                    "data": {"content_text": "POST_REVOKE_LEAK_FORBIDDEN"},
                },
            )
            async for chunk in gen:
                frames.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
            return frames

        sse_frames = asyncio.run(_run_sse_revocation())
        joined = "\n".join(sse_frames)
        assert ("PERMISSIONS_CHANGED" if policy_change else "auth_revoked") in joined
        denied = client.get(f"/api/desk/v1/threads/{ids['conv_a']}/messages", headers=h_a)
        assert denied.status_code in (401, 403)
        assert "POST_REVOKE_LEAK_FORBIDDEN" not in joined
        assert "VISIBLE_ACC_A_MSG" not in joined
    finally:
        app.dependency_overrides.clear()


def test_versioned_takeover_conflict_and_stale_send_rejected_across_desk_and_web(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    u1, _, tok1 = create_desk_user(
        db_session,
        username="sale_race_1",
        display_name="Sale 1",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    u2, _, tok2 = create_desk_user(
        db_session,
        username="sale_race_2",
        display_name="Sale 2",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    assert tok1 and tok2

    client = _make_client(db_session)
    h_master = {"Authorization": "Bearer p11-master-secret"}
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}
    try:
        # Both Sales attempt to claim conv_a at expected_handoff_version=1 -> first wins, second gets 409
        r1 = client.post(
            f"/api/desk/v1/threads/{ids['conv_a']}/claim",
            headers=h1,
            json={"expected_handoff_version": 1},
        )
        assert r1.status_code == 200
        assert r1.json()["handoff_version"] == 2
        assert r1.json()["assignment"]["assigned_user_id"] == u1.id

        r2 = client.post(
            f"/api/desk/v1/threads/{ids['conv_a']}/claim",
            headers=h2,
            json={"expected_handoff_version": 1},
        )
        assert r2.status_code == 409

        # Sale 2 trying to send while Sale 1 owns HUMAN_ACTIVE -> 409 (and stale expected_handoff_version -> 409)
        r_stale_send = client.post(
            f"/api/desk/v1/threads/{ids['conv_a']}/send",
            headers=h2,
            json={"text": "Tin gửi trễ", "expected_handoff_version": 1},
        )
        assert r_stale_send.status_code == 409

        r_other_owner_send = client.post(
            f"/api/desk/v1/threads/{ids['conv_a']}/send",
            headers=h2,
            json={"text": "Tin gửi chen ngang", "expected_handoff_version": 2},
        )
        assert r_other_owner_send.status_code == 409

        # Web /api/chat/{id}/assign-sale with stale expected_handoff_version=1 -> 409; with current version=2 -> 200
        inbox_res = client.get("/inbox", headers=h_master)
        csrf_m = re.search(r'name="csrf_token"\s+value="([^"]+)"', inbox_res.text)
        assert csrf_m is not None
        csrf_tok = csrf_m.group(1)

        r_web_stale = client.post(
            f"/api/chat/{ids['conv_a']}/assign-sale",
            headers={**h_master, "Accept": "application/json"},
            data={"csrf_token": csrf_tok, "target_user_id": u2.id, "expected_handoff_version": "1"},
        )
        assert r_web_stale.status_code == 409

        r_web_ok = client.post(
            f"/api/chat/{ids['conv_a']}/assign-sale",
            headers={**h_master, "Accept": "application/json"},
            data={"csrf_token": csrf_tok, "target_user_id": u2.id, "expected_handoff_version": "2"},
        )
        assert r_web_ok.status_code == 200
        assert r_web_ok.json()["handoff_version"] == 3
        assert r_web_ok.json()["assignment"]["assigned_user_id"] == u2.id
    finally:
        app.dependency_overrides.clear()


def test_operator_settings_policy_update_requires_auth_csrf_and_exposes_no_tokens(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    user_a, _, raw_tok = create_desk_user(
        db_session,
        username="sale_cfg_ui",
        display_name="Sale Config UI",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    assert raw_tok

    client = _make_client(db_session)
    h_master = {"Authorization": "Bearer p11-master-secret"}
    try:
        # Unauthenticated request rejected (401)
        assert client.post(f"/api/settings/desk-users/{user_a.id}/policy").status_code == 401

        settings_res = client.get("/settings", headers=h_master)
        assert settings_res.status_code == 200
        # Raw tokens are NEVER exposed on /settings
        assert raw_tok not in settings_res.text
        assert "p11-master-secret" not in settings_res.text

        csrf_m = re.search(r'name="csrf_token"\s+value="([^"]+)"', settings_res.text)
        assert csrf_m is not None
        csrf_tok = csrf_m.group(1)

        # Missing CSRF rejected (403)
        assert (
            client.post(
                f"/api/settings/desk-users/{user_a.id}/policy",
                headers=h_master,
                data={"allowed_accounts_csv": ids["acc_b"], "account_scope_mode": "EXPLICIT"},
                follow_redirects=False,
            ).status_code
            == 403
        )

        # Valid CSRF updates policy to acc_b + view-only
        upd = client.post(
            f"/api/settings/desk-users/{user_a.id}/policy",
            headers=h_master,
            data={
                "csrf_token": csrf_tok,
                "allowed_accounts_csv": ids["acc_b"],
                "account_scope_mode": "EXPLICIT",
                "perm_view": "true",
            },
            follow_redirects=False,
        )
        assert upd.status_code == 303
        assert raw_tok not in (upd.headers.get("location") or "")

        h_sale = {"Authorization": f"Bearer {raw_tok}"}
        assert client.get(f"/api/desk/v1/threads/{ids['conv_a']}/messages", headers=h_sale).status_code == 403
        assert client.get(f"/api/desk/v1/threads/{ids['conv_b']}/messages", headers=h_sale).status_code == 200
        assert client.post(f"/api/desk/v1/threads/{ids['conv_b']}/send", headers=h_sale, json={"text": "Hi"}).status_code == 403

        # Also verify update_desk_user_policy bumps policy_version
        _, pol = update_desk_user_policy(
            db_session,
            user_a.id,
            allowed_account_ids=[],
            explicit_account_scope=True,
            permissions={"view": True},
        )
        assert pol.policy_version >= 3
        assert client.get(f"/api/desk/v1/threads/{ids['conv_b']}/messages", headers=h_sale).status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_b1_b4_restricted_admin_cannot_self_elevate_touch_owner_or_resolve_other_account_uncertain(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.models import OutboundDispatch, Task, TaskOrigin, TaskStatus, TaskType

    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    owner_u, owner_sess, _ = create_desk_user(
        db_session,
        username="owner_real",
        display_name="Real Owner",
        role="OWNER",
    )
    res_admin, _, tok_admin = create_desk_user(
        db_session,
        username="admin_restricted_a",
        display_name="Restricted Admin A",
        role="ADMIN",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": True,
            "assign": True,
            "ai": False,
            "admin": True,
            "export": False,
        },
    )
    sale_b, _, _ = create_desk_user(
        db_session,
        username="sale_only_b",
        display_name="Sale Only B",
        role="SALE",
        allowed_account_ids=[ids["acc_b"]],
        explicit_account_scope=True,
    )
    assert owner_sess and tok_admin

    # Seed an UNCERTAIN task on acc_b (outside restricted admin's scope)
    unc_task = Task(
        id="tsk_p11_unc_b",
        account_id=ids["acc_b"],
        conversation_id=ids["conv_b"],
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.UNCERTAIN.value,
        idempotency_key="idem_p11_unc_b",
        payload_json="{}",
        created_at=utcnow(),
    )
    unc_disp = OutboundDispatch(
        dispatch_id="dsp_p11_unc_b",
        task_id=unc_task.id,
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_b"],
        source_id="src_p11_unc_b",
        delivery_status="uncertain",
        created_at=utcnow(),
    )
    db_session.add(unc_task)
    db_session.flush()
    db_session.add(unc_disp)
    db_session.commit()

    client = _make_client(db_session)
    h_adm = {"Authorization": f"Bearer {tok_admin}"}
    h_master = {"Authorization": "Bearer p11-master-secret"}
    try:
        # B1: Self-elevation blocked
        assert (
            client.patch(
                f"/api/desk/v1/admin/users/{res_admin.id}/policy",
                headers=h_adm,
                json={
                    "role": "OWNER",
                    "explicit_account_scope": False,
                    "allowed_account_ids": [],
                    "permissions": {"view": True, "admin": True, "export": True},
                },
            ).status_code
            == 403
        )
        # Cannot create OWNER or widen scope or grant export/view_phone
        assert (
            client.post(
                "/api/desk/v1/admin/users",
                headers=h_adm,
                json={"username": "rogue_owner", "display_name": "Rogue", "role": "OWNER"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/desk/v1/admin/users",
                headers=h_adm,
                json={
                    "username": "rogue_export",
                    "display_name": "Rogue",
                    "role": "SALE",
                    "allowed_account_ids": [ids["acc_a"]],
                    "explicit_account_scope": True,
                    "permissions": {"view": True, "export": True},
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/desk/v1/admin/users",
                headers=h_adm,
                json={
                    "username": "rogue_scope",
                    "display_name": "Rogue",
                    "role": "SALE",
                    "allowed_account_ids": [ids["acc_b"]],
                    "explicit_account_scope": True,
                    "permissions": {"view": True},
                },
            ).status_code
            == 403
        )
        # Cannot mint/revoke OWNER or out-of-scope user
        assert client.post(f"/api/desk/v1/admin/users/{owner_u.id}/tokens", headers=h_adm, json={}).status_code == 403
        assert client.post(f"/api/desk/v1/admin/users/{owner_u.id}/revoke-all", headers=h_adm, json={}).status_code == 403
        assert client.post(f"/api/desk/v1/admin/sessions/{owner_sess.id}/revoke", headers=h_adm).status_code == 403
        assert client.post(f"/api/desk/v1/admin/users/{sale_b.id}/tokens", headers=h_adm, json={}).status_code == 403

        # Listing users hides OWNER and out-of-scope Sale B
        listed_ids = {u["id"] for u in client.get("/api/desk/v1/admin/users", headers=h_adm).json()["users"]}
        assert owner_u.id not in listed_ids
        assert sale_b.id not in listed_ids

        # B4: Restricted admin cannot resolve UNCERTAIN on unauthorized acc_b
        assert (
            client.post(
                f"/api/desk/v1/threads/{ids['conv_b']}/resolve-uncertain",
                headers=h_adm,
                json={"task_id": unc_task.id, "expected_status": "UNCERTAIN", "resolution": "FAILED"},
            ).status_code
            == 403
        )
        # Unrestricted master owner CAN still resolve acc_b UNCERTAIN
        assert (
            client.post(
                f"/api/desk/v1/threads/{ids['conv_b']}/resolve-uncertain",
                headers=h_master,
                json={"task_id": unc_task.id, "expected_status": "UNCERTAIN", "resolution": "FAILED"},
            ).status_code
            == 200
        )
    finally:
        app.dependency_overrides.clear()


def test_b2_queued_desk_send_reauthorized_before_dispatch_and_relay_and_uncertain_untouched(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task, release_account_lock
    from app.core.models import OutboundDispatch, Task, TaskOrigin, TaskStatus, TaskType

    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    # Mark conn_p11_a as relay_mode so send queues without immediate local transport
    conn_a = db_session.get(ExternalConnection, "conn_p11_a")
    assert conn_a is not None
    conn_a.meta_json = json.dumps({"relay_mode": True, "api_port": 17890})
    db_session.commit()

    sale_a, sess_a, tok_a = create_desk_user(
        db_session,
        username="sale_b2_a",
        display_name="Sale B2 A",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    assert sess_a and tok_a

    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {tok_a}"}
    try:
        from sqlalchemy import event

        from app.core.desk_collab import ConversationAssignment

        committed_senders = []

        def observe_first_commit(session):
            queued = session.query(Task).filter_by(idempotency_key=f"desk:{ids['conv_a']}:req_b2_1").first()
            if queued:
                body = json.loads(queued.payload_json)
                assignment = session.get(ConversationAssignment, ids["conv_a"])
                assert assignment and assignment.assigned_user_id == sale_a.id
                committed_senders.append((body.get("submitted_by_user_id"), body.get("submitted_by_session_id")))

        event.listen(db_session, "before_commit", observe_first_commit)
        try:
            r_send = client.post(
                f"/api/desk/v1/threads/{ids['conv_a']}/send",
                headers=h_a,
                json={"text": "Tin đang chờ gửi", "client_request_id": "req_b2_1"},
            )
        finally:
            event.remove(db_session, "before_commit", observe_first_commit)
        assert committed_senders and committed_senders[0] == (sale_a.id, sess_a.id)
        assert r_send.status_code == 200, r_send.text
        task_id = r_send.json()["created_task_id"]
        queued_task = db_session.get(Task, task_id)
        assert queued_task is not None
        assert tok_a not in (queued_task.payload_json or "")
        payload_obj = json.loads(queued_task.payload_json or "{}")
        assert payload_obj["submitted_by_user_id"] == sale_a.id
        assert payload_obj["submitted_by_session_id"] == sess_a.id

        # Revoke Sale A's session BEFORE dispatch -> authorize_dispatch must reject & cancel!
        revoke_desk_session(db_session, sess_a.id)
        lock = acquire_account_lock(db_session, ids["acc_a"], "w_b2", ttl_seconds=30, fence_callback=lambda *_: True)
        assert lock is not None
        leased = lease_next_task(db_session, ids["acc_a"], "w_b2", lease_seconds=30, allowed_types=[TaskType.MESSENGER_SEND.value])
        assert leased is not None and leased.task_id == task_id
        ok, reason = authorize_dispatch(db_session, leased.task_id, "w_b2", leased.lease_generation, lock.lock_generation)
        release_account_lock(db_session, ids["acc_a"], "w_b2", lock.lock_generation, fence_callback=lambda *_: True)
        assert ok is False
        assert reason == "DESK_SESSION_REVOKED"

        db_session.expire_all()
        reloaded = db_session.get(Task, task_id)
        assert reloaded is not None and reloaded.status == TaskStatus.CANCELLED_STALE.value

        # Verify a pre-existing non-Desk HUMAN manual task (no submitted_by_user_id) STILL authorizes
        manual_task = Task(
            id="tsk_manual_legacy_b2",
            account_id=ids["acc_a"],
            conversation_id=ids["conv_a"],
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.PENDING.value,
            idempotency_key="idem_manual_b2",
            payload_json=json.dumps({"text": "Manual web reply"}),
            created_at=utcnow(),
        )
        manual_disp = OutboundDispatch(
            dispatch_id="dsp_manual_b2",
            task_id=manual_task.id,
            channel_type=ChannelType.ZALO.value,
            account_id=ids["acc_a"],
            source_id="src_manual_b2",
            delivery_status="queued",
            created_at=utcnow(),
        )
        db_session.add(manual_task)
        db_session.flush()
        db_session.add(manual_disp)
        db_session.commit()

        lock2 = acquire_account_lock(db_session, ids["acc_a"], "w_b2_2", ttl_seconds=30, fence_callback=lambda *_: True)
        assert lock2 is not None
        leased2 = lease_next_task(db_session, ids["acc_a"], "w_b2_2", lease_seconds=30, allowed_types=[TaskType.MESSENGER_SEND.value])
        assert leased2 is not None and leased2.task_id == manual_task.id
        ok2, _ = authorize_dispatch(db_session, leased2.task_id, "w_b2_2", leased2.lease_generation, lock2.lock_generation)
        release_account_lock(db_session, ids["acc_a"], "w_b2_2", lock2.lock_generation, fence_callback=lambda *_: True)
        assert ok2 is True
    finally:
        app.dependency_overrides.clear()


def test_b3_b5_b6_zalo_ensure_thread_redacts_uniform_403_existence_and_web_inbox_renders_handoff_version(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p11-master-secret")
    ids = _seed_two_accounts_with_media_and_phones(db_session)

    _, _, host_token = create_desk_user(
        db_session,
        username="restricted_host",
        display_name="Restricted Host",
        role="ADMIN",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": False,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )
    _, _, tok_a = create_desk_user(
        db_session,
        username="sale_b3_a",
        display_name="Sale B3 A",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": False,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )
    assert tok_a
    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_master = {"Authorization": "Bearer p11-master-secret"}
    try:
        # B3: zalo/ensure-thread applies phone, attachment, AI redaction & capabilities
        ens = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=h_a,
            json={
                "uin": "100011",
                "thread_id": "77001122",
                "thread_name": "Anh Nam 0912345678",
                "is_group": False,
                "messages": [],
            },
        )
        assert ens.status_code == 403
        assert ens.json()["detail"] == "HOST_ROLE_REQUIRED"
        ens = client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers={"Authorization": f"Bearer {host_token}"},
            json=json.loads(ens.request.content),
        )
        assert ens.status_code == 200, ens.text
        ens_body = ens.json()
        assert "0912345678" not in json.dumps(ens_body, ensure_ascii=False)
        assert ens_body["thread"]["ai_draft_text"] == ""
        assert ens_body["thread"]["capabilities"]["approve_draft"] is False
        assert ens_body["messages"][0]["media_urls"] == []
        assert ens_body["messages"][0]["attachments"][0]["access_denied"] is True

        # B5: Unauthorized vs nonexistent thread are indistinguishable (both 403) for restricted Sale
        r_other = client.get(f"/api/desk/v1/threads/{ids['conv_b']}/messages", headers=h_a)
        r_missing = client.get("/api/desk/v1/threads/conv_does_not_exist_999/messages", headers=h_a)
        assert r_other.status_code == 403
        assert r_missing.status_code == 403
        assert r_other.json()["detail"] == r_missing.json()["detail"] == "ACCOUNT_FORBIDDEN"
        # Unrestricted master still gets 404 for nonexistent
        assert client.get("/api/desk/v1/threads/conv_does_not_exist_999/messages", headers=h_master).status_code == 404

        # B6: Web /inbox HTML and /api/inbox/live include handoff_version
        inbox_html = client.get("/inbox", headers=h_master)
        assert inbox_html.status_code == 200
        assert 'data-conv-handoff-version="1"' in inbox_html.text
        live_json = client.get("/api/inbox/live", headers=h_master).json()
        conv_a_live = next(c for c in live_json["conversations"] if c["id"] == ids["conv_a"])
        assert conv_a_live["handoff_version"] == 1
    finally:
        app.dependency_overrides.clear()


def test_p32_shared_long_and_disjoint_quyet_no_host_or_admin(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "p32-offline-master")
    ids = _seed_two_accounts_with_media_and_phones(db_session)
    client = _make_client(db_session)
    base = "/api/desk/v1"
    try:
        for name, own, other in (("long_a", "a", "b"), ("long_b", "a", "b"), ("quyet_c", "b", "a")):
            user, _, token = create_desk_user(
                db_session, username=name, display_name=name, role="SALE",
                allowed_account_ids=[ids[f"acc_{own}"]], explicit_account_scope=True,
                permissions={"view": True, "send": True, "read_attachments": True, "admin": True},
            )
            h = {"Authorization": f"Bearer {token}"}
            assert client.get(f"{base}/admin/users", headers=h).status_code == 403
            policy_url = f"{base}/admin/users/{user.id}/policy"
            grants = {"permissions": {"view": True, "send": True, "read_attachments": True, "admin": True}}
            assert client.patch(policy_url, headers=h, json=grants).status_code == 403
            patched = client.patch(
                policy_url, headers={"Authorization": "Bearer p32-offline-master"}, json=grants,
            )
            assert patched.status_code == 200, patched.text
            assert client.get(f"{base}/me", headers=h).json()["user"]["permissions"]["admin"] is False
            assert client.get(f"{base}/admin/users", headers=h).status_code == 403
            for route, payload in (
                ("events", {"uin": "100011", "messages": []}),
                ("ensure-thread", {"uin": "100011", "thread_id": "77001122"}),
                ("auto-bind", {"uin": "100011"}),
                ("outbound-lease", {"uin": "100011", "lease_seconds": 30}),
                ("outbound-complete", {
                    "uin": "100011", "task_id": "fake", "task_lease_generation": 1,
                    "account_lock_generation": 1, "outcome": "FAILED", "error_message": "offline",
                }),
            ):
                response = client.post(f"{base}/zalo/{route}", headers=h, json=payload)
                assert response.status_code == 403
                assert response.json()["detail"] == "HOST_ROLE_REQUIRED"
            rows = client.get(f"{base}/threads", headers=h).json()["threads"]
            assert [row["id"] for row in rows] == [ids[f"conv_{own}"]]
            for suffix in ("messages", "sales-context"):
                path = f"{base}/threads/{ids[f'conv_{other}']}/{suffix}"
                assert client.get(path, headers=h).status_code == 403
            assert client.get(f"{base}/media/{ids[f'asset_{other}']}/bytes", headers=h).status_code == 403
            assert client.get(f"{base}/media/{ids[f'asset_{own}']}/bytes", headers=h).status_code == 200
    finally:
        app.dependency_overrides.clear()
