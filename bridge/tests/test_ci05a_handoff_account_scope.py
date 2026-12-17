"""Changing one conversation must preserve the account's autonomy ceiling."""
import pytest
from starlette.requests import Request

from app.api import routes_ops
from app.core.models import Account, Conversation, HandoffState, MessengerMode, SyncState, Task


@pytest.mark.parametrize("account_mode", [MessengerMode.HUMAN_ONLY.value, MessengerMode.AI_DRAFT.value])
def test_conversation_handoff_does_not_enable_account_wide_auto(db_session, monkeypatch, account_mode):
    account = db_session.get(Account, "acc_sale_1")
    account.messenger_mode = account_mode
    conv = Conversation(
        id="ci05a-thread", account_id=account.id, channel_type=account.channel_type,
        external_thread_id="ci05a-thread", handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add(conv)
    db_session.commit()
    monkeypatch.setattr(routes_ops, "verify_admin_form_csrf", lambda *args: None)
    request = Request({"type": "http", "headers": [(b"accept", b"application/json")]})
    routes_ops.set_conversation_handoff_state_endpoint(
        request=request, conversation_id=conv.id, handoff_state=HandoffState.AI_AUTO.value,
        expected_handoff_version=conv.handoff_version, redirect_to="/inbox", csrf_token=None, _auth="fixture", db=db_session,
    )
    db_session.refresh(account)
    assert account.messenger_mode == account_mode


@pytest.mark.parametrize("account_mode", [MessengerMode.HUMAN_ONLY.value, MessengerMode.AI_DRAFT.value])
def test_inbound_trigger_preserves_account_ceiling(db_session, account_mode):
    from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation
    from app.core.engine import set_stop_all

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, "acc_sale_1")
    account.messenger_mode = account_mode
    conv = Conversation(
        id="ci05a-inbound", account_id=account.id, channel_type=account.channel_type,
        external_thread_id="ci05a-inbound", handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.commit()
    trigger_ai_for_inbound_conversation(
        db_session, conversation_id=conv.id, customer_text="fixture only", commit=True,
    )
    db_session.refresh(account)
    assert account.messenger_mode == account_mode
    assert db_session.query(Task).filter(Task.conversation_id == conv.id).count() == 0


def test_inbound_trigger_queues_ai_task_when_account_explicitly_ai_auto(db_session):
    from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation
    from app.core.engine import set_stop_all
    from app.core.models import TaskOrigin, TaskStatus, TaskType

    set_stop_all(db_session, enabled=False, actor="fixture")
    account = db_session.get(Account, "acc_sale_2")
    assert account is not None and account.messenger_mode == MessengerMode.AI_AUTO.value
    conv = Conversation(
        id="ci05a-positive-auto",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci05a-positive-auto",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.commit()

    res = trigger_ai_for_inbound_conversation(
        db_session, conversation_id=conv.id, customer_text="Tu van ThinkPad 12tr", commit=True
    )
    assert res["ok"] is True and res["action"] == "AI_AUTO_TASK_QUEUED"
    tasks = db_session.query(Task).filter(Task.conversation_id == conv.id).all()
    assert len(tasks) == 1
    assert tasks[0].origin == TaskOrigin.AI.value
    assert tasks[0].type == TaskType.MESSENGER_SEND.value
    assert tasks[0].status == TaskStatus.PENDING.value


def test_set_handoff_rejects_invalid_state_without_mutation_and_prevents_stale_version_rollback(
    db_session, monkeypatch
):
    from fastapi import HTTPException
    from sqlalchemy import update

    account = db_session.get(Account, "acc_sale_2")
    assert account is not None
    conv = Conversation(
        id="ci05a-ver-guard",
        account_id=account.id,
        channel_type=account.channel_type,
        external_thread_id="ci05a-ver-guard",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=2,
    )
    db_session.add(conv)
    db_session.commit()

    monkeypatch.setattr(routes_ops, "verify_admin_form_csrf", lambda *args: None)
    request = Request({"type": "http", "headers": [(b"accept", b"application/json")]})

    # 1. Invalid handoff_state raises HTTP 400 and leaves state/version untouched
    with pytest.raises(HTTPException) as exc_info:
        routes_ops.set_conversation_handoff_state_endpoint(
            request=request,
            conversation_id=conv.id,
            handoff_state="BOGUS_STATE", expected_handoff_version=2,
            redirect_to="/inbox",
            csrf_token=None,
            _auth="fixture",
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert conv.handoff_version == 2

    # 2. Stale identity-map row (version=2 in memory) must reload fresh DB version=7 -> bump to 8, never regress to 3
    db_session.execute(
        update(Conversation)
        .where(Conversation.id == conv.id)
        .values(handoff_version=7)
        .execution_options(synchronize_session=False)
    )
    db_session.commit()
    assert conv.handoff_version == 2  # stale in identity map

    with pytest.raises(HTTPException) as conflict:
        routes_ops.set_conversation_handoff_state_endpoint(
            request=request, conversation_id=conv.id, handoff_state=HandoffState.AI_DRAFT.value,
            expected_handoff_version=2, redirect_to="/inbox", csrf_token=None, _auth="fixture", db=db_session,
        )
    assert conflict.value.status_code == 409
    db_session.refresh(conv)
    assert conv.handoff_version == 7 and conv.handoff_state == HandoffState.HUMAN_ACTIVE.value

    res = routes_ops.set_conversation_handoff_state_endpoint(
        expected_handoff_version=7,
        request=request,
        conversation_id=conv.id,
        handoff_state=HandoffState.AI_DRAFT.value,
        redirect_to="/inbox",
        csrf_token=None,
        _auth="fixture",
        db=db_session,
    )
    assert res["ok"] is True
    assert res["handoff_state"] == HandoffState.AI_DRAFT.value
    assert res["handoff_version"] == 8
    db_session.refresh(conv)
    assert conv.handoff_version == 8
