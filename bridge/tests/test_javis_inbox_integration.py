"""Offline regression tests for Javis OS Chatbox v5 mechanisms integrated into CitiLap Auto (/inbox)."""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event
from sqlalchemy.orm import Session

import app.api as api_mod
import app.api.state as api_state
from app.api.auth import CSRF_COOKIE_NAME
from app.autosale.inbox_pro import (
    cache_inbound_remote_image,
    compute_conversation_who_state,
    get_account_yield_minutes,
    get_conversation_yield_map,
    get_conversation_yield_until,
    is_conversation_human_yielding,
    is_likely_channel_auto_greeting,
    record_human_yield_window,
    save_uploaded_media_asset,
    set_account_yield_minutes,
    sniff_image_mime,
    summarize_who_counts,
)
from app.connectors.meta_graph import (
    _explain_meta_error,
    extract_meta_referral_and_story_note,
    ingest_meta_webhook_payload,
)
from app.connectors.pancake_chat import (
    ingest_pancake_webhook_payload,
    pancake_reply_conversation,
)
from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    CustomerProfile,
    HandoffState,
    KBExample,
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
from app.core.worker import AccountWorkerOrchestrator


def _make_png_bytes(color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 48), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _seed_inbox_account(
    db: Session,
    *,
    account_id: str = "acc_javis_1",
    channel_type: str = ChannelType.FANPAGE.value,
    messenger_mode: str = MessengerMode.AI_AUTO.value,
) -> Account:
    acc = Account(
        id=account_id,
        name="Fanpage CitiLap Test",
        channel_type=channel_type,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=messenger_mode,
        chatwoot_inbox_id=None,
    )
    db.add(acc)
    db.commit()
    return acc


def test_inbox_yield_batch_matches_single_reads_in_one_query(db_session: Session) -> None:
    ids = ["long" * 16, "a:b", "not-set"] + [str(i) for i in range(297)]
    for cid in ids[:2]:
        record_human_yield_window(db_session, cid, minutes=10)
    expected = {cid: get_conversation_yield_until(db_session, cid) for cid in ids[:3]}
    calls = []

    def count(*args):
        calls.append(1)

    conn = db_session.connection()
    event.listen(conn, "before_cursor_execute", count)
    try:
        assert get_conversation_yield_map(db_session, []) == {}
        result = get_conversation_yield_map(db_session, ids)
    finally:
        event.remove(conn, "before_cursor_execute", count)
    assert len(calls) == 1
    assert {cid: result[cid] for cid in ids[:3]} == expected
    assert result["a:b"] and result[ids[0]] and result["not-set"] is None


