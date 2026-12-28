"""Synthetic Web cookie / Desk token history parity and account isolation."""
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.api.auth import SALE_SESSION_COOKIE_NAME, issue_sale_session_cookie_value
from app.config import settings
from app.core.desk_collab import build_principal_from_user, create_desk_user, DeskUserPolicy, update_desk_user_policy
from app.core.desk_reads import StaffRead
from app.core.message_history import fetch_message_history
from app.core.models import Account, ChannelType, Conversation, ConversationInboxState, HandoffState, Message, SyncState

STAMP = datetime(2026, 12, 1, 8, 15, tzinfo=UTC)


def seed_history(db):
    accounts = []
    conversations = []
    for nick in ("a", "b"):
        acc = Account(id=f"acc_p02_{nick}", name=f"Nick mẫu {nick}", channel_type=ChannelType.FANPAGE.value)
        conv = Conversation(
            id=f"p02_{nick}", account_id=acc.id, channel_type=acc.channel_type,
            external_thread_id="same-provider-thread", customer_name="Khách mẫu",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        db.add_all([acc, conv])
        accounts.append(acc)
        conversations.append(conv)
    db.flush()
    for acc, conv in zip(accounts, conversations, strict=True):
        db.add(ConversationInboxState(conversation_id=conv.id, is_unread=True, unread_count=3))
        for i in range(3):
            db.add(Message(
                id=f"{conv.id}_{i}", account_id=acc.id, conversation_id=conv.id,
                channel_type=acc.channel_type, external_msg_id=f"same-message-{i}",
                content_text=f"fixture-{conv.id}-{i}", created_at=STAMP,
            ))
    # Deliberately corrupted historic row: never expose another nick's content
    # merely because a conversation FK happens to point at the allowed thread.
    db.add(Message(
        id="p02_wrong_account", account_id=accounts[1].id, conversation_id=conversations[0].id,
        channel_type=accounts[1].channel_type, external_msg_id="bad-import",
        content_text="must-not-leak", created_at=STAMP,
    ))
    db.commit()
    return accounts, conversations


def test_shared_history_cookie_token_scopes_and_cursor(api_client, admin_headers, db_session):
    (a, b), (conv_a, conv_b) = seed_history(db_session)
    user, session, token = create_desk_user(
        db_session, username="p02_sale_a", display_name="Sale mẫu", role="SALE",
        allowed_account_ids=[a.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    assert session and token
    cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    api_client.cookies.set(SALE_SESSION_COOKIE_NAME, cookie)
    bearer = {"Authorization": f"Bearer {token}"}

    def paired(conversation_id, **params):
        return [
            api_client.get(f"/api/chat/{conversation_id}/messages", params=params),
            api_client.get(f"/api/desk/v1/threads/{conversation_id}/messages", params=params, headers=bearer),
        ]

    pages = paired(conv_a.id, limit=2)
    assert [r.status_code for r in pages] == [200, 200]
    data = [r.json() for r in pages]
    assert data[0]["latest_cursor"] == data[1]["latest_cursor"]
    assert data[0]["next_cursor"] == data[1]["next_cursor"]
    for response in pages:
        assert "must-not-leak" not in response.text and "fixture-p02_b" not in response.text
        assert [m["id"] for m in response.json()["messages"]] == ["p02_a_1", "p02_a_2"]
    for response in paired(conv_a.id, before=data[0]["next_cursor"]):
        assert response.status_code == 200
        assert [m["id"] for m in response.json()["messages"]] == ["p02_a_0"]
    for response in paired(conv_a.id, after="p02_wrong_account"):
        assert response.status_code == 400
    for denied in (conv_b.id, "nonexistent-conversation"):
        for response in paired(denied):
            assert response.status_code == 403
            assert response.json()["detail"] == "ACCOUNT_FORBIDDEN"
    assert db_session.get(ConversationInboxState, conv_a.id).is_unread
    assert db_session.scalars(select(StaffRead).where(StaffRead.user_id == user.id)).all() == []
    update_desk_user_policy(db_session, user.id, allowed_account_ids=[b.id], explicit_account_scope=True)
    for response in paired(conv_a.id):
        assert response.status_code == 403
    for response in paired(conv_b.id, before=data[0]["next_cursor"]):
        assert response.status_code == 400
    for response in paired(conv_b.id):
        assert response.status_code == 200
        assert [m["id"] for m in response.json()["messages"]] == ["p02_b_0", "p02_b_1", "p02_b_2"]


def test_shared_history_core_enforces_permission_account_and_bounds(db_session):
    (a, b), (conv_a, conv_b) = seed_history(db_session)
    user, session, _ = create_desk_user(
        db_session, username="p02_core_a", display_name="Sale mẫu", role="SALE",
        allowed_account_ids=[a.id], explicit_account_scope=True, permissions={"view": True},
    )
    principal = build_principal_from_user(
        user, db_session.get(DeskUserPolicy, user.id), auth_kind="test", session_id=session.id,
    )

    def query(conv=conv_a, account=a, limit=3):
        return fetch_message_history(db_session, conv, principal=principal, limit=limit,
                                     before=None, after=None, overlap=0, account=account, stop_all=False)

    rows, _, _ = query()
    assert [m.id for m in rows] == ["p02_a_0", "p02_a_1", "p02_a_2"]
    for conv, account in ((conv_b, b), (conv_a, b)):
        with pytest.raises(HTTPException) as caught:
            query(conv, account)
        assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        query(limit=301)
    assert caught.value.status_code == 400
    principal.permissions["view"] = False
    with pytest.raises(HTTPException) as caught:
        query()
    assert caught.value.status_code == 403
    assert caught.value.detail == "PERMISSION_DENIED:view"
