"""API connector routing must not depend on an account ID naming convention."""
import json

import pytest

from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token
from app.core.engine import set_stop_all
from app.core.models import Account, Conversation, Task
from app.core.worker import AccountWorkerOrchestrator


@pytest.mark.parametrize("thread", ["meta_msg:page:customer", "meta_cmt:page:comment", "pancake:page:customer"])
def test_custom_account_routes_canonical_thread_to_connector(db_session, monkeypatch, thread):
    set_stop_all(db_session, enabled=False, actor="fixture")
    account = Account(
        id="custom_fanpage", name="Fixture", persona_id="sale_1", channel_type="FANPAGE",
        messenger_mode="HUMAN_ONLY", group_mode="OFF", status="ACTIVE", stop_flag=False,
    )
    conv = Conversation(
        id="ci04f-conv", account_id=account.id, channel_type="FANPAGE", external_thread_id=thread,
        handoff_state="HUMAN_ACTIVE", sync_state="READY",
    )
    task = Task(
        id="ci04f-task", account_id=account.id, conversation_id=conv.id, origin="HUMAN",
        type="MESSENGER_SEND", idempotency_key="ci04f-route", status="PENDING",
        payload_json=json.dumps({"text": "fixture only"}),
    )
    db_session.add_all([account, conv, task])
    db_session.commit()
    calls = []
    orchestrator = AccountWorkerOrchestrator()

    def connector(*args, **kwargs):
        calls.append(kwargs["task"].id)
        return False, "intercepted before transport"

    monkeypatch.setattr(orchestrator, "_execute_connector_outbound_task", connector)
    result = orchestrator.run_account_tick(db_session, account_id=account.id)
    assert result["action"] == "EXECUTED_CONNECTOR_REPLY"
    assert calls == [task.id], "Canonical API thread must not require a browser page"


@pytest.mark.parametrize(
    ("acc_id", "channel", "thread", "expect_connector"),
    [
        ("acc_meta_legacy_1", "FANPAGE", "raw_legacy_psid", True),
        ("acc_pancake_legacy_1", "FANPAGE", "raw_legacy_conv", True),
        ("zalo_custom_1", "ZALO", "zalo:conn1:uid1", True),
        ("custom_fanpage_z", "FANPAGE", "zalo:conn1:uid1", False),
        ("acc_sale_1", "PERSONAL", "fb_browser_thread_1", False),
    ],
)
def test_legacy_zalo_and_browser_routing_boundaries(db_session, monkeypatch, acc_id, channel, thread, expect_connector):
    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, acc_id)
    if account is None:
        account = Account(
            id=acc_id, name="Fixture", persona_id="sale_1", channel_type=channel,
            messenger_mode="HUMAN_ONLY", group_mode="OFF", status="ACTIVE", stop_flag=False,
        )
        db_session.add(account)
    else:
        account.channel_type = channel
        account.status = "ACTIVE"
        account.stop_flag = False
    conv = Conversation(
        id=f"ci04f-b-{acc_id}", account_id=account.id, channel_type=channel, external_thread_id=thread,
        handoff_state="HUMAN_ACTIVE", sync_state="READY",
    )
    task = Task(
        id=f"ci04f-t-{acc_id}", account_id=account.id, conversation_id=conv.id, origin="HUMAN",
        type="MESSENGER_SEND", idempotency_key=f"ci04f-b-{acc_id}", status="PENDING",
        payload_json=json.dumps({"text": "fixture only"}),
    )
    db_session.add_all([conv, task])
    db_session.commit()

    calls = []
    orchestrator = AccountWorkerOrchestrator()

    def connector(*args, **kwargs):
        calls.append(kwargs["task"].id)
        return False, "intercepted"

    monkeypatch.setattr(orchestrator, "_execute_connector_outbound_task", connector)
    result = orchestrator.run_account_tick(db_session, account_id=account.id)
    if expect_connector:
        assert result["action"] == "EXECUTED_CONNECTOR_REPLY"
        assert calls == [task.id]
    else:
        assert result["action"] == "DEFERRED_NO_BROWSER_PAGE"
        assert calls == []


