"""Offline regression tests for INBOX-QA-R7 unread watermark & manual unread preservation."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from test_inbox_r1_status import (
    _csrf,
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.autosale.inbox_pro import mark_conversation_unread
from app.core.models import ChannelType, Message, SenderOrigin


def test_mark_read_watermark_preserves_unread_when_new_message_arrives_between_get_and_post(
    api_client, admin_headers, db_session
):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_r7_watermark")
    t0 = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    db_session.add(Message(
        id="m_r7_1",
        conversation_id=conv.id,
        account_id=account.id,
        channel_type=ChannelType.FANPAGE.value,
        external_msg_id="ext_r7_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Tin 1",
        created_at=t0,
    ))
    conv.context_version = 1
    mark_conversation_unread(db_session, conv.id, increment=True, commit=False)
    db_session.commit()

    csrf = _csrf(api_client, admin_headers)

    # 1. Client fetches /messages at context_version=1, last_seen=m_r7_1
    r_get = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_get.status_code == 200
    body_get = r_get.json()
    assert body_get["conversation"]["context_version"] == 1
    assert body_get["conversation"]["is_unread"] is True
    assert body_get["messages"][-1]["id"] == "m_r7_1"

    # 2. A newer customer message arrives BEFORE client's mark-read POST hits the server
    db_session.add(Message(
        id="m_r7_2",
        conversation_id=conv.id,
        account_id=account.id,
        channel_type=ChannelType.FANPAGE.value,
        external_msg_id="ext_r7_2",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Tin 2 moi den",
        created_at=t0 + timedelta(seconds=5),
    ))
    conv.context_version = 2
    mark_conversation_unread(db_session, conv.id, increment=True, commit=False)
    db_session.commit()

    # 3. Stale mark-read POST (expected_context_version=1, last_seen=m_r7_1) MUST NOT clear unread
    r_stale = api_client.post(
        f"/api/chat/{conv.id}/mark-read",
        data={
            "csrf_token": csrf,
            "expected_context_version": "1",
            "last_seen_message_id": "m_r7_1",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_stale.status_code == 200
    stale_json = r_stale.json()
    assert stale_json["ok"] is True
    assert stale_json["stale"] is True
    assert stale_json["marked_read"] is False
    assert stale_json["is_unread"] is True

    # Confirm /api/inbox/live still reports unread
    r_live = api_client.get("/api/inbox/live", headers=admin_headers)
    card = next(c for c in r_live.json()["conversations"] if c["id"] == conv.id)
    assert card["is_unread"] is True

    # 4. Stale last_seen_message_id alone (even if context_version matched) also preserves unread
    r_stale_mid = api_client.post(
        f"/api/chat/{conv.id}/mark-read",
        data={
            "csrf_token": csrf,
            "expected_context_version": "2",
            "last_seen_message_id": "m_r7_1",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_stale_mid.status_code == 200
    assert r_stale_mid.json()["stale"] is True
    assert r_stale_mid.json()["is_unread"] is True

    # 5. Up-to-date watermark clears unread cleanly
    r_ok = api_client.post(
        f"/api/chat/{conv.id}/mark-read",
        data={
            "csrf_token": csrf,
            "expected_context_version": "2",
            "last_seen_message_id": "m_r7_2",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_ok.status_code == 200
    ok_json = r_ok.json()
    assert ok_json["stale"] is False
    assert ok_json["marked_read"] is True
    assert ok_json["is_unread"] is False


def test_mark_read_legacy_client_and_manual_unread_preserved_on_read_only_get(
    api_client, admin_headers, db_session
):
    _account, conv = _seed_meta_conv(db_session, conv_id="qa_r7_legacy")
    csrf = _csrf(api_client, admin_headers)

    # Manual unread sets unread=True and GET /messages alone does not clear it
    r_un = api_client.post(
        f"/api/chat/{conv.id}/mark-unread",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_un.status_code == 200
    assert r_un.json()["is_unread"] is True
    assert r_un.json()["marked_unread_manually"] is True

    r_get = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_get.status_code == 200
    assert r_get.json()["conversation"]["is_unread"] is True
    assert r_get.json()["conversation"]["marked_unread_manually"] is True

    # Legacy client calling /mark-read without optional watermark fields still succeeds
    r_legacy = api_client.post(
        f"/api/chat/{conv.id}/mark-read",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_legacy.status_code == 200
    assert r_legacy.json()["is_unread"] is False
    assert r_legacy.json()["marked_read"] is True


def test_mark_read_reloads_cached_conversation_version(db_session):
    from sqlalchemy import update

    from app.autosale.inbox_pro import mark_conversation_read
    from app.core.models import Conversation

    _, conv = _seed_meta_conv(db_session, conv_id="qa_r7_cached_version")
    mark_conversation_unread(db_session, conv.id, commit=True)
    seen_version = conv.context_version
    # Represent a concurrent writer changing DB after request loaded Conversation.
    db_session.execute(update(Conversation).where(Conversation.id == conv.id).values(
        context_version=seen_version + 1,
    ).execution_options(synchronize_session=False))
    assert conv.context_version == seen_version
    result = mark_conversation_read(
        db_session, conv.id, expected_context_version=seen_version, commit=True,
    )
    assert result["stale"] is True
    assert result["is_unread"] is True


def test_delayed_read_cannot_erase_new_manual_unread(api_client, admin_headers, db_session):
    _, conv = _seed_meta_conv(db_session, conv_id="two_tabs")
    url = f"/api/chat/{conv.id}"
    form = {"csrf_token": _csrf(api_client, admin_headers), "expected_context_version": conv.context_version}

    def mark(action):
        response = api_client.post(f"{url}/mark-{action}", data=form, headers=admin_headers)
        assert response.status_code == 200
        return response.json()

    for _ in range(2):
        assert mark("unread")["is_unread"]
        stale = mark("read")
        assert stale["stale"] and stale["is_unread"]
        state = api_client.get(f"{url}/messages", headers=admin_headers).json()["conversation"]
        form["expected_unread_version"] = state["unread_version"]
    assert mark("read")["is_unread"] is False
