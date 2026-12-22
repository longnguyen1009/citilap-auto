"""Meta polling must preserve messages when webhook delivery is missed."""
from datetime import UTC, datetime

import httpx

from test_inbox_qa_attachments import _seed_meta_page_env

from app.connectors.meta_graph import sync_meta_page_conversations_to_inbox
from app.core.models import (
    Conversation, HandoffState, Message, Task, TaskOrigin, TaskStatus, TaskType, utcnow,
)


def _pull(db, connection, message):
    def respond(request):
        return httpx.Response(200, json={"data": [{
            "id": "qa_graph_thread", "senders": {"data": [{"id": "qa_customer", "name": "QA"}]},
            "messages": {"data": [message]},
        }]})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        return sync_meta_page_conversations_to_inbox(db, connection_id=connection.id, client=client)


def test_polling_keeps_captionless_image(db_session):
    _, connection = _seed_meta_page_env(db_session, page_id="qa_poll_image")
    result = _pull(db_session, connection, {
        "id": "qa_poll_image_mid", "from": {"id": "qa_customer"},
        "created_time": "2026-11-28T10:15:00+0000",
        "attachments": {"data": [{"id": "att1", "mime_type": "image/jpeg",
                                    "image_data": {"url": "https://example.com/qa.jpg"}}]},
    })
    assert result["imported_messages"] == 1
    message = db_session.query(Message).filter_by(external_msg_id="qa_poll_image_mid").one()
    assert "https://example.com/qa.jpg" in message.content_text


def test_polling_preserves_meta_message_timestamp(db_session):
    _, connection = _seed_meta_page_env(db_session, page_id="qa_poll_time")
    _pull(db_session, connection, {
        "id": "qa_poll_time_mid", "message": "QA", "from": {"id": "qa_customer"},
        "created_time": "2026-11-28T10:15:00+0000",
    })
    message = db_session.query(Message).filter_by(external_msg_id="qa_poll_time_mid").one()
    assert message.created_at.replace(tzinfo=UTC) == datetime(2026, 11, 28, 10, 15, tzinfo=UTC)