def test_who_state_and_flexible_human_yield_cooldown(db_session: Session) -> None:
    acc = _seed_inbox_account(db_session, account_id="acc_who_1")
    conv_wait = Conversation(
        id="conv_who_wait",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:p1:u1",
        customer_name="Anh Minh",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.WAITING_HUMAN.value,
    )
    conv_ai = Conversation(
        id="conv_who_ai",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:p1:u2",
        customer_name="Chị Lan",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.AI_AUTO.value,
    )
    conv_owner = Conversation(
        id="conv_who_owner",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:p1:u3",
        customer_name="Anh Tuấn",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add_all([conv_wait, conv_ai, conv_owner])
    db_session.commit()

    st_wait = compute_conversation_who_state(conv_wait, account=acc, is_unread=True)
    st_ai = compute_conversation_who_state(conv_ai, account=acc)
    st_owner = compute_conversation_who_state(conv_owner, account=acc)
    assert st_wait["who"] == "you"
    assert st_ai["who"] == "ai"
    assert st_owner["who"] == "owner"

    counts = summarize_who_counts([st_wait, st_ai, st_owner])
    assert counts == {"all": 3, "you": 1, "ai": 1, "owner": 1, "log": 0}

    # Default yield policy is -1 (permanent takeover to preserve existing CitiLap behavior)
    assert get_account_yield_minutes(db_session, acc.id) == -1

    # Switch to 10-minute cooldown (Javis OS style)
    saved = set_account_yield_minutes(db_session, acc.id, 10)
    assert saved == 10
    assert get_account_yield_minutes(db_session, acc.id) == 10

    # Auto-greeting echo within <10s of customer message must NOT trigger staff yield
    cust_msg = Message(
        id="msg_cust_1",
        conversation_id=conv_ai.id,
        channel_type=conv_ai.channel_type,
        account_id=acc.id,
        external_msg_id="ext_c1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Shop ơi tư vấn giúp mình",
        created_at=utcnow() - timedelta(seconds=3),
    )
    db_session.add(cust_msg)
    db_session.commit()
    assert is_likely_channel_auto_greeting(db_session, conv_ai.id) is True


def test_inbound_image_cache_magic_sniff_and_ssrf_redirect_guard(tmp_path: Path, monkeypatch: Any) -> None:
    import app.autosale.inbox_pro as inbox_pro_mod

    monkeypatch.setattr(inbox_pro_mod, "INBOUND_MEDIA_CACHE_DIR", tmp_path)
    png_bytes = _make_png_bytes((40, 200, 90))
    assert sniff_image_mime(png_bytes) == "image/png"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "evil-redirect.example.com" in url_str:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret.png"})
        return httpx.Response(
            200,
            headers={"Content-Type": "application/octet-stream"},
            content=png_bytes,
        )

    transport = httpx.MockTransport(_mock_handler)
    with httpx.Client(transport=transport) as mock_client:
        # 1. Valid CDN image served as octet-stream (common on Zalo/FB) -> sniffed as PNG & cached locally
        local_url, err_ok = cache_inbound_remote_image("https://cdn.example.com/zalo_raw_blob", client=mock_client)
        assert err_ok == ""
        assert local_url is not None
        assert local_url.startswith("/api/media/inbound/")
        assert local_url.endswith(".png")
        cached_name = local_url.rsplit("/", 1)[-1]
        assert (tmp_path / cached_name).is_file()

        # 2. Redirect to loopback IP -> blocked by SSRF hop-by-hop check!
        blocked, err_blk = cache_inbound_remote_image("https://evil-redirect.example.com/img.png", client=mock_client)
        assert blocked is None
        assert err_blk != ""


def test_meta_referral_error_codes_and_pancake_zalo_attachments(db_session: Session, monkeypatch: Any) -> None:
    # 1. Meta error explanation in clear Vietnamese
    err_24h = _explain_meta_error({"error": {"code": 10, "error_subcode": 2018278, "message": "Outside 24h"}})
    assert "24 giờ" in err_24h
    err_priv = _explain_meta_error({"error": {"code": 10900, "message": "Already replied"}})
    assert "nhắn riêng" in err_priv.lower()

    # 2. Meta Ads / m.me referral & Story reply extraction
    note = extract_meta_referral_and_story_note(
        {
            "referral": {
                "source": "ADS",
                "ad_id": "ad_9988",
                "ref": "camp_thinkpad",
                "ads_context_data": {"ad_title": "Xả kho ThinkPad T14"},
            },
            "message": {"reply_to": {"story": {"url": "https://cdn.fbsbx.com/story1.jpg"}}},
        }
    )
    assert "Xả kho ThinkPad T14" in note
    assert "camp_thinkpad" in note
    assert "Story" in note

    # 3. Meta webhook with referral + 30m yield policy when external Sale replies on Page
    from app.config import settings
    from app.connectors.secrets_store import encrypt_credentials_dict
    from app.core.models import ExternalConnection

    acc = _seed_inbox_account(db_session, account_id="acc_meta_ref")
    db_session.add(
        ExternalConnection(
            id="conn_meta_123",
            connector_type="meta_page",
            external_id="page_123",
            label="Fanpage CitiLap",
            account_id=acc.id,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            credentials_encrypted="",
        )
    )
    db_session.commit()
    set_account_yield_minutes(db_session, acc.id, 30)

    res_in = ingest_meta_webhook_payload(
        db_session,
        {
            "object": "page",
            "entry": [
                {
                    "id": "page_123",
                    "messaging": [
                        {
                            "sender": {"id": "psid_cust_9"},
                            "recipient": {"id": "page_123"},
                            "timestamp": 1700000000000,
                            "referral": {"source": "SHORTLINK", "ref": "zalo_bio"},
                            "message": {"mid": "m_in_1", "text": " Shop còn ThinkPad T14 không? "},
                        }
                    ],
                }
            ],
        },
    )
    assert res_in["ingested_messages"] == 1
    conv = db_session.query(Conversation).filter(Conversation.account_id == acc.id).first()
    assert conv is not None
    conv.handoff_state = HandoffState.AI_AUTO.value

    # Backdate customer message >10s so external staff echo is treated as real human reply (not <10s auto-greeting)
    first_cust_msg = db_session.query(Message).filter(Message.conversation_id == conv.id).first()
    assert first_cust_msg is not None
    assert "zalo_bio" in first_cust_msg.content_text
    first_cust_msg.created_at = utcnow() - timedelta(seconds=30)
    db_session.commit()

    # External human echo 30 seconds later -> keeps AI_AUTO and sets 30m yield window!
    ingest_meta_webhook_payload(
        db_session,
        {
            "object": "page",
            "entry": [
                {
                    "id": "page_123",
                    "messaging": [
                        {
                            "sender": {"id": "page_123"},
                            "recipient": {"id": "psid_cust_9"},
                            "timestamp": 1700000030000,
                            "message": {"mid": "m_echo_staff_1", "is_echo": True, "text": "Dạ chào anh, em gửi cấu hình ạ"},
                        }
                    ],
                }
            ],
        },
    )
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert is_conversation_human_yielding(db_session, conv.id) is True
    assert get_conversation_yield_until(db_session, conv.id) is not None

    # 4. Pancake webhook attachment preservation + outbound internal tag stripping
    pk_res = ingest_pancake_webhook_payload(
        db_session,
        {
            "page_id": "pk_page_1",
            "conversation_id": "pk_conv_77",
            "customer_name": "Khách Pancake",
            "message": {
                "id": "pk_m_1",
                "message": "",
                "attachments": [{"type": "photo", "url": "https://statics.pancake.vn/p1/laptop.jpg"}],
            },
        },
    )
    assert pk_res["ingested"] == 1
    pk_msg = db_session.query(Message).filter(Message.external_msg_id == "pk_pk_page_1_pk_m_1").first()
    assert pk_msg is not None
    assert "[Ảnh đính kèm: Ảnh Pancake](https://statics.pancake.vn/p1/laptop.jpg)" in pk_msg.content_text

    asset = save_uploaded_media_asset(
        db_session,
        folder_id="ALL",
        raw_bytes=_make_png_bytes(),
        original_filename="thinkpad_real.png",
        title="ThinkPad X1",
    )
    pk_conn = ExternalConnection(
        id="conn_pk_1",
        connector_type="pancake_chat",
        external_id="pk_page_1",
        label="Pancake CitiLap",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict(
            {"page_id": "pk_page_1", "page_access_token": "pk_tok_test"}
        ),
    )
    db_session.add(pk_conn)
    db_session.commit()
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://bridge.citilap.vn")

    captured_pk_json: dict[str, Any] = {}

    def _pk_send_handler(req: httpx.Request) -> httpx.Response:
        captured_pk_json.update(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"success": True, "id": "pk_sent_99"})

    with httpx.Client(transport=httpx.MockTransport(_pk_send_handler)) as pk_client:
        out_pk = pancake_reply_conversation(
            db_session,
            conversation_id="pk_conv_77",
            message=f"Dạ ảnh máy đây ạ\n[Ảnh đính kèm: ThinkPad X1](/api/media/files/{asset.id})",
            connection_id=pk_conn.id,
            allow_human_active=True,
            client=pk_client,
        )
    assert out_pk["ok"] is True
    assert "/api/media/files/" not in captured_pk_json["message"]
    assert len(captured_pk_json["content_urls"]) == 1
    assert captured_pk_json["content_urls"][0].startswith("https://")
    assert asset.id in captured_pk_json["content_urls"][0]

    # 5. Zalo captionless photo sync + outbound image dispatch via worker
    zalo_acc = _seed_inbox_account(db_session, account_id="acc_zalo_1", channel_type=ChannelType.ZALO.value)
    zl_conn = ExternalConnection(
        id="conn_zl_1",
        connector_type="zalo_personal",
        external_id="zl_own_1",
        label="Zalo Sale 1",
        account_id=zalo_acc.id,
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        home_dir=str(Path.cwd()),
        credentials_encrypted="",
    )
    db_session.add(zl_conn)
    db_session.commit()

    zl_sync = sync_zalo_messages_to_inbox(
        db_session,
        connection_id=zl_conn.id,
        raw_messages=[
            {
                "threadId": "zl_u_88",
                "msgId": "zl_m_photo_1",
                "dName": "Anh Hải Zalo",
                "content": "",
                "msgType": "chat.photo",
                "thumb": "https://zalo-photo.zadn.vn/photo_test.jpg",
                "ts": 1732840000000,
                "isSelf": False,
            }
        ],
    )
    assert zl_sync["imported_messages"] == 1
    zl_conv = db_session.query(Conversation).filter(Conversation.account_id == zalo_acc.id).first()
    assert zl_conv is not None
    zl_msg = db_session.query(Message).filter(Message.conversation_id == zl_conv.id).first()
    assert zl_msg is not None
    assert "[Ảnh đính kèm: Ảnh Zalo](https://zalo-photo.zadn.vn/photo_test.jpg)" in zl_msg.content_text

    # Test Zalo outbound task sending both stripped text AND local MediaAsset image
    zl_task = Task(
        id="tsk_zl_img_1",
        account_id=zalo_acc.id,
        conversation_id=zl_conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="idem_zl_img_1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(
            {
                "text": f"Em gửi ảnh máy thật ạ\n[Ảnh đính kèm: ThinkPad X1](/api/media/files/{asset.id})",
                "media_asset_ids": [asset.id],
            },
            ensure_ascii=False,
        ),
    )
    db_session.add(zl_task)
    db_session.commit()

    sent_texts: list[str] = []
    sent_imgs: list[str] = []
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.zalo_send_message",
        lambda db, *, thread_id, message, **kw: sent_texts.append(message) or {"ok": True, "message_id": "zl_out_txt_1"},
    )
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.zalo_send_image",
        lambda db, *, thread_id, image_path, caption="", **kw: sent_imgs.append(str(image_path)) or {"ok": True, "message_id": "zl_out_img_1"},
    )

    orch = AccountWorkerOrchestrator()
    tick_res = orch.run_account_tick(db_session, account_id=zalo_acc.id)
    assert tick_res["ok"] is True
    db_session.refresh(zl_task)
    assert zl_task.status == TaskStatus.SUCCEEDED.value
    assert sent_texts == ["Em gửi ảnh máy thật ạ"]
    assert len(sent_imgs) == 1 and sent_imgs[0].endswith(asset.file_name)


