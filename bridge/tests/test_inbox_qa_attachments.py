"""Offline regression: incoming image without caption must remain visible in inbox."""
from app.connectors.meta_graph import ingest_meta_webhook_payload
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.models import Account, ChannelType, ExternalConnection, Message, utcnow


def test_meta_image_without_caption_is_ingested(db_session):
    page_id = "qa_page"
    account_id = "acc_meta_qa_page"
    db_session.add(Account(id=account_id, name="QA", channel_type=ChannelType.FANPAGE.value))
    db_session.add(ExternalConnection(
        id="qa_meta_connection", connector_type="meta_page", label="QA",
        external_id=page_id, account_id=account_id, enabled=True, status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": page_id, "page_token": "qa"}),
        created_at=utcnow(), updated_at=utcnow(),
    ))
    db_session.commit()
    result = ingest_meta_webhook_payload(db_session, {
        "object": "page", "entry": [{"id": page_id, "messaging": [{
            "sender": {"id": "qa_customer"}, "recipient": {"id": page_id},
            "message": {"mid": "qa_image_mid", "attachments": [{
                "type": "image", "payload": {"url": "https://example.com/qa.png"},
            }]},
        }]}],
    })
    assert result["ingested_messages"] == 1
    message = db_session.query(Message).filter(Message.external_msg_id == "qa_image_mid").one()
    assert message.content_text


def test_meta_rejected_image_must_not_report_success(db_session, catalog_fixture, monkeypatch):
    import app.connectors.meta_graph as meta
    from app.config import settings
    from app.core.engine import set_stop_all
    from app.core.models import (
        AccountStatus, Conversation, HandoffState, MediaAsset,
        MediaFolder, MessengerMode, SyncState, Task, TaskStatus,
    )
    from app.core.sync import InboxType, handle_chatwoot_message_webhook
    from app.core.worker import AccountWorkerOrchestrator

    monkeypatch.setattr(settings, "r2_public_base_url", "https://example.com")
    monkeypatch.setattr(meta, "fb_page_send_messenger_reply", lambda *a, **kw: {"ok": True, "message_id": "qa_text"})
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: {"ok": False, "error": "QA_IMAGE_REJECTED"})
    set_stop_all(db_session, enabled=False, actor="test")
    db_session.add(Account(
        id="acc_meta_qa_image", name="QA", channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value, stop_flag=False,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    ))
    db_session.flush()
    conv = Conversation(
        id="qa_image_conv", account_id="acc_meta_qa_image", channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:qa_image:qa_customer", handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value, created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.add(MediaFolder(id="qa_folder", name="QA", slug="qa", sort_order=1, created_at=utcnow()))
    db_session.flush()
    db_session.add(MediaAsset(
        id="qa_asset", folder_id="qa_folder", title="QA", file_name="qa.png", mime_type="image/png",
        width=1, height=1, size_bytes=1, sha256_hex="a" * 64, created_at=utcnow(),
    ))
    db_session.commit()
    queued = handle_chatwoot_message_webhook(
        db_session, inbox_type=InboxType.META_API_CHANNEL.value, account_id=conv.account_id,
        external_thread_id=conv.external_thread_id, external_msg_id="qa_outbound_image",
        message_type="outgoing", private=False, source_id=None,
        content_text="[Ảnh đính kèm: QA](/api/media/files/qa_asset)",
    )
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=conv.account_id)
    task = db_session.get(Task, queued.created_task_id)
    assert task.status != TaskStatus.SUCCEEDED.value


def _seed_meta_page_env(db_session, *, page_id: str = "qa_page_r2", messenger_mode: str = "AI_AUTO"):
    from app.core.models import AccountStatus, MessengerMode

    account_id = f"acc_meta_{page_id}"
    acc = Account(
        id=account_id,
        name=f"QA {page_id}",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        messenger_mode=messenger_mode or MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id=f"conn_{page_id}",
        connector_type="meta_page",
        label=f"QA {page_id}",
        external_id=page_id,
        account_id=account_id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted=encrypt_credentials_dict({"page_id": page_id, "page_token": "qa"}),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc, conn])
    db_session.commit()
    return acc, conn