def test_polling_external_sale_reply_takes_over_and_cancels_ai(db_session):
    account, connection = _seed_meta_page_env(db_session, page_id="qa_poll_takeover")
    conv = Conversation(
        id="qa_poll_takeover_conv", account_id=account.id, channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_takeover:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value, handoff_version=1, context_version=1,
        created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    task = Task(
        id="qa_poll_pending_ai", account_id=account.id, conversation_id=conv.id,
        type=TaskType.MESSENGER_SEND.value, origin=TaskOrigin.AI.value,
        status=TaskStatus.PENDING.value, idempotency_key="qa_poll_pending_ai",
    )
    db_session.add(task)
    db_session.commit()
    _pull(db_session, connection, {
        "id": "qa_poll_sale_mid", "message": "Sale dang tu van", "from": {"id": "qa_poll_takeover"},
        "created_time": datetime.now(UTC).isoformat(),
    })
    db_session.refresh(conv)
    db_session.refresh(task)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert task.status == TaskStatus.CANCELLED_STALE.value


def _pull_batch(db, connection, messages, *, capture_requests: list | None = None):
    def respond(request):
        if capture_requests is not None:
            capture_requests.append(request)
        return httpx.Response(200, json={"data": [{
            "id": "qa_graph_thread",
            "senders": {"data": [{"id": "qa_customer", "name": "QA"}]},
            "messages": {"data": messages},
        }]})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        return sync_meta_page_conversations_to_inbox(db, connection_id=connection.id, client=client)


def test_polling_requests_attachment_fields_handles_caption_unsafe_urls_and_timestamps(db_session):
    _, connection = _seed_meta_page_env(db_session, page_id="qa_poll_att_ts")
    captured: list[httpx.Request] = []
    # Graph returns newest-first
    res = _pull_batch(
        db_session,
        connection,
        [
            {
                "id": "mid_bad_ts",
                "message": "Tin loi gio",
                "from": {"id": "qa_customer"},
                "created_time": "not-a-valid-date",
            },
            {
                "id": "mid_overflow_ts",
                "message": "Tin overflow gio",
                "from": {"id": "qa_customer"},
                "created_time": "0001-01-01T00:00:00+07:00",
            },
            {
                "id": "mid_cap_plus07",
                "message": "May nay bao nhieu shop?",
                "from": {"id": "qa_customer"},
                "created_time": "2026-11-28T17:15:00+07:00",
                "attachments": {"data": [
                    {"id": "a1", "mime_type": "image/png", "image_data": {"url": "https://cdn.example.com/ok.png"}},
                    {"id": "a2", "mime_type": "image/png", "image_data": {"url": "javascript:alert(1)"}},
                    {"id": "a3", "mime_type": "image/png", "image_data": {"url": "https://127.0.0.1/priv.png"}},
                    {"id": "a4", "mime_type": "audio/mpeg", "file_url": "file:///etc/passwd"},
                    {"id": "a5", "mime_type": "video/mp4", "video_data": {"url": "https://cdn.example.com/clip.mp4"}},
                ]},
            },
        ],
        capture_requests=captured,
    )
    assert res["imported_messages"] == 3
    assert captured and "attachments{" in (captured[0].url.params.get("fields") or "")

    m_cap = db_session.query(Message).filter_by(external_msg_id="mid_cap_plus07").one()
    assert "May nay bao nhieu shop?" in m_cap.content_text
    assert "https://cdn.example.com/ok.png" in m_cap.content_text
    assert "https://cdn.example.com/clip.mp4" in m_cap.content_text
    assert "javascript:" not in m_cap.content_text
    assert "127.0.0.1" not in m_cap.content_text
    assert "file://" not in m_cap.content_text
    assert "Âm thanh đính kèm" in m_cap.content_text
    assert m_cap.created_at.replace(tzinfo=UTC) == datetime(2026, 11, 28, 10, 15, tzinfo=UTC)

    # Invalid and overflow timestamps must not crash or drop messages
    assert db_session.query(Message).filter_by(external_msg_id="mid_bad_ts").one().content_text == "Tin loi gio"
    assert db_session.query(Message).filter_by(external_msg_id="mid_overflow_ts").one().content_text == "Tin overflow gio"

    # Batch had unparseable timestamps + attachment -> AI must NOT auto-trigger
    assert db_session.query(Task).filter(Task.origin == TaskOrigin.AI.value).count() == 0


def test_polling_dedup_is_idempotent_and_own_secondary_image_echo_does_not_takeover(db_session):
    import json

    from app.autosale.inbox_pro import get_inbox_states_map

    account, connection = _seed_meta_page_env(db_session, page_id="qa_poll_dedup", messenger_mode="AI_AUTO")
    conv = Conversation(
        id="conv_poll_dedup",
        account_id=account.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_dedup:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    local_out = Message(
        id="msg_local_own_1",
        conversation_id=conv.id,
        channel_type="FANPAGE",
        account_id=account.id,
        external_msg_id="mid_own_text_1",
        sender_origin="HUMAN_CHATWOOT",
        content_text="Em gui anh may",
        created_at=utcnow(),
    )
    own_task = Task(
        id="tsk_own_multi_1",
        account_id=account.id,
        conversation_id=conv.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.HUMAN.value,
        status=TaskStatus.SUCCEEDED.value,
        idempotency_key="tsk_own_multi_1",
        payload_json=json.dumps({
            "local_message_id": local_out.id,
            "sent_meta_message_ids": ["mid_own_text_1", "mid_own_secondary_img_2"],
        }),
    )
    uncertain_task = Task(
        id="tsk_uncertain_keep",
        account_id=account.id,
        conversation_id=conv.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.UNCERTAIN.value,
        idempotency_key="tsk_uncertain_keep",
    )
    db_session.add_all([local_out, own_task, uncertain_task])
    db_session.commit()

    # 1. Own secondary image echo must NOT duplicate and must NOT takeover AI_AUTO
    res_own = _pull(db_session, connection, {
        "id": "mid_own_secondary_img_2",
        "from": {"id": "qa_poll_dedup"},
        "created_time": "2026-11-28T10:20:00+0000",
        "attachments": {"data": [{"id": "att_own", "mime_type": "image/jpeg", "image_data": {"url": "https://cdn.example.com/own.jpg"}}]},
    })
    assert res_own["imported_messages"] == 0
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert conv.handoff_version == 1

    # 2. Repeated poll of external Sale reply & customer message does NOT increment unread/handoff_version twice
    batch = [
        {
            "id": "mid_ext_sale_once",
            "message": "Sale tu van",
            "from": {"id": "qa_poll_dedup"},
            "created_time": "2026-11-28T10:22:00+0000",
        },
        {
            "id": "mid_cust_once",
            "message": "Chao shop",
            "from": {"id": "qa_customer"},
            "created_time": "2026-11-28T10:21:00+0000",
        },
    ]
    r1 = _pull_batch(db_session, connection, batch)
    assert r1["imported_messages"] == 2
    db_session.refresh(conv)
    db_session.refresh(uncertain_task)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    hv_after_first = conv.handoff_version
    assert uncertain_task.status == TaskStatus.UNCERTAIN.value  # Never touch UNCERTAIN tasks

    # Second identical poll must be a complete no-op
    r2 = _pull_batch(db_session, connection, batch)
    assert r2["imported_messages"] == 0
    db_session.refresh(conv)
    assert conv.handoff_version == hv_after_first
    ist = get_inbox_states_map(db_session, [conv.id]).get(conv.id) or {}
    assert ist.get("unread_count", 0) == 0


def test_polling_newer_attachment_suppresses_old_text_ai_while_plain_text_still_triggers_ai(db_session):
    from app.core.engine import set_stop_all

    set_stop_all(db_session, enabled=False, actor="test")

    # 1. Batch with older customer text + newer customer image -> AI must NOT queue on the older text
    acc1, conn1 = _seed_meta_page_env(db_session, page_id="qa_poll_batch_att", messenger_mode="AI_AUTO")
    conv1 = Conversation(
        id="conv_poll_batch_att",
        account_id=acc1.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_batch_att:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=utcnow(),
    )
    db_session.add(conv1)
    db_session.commit()

    res_att = _pull_batch(db_session, conn1, [
        {
            "id": "mid_b_img_newer",
            "from": {"id": "qa_customer"},
            "created_time": "2026-11-28T11:02:00+0000",
            "attachments": {"data": [{"id": "att2", "mime_type": "image/jpeg", "image_data": {"url": "https://cdn.example.com/newer.jpg"}}]},
        },
        {
            "id": "mid_b_txt_older",
            "message": "Em can laptop van phong",
            "from": {"id": "qa_customer"},
            "created_time": "2026-11-28T11:01:00+0000",
        },
    ])
    assert res_att["imported_messages"] == 2
    assert db_session.query(Task).filter(Task.conversation_id == conv1.id, Task.origin == TaskOrigin.AI.value).count() == 0

    # 2. Normal plain-text inbound on AI_AUTO conversation still queues an AI task
    acc2, conn2 = _seed_meta_page_env(db_session, page_id="qa_poll_plain_ai", messenger_mode="AI_AUTO")
    conv2 = Conversation(
        id="conv_poll_plain_ai",
        account_id=acc2.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_plain_ai:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=utcnow(),
    )
    db_session.add(conv2)
    db_session.commit()

    res_old = _pull(db_session, conn2, {
        "id": "mid_archive", "message": "Tin cũ", "from": {"id": "qa_customer"},
        "created_time": "2020-11-28T11:05:00+0000",
    })
    assert res_old["imported_messages"] == 1
    assert not db_session.query(Task).filter_by(conversation_id=conv2.id).count()
    res_txt = _pull(db_session, conn2, {
        "id": "mid_plain_text_1",
        "message": "Tu van giup em Dell Latitude 5420",
        "from": {"id": "qa_customer"},
        "created_time": utcnow().isoformat(),
    })
    assert res_txt["imported_messages"] == 1
    ai_tasks = db_session.query(Task).filter(Task.conversation_id == conv2.id, Task.origin == TaskOrigin.AI.value).all()
    assert len(ai_tasks) == 1
    assert ai_tasks[0].status == TaskStatus.PENDING.value


def test_meta_burst_recovers_missing_pages_without_repeating_turns(db_session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from app.config import settings
    from app.core.worker import BackgroundWorkerManager

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "offline_test_mode", False)
    db = db_session
    acc, conn = _seed_meta_page_env(db, page_id="burst")
    stamp = utcnow().isoformat()
    rows = []
    for i in range(50):
        db.add(Conversation(id=f"c{i}", account_id=acc.id, channel_type="FANPAGE",
                            external_thread_id=f"meta_msg:burst:u{i}", handoff_state="AI_AUTO", sync_state="READY"))
        rows.append({"updated_time": stamp, "senders": {"data": [{"id": f"u{i}"}]},
                     "messages": {"data": [{"id": f"m{i}", "from": {"id": f"u{i}"},
                                            "message": f"Khách {i}", "created_time": stamp}]}})
    db.commit()
    offsets = []

    def respond(request):
        offset = int(request.url.params.get("after", "0"))
        offsets.append(offset)
        if len(offsets) == 3:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        end = offset + int(request.url.params["limit"])
        paging = {"next": "ignored", "cursors": {"after": str(end)}} if end < len(rows) else {}
        return httpx.Response(200, json={"data": rows[offset:end], "paging": paging})

    manager = BackgroundWorkerManager()
    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False, autoflush=False)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(manager, "_get_meta_http_client", lambda: client)
        monkeypatch.setattr(manager, "_get_pancake_http_client", lambda: client)
        assert manager._run_omnichannel_connectors_tick(factory)["meta_msgs"] == 16
        assert conn.id not in manager._last_meta_poll
        manager._last_connector_sync_mono = 0
        assert manager._run_omnichannel_connectors_tick(factory)["meta_msgs"] == 34
    assert offsets == [0, 8, 16, 0, 8, 16, 24, 32, 40, 48]
    assert db.query(Message).filter_by(account_id=acc.id).count() == 50
    assert sorted(t.conversation_id for t in db.query(Task).filter_by(status="PENDING")) == sorted(f"c{i}" for i in range(50))


def test_meta_trial_only_answers_new_verified_turn(db_session, catalog_fixture, monkeypatch):
    from datetime import timedelta

    from app.ai.client import StatelessAIOrchestrator
    from app.config import settings
    from app.connectors import meta_graph, meta_trial
    from app.core.worker import AccountWorkerOrchestrator

    db = db_session
    account, conn = _seed_meta_page_env(db, page_id="1122")
    conv = Conversation(id="trial", account_id=account.id, channel_type="FANPAGE",
                        external_thread_id="meta_msg:1122:3344", handoff_state="AI_AUTO", sync_state="READY")
    db.add(conv)
    old = Task(id="old", account_id=account.id, type="MESSENGER_SEND", origin="HUMAN",
               idempotency_key="old", priority=0, status="PENDING", deadline_at=utcnow() - timedelta(days=1))
    db.add(old)
    db.commit()
    start = utcnow() - timedelta(seconds=3)
    end = start + timedelta(minutes=5)
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply",
                        lambda *a, **kw: (True, {"reply_text": "Anh cần máy dùng việc gì ạ?"}, "ok"))
    sent = []

    def send(db, *, page_ref, recipient_psid, message, account_id=None):
        sent.append((page_ref, recipient_psid))
        return {"ok": True, "message_id": "out"}

    monkeypatch.setattr(meta_graph, "fb_page_send_messenger_reply", send)
    msg = {"id": "first", "from": {"id": "3344"}, "message": "Tư vấn laptop",
           "created_time": utcnow().isoformat()}
    row = {"senders": {"data": [{"id": "3344"}]}, "messages": {"data": [msg]}}
    newest = {"data": [row]}
    monkeypatch.setattr(meta_trial, "_graph_get", lambda *a, **kw: newest)

    def tick():
        def respond(req):
            assert req.url.params["user_id"] == "3344"
            return httpx.Response(200, json={"data": [row]})
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            return meta_trial.poll(db, client, worker, conn.id, conv.id, conv.external_thread_id, start, end)

    row["senders"]["data"][0]["id"] = "5566"
    assert tick() == "IDLE"
    row["senders"]["data"][0]["id"] = "3344"
    msg["from"]["id"] = "5555"
    assert tick() == "IDLE"
    msg["from"]["id"] = "3344"
    for stamp in ("bad", (start - timedelta(seconds=5)).isoformat()):
        msg["created_time"] = stamp
        assert tick() == "IDLE"
    assert not db.query(Message).count()
    msg["created_time"] = utcnow().isoformat()
    assert tick() == "SENT"
    assert "trial_task" not in db.info
    assert tick() == "IDLE"
    msg.update(id="next", created_time=(utcnow() + timedelta(seconds=1)).isoformat())
    newest = {"data": []}
    assert tick() == "CANCELLED_STALE"
    assert sent == [("1122", "3344")]
    db.refresh(old)
    assert old.status == "PENDING"
    conv.handoff_state = "HUMAN_ACTIVE"
    db.commit()
    assert tick() == "STOPPED"