@pytest.mark.parametrize("bad_thread", ["unknown_raw_thread", "zalo:conn1:uid1", "pancake:missing_conv"])
def test_unknown_direct_connector_target_fails_closed_without_calling_pancake(db_session, monkeypatch, bad_thread):
    from app.connectors import pancake_chat
    from app.core.engine import acquire_account_lock, lease_next_task

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = Account(
        id="custom_unknown_fp", name="Fixture", persona_id="sale_1", channel_type="FANPAGE",
        messenger_mode="HUMAN_ONLY", group_mode="OFF", status="ACTIVE", stop_flag=False,
    )
    conv = Conversation(
        id="ci04f-unk-conv", account_id=account.id, channel_type="FANPAGE", external_thread_id=bad_thread,
        handoff_state="HUMAN_ACTIVE", sync_state="READY",
    )
    task = Task(
        id="ci04f-unk-task", account_id=account.id, conversation_id=conv.id, origin="HUMAN",
        type="MESSENGER_SEND", idempotency_key="ci04f-unk", status="PENDING",
        payload_json=json.dumps({"text": "do not send to pancake", "external_thread_id": bad_thread}),
    )
    db_session.add_all([account, conv, task])
    db_session.commit()

    pancake_calls = []

    def _forbidden_pancake(*args, **kwargs):
        pancake_calls.append((args, kwargs))
        return {"ok": True, "message_id": "should_never_happen"}

    monkeypatch.setattr(pancake_chat, "pancake_reply_conversation", _forbidden_pancake)
    lock = acquire_account_lock(db_session, account_id=account.id, worker_id="w_ci04f")
    leased = lease_next_task(db_session, account_id=account.id, worker_id="w_ci04f")
    assert leased is not None
    ok, detail = AccountWorkerOrchestrator()._execute_connector_outbound_task(
        db_session,
        acc=account,
        task=task,
        worker_id="w_ci04f",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock.lock_generation,
    )
    assert ok is False
    assert detail == "UNSUPPORTED_CONNECTOR_TARGET"
    assert pancake_calls == []
    db_session.refresh(task)
    assert task.status == "FAILED"


def test_routes_ops_human_reply_and_ai_handoff_tick_custom_canonical_account(db_session, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import app as fastapi_app
    from app.api import routes_ops
    from app.config import settings
    from app.core.models import Message, SenderOrigin
    from app.db import get_db

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = Account(
        id="custom_fp_api", name="Custom FP", persona_id="sale_1", channel_type="FANPAGE",
        messenger_mode="AI_AUTO", group_mode="OFF", status="ACTIVE", stop_flag=False,
    )
    conv = Conversation(
        id="ci04f-api-conv", account_id=account.id, channel_type="FANPAGE",
        external_thread_id="meta_msg:page99:cust88", handoff_state="HUMAN_ACTIVE", sync_state="READY",
    )
    cust_msg = Message(
        id="ci04f-cust-msg", conversation_id=conv.id, channel_type="FANPAGE", account_id=account.id,
        external_msg_id="m_cust_ci04f", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Shop oi laptop 10tr co may nao?",
    )
    db_session.add_all([account, conv, cust_msg])
    db_session.commit()

    ticked_accounts: list[str] = []

    def _fake_tick(s, *, account_id, **kwargs):
        ticked_accounts.append(account_id)
        return {"ok": True, "account_id": account_id, "action": "EXECUTED_CONNECTOR_REPLY", "task_id": "mock"}

    monkeypatch.setattr(settings, "admin_api_token", "ci04f-token")
    monkeypatch.setattr(settings, "ai_provider_mode", "openai_9router")
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "")
    monkeypatch.setattr(routes_ops.worker_manager.orchestrator, "run_account_tick", _fake_tick)

    class _SyncThread:
        def __init__(self, target, args=(), daemon=True):
            self._target = target
            self._args = args

        def start(self):
            # Avoid opening a separate SessionLocal DB; call tick spy directly on db_session
            routes_ops.worker_manager.orchestrator.run_account_tick(db_session, account_id=self._args[0])

    import threading

    monkeypatch.setattr(threading, "Thread", _SyncThread)

    def _override_get_db():
        yield db_session

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)
        headers = {"Authorization": "Bearer ci04f-token", "Accept": "application/json"}
        csrf = issue_csrf_token(settings.admin_api_token)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)

        # 1. Human reply on custom account + canonical meta_msg thread queues Task and triggers immediate tick
        r_hr = client.post(
            f"/api/chat/{conv.id}/human-reply",
            data={"csrf_token": csrf, "reply_text": "Chao anh, em tu van ngay!"},
            headers=headers,
        )
        assert r_hr.status_code == 200 and r_hr.json()["ok"] is True
        assert ticked_accounts == [account.id]

        # 2. AI handoff wakes the parallel queue, without an inline tick under the account lock.
        from app.autosale.inbox_pro import clear_conversation_yield_window

        ticked_accounts.clear()
        wakeups = []
        monkeypatch.setattr("app.core.realtime_bus.wake_connector_outbound", lambda: wakeups.append(True))
        clear_conversation_yield_window(db_session, conv.id)
        db_session.add(Message(
            id="ci04f-return", conversation_id=conv.id, channel_type="FANPAGE", account_id=account.id,
            external_msg_id="m_return", sender_origin=SenderOrigin.CUSTOMER.value, content_text="Còn máy nào?",
        ))
        db_session.commit()
        r_ho = client.post(
            f"/api/chat/{conv.id}/set-handoff",
            data={"csrf_token": csrf, "handoff_state": "AI_AUTO", "expected_handoff_version": conv.handoff_version},
            headers=headers,
        )
        assert r_ho.status_code == 200 and r_ho.json()["ok"] is True
        assert r_ho.json()["ai_action"] == "AI_AUTO_TASK_QUEUED"
        assert wakeups and not ticked_accounts
        assert db_session.query(Task).filter_by(account_id=account.id, origin="AI", status="PENDING").count() == 1
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)
