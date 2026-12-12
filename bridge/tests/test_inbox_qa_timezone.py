"""Inbox display uses Vietnam time while stored instants remain UTC."""
from datetime import UTC, datetime

from test_inbox_r1_status import (
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.core.models import ChannelType, Message, SenderOrigin


def test_live_inbox_converts_utc_across_midnight(api_client, admin_headers, db_session):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_timezone_conv")
    db_session.add(Message(
        id="qa_timezone_message", conversation_id=conv.id, account_id=account.id,
        channel_type=ChannelType.FANPAGE.value, external_msg_id="qa_timezone_external",
        sender_origin=SenderOrigin.CUSTOMER.value, content_text="QA",
        created_at=datetime(2026, 11, 28, 23, 30, tzinfo=UTC),
    ))
    db_session.commit()
    response = api_client.get("/api/inbox/live", headers=admin_headers)
    assert response.status_code == 200
    card = next(c for c in response.json()["conversations"] if c["id"] == conv.id)
    assert card["last_message_at"] == "06:30 29/11"


def test_vn_timestamp_helper_handles_utc_naive_plus07_month_boundary_and_invalid():
    from datetime import timedelta, timezone

    from app.autosale.inbox_pro import format_inbox_vn_timestamp

    vn_tz = timezone(timedelta(hours=7))
    assert format_inbox_vn_timestamp(datetime(2026, 11, 28, 23, 30, tzinfo=UTC)) == "06:30 29/11"
    assert format_inbox_vn_timestamp(datetime(2026, 11, 28, 23, 30)) == "06:30 29/11"
    assert format_inbox_vn_timestamp(datetime(2026, 11, 29, 6, 30, tzinfo=vn_tz)) == "06:30 29/11"
    assert format_inbox_vn_timestamp(datetime(2026, 11, 30, 18, 15, tzinfo=UTC)) == "01:15 01/12"
    assert format_inbox_vn_timestamp(datetime(2026, 12, 31, 19, 45, tzinfo=UTC)) == "02:45 01/01"
    assert format_inbox_vn_timestamp("2026-11-28T23:30:00Z") == "06:30 29/11"
    assert format_inbox_vn_timestamp("2026-11-29T06:30:00+07:00") == "06:30 29/11"
    assert format_inbox_vn_timestamp("") == ""
    assert format_inbox_vn_timestamp("not-a-date") == ""
    assert format_inbox_vn_timestamp(None) == ""


def test_inbox_ssr_messages_notes_draft_and_sort_order_use_utc_instants_and_vn_display(
    api_client, admin_headers, db_session
):
    from app.core.models import (
        Conversation,
        ConversationInboxState,
        ConversationInternalNote,
        HandoffState,
        SyncState,
    )

    account, conv_newer = _seed_meta_conv(db_session, conv_id="qa_tz_newer")
    conv_older = Conversation(
        id="qa_tz_older",
        channel_type=ChannelType.FANPAGE.value,
        account_id=account.id,
        external_thread_id="meta_msg:r1_page:psid_older",
        customer_name="Khach Older",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=datetime(2026, 11, 28, 15, 0, tzinfo=UTC),
    )
    db_session.add(conv_older)
    db_session.flush()

    # Older instant: 2026-11-28 16:00 UTC -> 23:00 28/11 VN
    # Newer instant: 2026-11-28 23:30 UTC -> 06:30 29/11 VN (string "06:30" < "23:00" but instant is newer!)
    db_session.add_all([
        Message(
            id="m_tz_older",
            conversation_id=conv_older.id,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_tz_older",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Tin cu hon",
            created_at=datetime(2026, 11, 28, 16, 0, tzinfo=UTC),
        ),
        Message(
            id="m_tz_newer",
            conversation_id=conv_newer.id,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_tz_newer",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Tin moi hon",
            created_at=datetime(2026, 11, 28, 23, 30, tzinfo=UTC),
        ),
        ConversationInboxState(
            conversation_id=conv_newer.id,
            is_unread=False,
            unread_count=0,
            ai_draft_text="Nhap test",
            ai_draft_updated_at=datetime(2026, 11, 28, 23, 35, tzinfo=UTC),
        ),
        ConversationInternalNote(
            id="note_tz_1",
            conversation_id=conv_newer.id,
            author="Sale",
            note_text="Ghi chu qua thang",
            created_at=datetime(2026, 11, 30, 18, 15, tzinfo=UTC),
        ),
    ])
    db_session.commit()

    # 1. /api/inbox/live sorts by real UTC instant (newer first) & formats VN time
    r_live = api_client.get("/api/inbox/live", headers=admin_headers)
    assert r_live.status_code == 200
    convs = [c for c in r_live.json()["conversations"] if c["id"] in (conv_newer.id, conv_older.id)]
    assert [c["id"] for c in convs] == [conv_newer.id, conv_older.id]
    assert convs[0]["last_message_at"] == "06:30 29/11"
    assert convs[1]["last_message_at"] == "23:00 28/11"

    # 2. SSR /inbox HTML renders VN timestamps (not raw UTC 23:30 28/11)
    r_ssr = api_client.get("/inbox", headers=admin_headers)
    assert r_ssr.status_code == 200
    assert "06:30 29/11" in r_ssr.text
    assert "23:30 28/11" not in r_ssr.text

    # 3. /api/chat/{id}/messages returns explicit UTC ISO for messages & VN time for ai_draft_updated_at
    r_msgs = api_client.get(f"/api/chat/{conv_newer.id}/messages", headers=admin_headers)
    assert r_msgs.status_code == 200
    body_msgs = r_msgs.json()
    assert body_msgs["conversation"]["ai_draft_updated_at"] == "06:35 29/11"
    assert body_msgs["messages"][-1]["created_at"] == "2026-11-28T23:30:00+00:00"

    # 4. /api/chat/{id}/crm-extras formats note created_at in VN time across month boundary
    r_crm = api_client.get(f"/api/chat/{conv_newer.id}/crm-extras", headers=admin_headers)
    assert r_crm.status_code == 200
    assert r_crm.json()["notes"][0]["created_at"] == "01:15 01/12"