def test_model_opt_out_stops_contact_without_heuristics(db_session, catalog_fixture, monkeypatch):
    from app.ai.client import StatelessAIOrchestrator
    from app.autosale.followups import schedule_followups_for_conversation
    from app.autosale.inbox_pro import customer_opted_out, trigger_ai_for_inbound_conversation
    from app.brain.customer_profiles import get_customer_profile_context, refresh_customer_profile
    from app.config import settings
    from app.core.worker import AccountWorkerOrchestrator

    db = db_session
    account, _ = _seed_meta_page_env(db, page_id="1144")
    conv = Conversation(id="declined", account_id=account.id, channel_type="FANPAGE",
                        external_thread_id="meta_msg:1144:8877", handoff_state="AI_AUTO", sync_state="READY")
    db.add(conv)
    db.commit()
    scheduled = schedule_followups_for_conversation(db, conversation_id=conv.id)
    assert len(scheduled) == 2
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected preprocessing")

    monkeypatch.setattr("app.brain.sales_brain.remembers_stop", forbidden)
    monkeypatch.setattr("app.autosale.advisor_memory.recall", forbidden)
    monkeypatch.setattr("app.brain.customer_profiles._summarize_profile_via_9router", forbidden)
    monkeypatch.setattr("app.content.guardrail.get_allowed_template_ids", forbidden)
    text = "Thôi, như lần trước mình đã thống nhất nha"
    db.add(Message(id="turn", account_id=account.id, channel_type="FANPAGE", sender_origin="CUSTOMER",
                   conversation_id=conv.id, external_msg_id="inbound", content_text=text))
    db.commit()
    assert refresh_customer_profile(db, conversation_id=conv.id, on_sync=True)["status"] == "unchanged"
    decision = {"need_handoff": True, "opt_out": True, "updated_customer_context": "Khách từ chối liên hệ."}
    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply",
                        lambda *a, **kw: (True, decision, "ok"))
    queued = trigger_ai_for_inbound_conversation(db, conversation_id=conv.id, customer_text=text, commit=True)
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    result = worker.run_account_tick(db, account_id=account.id, only_task_id=queued["task_id"])
    assert not result["ok"] and "AI_EXPLICIT_HANDOFF" in result["detail"]
    db.expire_all()
    assert conv.handoff_state == "WAITING_HUMAN" and customer_opted_out(db, conv.id)
    assert all(f.cancel_reason == "CUSTOMER_OPT_OUT" for f in scheduled)
    assert not schedule_followups_for_conversation(db, conversation_id=conv.id)
    assert "Khách từ chối liên hệ." in get_customer_profile_context(db, conv.id)
    assert not db.query(Message).filter_by(sender_origin="AI").count()


