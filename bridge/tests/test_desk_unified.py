"""Offline cross-channel Desk contract and safety checks."""
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.core.models import Account, Conversation, ConversationInboxState, ConversationTagAssignment, ExternalConnection, Message, Task, utcnow

URL = "/api/desk/v1/threads"


def test_filter_and_seek_past_500(api_client, admin_headers, db_session):
    now = utcnow()
    channels = ["FANPAGE", "PERSONAL", "TIKTOK", "WEBSITE", "ZALO"]
    db_session.add_all([Account(id=ch, name=ch, channel_type=ch) for ch in channels])
    db_session.flush()
    for i in range(501):
        ch = channels[i % len(channels)]
        db_session.add(Conversation(
            id=f"t{i:04}", account_id=ch, channel_type=ch, external_thread_id=str(i),
            customer_name="Đặng Thảo" if not i else "Trùng tên", created_at=now,
        ))
    db_session.flush()
    db_session.add(ConversationTagAssignment(id="tag", conversation_id="t0000", tag_key="hot", tag_label="Hot"))
    db_session.add(ConversationInboxState(conversation_id="t0000", is_unread=True, unread_count=3))
    db_session.commit()

    def page(**params):
        r = api_client.get(URL, params=params, headers=admin_headers)
        assert r.status_code == 200, r.text
        return r.json()

    first = page(limit=200)
    assert first["total"] == first["who_counts"]["all"] == 501
    assert first["who_counts"]["unread"] == 3
    assert [r["channel_type"] for r in first["threads"][:5]] == [channels[i % 5] for i in range(500, 495, -1)]
    second = page(limit=200, cursor=first["next_cursor"])
    last = page(limit=200, cursor=second["next_cursor"])
    assert not last["has_more"] and last["next_cursor"] is None
    assert [r["id"] for p in (first, second, last) for r in p["threads"]] == [f"t{i:04}" for i in range(500, -1, -1)]
    for params in ({"tag":"hot"}, {"who":"you"}, {"unread_only":True}, {"q":"dang thao"}):
        result = page(**params)
        assert result["total"] == 1 and result["threads"][0]["id"] == "t0000"
    assert page(offset=500)["threads"][0]["id"] == "t0000"
    for params in ({"cursor":"bad"}, {"cursor":first["next_cursor"], "offset":1}):
        assert api_client.get(URL, params=params, headers=admin_headers).status_code == 400