def test_meta_attachments_caption_duplicate_unsafe_url_and_no_ai_trigger(db_session):
    from app.autosale.inbox_pro import get_inbox_states_map
    from app.core.models import Conversation, Task, TaskOrigin

    page_id = "qa_page_att"
    _acc, _conn = _seed_meta_page_env(db_session, page_id=page_id, messenger_mode="AI_AUTO")

    # 1. Image with caption + unsafe URLs + unsupported video/audio/file placeholders
    payload = {
        "object": "page",
        "entry": [{
            "id": page_id,
            "messaging": [
                {
                    "sender": {"id": "cust_1"},
                    "recipient": {"id": page_id},
                    "message": {
                        "mid": "mid_cap_1",
                        "text": "May nay con khong shop?",
                        "attachments": [
                            {"type": "image", "payload": {"url": "https://cdn.example.com/photo1.jpg"}},
                            {"type": "image", "payload": {"url": "javascript:alert(1)"}},
                            {"type": "image", "payload": {"url": "https://127.0.0.1/secret.png"}},
                            {"type": "audio", "payload": {"url": "data:audio/mp3;base64,AAA"}},
                            {"type": "video", "payload": {"url": "file:///etc/passwd"}},
                        ],
                    },
                },
            ],
        }],
    }
    res1 = ingest_meta_webhook_payload(db_session, payload)
    assert res1["ingested_messages"] == 1

    msg = db_session.query(Message).filter(Message.external_msg_id == "mid_cap_1").one()
    assert "May nay con khong shop?" in msg.content_text
    assert "https://cdn.example.com/photo1.jpg" in msg.content_text
    assert "javascript:" not in msg.content_text
    assert "127.0.0.1" not in msg.content_text
    assert "data:" not in msg.content_text
    assert "file://" not in msg.content_text
    assert "Âm thanh đính kèm" in msg.content_text
    assert "Video đính kèm" in msg.content_text

    # Unread marked & no AI auto task created for image message
    conv = db_session.query(Conversation).filter(Conversation.id == msg.conversation_id).one()
    ist = get_inbox_states_map(db_session, [conv.id]).get(conv.id) or {}
    assert ist.get("is_unread") is True
    ai_tasks = db_session.query(Task).filter(Task.conversation_id == conv.id, Task.origin == TaskOrigin.AI.value).all()
    assert ai_tasks == []

    # 2. Duplicate mid is idempotent
    res_dup = ingest_meta_webhook_payload(db_session, payload)
    assert res_dup["ingested_messages"] == 0
    assert db_session.query(Message).filter(Message.external_msg_id == "mid_cap_1").count() == 1