def test_caption_poll_and_webhook_once_without_cdn_token(db_session, monkeypatch):
    from app.ai.client import redact_pii
    from app.autosale import inbox_pro
    from app.connectors.meta_graph import ingest_meta_webhook_payload

    _, conn = _seed_meta_page_env(db_session, page_id="caption", messenger_mode="AI_DRAFT")
    calls = []

    def trigger(db, **kwargs):
        calls.append(redact_pii(kwargs["customer_text"]))
        return {}

    monkeypatch.setattr(inbox_pro, "trigger_ai_for_inbound_conversation", trigger)
    url = "https://cdn.example.com/a.jpg?token=private"
    msg = {"id": "photo1", "message": "Xem giúp em", "from": {"id": "qa_customer"},
           "created_time": utcnow().isoformat(),
           "attachments": {"data": [{"mime_type": "image/jpeg", "image_data": {"url": url}}]}}
    _pull(db_session, conn, msg)
    event = {"sender": msg["from"], "recipient": {"id": "caption"}, "timestamp": int(utcnow().timestamp()*1000),
             "message": {"mid": "photo1", "text": msg["message"], "attachments": [{"type": "image", "payload": {"url": url}}]}}
    payload = {"object": "page", "entry": [{"id": "caption", "messaging": [event]}]}
    ingest_meta_webhook_payload(db_session, payload)
    event["message"]["mid"] = "photo2"
    ingest_meta_webhook_payload(db_session, payload)
    ingest_meta_webhook_payload(db_session, payload)
    assert len(calls) == 2
    assert all("Xem giúp em" in text and "chưa đọc được" in text and "private" not in text for text in calls)


