"""Pancake must not fabricate delivery receipts after ambiguous outbound results."""
from types import SimpleNamespace

import httpx
import pytest

from app.connectors import pancake_chat


@pytest.mark.parametrize("receipt", [
    {}, {"data": {}}, {"id": True}, {"id": ["bad"]}, {"id": {"bad": "id"}},
    {"id": "maybe-sent", "uncertain": True},
    {"data": {"id": "maybe-sent", "uncertain": True}},
    {"id": "maybe-sent", "uncertain": True, "error": "delivery unknown"},
    {"success": False, "data": {"uncertain": True}},
    "html", "timeout", "server_error",
])
def test_ambiguous_pancake_response_is_not_delivery(db_session, monkeypatch, receipt):
    connection = SimpleNamespace(id="ci02c", enabled=True, perm_level="full", account_id="acc_sale_1", label="review")
    monkeypatch.setattr(pancake_chat, "_resolve_pancake_connection", lambda *args: connection)
    monkeypatch.setattr(pancake_chat, "_get_pancake_creds", lambda *args: ("review-page", "test-only", "https://pancake.invalid"))
    calls = []

    def handle(request):
        calls.append(request.method)
        if receipt == "timeout":
            raise httpx.ReadTimeout("reply lost after possible delivery", request=request)
        if receipt == "server_error":
            return httpx.Response(500, json={"error": "SECRET_UPSTREAM_BODY"})
        if receipt == "html":
            return httpx.Response(200, text="<html>invalid receipt</html>")
        return httpx.Response(200, json=receipt)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = pancake_chat.pancake_reply_conversation(
            db_session, conversation_id="fixture", message="fixture only", client=client,
        )
    assert calls == ["POST"], "Outbound attempt must not be retried"
    assert result.get("ok") is False and result.get("uncertain") is True
    assert "SECRET_UPSTREAM_BODY" not in str(result.get("error") or "")
    assert not result.get("message_id"), "Ambiguous receipt must not become a fabricated message ID"


def test_pancake_reply_valid_ids_explicit_rejection_no_leak_and_get_non_uncertain(db_session, monkeypatch):
    from app.core.models import ChannelType, Conversation, HandoffState, Message

    conv = Conversation(
        id="conv_ci02c_1",
        account_id="acc_sale_1",
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id="pancake:review-page:c1",
        handoff_state=HandoffState.AI_AUTO.value,
    )
    db_session.add(conv)
    db_session.commit()

    connection = SimpleNamespace(id="ci02c-2", enabled=True, perm_level="full", account_id="acc_sale_1", label="review")
    monkeypatch.setattr(pancake_chat, "_resolve_pancake_connection", lambda *args: connection)
    monkeypatch.setattr(
        pancake_chat, "_get_pancake_creds", lambda *args: ("review-page", "SECRET_PK_TOK", "https://pancake.invalid")
    )

    # 1. Valid string and int IDs succeed
    for payload, expected_id in (({"success": True, "id": "pk_real_1"}, "pk_real_1"), ({"data": {"id": 4201}}, "4201")):
        with httpx.Client(transport=httpx.MockTransport(lambda req, p=payload: httpx.Response(200, json=p))) as cli:
            res = pancake_chat.pancake_reply_conversation(
                db_session, conversation_id="c1", message="Gia may chuan", client=cli
            )
        assert res["ok"] is True and res["message_id"] == expected_id

    # 2. Explicit 4xx rejection -> uncertain=False
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(400, json={"success": False, "message": "Invalid thread"}))
    ) as cli:
        res_rej = pancake_chat.pancake_reply_conversation(
            db_session, conversation_id="c1", message="Gia may chuan", client=cli
        )
    assert res_rej["ok"] is False and res_rej["uncertain"] is False

    # 3. Timeout / HTML never leak secret token, customer text, or response body and write 0 fake Messages
    msg_before = db_session.query(Message).filter(Message.conversation_id == conv.id).count()
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>SECRET_BODY_DUMP</html>"))
    ) as cli:
        res_html = pancake_chat.pancake_reply_conversation(
            db_session, conversation_id="c1", message="SDT khach 0909888777", client=cli
        )
    assert res_html["ok"] is False and res_html["uncertain"] is True
    for sensitive in ("SECRET_PK_TOK", "SECRET_BODY_DUMP", "0909888777"):
        assert sensitive not in str(res_html.get("error") or "")
    assert db_session.query(Message).filter(Message.conversation_id == conv.id).count() == msg_before

    # 4. GET transport failure is NOT marked _transport_uncertain
    def fail_get(req):
        raise httpx.ReadTimeout("get timeout", request=req)

    with httpx.Client(transport=httpx.MockTransport(fail_get)) as cli:
        ok_g, status_g, data_g = pancake_chat._pancake_request("GET", "https://pancake.invalid/list", client=cli)
    assert ok_g is False and status_g == 0 and data_g.get("_transport_uncertain") is not True


@pytest.mark.parametrize(
    ("outcome_payload", "expected_status"),
    [
        ({"ok": False, "uncertain": True, "error": "TRANSPORT_ERROR:ReadTimeout"}, "UNCERTAIN"),
        ({}, "UNCERTAIN"),
        ({"ok": "yes"}, "UNCERTAIN"),
        ({"ok": True}, "UNCERTAIN"),
        ({"ok": True, "message_id": True}, "UNCERTAIN"),
        ("raise", "UNCERTAIN"),
        ({"ok": False, "uncertain": False, "error": "Invalid recipient"}, "FAILED"),
    ],
)
def test_worker_pancake_uncertain_missing_id_exception_and_no_retry(
    db_session, monkeypatch, outcome_payload, expected_status
):
    import json

    from app.core.engine import set_stop_all
    from app.core.models import (
        Account,
        AccountStatus,
        ChannelType,
        Conversation,
        ExternalConnection,
        GroupMode,
        HandoffState,
        MessengerMode,
        SyncState,
        Task,
        TaskOrigin,
        TaskStatus,
        TaskType,
        utcnow,
    )
    from app.core.worker import AccountWorkerOrchestrator

    set_stop_all(db_session, enabled=False, actor="test_ci02c")
    acc = Account(
        id="acc_pancake_ci02c_page",
        name="Pancake CI02C",
        persona_id="sale_1",
        channel_type=ChannelType.FANPAGE.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
        created_at=utcnow(),
    )
    conv = Conversation(
        id="conv_pk_ci02c",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="pancake:ci02c_page:pk_c1",
        customer_name="Khach PK",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        context_version=1,
        created_at=utcnow(),
    )
    task = Task(
        id="tsk_pk_ci02c",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="idem_pk_ci02c",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"text": "Chao anh"}, ensure_ascii=False),
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id="conn_pk_ci02c",
        connector_type="pancake_chat",
        label="Pancake CI02C",
        account_id=acc.id,
        external_id="ci02c_page",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([acc, conn, conv, task])
    db_session.commit()

    calls = []

    def fake_reply(*args, **kwargs):
        calls.append(1)
        if outcome_payload == "raise":
            raise RuntimeError("socket dropped after send")
        return outcome_payload

    monkeypatch.setattr(pancake_chat, "pancake_reply_conversation", fake_reply)
    orch = AccountWorkerOrchestrator()
    res = orch.run_account_tick(db_session, account_id=acc.id)
    assert res["ok"] is False
    db_session.refresh(task)
    assert task.status == expected_status
    assert len(calls) == 1

    # Next tick must never replay UNCERTAIN (or FAILED) task
    orch.run_account_tick(db_session, account_id=acc.id)
    assert len(calls) == 1
