"""Bounded offline replay checks. No network or actual account sessions."""

import asyncio
import json

from app.api.routes_desk import desk_sse_stream_endpoint
from app.core.desk_sync import record_desk_sync_event


def test_resume_drains_backlog_before_waiting(db_session, monkeypatch):
    class NoWait:
        async def receive(self):
            raise AssertionError("waited for a hint despite pending replay")

    monkeypatch.setattr("app.api.routes_desk.subscribe_inbox_events", lambda: (-1, NoWait()))
    cursors = [
        record_desk_sync_event(db_session, event_type="thread.updated", defer_broadcast=False)["cursor"]
        for _ in range(5)
    ]
    db_session.commit()

    async def read(after, once, expected):
        stream = desk_sse_stream_endpoint(
            db=db_session,
            last_event_id=after,
            limit=2,
            once=once,
            principal=None,
        ).body_iterator
        try:
            init = json.loads((await anext(stream)).split("data: ")[1])
            assert init["has_more"]
            for cursor in expected:
                frame = await anext(stream)
                assert frame.startswith(f"id: {cursor}\n")
            if once:
                assert await anext(stream, None) is None
        finally:
            await stream.aclose()

    asyncio.run(read(0, True, cursors[:2]))
    asyncio.run(read(cursors[0], False, cursors[1:]))