def test_read_watermark_handoff_and_channel_capabilities(api_client, admin_headers, db_session):
    from app.autosale.inbox_pro import mark_conversation_unread
    from app.core.engine import set_stop_all

    for account_id, channel, ref in [("custom", "FANPAGE", "page1"), ("other", "FANPAGE", "page2"), ("tt", "TIKTOK", "tt")]:
        db_session.add(Account(id=account_id, name=account_id, channel_type=channel))
        db_session.flush()
        db_session.add(ExternalConnection(id=ref, connector_type="meta_page" if account_id != "tt" else "tiktok_business",
                                          account_id=account_id, external_id=ref))
        db_session.add(Conversation(id=account_id, channel_type=channel, account_id=account_id, customer_name="Trùng tên",
                                    external_thread_id=f"meta_msg:{ref}:psid" if account_id != "tt" else "tiktok:tt:psid"))
    db_session.commit()
    db_session.add(Message(id="m1", channel_type="FANPAGE", account_id="custom", conversation_id="custom", external_msg_id="e1"))
    mark_conversation_unread(db_session, "custom", commit=True)

    def detail(cid):
        return api_client.get(f"{URL}/{cid}/messages", headers=admin_headers).json()["conversation"]

    def send(cid, action="send", **data):
        return api_client.post(f"{URL}/{cid}/{action}", headers=admin_headers, json=data)

    c = detail("custom")
    assert c["source_refs"]["connection_id"] == "page1" and c["capabilities"]["send_text"]
    assert not detail("tt")["capabilities"]["send_text"]
    assert send("tt", text="No route").status_code == 422
    assert not db_session.query(Task).count()
    read = dict(expected_context_version=c["context_version"], expected_unread_version=c["unread_version"],
                last_seen_message_id=c["last_message_id"])
    mark_conversation_unread(db_session, "custom", manual=True, commit=True)
    assert send("custom", "read", **read).status_code == 409
    assert detail("custom")["is_unread"]
    read["expected_unread_version"] = detail("custom")["unread_version"]
    assert send("custom", "read", **read).status_code == 200
    ver = c["handoff_version"]
    assert send("custom", "handoff", state="HUMAN_ACTIVE", expected_handoff_version=ver).status_code == 200
    assert send("custom", "handoff", state="AI_AUTO", expected_handoff_version=ver).status_code == 409
    assert detail("custom")["handoff_state"] == "HUMAN_ACTIVE"
    set_stop_all(db_session, True, actor="test")
    assert not detail("custom")["capabilities"]["send_text"]
    assert send("custom", text="stop").status_code == 423
    set_stop_all(db_session, False, actor="test")
    other = db_session.get(Conversation, "other")
    other.external_thread_id = "meta_msg:page1:psid"
    db_session.commit()
    assert not detail("other")["capabilities"]["send_text"]
    assert send("other", text="Wrong page").status_code == 403
    data = dict(text="Đúng tài khoản", client_request_id="send_9000")
    r = send("custom", **data)
    assert r.status_code == 200 and r.json()["delivery_status"] == "queued"
    assert db_session.query(Task).one().account_id == "custom"

    task = db_session.query(Task).one()
    for status, delivery in [("PENDING","queued"), ("SENDING","sending"), ("UNCERTAIN","uncertain"),
                             ("FAILED","failed"), ("SUCCEEDED","sent")]:
        task.status = status
        db_session.commit()
        body = send("custom", **data).json()
        assert body["delivery_status"] == delivery and body["created_task_id"] == task.id
        if status == "UNCERTAIN":
            r_new = send("custom", text="Thử lại", client_request_id="new")
            assert r_new.status_code == 200
            new_tid = r_new.json()["created_task_id"]
            assert new_tid != task.id
            db_session.expire_all()
            assert db_session.get(Task, task.id).status == "UNCERTAIN"
            task = db_session.get(Task, task.id)
    assert send("custom", text="Nội dung khác", client_request_id="send_9000").status_code == 409
    assert send("custom", text="test", client_request_id="0/0").status_code == 422
    assert db_session.query(Task).count() == 2
    assert db_session.query(Message).filter_by(conversation_id="custom").count() == 3


def test_sse_resync_and_image_upload(api_client, admin_headers, monkeypatch, tmp_path):
    import io

    from PIL import Image

    from app.core.realtime_bus import get_latest_inbox_seq

    base = "/api/desk/v1"
    seq = get_latest_inbox_seq()
    res = api_client.get(f"{base}/stream?once=true", headers={**admin_headers, "Last-Event-ID": str(seq+1)})
    assert f"id: {seq}" in res.text and '"type": "resync"' in res.text
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")
    url = base + "/media/upload"
    assert api_client.post(url, content=b"bad").status_code == 401
    assert api_client.post(url, content=b"bad", headers=admin_headers).status_code == 422
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, "PNG")
    asset = api_client.post(url, headers=admin_headers, content=buf.getvalue()).json()
    assert asset["url"] == "/api/media/files/" + asset["id"]
    assert api_client.get(asset["url"], headers=admin_headers).status_code == 200


