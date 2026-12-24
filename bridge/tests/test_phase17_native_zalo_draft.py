"""Offline verification of human-approved native Zalo text in the Desk API."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import app
from app.autosale.inbox_pro import save_conversation_ai_draft
from app.autosale.inbox_projection import build_thread_contract
from app.config import settings
from app.core.desk_collab import create_desk_user
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
)
from app.db import get_db


DRAFT = "No test delivery, offline only."


def _native_rows():
    acc = Account(
        id="acc_zalo_666444",
        name="Internal test",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=False,
    )
    conn = ExternalConnection(
        id="draft_native_local",
        connector_type="zalo_ctdozlite",
        external_id="666444",
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        perm_level="safe",
        meta_json='{"api_port": 17891, "relay_mode": false}',
    )
    conv = Conversation(
        id="draft_native_thread",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id=f"zalo:{conn.id}:123123",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=3,
        context_version=5,
    )
    ctx = ConversationContext(
        conversation_id=conv.id,
        peer_kind="PERSON",
        thread_type="user",
        native_thread_id="123123",
        provider="ctdozlite",
    )
    return acc, conn, conv, ctx


@pytest.mark.parametrize(
    "blocked",
    [
        "group",
        "legacy-context",
        "other-peer",
        "invalid-peer",
        "self-peer",
        "invalid-uin",
        "wrong-local-owner",
        "invalid-port",
        "other-account",
        "disabled",
        "paused",
        "missing-scope",
        "readonly",
        "bad-metadata",
        "relay",
        "ambiguous",
        "stopped",
        "human-active",
    ],
)
def test_native_draft_projection_rejects_unverified_scope(blocked: str) -> None:
    acc, conn, conv, ctx = _native_rows()
    conns = [conn]
    if blocked == "group":
        ctx.peer_kind, ctx.thread_type = "GROUP", "group"
    elif blocked == "legacy-context":
        ctx.provider = "zalo_mcp"
    elif blocked == "other-peer":
        ctx.native_thread_id = "133333"
    elif blocked in {"invalid-peer", "self-peer"}:
        ctx.native_thread_id = "nondigit" if blocked == "invalid-peer" else conn.external_id
        conv.external_thread_id = f"zalo:{conn.id}:{ctx.native_thread_id}"
    elif blocked == "invalid-uin":
        conn.external_id = "unknown"
    elif blocked == "wrong-local-owner":
        acc.id = conn.account_id = conv.account_id = "noncanonical_account"
    elif blocked == "invalid-port":
        conn.meta_json = '{"api_port": 8080}'
    elif blocked == "other-account":
        conn.account_id = "different_account"
    elif blocked == "disabled":
        conn.enabled = False
    elif blocked == "paused":
        conn.status = "NEEDS_QR"
    elif blocked == "missing-scope":
        conn.perm_level = ""
    elif blocked == "readonly":
        conn.perm_level = "readonly"
    elif blocked == "bad-metadata":
        conn.meta_json = "{"
    elif blocked == "relay":
        conn.meta_json = '{"api_port": 17891, "relay_mode": true}'
    elif blocked == "ambiguous":
        conns.append(ExternalConnection(
            id="draft_native_other",
            connector_type="zalo_ctdozlite",
            account_id=acc.id,
            enabled=True,
        ))
    elif blocked == "human-active":
        conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
    actual = build_thread_contract(conv, acc, ctx, conns, blocked == "stopped")
    assert actual["capabilities"]["approve_draft"] is False


def test_desk_native_zalo_draft_uses_existing_human_text_and_keeps_safety_gates(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "offline-phase17-admin")
    acc, conn, conv, ctx = _native_rows()
    db_session.add_all([acc, conn, conv, ctx])
    db_session.commit()
    save_conversation_ai_draft(db_session, conv.id, draft_text=DRAFT, context_version=5, commit=True)
    set_stop_all(db_session, False, actor="offline_test")
    _, _, submit_token = create_desk_user(
        db_session,
        username="draft_reviewer",
        display_name="Test Reviewer",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": True},
    )
    _, _, no_ai_token = create_desk_user(
        db_session,
        username="draft_noai",
        display_name="Test No AI",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": False},
    )
    assert submit_token and no_ai_token
    headers = {"Authorization": f"Bearer {submit_token}"}
    no_ai_headers = {"Authorization": f"Bearer {no_ai_token}"}
    route = f"/api/desk/v1/threads/{conv.id}"
    payload = {
        "text": DRAFT,
        "approve_draft": True,
        "expected_handoff_version": 3,
        "expected_context_version": 5,
        "client_request_id": "offline-native-draft-1",
    }

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        inbox = client.get(f"{route}/messages", headers=headers)
        assert inbox.status_code == 200, inbox.text
        assert inbox.json()["conversation"]["capabilities"]["approve_draft"] is True
        assert (
            client.get(f"{route}/messages", headers=no_ai_headers)
            .json()["conversation"]["capabilities"]["approve_draft"] is False
        )
        assert client.post(f"{route}/send", headers=no_ai_headers, json=payload).status_code == 403
        assert client.post(
            f"{route}/send", headers=headers, json={**payload, "expected_context_version": 4}
        ).status_code == 409
        assert client.post(
            f"{route}/send", headers=headers, json={**payload, "text": "Changed draft"}
        ).status_code == 409
        set_stop_all(db_session, True, actor="offline_test")
        assert client.post(f"{route}/send", headers=headers, json=payload).status_code == 423
        set_stop_all(db_session, False, actor="offline_test")
        assert db_session.scalar(select(Task).where(Task.conversation_id == conv.id)) is None

        approved = client.post(f"{route}/send", headers=headers, json=payload)
        assert approved.status_code == 200, approved.text
        task_id = approved.json()["created_task_id"]
        task = db_session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert (task.origin, task.type, task.status) == (
            TaskOrigin.HUMAN.value, TaskType.MESSENGER_SEND.value, TaskStatus.PENDING.value
        )
        task_payload = json.loads(task.payload_json)
        assert task_payload["external_thread_id"] == conv.external_thread_id
        assert task_payload["text"] == DRAFT
        assert task_payload["submitted_by_user_id"]

        replay = client.post(f"{route}/send", headers=headers, json=payload)
        assert replay.status_code == 200
        assert replay.json()["created_task_id"] == task_id

        # Authorize through the actual queue contract without invoking the connector.
        worker_id = "offline-native-draft-worker"
        lock = acquire_account_lock(db_session, acc.id, worker_id, ttl_seconds=60)
        assert lock is not None
        lease = lease_next_task(db_session, acc.id, worker_id, lease_seconds=60)
        assert lease and lease.task_id == task_id
        ok, reason = authorize_dispatch(
            db_session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=lease.lease_generation,
            account_lock_generation=lock.lock_generation,
        )
        assert ok, reason
        complete_task_dispatch(
            db_session,
            task_id=task_id,
            outcome=TaskStatus.UNCERTAIN,
            error_message="Simulated delivery uncertainty; no network used",
            worker_id=worker_id,
            task_lease_generation=lease.lease_generation,
            account_lock_generation=lock.lock_generation,
        )
        retry = client.post(
            f"{route}/send",
            headers=headers,
            json={
                **payload,
                "client_request_id": "offline-native-draft-2",
                "expected_handoff_version": conv.handoff_version,
                "expected_context_version": conv.context_version,
            },
        )
        assert retry.status_code == 409
        tasks = db_session.scalars(select(Task).where(Task.conversation_id == conv.id)).all()
        assert [t.id for t in tasks] == [task_id]
        messages = db_session.scalars(select(Message).where(Message.conversation_id == conv.id)).all()
        assert len(messages) == 1
    finally:
        app.dependency_overrides.clear()