def test_inbox_api_delta_sync_guided_draft_profile_yield_and_private_reply(
    db_session: Session,
    monkeypatch: Any,
) -> None:
    from app.config import settings
    from app.db import get_db

    monkeypatch.setattr(settings, "admin_api_token", "tok_javis_qa")
    acc = _seed_inbox_account(db_session, account_id="acc_api_1", messenger_mode=MessengerMode.AI_DRAFT.value)
    acc.meta_page_id = "page_api_1"
    acc.meta_access_token = "tok_page_test"
    conv = Conversation(
        id="conv_api_cmt_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:page_api_1:post_9:cmt_55",
        customer_name="Khách Bình Luận",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.AI_DRAFT.value,
        context_version=2,
    )
    m1 = Message(
        id="m_api_1",
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        account_id=acc.id,
        external_msg_id="ext_m_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Tư vấn giúp anh máy văn phòng bền pin tốt, ship COD về Đà Nẵng thế nào?",
        created_at=utcnow() - timedelta(minutes=2),
    )
    db_session.add_all([conv, m1])
    db_session.commit()

    from tests.conftest import SAMPLE_CATALOG_FIXTURE_ROWS

    api_state.catalog_adapter.set_snapshot_from_rows(SAMPLE_CATALOG_FIXTURE_ROWS, policy_version="policy_v1.0")
    api_mod.app.dependency_overrides[get_db] = lambda: db_session
    headers = {"Authorization": "Bearer tok_javis_qa", "Accept": "application/json"}

    try:
        with TestClient(api_mod.app) as client:
            # Grab CSRF token from /inbox
            r_inbox = client.get("/inbox?who=you", headers={"Authorization": "Bearer tok_javis_qa"})
            assert r_inbox.status_code == 200
            csrf = client.cookies.get(CSRF_COOKIE_NAME) or ""
            assert csrf

            # 1. Initial GET /messages returns latest_cursor, who metadata, and is_fanpage_comment=True
            r_msgs_1 = client.get(f"/api/chat/{conv.id}/messages", headers=headers).json()
            assert r_msgs_1["ok"] is True
            assert r_msgs_1["conversation"]["is_fanpage_comment"] is True
            cursor_1 = r_msgs_1["latest_cursor"]
            assert cursor_1

            # Delta GET with no new messages returns empty list
            r_delta_empty = client.get(f"/api/chat/{conv.id}/messages?after={cursor_1}", headers=headers).json()
            assert r_delta_empty["ok"] is True
            assert r_delta_empty["delta"] is True
            assert r_delta_empty["messages"] == []

            # Insert m2 -> delta GET returns ONLY m2!
            m2 = Message(
                id="m_api_2",
                conversation_id=conv.id,
                channel_type=conv.channel_type,
                account_id=acc.id,
                external_msg_id="ext_m_2",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop có cho kiểm hàng trước khi thanh toán không?",
                created_at=utcnow(),
            )
            db_session.add(m2)
            db_session.commit()

            r_delta_new = client.get(f"/api/chat/{conv.id}/messages?after={cursor_1}", headers=headers).json()
            assert [x["id"] for x in r_delta_new["messages"]] == ["m_api_2"]

            # 2. Save Customer Profile manually + optimistic version conflict check
            r_prof = client.post(
                f"/api/chat/{conv.id}/customer-profile",
                headers=headers,
                data={"csrf_token": csrf, "action": "save", "summary_text": "Xưng hô: anh. Cần ship COD Đà Nẵng."},
            ).json()
            assert r_prof["ok"] is True
            v1 = r_prof["customer_profile"]["version"]
            assert "Đà Nẵng" in r_prof["customer_profile"]["summary_text"]

            r_prof_conflict = client.post(
                f"/api/chat/{conv.id}/customer-profile",
                headers=headers,
                data={
                    "csrf_token": csrf,
                    "action": "save",
                    "summary_text": "Bản cũ bị lỡ nhịp",
                    "expected_version": str(v1 - 1),
                },
            ).json()
            assert r_prof_conflict["conflict"] is True
            prof_row = db_session.query(CustomerProfile).first()
            assert prof_row is not None and "Đà Nẵng" in prof_row.profile_text

            # 3. Guided AI Suggest (`instruction`) + persist_draft + dismiss draft
            r_sug = client.post(
                f"/api/chat/{conv.id}/ai-suggest",
                headers=headers,
                data={
                    "csrf_token": csrf,
                    "instruction": "báo bên em miễn phí ship toàn quốc và được mở hộp kiểm tra trước khi nhận",
                    "persist_draft": "true",
                },
            ).json()
            assert r_sug["ok"] is True
            assert r_sug["draft_text"]

            r_dismiss = client.post(
                f"/api/chat/{conv.id}/draft-dismiss",
                headers=headers,
                data={"csrf_token": csrf},
            ).json()
            assert r_dismiss["ok"] is True

            # 4. Update yield policy to 10 minutes via API
            r_yield = client.post(
                f"/api/chat/{conv.id}/yield-policy",
                headers=headers,
                data={"csrf_token": csrf, "yield_minutes": "10"},
            ).json()
            assert r_yield["ok"] is True
            assert r_yield["yield_minutes"] == 10

            # 5. Fanpage Comment Private Reply (`reply_mode=private_reply`) + `learn_reply=true` (price & PII stripped!)
            private_calls: list[tuple[str, str]] = []
            monkeypatch.setattr(
                "app.connectors.meta_graph.fb_page_private_reply_comment",
                lambda db, *, comment_id, message, page_ref, account_id: (
                    private_calls.append((comment_id, message))
                    or {"ok": True, "message_id": "mid_priv_1", "recipient_id": "psid_priv_1"}
                ),
            )
            url = f"/api/chat/{conv.id}/human-reply"
            private = {"csrf_token": csrf, "reply_text": "Riêng tư", "reply_mode": "private_reply"}
            for target in ("", m1.id):
                assert client.post(url, headers=headers, data={**private, "private_target_id": target}).status_code == 409
            private["private_target_id"] = m2.id
            assert client.post(url, headers=headers, data={**private, "reply_mode": "comment"}).status_code == 400
            assert client.post(url, headers=headers, data={**private, "reply_text": "x" * 1901}).status_code == 400
            conv.external_thread_id = "meta_msg:page_api_1:customer"
            db_session.commit()
            assert client.post(url, headers=headers, data=private).status_code == 400
            conv.external_thread_id = "meta_cmt:page_api_1:post_9:cmt_55"
            db_session.commit()
            assert not private_calls
            r_priv = client.post(
                f"/api/chat/{conv.id}/human-reply",
                headers=headers,
                data={
                    "csrf_token": csrf,
                    "reply_text": "Dạ anh nhắn SĐT 0988123456 bên em gửi ship COD toàn quốc, được kiểm tra máy thoải mái trước khi thanh toán ạ!",
                    "reply_mode": "private_reply",
                    "private_target_id": m2.id,
                    "learn_reply": "true",
                    "draft_instruction": "báo ship cod đồng kiểm",
                },
            ).json()
            assert r_priv["ok"] is True
            assert r_priv["delivery_status"] == "sent"
            assert r_priv["reply_mode"] == "private_reply"
            assert private_calls and private_calls[0][0] == "ext_m_2"
            assert client.post(url, headers=headers, data=private).status_code == 409
            assert len(private_calls) == 1
            assert r_priv["learned"]["learned"] is True

            # Verify learned KB entry redacted phone PII!
            kb_row = db_session.query(KBExample).order_by(KBExample.created_at.desc()).first()
            assert kb_row is not None
            assert "0988123456" not in kb_row.sale_answer
            # Verify 10m yield kept conversation out of permanent HUMAN_ACTIVE lock
            db_session.refresh(conv)
            assert is_conversation_human_yielding(db_session, conv.id) is True
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def test_inbox_search_by_message_content_and_vietnamese_diacritics(
    db_session: Session,
    monkeypatch: Any,
) -> None:
    from app.config import settings
    from app.core.models import ConversationInternalNote
    from app.db import get_db

    monkeypatch.setattr(settings, "admin_api_token", "tok_search_qa")
    acc = _seed_inbox_account(db_session, account_id="acc_search_1")

    conv1 = Conversation(
        id="conv_search_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:p_s:u1",
        customer_name="Nguyễn Văn A",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    conv2 = Conversation(
        id="conv_search_2",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:p_s:u2",
        customer_name="Trần Thị B",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add_all([conv1, conv2])
    db_session.flush()

    db_session.add_all(
        [
            Message(
                id="m_s_1_old",
                conversation_id=conv1.id,
                channel_type=conv1.channel_type,
                account_id=acc.id,
                external_msg_id="ext_s_1_old",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Anh hỏi máy ThinkPad T14 ship COD về Đà Nẵng, gọi 0988776655",
                created_at=utcnow() - timedelta(minutes=10),
            ),
            Message(
                id="m_s_1_latest",
                conversation_id=conv1.id,
                channel_type=conv1.channel_type,
                account_id=acc.id,
                external_msg_id="ext_s_1_latest",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text="Dạ vâng anh ạ",
                created_at=utcnow() - timedelta(minutes=1),
            ),
            Message(
                id="m_s_2",
                conversation_id=conv2.id,
                channel_type=conv2.channel_type,
                account_id=acc.id,
                external_msg_id="ext_s_2",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop có MacBook Pro không?",
                created_at=utcnow(),
            ),
            ConversationInternalNote(
                id="note_s_1",
                conversation_id=conv1.id,
                author="Sale",
                note_text="Khách hẹn 19h qua xem",
                created_at=utcnow(),
            ),
        ]
    )
    db_session.commit()

    api_mod.app.dependency_overrides[get_db] = lambda: db_session
    headers = {"Authorization": "Bearer tok_search_qa", "Accept": "application/json"}
    try:
        with TestClient(api_mod.app) as client:
            # 1. Exact/ASCII keyword inside older message (even though latest msg is "Dạ vâng anh ạ")
            r_tp = client.get("/api/inbox/live?q=ThinkPad+T14", headers=headers).json()
            assert [c["id"] for c in r_tp["conversations"]] == ["conv_search_1"]
            assert "ThinkPad T14" in r_tp["conversations"][0]["last_message_text"]

            # 2. Accentless Vietnamese query ("da nang" -> matches "Đà Nẵng")
            r_dn = client.get("/api/inbox/live?q=da+nang", headers=headers).json()
            assert [c["id"] for c in r_dn["conversations"]] == ["conv_search_1"]
            assert "Đà Nẵng" in r_dn["conversations"][0]["last_message_text"]

            # 3. Phone number inside message
            r_ph = client.get("/api/inbox/live?q=0988776655", headers=headers).json()
            assert [c["id"] for c in r_ph["conversations"]] == ["conv_search_1"]

            # 4. Accentless internal note ("hen 19h" -> matches "Khách hẹn 19h qua xem")
            r_nt = client.get("/api/inbox/live?q=hen+19h", headers=headers).json()
            assert [c["id"] for c in r_nt["conversations"]] == ["conv_search_1"]

            # 5. Server-rendered /inbox?q=da+nang page
            r_html = client.get("/inbox?q=da+nang", headers={"Authorization": "Bearer tok_search_qa"})
            assert r_html.status_code == 200
            assert "conv_search_1" in r_html.text
            assert "conv_search_2" not in r_html.text
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)
