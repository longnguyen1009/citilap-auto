"""Old customers with fresh inbound activity must remain visible above list limits."""
import re
from datetime import UTC, datetime, timedelta

import pytest
from test_inbox_r1_status import (
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.autosale.inbox_pro import mark_conversation_unread
from app.core.models import Account, AccountStatus, ChannelType, Conversation, HandoffState, Message, SenderOrigin


def _extract_ssr_conv_ids(html: str) -> list[str]:
    return re.findall(r'data-pk-conv-item="([^"]+)"', html)


@pytest.mark.parametrize("endpoint", ["/api/inbox/live", "/inbox"])
@pytest.mark.parametrize("unread", [True, False])
def test_old_customer_new_message_survives_conversation_window(
    api_client, admin_headers, db_session, endpoint, unread,
):
    account, old = _seed_meta_conv(db_session, conv_id="qa_old_returning_customer")
    base = datetime(2026, 11, 1, tzinfo=UTC)
    old.created_at = base
    for index in range(105):
        db_session.add(Conversation(
            id=f"qa_newer_{index:03d}",
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_thread_id=f"meta_msg:r1_page:newer_{index}",
            customer_name=f"New customer {index}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            created_at=base + timedelta(days=1, minutes=index),
        ))
    db_session.add(Message(
        id="qa_returning_inbound", conversation_id=old.id, account_id=account.id,
        channel_type=ChannelType.FANPAGE.value, external_msg_id="qa_returning_external",
        sender_origin=SenderOrigin.CUSTOMER.value, content_text="Returning customer needs help",
        created_at=base + timedelta(days=10),
    ))
    if unread:
        mark_conversation_unread(db_session, old.id, commit=False)
    db_session.commit()
    response = api_client.get(endpoint, headers=admin_headers)
    assert response.status_code == 200
    if endpoint == "/api/inbox/live":
        items = response.json()["conversations"]
        assert items[0]["id"] == old.id, "Fresh unread customer omitted before activity ordering"
    else:
        assert f'data-pk-conv-item="{old.id}"' in response.text, "SSR hid returning customer"


def test_inbox_window_enforces_limit_unread_priority_and_ssr_live_parity(
    api_client, admin_headers, db_session,
):
    account, old_read = _seed_meta_conv(db_session, conv_id="qa_old_read_active")
    base = datetime(2026, 11, 1, tzinfo=UTC)
    old_read.created_at = base
    old_unread = Conversation(
        id="qa_old_unread_no_msg",
        account_id=account.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:r1_page:old_unread_no_msg",
        customer_name="Old Unread No Msg",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=base - timedelta(days=5),
    )
    db_session.add(old_unread)
    for index in range(105):
        db_session.add(Conversation(
            id=f"qa_fill_{index:03d}",
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_thread_id=f"meta_msg:r1_page:fill_{index}",
            customer_name=f"Filler {index}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            created_at=base + timedelta(days=1, minutes=index),
        ))
    db_session.add(Message(
        id="qa_old_read_recent_msg",
        conversation_id=old_read.id,
        account_id=account.id,
        channel_type=ChannelType.FANPAGE.value,
        external_msg_id="qa_old_read_recent_ext",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Recent read inbound",
        created_at=base + timedelta(days=20),
    ))
    mark_conversation_unread(db_session, old_unread.id, manual=True, commit=False)
    db_session.commit()

    live_res = api_client.get("/api/inbox/live?order=unread", headers=admin_headers)
    ssr_res = api_client.get("/inbox?order=unread", headers=admin_headers)
    assert live_res.status_code == 200
    assert ssr_res.status_code == 200

    live_ids = [row["id"] for row in live_res.json()["conversations"]]
    ssr_ids = _extract_ssr_conv_ids(ssr_res.text)
    assert len(live_ids) == 60
    assert len(ssr_ids) == 60
    assert live_ids == ssr_ids
    # Unread beats read even with older fallback created_at; old read with latest message is #2
    assert live_ids[0] == old_unread.id
    assert live_ids[1] == old_read.id

    latest = api_client.get("/api/inbox/live", headers=admin_headers).json()
    latest_ids = [row["id"] for row in latest["conversations"]]
    assert latest_ids[0] == old_read.id
    assert old_unread.id not in latest_ids
    html = api_client.get("/inbox", headers=admin_headers).text
    assert _extract_ssr_conv_ids(html) == latest_ids
    assert 'value="latest" selected' in html
    page = api_client.get("/api/inbox/live", headers=admin_headers,
                          params={"order": "latest", "cursor": latest["next_cursor"]}).json()
    assert old_unread.id in {row["id"] for row in page["conversations"]}


def test_inbox_window_filters_and_deterministic_tie_break(
    api_client, admin_headers, db_session,
):
    account, old_waiting = _seed_meta_conv(db_session, conv_id="qa_old_waiting_returning")
    base = datetime(2026, 11, 1, tzinfo=UTC)
    old_waiting.created_at = base
    old_waiting.handoff_state = HandoffState.WAITING_HUMAN.value
    old_waiting.lead_outcome = "QUALIFIED"
    old_waiting.customer_name = "VIP Returning Laptop"

    # Seed 70 newer WAITING_HUMAN + 40 newer Pancake FANPAGE rows so unfiltered created_at window excludes old_waiting
    for index in range(70):
        db_session.add(Conversation(
            id=f"qa_wait_{index:03d}",
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_thread_id=f"meta_msg:r1_page:wait_{index}",
            customer_name=f"VIP New {index}",
            handoff_state=HandoffState.WAITING_HUMAN.value,
            lead_outcome="QUALIFIED",
            created_at=base + timedelta(days=1, minutes=index),
        ))
    pancake_acc = Account(
        id="acc_pancake_test",
        name="Pancake Test",
        channel_type=ChannelType.FANPAGE.value,
        persona_id="sale_pk",
        status=AccountStatus.ACTIVE.value,
    )
    db_session.add(pancake_acc)
    db_session.flush()
    for index in range(40):
        db_session.add(Conversation(
            id=f"qa_pk_{index:03d}",
            account_id=pancake_acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_thread_id=f"pancake:thread_{index}",
            customer_name=f"VIP Pancake {index}",
            handoff_state=HandoffState.WAITING_HUMAN.value,
            lead_outcome="QUALIFIED",
            created_at=base + timedelta(days=5, minutes=index),
        ))

    # Deterministic tie-break: same activity timestamp & same unread state -> ordered by created_at DESC, id DESC
    tie_ts = base + timedelta(days=15)
    for cid, c_offset in (("qa_tie_a", 0), ("qa_tie_z", 0), ("qa_tie_newer_conv", 60)):
        db_session.add(Conversation(
            id=cid,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_thread_id=f"meta_msg:r1_page:{cid}",
            customer_name=f"VIP Tie {cid}",
            handoff_state=HandoffState.WAITING_HUMAN.value,
            lead_outcome="QUALIFIED",
            created_at=base + timedelta(seconds=c_offset),
        ))
        db_session.add(Message(
            id=f"msg_{cid}",
            conversation_id=cid,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id=f"ext_{cid}",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Same timestamp inquiry",
            created_at=tie_ts,
        ))

    db_session.add(Message(
        id="msg_old_waiting_latest",
        conversation_id=old_waiting.id,
        account_id=account.id,
        channel_type=ChannelType.FANPAGE.value,
        external_msg_id="ext_old_waiting_latest",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Still interested in ThinkPad",
        created_at=base + timedelta(days=20),
    ))
    db_session.commit()

    query_str = "?channel=FANPAGE&handoff=WAITING_HUMAN&outcome=QUALIFIED&q=VIP&order=unread"
    live_res = api_client.get(f"/api/inbox/live{query_str}", headers=admin_headers)
    ssr_res = api_client.get(f"/inbox{query_str}", headers=admin_headers)
    assert live_res.status_code == 200
    assert ssr_res.status_code == 200

    live_ids = [row["id"] for row in live_res.json()["conversations"]]
    ssr_ids = _extract_ssr_conv_ids(ssr_res.text)
    assert len(live_ids) == 60
    assert live_ids == ssr_ids
    # No Pancake rows leaked into FANPAGE filter
    assert all(not cid.startswith("qa_pk_") for cid in live_ids)
    # Top 4: latest message first, then deterministic tie-break (created_at DESC, id DESC)
    assert live_ids[:4] == [old_waiting.id, "qa_tie_newer_conv", "qa_tie_z", "qa_tie_a"]