def test_meta_nested_cursor_and_duplicate_pancake_webhook(db_session):
    from app.connectors.pancake_chat import ingest_pancake_webhook_payload

    _, conn = _seed_meta_page_env(db_session, page_id="100")
    now = utcnow()
    def message(mid):
        return {"id": mid, "message": "same text", "from": {"id": "200"}, "created_time": now.isoformat()}

    def respond(req):
        if req.url.path.endswith("/conversations"):
            return httpx.Response(200, json={"data": [{
                "id": "t_1", "senders": {"data": [{"id": "200"}]},
                "messages": {"data": [message("m_new")],
                             "paging": {"next": "ignored", "cursors": {"after": "cursor1"}}},
            }]})
        assert req.url.path.endswith("/t_1/messages") and req.url.params["after"] == "cursor1"
        return httpx.Response(200, json={"data": [message("m_old")]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for count in (2, 0):
            result = sync_meta_page_conversations_to_inbox(db_session, connection_id=conn.id,
                                                          client=client, since_utc=now)
            assert not result["partial_read"] and result["imported_messages"] == count

    payload = {"page_id": "100", "conversation_id": "cust",
               "message": {**message("pk1"), "facebook_message_id": "m_new"}}
    assert ingest_pancake_webhook_payload(db_session, payload)["duplicate"]
    assert not db_session.query(Conversation).filter_by(external_thread_id="pancake:100:cust").count()
    payload["message"].update(id="pk2", facebook_message_id="m_next")
    ingest_pancake_webhook_payload(db_session, payload)
    assert _pull(db_session, conn, message("m_next"))["imported_messages"] == 0
    assert not db_session.query(Conversation).filter_by(external_thread_id="meta_msg:100:qa_customer").count()
    payload["page_id"] = "101"
    ingest_pancake_webhook_payload(db_session, payload)
    assert db_session.query(Message).filter_by(content_text="same text").count() == 4


def test_polling_pending_draft_and_leased_ai_do_not_silence_sale_reply(db_session):
    from app.core.models import ConversationInboxState

    account, connection = _seed_meta_page_env(db_session, page_id="qa_poll_draft_leased", messenger_mode="AI_AUTO")
    conv = Conversation(
        id="conv_poll_draft_leased",
        account_id=account.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_draft_leased:qa_customer",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(ConversationInboxState(conversation_id=conv.id, ai_draft_text="Nháp AI cũ"))
    leased = Task(
        id="tsk_poll_leased_ai",
        account_id=account.id,
        conversation_id=conv.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.LEASED.value,
        idempotency_key="tsk_poll_leased_ai",
        created_at=utcnow(),
    )
    db_session.add(leased)
    db_session.commit()

    res = _pull(db_session, connection, {
        "id": "mid_sale_over_leased",
        "message": "Sale đang nhắn thật",
        "from": {"id": "qa_poll_draft_leased"},
        "created_time": utcnow().isoformat(),
    })
    assert res["imported_messages"] == 1
    assert res["partial_read"] is False
    db_session.refresh(conv)
    db_session.refresh(leased)
    ist = db_session.get(ConversationInboxState, conv.id)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert leased.status == TaskStatus.CANCELLED_STALE.value
    assert ist is not None and not (ist.ai_draft_text or "")


def test_polling_sending_guard_uses_sending_started_at_and_respects_committed_echo(db_session):
    import json
    from datetime import timedelta

    from app.core.models import OutboundDispatch

    now = utcnow()
    # A. Active SENDING (created >120s ago, sending_started_at recent) defers recent unseen self msg,
    #    still imports older external Sale reply (< sending_started_at - 60s), and never mutates SENDING.
    acc_a, conn_a = _seed_meta_page_env(db_session, page_id="qa_poll_send_a", messenger_mode="AI_AUTO")
    conv_a = Conversation(
        id="conv_poll_send_a",
        account_id=acc_a.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_send_a:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now - timedelta(minutes=10),
    )
    db_session.add(conv_a)
    db_session.flush()
    sending_task = Task(
        id="tsk_poll_sending_a",
        account_id=acc_a.id,
        conversation_id=conv_a.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SENDING.value,
        idempotency_key="tsk_poll_sending_a",
        created_at=now - timedelta(minutes=5),
        sending_started_at=now - timedelta(seconds=10),
    )
    db_session.add(sending_task)
    db_session.commit()

    res_defer = _pull(db_session, conn_a, {
        "id": "mid_inflight_recent",
        "message": "Đang gửi",
        "from": {"id": "qa_poll_send_a"},
        "created_time": now.isoformat(),
    })
    assert res_defer["partial_read"] is True
    assert res_defer["imported_messages"] == 0
    db_session.refresh(conv_a)
    db_session.refresh(sending_task)
    assert conv_a.handoff_state == HandoffState.AI_AUTO.value
    assert sending_task.status == TaskStatus.SENDING.value

    res_older = _pull(db_session, conn_a, {
        "id": "mid_sale_before_send",
        "message": "Sale nhắn trước đó",
        "from": {"id": "qa_poll_send_a"},
        "created_time": (now - timedelta(minutes=3)).isoformat(),
    })
    assert res_older["imported_messages"] == 1
    db_session.refresh(conv_a)
    db_session.refresh(sending_task)
    assert conv_a.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert sending_task.status == TaskStatus.SENDING.value

    # B. Once SENDING finishes with a committed receipt, polling suppresses it without takeover.
    acc_b, conn_b = _seed_meta_page_env(db_session, page_id="qa_poll_send_b", messenger_mode="AI_AUTO")
    conv_b = Conversation(
        id="conv_poll_send_b",
        account_id=acc_b.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_send_b:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now - timedelta(minutes=5),
    )
    db_session.add(conv_b)
    db_session.flush()
    local_b = Message(
        id="msg_local_b",
        conversation_id=conv_b.id,
        channel_type="FANPAGE",
        account_id=acc_b.id,
        external_msg_id="m_ai_local_b",
        sender_origin="AI",
        content_text="AI đã gửi",
        created_at=now - timedelta(seconds=5),
    )
    done_task = Task(
        id="tsk_poll_done_b",
        account_id=acc_b.id,
        conversation_id=conv_b.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SUCCEEDED.value,
        idempotency_key="tsk_poll_done_b",
        payload_json=json.dumps({"local_message_id": local_b.id, "sent_meta_message_ids": ["mid_done_b"]}),
    )
    db_session.add_all([local_b, done_task])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="dsp_done_b",
        task_id=done_task.id,
        channel_type="FANPAGE",
        account_id=acc_b.id,
        source_id="br:dsp_done_b",
        delivery_status="sent",
        external_msg_id="meta_out_mid_done_b",
    ))
    db_session.commit()

    res_done = _pull(db_session, conn_b, {
        "id": "mid_done_b",
        "message": "AI đã gửi",
        "from": {"id": "qa_poll_send_b"},
        "created_time": now.isoformat(),
    })
    assert res_done["partial_read"] is False
    assert res_done["imported_messages"] == 0
    db_session.refresh(conv_b)
    assert conv_b.handoff_state == HandoffState.AI_AUTO.value

    # C. Stale crashed SENDING (sending_started_at >120s ago) must NOT silence real Sale replies.
    acc_c, conn_c = _seed_meta_page_env(db_session, page_id="qa_poll_send_c", messenger_mode="AI_AUTO")
    conv_c = Conversation(
        id="conv_poll_send_c",
        account_id=acc_c.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_poll_send_c:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now - timedelta(minutes=10),
    )
    db_session.add(conv_c)
    db_session.flush()
    stale_sending = Task(
        id="tsk_poll_stale_sending_c",
        account_id=acc_c.id,
        conversation_id=conv_c.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SENDING.value,
        idempotency_key="tsk_poll_stale_sending_c",
        created_at=now - timedelta(minutes=10),
        sending_started_at=now - timedelta(seconds=180),
    )
    db_session.add(stale_sending)
    db_session.commit()

    res_stale = _pull(db_session, conn_c, {
        "id": "mid_sale_after_stale_send",
        "message": "Sale trả lời thật",
        "from": {"id": "qa_poll_send_c"},
        "created_time": now.isoformat(),
    })
    assert res_stale["partial_read"] is False
    assert res_stale["imported_messages"] == 1
    db_session.refresh(conv_c)
    db_session.refresh(stale_sending)
    assert conv_c.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert stale_sending.status == TaskStatus.SENDING.value


def test_polling_and_webhook_uncertain_retention_and_exact_ai_reconcile(db_session):
    import json

    from app.connectors.meta_graph import build_meta_task_metadata, ingest_meta_webhook_payload
    from app.core.models import OutboundDispatch, SenderOrigin

    now = utcnow()
    # 1. Unmatched external Sale reply (even identical text/time) retains UNCERTAIN and takes over.
    acc1, conn1 = _seed_meta_page_env(db_session, page_id="qa_unc_keep", messenger_mode="AI_AUTO")
    conv1 = Conversation(
        id="conv_unc_keep",
        account_id=acc1.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_unc_keep:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv1)
    db_session.flush()
    t_unc1 = Task(
        id="tsk_unc_keep_1",
        account_id=acc1.id,
        conversation_id=conv1.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.UNCERTAIN.value,
        idempotency_key="tsk_unc_keep_1",
        payload_json=json.dumps({"text": "Dạ máy sẵn kho"}),
        created_at=now,
    )
    db_session.add(t_unc1)
    db_session.commit()
    r1 = _pull(db_session, conn1, {
        "id": "mid_unmatched_same_text",
        "message": "Dạ máy sẵn kho",
        "from": {"id": "qa_unc_keep"},
        "created_time": now.isoformat(),
    })
    assert r1["imported_messages"] == 1
    db_session.refresh(t_unc1)
    db_session.refresh(conv1)
    assert t_unc1.status == TaskStatus.UNCERTAIN.value
    assert conv1.handoff_state == HandoffState.HUMAN_ACTIVE.value

    # 2. AI UNCERTAIN (no local_message_id) reconciled via exact saved receipt in polling keeps AI_AUTO & AI origin.
    acc2, conn2 = _seed_meta_page_env(db_session, page_id="qa_unc_ai_poll", messenger_mode="AI_AUTO")
    conv2 = Conversation(
        id="conv_unc_ai_poll",
        account_id=acc2.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_unc_ai_poll:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv2)
    db_session.flush()
    t_unc2 = Task(
        id="tsk_unc_ai_poll",
        account_id=acc2.id,
        conversation_id=conv2.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.UNCERTAIN.value,
        idempotency_key="tsk_unc_ai_poll",
        payload_json=json.dumps({"channel_type": "FANPAGE", "external_thread_id": conv2.external_thread_id, "dispatch_id": "dsp_ai_poll_1"}),
        created_at=now,
    )
    db_session.add(t_unc2)
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="dsp_ai_poll_1",
        task_id=t_unc2.id,
        channel_type="FANPAGE",
        account_id=acc2.id,
        source_id="br:dsp_ai_poll_1",
        delivery_status="uncertain",
        external_msg_id="meta_out_mid_ai_rec_poll",
    ))
    db_session.commit()
    r2 = _pull(db_session, conn2, {
        "id": "mid_ai_rec_poll",
        "message": "AI tư vấn",
        "from": {"id": "qa_unc_ai_poll"},
        "created_time": now.isoformat(),
    })
    assert r2["reconciled_uncertain"] == 1
    assert r2["human_takeovers"] == 0
    db_session.refresh(t_unc2)
    db_session.refresh(conv2)
    msg2 = db_session.query(Message).filter_by(external_msg_id="mid_ai_rec_poll").one()
    assert t_unc2.status == TaskStatus.SUCCEEDED.value
    assert conv2.handoff_state == HandoffState.AI_AUTO.value
    assert msg2.sender_origin == SenderOrigin.AI.value

    # 3. AI UNCERTAIN (no local_message_id) reconciled via exact metadata in webhook keeps AI_AUTO & AI origin.
    acc3, _conn3 = _seed_meta_page_env(db_session, page_id="qa_unc_ai_wh", messenger_mode="AI_AUTO")
    conv3 = Conversation(
        id="conv_unc_ai_wh",
        account_id=acc3.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_unc_ai_wh:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv3)
    db_session.flush()
    t_unc3 = Task(
        id="tsk_unc_ai_wh",
        account_id=acc3.id,
        conversation_id=conv3.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.UNCERTAIN.value,
        idempotency_key="tsk_unc_ai_wh",
        payload_json=json.dumps({"channel_type": "FANPAGE", "external_thread_id": conv3.external_thread_id, "dispatch_id": "dsp_ai_wh_1"}),
        created_at=now,
    )
    db_session.add(t_unc3)
    db_session.flush()
    disp3 = OutboundDispatch(
        dispatch_id="dsp_ai_wh_1",
        task_id=t_unc3.id,
        channel_type="FANPAGE",
        account_id=acc3.id,
        source_id="br:dsp_ai_wh_1",
        delivery_status="uncertain",
    )
    db_session.add(disp3)
    db_session.commit()
    meta_tok = build_meta_task_metadata(t_unc3.id, disp3.dispatch_id)
    r3 = ingest_meta_webhook_payload(db_session, {
        "object": "page",
        "entry": [{
            "id": "qa_unc_ai_wh",
            "messaging": [{
                "sender": {"id": "qa_unc_ai_wh"},
                "recipient": {"id": "qa_customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "mid_ai_rec_wh", "text": "AI tư vấn WH", "is_echo": True, "metadata": meta_tok},
            }],
        }],
    })
    assert r3["reconciled_uncertain"] == 1
    assert r3["human_takeovers"] == 0
    db_session.refresh(t_unc3)
    db_session.refresh(conv3)
    msg3 = db_session.query(Message).filter_by(external_msg_id="mid_ai_rec_wh").one()
    assert t_unc3.status == TaskStatus.SUCCEEDED.value
    assert conv3.handoff_state == HandoffState.AI_AUTO.value
    assert msg3.sender_origin == SenderOrigin.AI.value


def test_webhook_own_sending_echo_suppressed_while_external_echo_with_pending_ai_takes_over(db_session):
    from app.connectors.meta_graph import build_meta_task_metadata, ingest_meta_webhook_payload
    from app.core.models import OutboundDispatch

    now = utcnow()
    # 1. Exact metadata for our SENDING task suppresses duplicate bubble and false takeover.
    acc1, _conn1 = _seed_meta_page_env(db_session, page_id="qa_wh_own_send", messenger_mode="AI_AUTO")
    conv1 = Conversation(
        id="conv_wh_own_send",
        account_id=acc1.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_wh_own_send:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv1)
    db_session.flush()
    t_send = Task(
        id="tsk_wh_sending_1",
        account_id=acc1.id,
        conversation_id=conv1.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SENDING.value,
        idempotency_key="tsk_wh_sending_1",
        sending_started_at=now,
        created_at=now,
    )
    db_session.add(t_send)
    db_session.flush()
    disp = OutboundDispatch(
        dispatch_id="dsp_wh_sending_1",
        task_id=t_send.id,
        channel_type="FANPAGE",
        account_id=acc1.id,
        source_id="br:dsp_wh_sending_1",
        delivery_status="sending",
    )
    db_session.add(disp)
    db_session.commit()
    meta_tok = build_meta_task_metadata(t_send.id, disp.dispatch_id)
    r_own = ingest_meta_webhook_payload(db_session, {
        "object": "page",
        "entry": [{
            "id": "qa_wh_own_send",
            "messaging": [{
                "sender": {"id": "qa_wh_own_send"},
                "recipient": {"id": "qa_customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "mid_wh_own_echo", "text": "Đang gửi AI", "is_echo": True, "metadata": meta_tok},
            }],
        }],
    })
    assert r_own["ingested_messages"] == 0
    assert r_own["human_takeovers"] == 0
    db_session.refresh(conv1)
    db_session.refresh(t_send)
    assert conv1.handoff_state == HandoffState.AI_AUTO.value
    assert t_send.status == TaskStatus.SENDING.value

    # 2. Unmatched webhook echo with PENDING AI task imports, takes over, and cancels PENDING AI task.
    acc2, _conn2 = _seed_meta_page_env(db_session, page_id="qa_wh_ext_pend", messenger_mode="AI_AUTO")
    conv2 = Conversation(
        id="conv_wh_ext_pend",
        account_id=acc2.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_wh_ext_pend:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv2)
    db_session.flush()
    t_pend = Task(
        id="tsk_wh_pending_ai",
        account_id=acc2.id,
        conversation_id=conv2.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="tsk_wh_pending_ai",
        created_at=now,
    )
    db_session.add(t_pend)
    db_session.commit()
    r_ext = ingest_meta_webhook_payload(db_session, {
        "object": "page",
        "entry": [{
            "id": "qa_wh_ext_pend",
            "messaging": [{
                "sender": {"id": "qa_wh_ext_pend"},
                "recipient": {"id": "qa_customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "mid_wh_ext_sale", "text": "Sale rep tay", "is_echo": True},
            }],
        }],
    })
    assert r_ext["ingested_messages"] == 1
    assert r_ext["human_takeovers"] == 1
    db_session.refresh(conv2)
    db_session.refresh(t_pend)
    assert conv2.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert t_pend.status == TaskStatus.CANCELLED_STALE.value


def test_webhook_own_echo_requires_exact_mid_and_dispatch_status(db_session):
    from app.connectors.meta_graph import build_meta_task_metadata, ingest_meta_webhook_payload
    from app.core.models import OutboundDispatch

    now = utcnow()
    # 1. SUCCEEDED task with external_msg_id=meta_out_MID1 MUST NOT suppress distinct echo MID2.
    acc1, _conn1 = _seed_meta_page_env(db_session, page_id="qa_wh_mid_check", messenger_mode="AI_AUTO")
    conv1 = Conversation(
        id="conv_wh_mid_check",
        account_id=acc1.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_wh_mid_check:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv1)
    db_session.flush()
    t_done = Task(
        id="tsk_wh_done_mid1",
        account_id=acc1.id,
        conversation_id=conv1.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SUCCEEDED.value,
        idempotency_key="tsk_wh_done_mid1",
        created_at=now,
    )
    db_session.add(t_done)
    db_session.flush()
    d_done = OutboundDispatch(
        dispatch_id="dsp_wh_done_mid1",
        task_id=t_done.id,
        channel_type="FANPAGE",
        account_id=acc1.id,
        source_id="br:dsp_wh_done_mid1",
        delivery_status="sent",
        external_msg_id="meta_out_MID1",
    )
    db_session.add(d_done)
    db_session.commit()
    meta_done = build_meta_task_metadata(t_done.id, d_done.dispatch_id)
    r_mid2 = ingest_meta_webhook_payload(db_session, {
        "object": "page",
        "entry": [{
            "id": "qa_wh_mid_check",
            "messaging": [{
                "sender": {"id": "qa_wh_mid_check"},
                "recipient": {"id": "qa_customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "MID2", "text": "Tin khác mang metadata cũ", "is_echo": True, "metadata": meta_done},
            }],
        }],
    })
    assert r_mid2["ingested_messages"] == 1
    assert r_mid2["human_takeovers"] == 1
    db_session.refresh(conv1)
    assert conv1.handoff_state == HandoffState.HUMAN_ACTIVE.value

    # 2. SENDING task with contradictory delivery_status=failed MUST NOT suppress echo.
    acc2, _conn2 = _seed_meta_page_env(db_session, page_id="qa_wh_disp_fail", messenger_mode="AI_AUTO")
    conv2 = Conversation(
        id="conv_wh_disp_fail",
        account_id=acc2.id,
        channel_type="FANPAGE",
        external_thread_id="meta_msg:qa_wh_disp_fail:qa_customer",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        created_at=now,
    )
    db_session.add(conv2)
    db_session.flush()
    t_bad = Task(
        id="tsk_wh_sending_bad",
        account_id=acc2.id,
        conversation_id=conv2.id,
        type=TaskType.MESSENGER_SEND.value,
        origin=TaskOrigin.AI.value,
        status=TaskStatus.SENDING.value,
        idempotency_key="tsk_wh_sending_bad",
        created_at=now,
    )
    db_session.add(t_bad)
    db_session.flush()
    d_bad = OutboundDispatch(
        dispatch_id="dsp_wh_sending_bad",
        task_id=t_bad.id,
        channel_type="FANPAGE",
        account_id=acc2.id,
        source_id="br:dsp_wh_sending_bad",
        delivery_status="failed",
    )
    db_session.add(d_bad)
    db_session.commit()
    meta_bad = build_meta_task_metadata(t_bad.id, d_bad.dispatch_id)
    r_bad = ingest_meta_webhook_payload(db_session, {
        "object": "page",
        "entry": [{
            "id": "qa_wh_disp_fail",
            "messaging": [{
                "sender": {"id": "qa_wh_disp_fail"},
                "recipient": {"id": "qa_customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "MID_EXT_REAL", "text": "Sale rep tay", "is_echo": True, "metadata": meta_bad},
            }],
        }],
    })
    assert r_bad["ingested_messages"] == 1
    assert r_bad["human_takeovers"] == 1
    db_session.refresh(conv2)
    assert conv2.handoff_state == HandoffState.HUMAN_ACTIVE.value