def test_fanpage_24h_vs_uncertain_vs_sending_and_exact_receipt(api_client, admin_headers, db_session):
    from app.core.models import OutboundDispatch, TaskOrigin, TaskStatus, TaskType

    acc = Account(id="fp_rec", name="FP Receipt", channel_type="FANPAGE", status="ACTIVE")
    db_session.add(acc)
    db_session.flush()
    db_session.add(ExternalConnection(
        id="page_rec", connector_type="meta_page", account_id=acc.id, external_id="page_rec",
        perm_level="safe", enabled=True, status="CONNECTED",
    ))
    conv = Conversation(
        id="conv_fp_rec", channel_type="FANPAGE", account_id=acc.id,
        external_thread_id="meta_msg:page_rec:psid_1", customer_name="Khach FP",
    )
    db_session.add(conv)
    db_session.commit()

    # 1) Clean Fanpage 24h failure: FAILED + failed OutboundDispatch without external_msg_id
    r = api_client.post(
        f"{URL}/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Chao anh 24h", "client_request_id": "req_24h_fail"},
    )
    assert r.status_code == 200
    tid_24h = r.json()["created_task_id"]
    task_24h = db_session.get(Task, tid_24h)
    task_24h.status = TaskStatus.FAILED.value
    task_24h.error_message = "Đã quá 24 giờ kể từ tin cuối khách nhắn cho Page"
    disp = db_session.query(OutboundDispatch).filter_by(task_id=tid_24h).one()
    disp.delivery_status = "failed"
    disp.external_msg_id = None
    db_session.commit()

    detail = api_client.get(
        f"{URL}/{conv.id}/messages",
        params={"client_request_id": "req_24h_fail"},
        headers=admin_headers,
    ).json()
    assert detail["conversation"]["has_unresolved_send"] is False
    assert detail["conversation"]["previous_send_uncertain"] is False
    assert detail["request_receipt"]["client_request_id"] == "req_24h_fail"
    assert detail["request_receipt"]["delivery_status"] == "failed"
    assert "24 giờ" in detail["request_receipt"]["delivery_error"]

    # Ambiguity fail-closed: failed task with unexpected external_msg_id yields None receipt
    disp = db_session.query(OutboundDispatch).filter_by(task_id=tid_24h).one()
    disp.external_msg_id = "meta_out_unexpected"
    db_session.commit()
    ambig = api_client.get(
        f"{URL}/{conv.id}/messages",
        params={"client_request_id": "req_24h_fail"},
        headers=admin_headers,
    ).json()
    assert ambig["request_receipt"] is None

    # 2) Separate SENDING (has_unresolved_send=True, previous_send_uncertain=False)
    #    from UNCERTAIN (has_unresolved_send=True, previous_send_uncertain=True)
    t_send = Task(
        id="task_sending_sep", account_id=acc.id, conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value, type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.SENDING.value, idempotency_key=f"desk:{conv.id}:req_sep",
        payload_json='{"text":"hi"}',
    )
    db_session.add(t_send)
    db_session.commit()
    d_sending = api_client.get(f"{URL}/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    assert d_sending["has_unresolved_send"] is True
    assert d_sending["previous_send_uncertain"] is False

    t_send.status = TaskStatus.UNCERTAIN.value
    db_session.commit()
    d_unc = api_client.get(f"{URL}/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    assert d_unc["has_unresolved_send"] is True
    assert d_unc["previous_send_uncertain"] is True


def test_personal_human_dispatch_targeted_and_no_browser_honest_status(
    api_client, admin_headers, db_session, monkeypatch,
):
    from sqlalchemy.orm import sessionmaker

    from app.core.engine import set_stop_all
    from app.core.models import TaskOrigin, TaskStatus, TaskType
    from app.core.worker import AccountWorkerOrchestrator, BackgroundWorkerManager

    acc = Account(id="acc_pers_1", name="Sale FB 1", channel_type="PERSONAL", status="ACTIVE")
    db_session.add(acc)
    db_session.flush()
    conv = Conversation(
        id="conv_pers_1", channel_type="PERSONAL", account_id=acc.id,
        external_thread_id="1000999888777", customer_name="Khach FB",
    )
    msg = Message(
        id="msg_pers_out_1", conversation_id=conv.id, channel_type="PERSONAL",
        account_id=acc.id, external_msg_id="m_pers_out_1", sender_origin="HUMAN_CHATWOOT",
        content_text="Tin dang cho",
    )
    old_task = Task(
        id="task_pers_old", account_id=acc.id, conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value, type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value, idempotency_key="old_pers_key",
        payload_json='{"text":"old","local_message_id":"msg_pers_out_1"}',
    )
    new_task = Task(
        id="task_pers_new", account_id=acc.id, conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value, type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value, idempotency_key="new_pers_key",
        payload_json='{"text":"new","external_thread_id":"1000999888777"}',
    )
    db_session.add_all([conv, msg, old_task, new_task])
    db_session.commit()

    # Without a live browser: GET /messages surfaces send_block_reason + delivery_error on queued msg
    d_no_browser = api_client.get(f"{URL}/{conv.id}/messages", headers=admin_headers).json()
    assert d_no_browser["conversation"]["capabilities"]["send_text"] is False
    assert "trình duyệt" in d_no_browser["conversation"]["send_block_reason"].lower()
    m_row = d_no_browser["messages"][0]
    assert m_row["delivery_status"] == "queued"
    assert "trình duyệt" in (m_row["delivery_error"] or "").lower()

    # Targeted dispatch fails closed when no live browser is running (no fake success, no global worker)
    factory = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)

    class _FakeSupervisor:
        live = False
        ran_pages = 0

        def has_live_managed_session(self, account_id: str) -> bool:
            return self.live and account_id == acc.id

        def is_fenced(self, *_args) -> bool:
            return False

        def fence_callback(self, *_args) -> bool:
            return True

        def run_on_account_page(self, account_id: str, fn, timeout: float = 45.0):
            self.ran_pages += 1

            class _FakePage:
                url = "https://www.messenger.com/t/1000999888777"

            class _FakeCtx:
                pages = [_FakePage()]

            return True, fn(_FakeCtx(), _FakePage())

    sup = _FakeSupervisor()
    mgr = BackgroundWorkerManager(AccountWorkerOrchestrator(pw_supervisor=sup))
    assert mgr.dispatch_personal_human_task(acc.id, new_task.id, session_factory=factory, async_dispatch=False) is False
    assert sup.ran_pages == 0
    assert mgr._running is False

    # With live browser + STOP_ALL: still blocked, no send, no fake success
    sup.live = True
    set_stop_all(db_session, True, actor="test")
    assert mgr.dispatch_personal_human_task(acc.id, new_task.id, session_factory=factory, async_dispatch=False) is False
    db_session.expire_all()
    assert db_session.get(Task, new_task.id).status == TaskStatus.PENDING.value
    set_stop_all(db_session, False, actor="test")

    # With live browser & STOP_ALL off: dispatches ONLY new_task, leaves old_task untouched
    executed: list[str] = []

    def _fake_exec(self, session, *, task_id, worker_id, task_lease_generation, account_lock_generation, page, catalog_adapter):
        from app.core.engine import authorize_dispatch, complete_task_dispatch

        ok, reason = authorize_dispatch(
            session, task_id=task_id, worker_id=worker_id,
            task_lease_generation=task_lease_generation, account_lock_generation=account_lock_generation,
        )
        assert ok, reason
        executed.append(task_id)
        complete_task_dispatch(
            session, task_id=task_id, outcome=TaskStatus.SUCCEEDED, worker_id=worker_id,
            task_lease_generation=task_lease_generation, account_lock_generation=account_lock_generation,
            external_msg_id="fb_pers_sent_1",
        )
        return True, "fb_pers_sent_1"

    monkeypatch.setattr("app.core.worker.PersonalMessengerAdapter.execute_outbound_messenger_task", _fake_exec)
    assert mgr.dispatch_personal_human_task(acc.id, new_task.id, session_factory=factory, async_dispatch=False) is True
    assert executed == [new_task.id]
    assert mgr._running is False
    db_session.expire_all()
    assert db_session.get(Task, new_task.id).status == TaskStatus.SUCCEEDED.value
    assert db_session.get(Task, old_task.id).status == TaskStatus.PENDING.value
