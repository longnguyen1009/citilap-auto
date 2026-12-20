"""Long inbox threads must retain their newest customer messages."""
from datetime import UTC, datetime, timedelta

from test_inbox_r1_status import (
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.core.models import ChannelType, Message, SenderOrigin


def test_long_thread_returns_latest_100_in_chronological_order(
    api_client, admin_headers, db_session
):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_history_conv")
    start = datetime(2026, 11, 28, tzinfo=UTC)
    for index in range(125):
        db_session.add(Message(
            id=f"qa_history_{index:03d}", conversation_id=conv.id,
            account_id=account.id, channel_type=ChannelType.FANPAGE.value,
            external_msg_id=f"qa_history_external_{index}",
            sender_origin=SenderOrigin.CUSTOMER.value, content_text=f"QA {index}",
            created_at=start + timedelta(seconds=index),
        ))
    db_session.commit()
    response = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert response.status_code == 200
    messages = response.json()["messages"]
    assert [m["id"] for m in messages] == [f"qa_history_{i:03d}" for i in range(25, 125)]


def test_cursor_pagination_walks_all_pages_without_gaps_or_duplicates(
    api_client, admin_headers, db_session
):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_hist_pages")
    start = datetime(2026, 11, 28, tzinfo=UTC)
    for index in range(125):
        db_session.add(Message(
            id=f"pg_msg_{index:03d}",
            conversation_id=conv.id,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id=f"pg_ext_{index}",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text=f"Msg {index}",
            created_at=start + timedelta(seconds=index),
        ))
    db_session.commit()

    collected_pages: list[list[str]] = []
    cursor: str | None = None
    for _ in range(5):
        url = f"/api/chat/{conv.id}/messages?limit=50"
        if cursor:
            url += f"&before={cursor}"
        r = api_client.get(url, headers=admin_headers)
        assert r.status_code == 200
        body = r.json()
        collected_pages.append([m["id"] for m in body["messages"]])
        if not body["has_more"]:
            assert body["next_cursor"] is None
            break
        assert body["next_cursor"]
        cursor = body["next_cursor"]

    assert [len(p) for p in collected_pages] == [50, 50, 25]
    combined: list[str] = []
    for p in reversed(collected_pages):
        combined.extend(p)
    assert combined == [f"pg_msg_{i:03d}" for i in range(125)]


def test_same_timestamp_tiebreak_is_stable_across_pages(
    api_client, admin_headers, db_session
):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_hist_tie")
    same_ts = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    for index in range(7):
        db_session.add(Message(
            id=f"tie_msg_{index:02d}",
            conversation_id=conv.id,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id=f"tie_ext_{index}",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text=f"Tie {index}",
            created_at=same_ts,
        ))
    db_session.commit()

    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        url = f"/api/chat/{conv.id}/messages?limit=3"
        if cursor:
            url += f"&before={cursor}"
        r = api_client.get(url, headers=admin_headers)
        assert r.status_code == 200
        body = r.json()
        pages.append([m["id"] for m in body["messages"]])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]

    assert [len(p) for p in pages] == [3, 3, 1]
    all_ids: list[str] = []
    for p in reversed(pages):
        all_ids.extend(p)
    assert all_ids == [f"tie_msg_{i:02d}" for i in range(7)]


def test_invalid_and_cross_conversation_cursors_return_validation_error(
    api_client, admin_headers, db_session
):
    from app.core.models import Conversation, HandoffState, SyncState

    account, conv_a = _seed_meta_conv(db_session, conv_id="qa_hist_cur_a")
    conv_b = Conversation(
        id="qa_hist_cur_b",
        channel_type=ChannelType.FANPAGE.value,
        account_id=account.id,
        external_thread_id="meta_msg:r1_page:psid_cur_b",
        customer_name="Khach B",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=datetime(2026, 11, 28, tzinfo=UTC),
    )
    db_session.add(conv_b)
    start = datetime(2026, 11, 28, tzinfo=UTC)
    for idx in range(5):
        db_session.add(Message(
            id=f"cur_b_{idx}",
            conversation_id=conv_b.id,
            account_id=account.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id=f"cur_b_ext_{idx}",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text=f"B {idx}",
            created_at=start + timedelta(seconds=idx),
        ))
    db_session.commit()

    # Valid cursor from conv_b must be rejected when sent to conv_a
    r_b = api_client.get(f"/api/chat/{conv_b.id}/messages?limit=2", headers=admin_headers)
    assert r_b.status_code == 200
    cursor_b = r_b.json()["next_cursor"]
    assert cursor_b

    r_cross = api_client.get(f"/api/chat/{conv_a.id}/messages?before={cursor_b}", headers=admin_headers)
    assert r_cross.status_code == 400

    # Malformed / empty cursors return 400 (never 500)
    assert api_client.get(f"/api/chat/{conv_a.id}/messages?before=not_valid_cursor", headers=admin_headers).status_code == 400
    assert api_client.get(f"/api/chat/{conv_a.id}/messages?before=", headers=admin_headers).status_code == 400

    # Out-of-bounds limit returns 422
    assert api_client.get(f"/api/chat/{conv_a.id}/messages?limit=0", headers=admin_headers).status_code == 422
    assert api_client.get(f"/api/chat/{conv_a.id}/messages?limit=500", headers=admin_headers).status_code == 422


def test_cursor_datetime_overflow_is_validation_error(api_client, admin_headers, db_session):
    import base64
    import json

    _, conv = _seed_meta_conv(db_session, conv_id="qa_hist_overflow")
    for timestamp in ("0001-01-01T00:00:00+07:00", "9999-12-31T23:59:59-07:00"):
        cursor = base64.urlsafe_b64encode(json.dumps({
            "c": conv.id, "t": timestamp, "id": "qa",
        }).encode()).decode()
        response = api_client.get(
            f"/api/chat/{conv.id}/messages", params={"before": cursor}, headers=admin_headers,
        )
        assert response.status_code == 400


def test_delta_burst_and_late_tie(api_client, admin_headers, db_session):
    account, conv = _seed_meta_conv(db_session, conv_id="qa_burst")
    stamp = datetime(2026, 12, 1, tzinfo=UTC)

    def add(i):
        db_session.add(Message(
            id=f"burst_{i:03}", conversation_id=conv.id, account_id=account.id,
            channel_type=conv.channel_type, external_msg_id=f"external_{i}",
            created_at=stamp, content_text=str(i),
        ))

    add(1)
    db_session.commit()
    url = f"/api/chat/{conv.id}/messages"
    cursor = api_client.get(url, headers=admin_headers).json()["latest_cursor"]
    for i in [0, *range(2, 204)]:
        add(i)
    db_session.commit()
    received = []
    for page in range(3):
        result = api_client.get(url, headers=admin_headers, params={
            "after": cursor, "overlap": 2 if page == 0 else 0,
        }).json()
        received.extend(int(m["content_text"]) for m in result["messages"])
        assert result["has_more"] == (page < 2)
        cursor = result["next_cursor"]
    assert cursor is None
    assert received == list(range(204))
