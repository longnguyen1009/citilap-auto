"""Offline durable SSE ordering, resumption and subscription lifetime."""
import asyncio
import json

from app.api.routes_desk import desk_sse_stream_endpoint
from app.core import realtime_bus
from app.core.desk_collab import DeskPrincipal
from app.core.desk_sync import record_desk_sync_event


def test_p33_upgrade_staff_reads_preserves_existing_log(db_session):
    from app.core.desk_reads import StaffRead
    from app.core.desk_sync import ensure_desk_sync_tables, fetch_desk_sync_events

    event = record_desk_sync_event(db_session, event_type="thread.updated", commit=True)
    StaffRead.__table__.drop(db_session.connection())
    for _ in range(2):
        ensure_desk_sync_tables(db_session)
        assert db_session.query(StaffRead).count() == 0
        assert fetch_desk_sync_events(db_session, after_cursor=0)["events"][-1] == event


def test_p33_master_live_stream_skips_private_staff_reads_across_pages(db_session):
    owner = DeskPrincipal(
        user_id="usr_master_owner", username="owner", display_name="Owner",
        role="OWNER", auth_kind="bearer_token", is_master_token=True,
    )

    async def exercise():
        stream = desk_sse_stream_endpoint(
            once=False, principal=owner, db=db_session, limit=1, after_cursor=0,
        ).body_iterator
        try:
            assert "connected" in await anext(stream)
            for payload in ({"reader_user_id": "sale_a", "is_unread": False}, {"is_unread": True}):
                event = record_desk_sync_event(
                    db_session, event_type="read_watermark.updated", conversation_id="long",
                    account_id="acc_sale_1", payload=payload, commit=True, defer_broadcast=False,
                )
            realtime_bus.publish_inbox_event(conv_id="long", cursor=event["cursor"])
            raw = await asyncio.wait_for(anext(stream), 3)
            assert "sale_a" not in raw
            received = json.loads(raw.split("data: ", 1)[1])
            assert received["cursor"] == event["cursor"]
            assert received["event_type"] == "read_watermark.updated"
            assert received["data"]["is_unread"] is True
        finally:
            await stream.aclose()

    asyncio.run(exercise())


def test_p33_reordered_hints_snapshot_gap_and_twenty_reconnects(db_session):
    owner = DeskPrincipal(
        user_id="fixture", username="fixture", display_name="fixture",
        role="OWNER", auth_kind="bearer_token", is_master_token=True,
    )

    def record(i):
        return record_desk_sync_event(
            db_session, event_type="message.created", conversation_id="long",
            account_id="acc_sale_1", entity_id=str(i), payload={"message_id": str(i)},
            commit=True, defer_broadcast=False,
        )["cursor"]

    async def frame(stream):
        raw = await asyncio.wait_for(anext(stream), 3)
        return json.loads(raw.split("data: ", 1)[1])

    async def exercise():
        baseline = len(realtime_bus._SUBSCRIBERS)
        cursor = record(0)
        for i in range(20):
            gap = record(i * 3 + 1)
            streams = [
                desk_sse_stream_endpoint(
                    once=False, principal=owner, db=db_session, limit=1, **resume,
                ).body_iterator
                for resume in ({"after_cursor": cursor}, {"last_event_id": cursor})
            ]
            try:
                assert len(realtime_bus._SUBSCRIBERS) == baseline + 2
                for stream in streams:
                    assert (await frame(stream))["replay_count"] == 1
                    assert not db_session.in_transaction()
                low = record(i * 3 + 2)
                high = record(i * 3 + 3)
                for hint in (high, low, high):
                    realtime_bus.publish_inbox_event(conv_id="long", cursor=hint)
                realtime_bus.publish_inbox_event(conv_id="long", source="legacy")
                for stream in streams:
                    assert [(await frame(stream))["cursor"] for _ in range(3)] == [gap, low, high]
                    bump = await asyncio.wait_for(anext(stream), 3)
                    assert bump.startswith("data: ") and "legacy" in bump
                cursor = high
            finally:
                for stream in streams:
                    await stream.aclose()
            assert len(realtime_bus._SUBSCRIBERS) == baseline

    asyncio.run(exercise())