def test_meta_external_image_echo_takeover_and_own_echo_dedup(db_session, catalog_fixture, monkeypatch):
    import app.connectors.meta_graph as meta
    from app.config import settings
    from app.core.engine import set_stop_all
    from app.core.models import (
        Conversation, HandoffState, MediaAsset, MediaFolder,
        SyncState, Task, TaskOrigin, TaskStatus, TaskType,
    )
    from app.core.sync import InboxType, handle_chatwoot_message_webhook
    from app.core.worker import AccountWorkerOrchestrator

    page_id = "qa_page_echo"
    acc, _conn = _seed_meta_page_env(db_session, page_id=page_id, messenger_mode="AI_AUTO")
    conv = Conversation(
        id="conv_echo_img",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_echo",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    pending_ai = Task(
        id="tsk_ai_pending_echo",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="ai_echo_test_1",
        status=TaskStatus.PENDING.value,
        payload_json='{"text":"AI draft"}',
        created_at=utcnow(),
    )
    db_session.add_all([conv, pending_ai])
    db_session.commit()

    # External human Sale sends captionless image from Meta Business Suite -> HUMAN_ACTIVE takeover & cancel pending AI
    ext_echo = {
        "object": "page",
        "entry": [{
            "id": page_id,
            "messaging": [{
                "sender": {"id": page_id},
                "recipient": {"id": "cust_echo"},
                "message": {
                    "mid": "mid_ext_echo_img",
                    "is_echo": True,
                    "attachments": [{"type": "image", "payload": {"url": "https://cdn.example.com/sale_photo.jpg"}}],
                },
            }],
        }],
    }
    res_ext = ingest_meta_webhook_payload(db_session, ext_echo)
    assert res_ext["ingested_messages"] == 1
    assert res_ext["human_takeovers"] == 1
    db_session.refresh(conv)
    db_session.refresh(pending_ai)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert pending_ai.status == TaskStatus.CANCELLED_STALE.value

    # Own image send via worker -> own echo with same Meta message_id must NOT duplicate
    set_stop_all(db_session, enabled=False, actor="test")
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://bridge.example.com")
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: {"ok": True, "message_id": "mid_own_img_99"})
    db_session.add(MediaFolder(id="fld_echo", name="QA", slug="qa-echo", sort_order=1, created_at=utcnow()))
    db_session.flush()
    db_session.add(MediaAsset(
        id="asset_echo_1", folder_id="fld_echo", title="Lap", file_name="lap.jpg", mime_type="image/jpeg",
        width=10, height=10, size_bytes=10, sha256_hex="b" * 64, created_at=utcnow(),
    ))
    db_session.commit()

    queued = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.META_API_CHANNEL.value,
        account_id=acc.id,
        external_thread_id=conv.external_thread_id,
        external_msg_id="local_own_img_1",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text="[Ảnh đính kèm: Lap](/api/media/files/asset_echo_1)",
    )
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc.id)
    tsk = db_session.get(Task, queued.created_task_id)
    assert tsk is not None and tsk.status == TaskStatus.SUCCEEDED.value

    before_count = db_session.query(Message).filter(Message.conversation_id == conv.id).count()
    own_echo = {
        "object": "page",
        "entry": [{
            "id": page_id,
            "messaging": [{
                "sender": {"id": page_id},
                "recipient": {"id": "cust_echo"},
                "message": {
                    "mid": "mid_own_img_99",
                    "is_echo": True,
                    "attachments": [{"type": "image", "payload": {"url": "https://cdn.example.com/rehosted.jpg"}}],
                },
            }],
        }],
    }
    res_own = ingest_meta_webhook_payload(db_session, own_echo)
    assert res_own["ingested_messages"] == 0
    assert db_session.query(Message).filter(Message.conversation_id == conv.id).count() == before_count


def _setup_outbound_image_case(db_session, *, suffix: str, assets: list[str], content_text: str):
    from app.core.engine import set_stop_all
    from app.core.models import (
        AccountStatus, Conversation, HandoffState, MediaAsset, MediaFolder,
        MessengerMode, SyncState,
    )
    from app.core.sync import InboxType, handle_chatwoot_message_webhook

    set_stop_all(db_session, enabled=False, actor="test")
    acc = Account(
        id=f"acc_meta_out_{suffix}",
        name=f"QA {suffix}",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add(acc)
    db_session.flush()
    conv = Conversation(
        id=f"conv_out_{suffix}",
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id=f"meta_msg:pg_{suffix}:cust_{suffix}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add(conv)
    folder = MediaFolder(id=f"fld_{suffix}", name="QA", slug=f"qa-{suffix}", sort_order=1, created_at=utcnow())
    db_session.add(folder)
    db_session.flush()
    for idx, aid in enumerate(assets):
        db_session.add(MediaAsset(
            id=aid, folder_id=folder.id, title=f"Img {idx}", file_name=f"{aid}.png", mime_type="image/png",
            width=10, height=10, size_bytes=10, sha256_hex=f"{idx:064x}", created_at=utcnow(),
        ))
    db_session.commit()
    queued = handle_chatwoot_message_webhook(
        db_session,
        inbox_type=InboxType.META_API_CHANNEL.value,
        account_id=acc.id,
        external_thread_id=conv.external_thread_id,
        external_msg_id=f"out_mid_{suffix}",
        message_type="outgoing",
        private=False,
        source_id=None,
        content_text=content_text,
    )
    return acc, conv, queued


def test_meta_outbound_image_success_real_mid_and_missing_url_no_side_effect(db_session, catalog_fixture, monkeypatch):
    import app.connectors.meta_graph as meta
    from app.config import settings
    from app.core.models import OutboundDispatch, Task, TaskStatus
    from app.core.worker import AccountWorkerOrchestrator

    # 1. Image-only success uses real Meta message_id (never fake meta_img_task)
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://cdn.example.com")
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: {"ok": True, "message_id": "m_real_img_77"})
    acc1, _c1, q1 = _setup_outbound_image_case(
        db_session, suffix="ok", assets=["ast_ok_1"], content_text="[Ảnh đính kèm: Img 0](/api/media/files/ast_ok_1)"
    )
    res1 = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc1.id)
    assert res1["ok"] is True
    t1 = db_session.get(Task, q1.created_task_id)
    disp1 = db_session.query(OutboundDispatch).filter(OutboundDispatch.task_id == q1.created_task_id).one()
    assert t1 is not None and t1.status == TaskStatus.SUCCEEDED.value
    assert disp1.external_msg_id == "meta_out_m_real_img_77"
    assert "meta_img_" not in (disp1.external_msg_id or "")

    # 2. Missing public URL fails BEFORE sending text or image (zero side effects)
    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "")
    monkeypatch.setattr(settings, "r2_public_base_url", "")
    send_calls: list[str] = []
    monkeypatch.setattr(meta, "fb_page_send_messenger_reply", lambda *a, **kw: send_calls.append("text") or {"ok": True, "message_id": "t"})
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: send_calls.append("img") or {"ok": True, "message_id": "i"})
    acc2, _c2, q2 = _setup_outbound_image_case(
        db_session,
        suffix="nourl",
        assets=["ast_nourl_1"],
        content_text="Gui anh may\n[Ảnh đính kèm: Img 0](/api/media/files/ast_nourl_1)",
    )
    res2 = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc2.id)
    assert res2["ok"] is False
    assert send_calls == []
    t2 = db_session.get(Task, q2.created_task_id)
    assert t2 is not None and t2.status == TaskStatus.FAILED.value
    assert "MISSING_PUBLIC_IMAGE_URL" in (t2.error_message or "")


