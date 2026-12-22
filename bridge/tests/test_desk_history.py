"""Desk history shares Inbox V6 cursors and delivery updates."""
from datetime import UTC, datetime, timedelta

from test_inbox_r1_status import (
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.autosale.inbox_pro import mark_conversation_unread
from app.core.models import Message, Task

URL = "/api/desk/v1/threads/desk_history/messages"
STAMP = datetime(2026, 12, 1, microsecond=123456, tzinfo=UTC)


def test_desk_history_ties_and_overlap(api_client, admin_headers, db_session):
    acc, conv = _seed_meta_conv(db_session, "desk_history")
    ids = ["older", *(f"m{i:03}" for i in range(301))]
    for mid in reversed(ids):
        db_session.add(Message(
            id=mid, conversation_id=conv.id, account_id=acc.id, channel_type=conv.channel_type,
            external_msg_id=f"ext_{mid}", content_text="same text",
            created_at=STAMP - timedelta(seconds=1) if mid == "older" else STAMP,
        ))
    db_session.commit()
    state = mark_conversation_unread(db_session, conv.id, commit=True)

    def page(**params):
        response = api_client.get(URL, params=params, headers=admin_headers)
        assert response.status_code == 200
        return response.json()

    initial = page()
    assert [m["id"] for m in initial["messages"]] == ids[-100:]
    assert initial["delta"] is False and initial["has_more"] is True
    assert initial["conversation"]["context_version"] == conv.context_version
    assert initial["conversation"]["unread_version"] == state["unread_version"]
    last = initial["messages"][-1]
    assert last["external_msg_id"] == "ext_m300" and last["created_at_vn"]
    assert last["created_at"] == last["created_at_iso"] == STAMP.isoformat()
    web = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert initial["latest_cursor"] == web["latest_cursor"]
    assert initial["next_cursor"] == web["next_cursor"]

    recent = page(limit=300, mark_read=True)
    assert len(recent["messages"]) == 300
    assert recent["conversation"]["is_unread"] is False
    older = page(before=recent["next_cursor"])
    assert older["delta"] is False and older["next_cursor"] is None
    assert [m["id"] for m in older["messages"] + recent["messages"]] == ids
    delta = page(after=older["latest_cursor"], overlap=2, limit=150)
    assert delta["delta"] is True and delta["has_more"] is True
    assert delta["next_cursor"] == delta["latest_cursor"]
    tail = page(after=delta["next_cursor"], limit=150)
    assert tail["has_more"] is False and tail["next_cursor"] is None
    assert [m["id"] for m in delta["messages"] + tail["messages"]] == ids


def test_desk_delivery_updates_without_new_messages(api_client, admin_headers, db_session):
    acc, conv = _seed_meta_conv(db_session, "desk_history")
    db_session.add(Message(
        id="local", conversation_id=conv.id, account_id=acc.id, channel_type=conv.channel_type,
        external_msg_id="ext", sender_origin="HUMAN_CHATWOOT", content_text="hello",
    ))
    task = Task(
        id="send", account_id=acc.id, conversation_id=conv.id, type="MESSENGER_SEND",
        idempotency_key="desk_send", payload_json='{"local_message_id":"local"}',
    )
    db_session.add(task)
    db_session.commit()
    message = api_client.get(URL, headers=admin_headers).json()["messages"][0]
    assert message["delivery_status"] == "queued" and message["delivery_error"] is None
    task.status, task.error_message = "UNCERTAIN", "timeout"
    db_session.commit()
    delta = api_client.get(URL, params={"after": "local"}, headers=admin_headers).json()
    assert delta["messages"] == [] and delta["latest_cursor"] is None
    assert delta["delivery_updates"] == {"local": {"delivery_status": "uncertain", "delivery_error": "timeout"}}


def test_desk_invalid_cursors_preserve_unread(api_client, admin_headers, db_session):
    acc, conv = _seed_meta_conv(db_session, "desk_history")
    db_session.add(Message(
        id="m", conversation_id=conv.id, account_id=acc.id, channel_type=conv.channel_type, external_msg_id="ext",
    ))
    mark_conversation_unread(db_session, conv.id, commit=True)
    cursor = api_client.get(URL, headers=admin_headers).json()["latest_cursor"]
    assert cursor
    for params in ({"before": cursor, "after": cursor}, {"before": "bad"}, {"after": ""}):
        response = api_client.get(URL, headers=admin_headers, params={**params, "mark_read": True})
        assert response.status_code == 400
    assert api_client.get(URL, headers=admin_headers).json()["conversation"]["is_unread"] is True