def test_meta_outbound_reject_partial_send_and_timeout_uncertain(db_session, catalog_fixture, monkeypatch):
    import app.connectors.meta_graph as meta
    from app.config import settings
    from app.core.models import Task, TaskStatus
    from app.core.worker import AccountWorkerOrchestrator

    monkeypatch.setattr(settings, "meta_oauth_public_base_url", "https://cdn.example.com")

    # 1. Image-only cleanly rejected by Meta -> FAILED (not SUCCEEDED)
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: {"ok": False, "error": "QA_IMAGE_REJECTED"})
    acc_r, _cr, q_r = _setup_outbound_image_case(
        db_session, suffix="rej", assets=["ast_rej_1"], content_text="[Ảnh đính kèm: Img 0](/api/media/files/ast_rej_1)"
    )
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc_r.id)
    t_r = db_session.get(Task, q_r.created_task_id)
    assert t_r is not None and t_r.status == TaskStatus.FAILED.value
    assert "QA_IMAGE_REJECTED" in (t_r.error_message or "")

    # 2. Partial send: text succeeds then image fails -> UNCERTAIN (no blind retry!)
    monkeypatch.setattr(meta, "fb_page_send_messenger_reply", lambda *a, **kw: {"ok": True, "message_id": "mid_txt_ok"})
    monkeypatch.setattr(meta, "fb_page_send_messenger_image", lambda *a, **kw: {"ok": False, "error": "IMAGE_TOO_LARGE"})
    acc_p, _cp, q_p = _setup_outbound_image_case(
        db_session,
        suffix="part",
        assets=["ast_part_1"],
        content_text="Em gui anh\n[Ảnh đính kèm: Img 0](/api/media/files/ast_part_1)",
    )
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc_p.id)
    t_p = db_session.get(Task, q_p.created_task_id)
    assert t_p is not None and t_p.status == TaskStatus.UNCERTAIN.value
    assert "PARTIAL_SEND_UNCERTAIN" in (t_p.error_message or "")

    # 3. Timeout / exception during image send -> UNCERTAIN (unknown side effect)
    def _raise_timeout(*_a, **_kw):
        raise TimeoutError("meta timed out after request")

    monkeypatch.setattr(meta, "fb_page_send_messenger_image", _raise_timeout)
    acc_t, _ct, q_t = _setup_outbound_image_case(
        db_session, suffix="to", assets=["ast_to_1"], content_text="[Ảnh đính kèm: Img 0](/api/media/files/ast_to_1)"
    )
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc_t.id)
    t_t = db_session.get(Task, q_t.created_task_id)
    assert t_t is not None and t_t.status == TaskStatus.UNCERTAIN.value
    assert "UNCERTAIN" in (t_t.error_message or "")
