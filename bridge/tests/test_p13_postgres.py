"""P1.3 isolated PG16. Use pytest -s to see numeric observations on success."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import Barrier, Lock
from time import perf_counter, process_time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from test_p04_postgres import _assert_real_postgres16, _override_pg_db
from test_p11_reply_safety import _add_zalo_msg, _seed_zalo_conv
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.api import app
from app.api.routes_desk import desk_sse_stream_endpoint
from app.config import settings
from app.core.desk_collab import DeskSession, DeskUserPolicy, build_principal_from_user, create_desk_user
from app.core.desk_sync import ensure_desk_sync_tables, get_sync_cursor_state, record_desk_sync_event
from app.core.models import Task, utcnow
from app.core.observability_rollout import _default_system_probe
from app.db import get_db


@pytest.mark.parametrize("sales", [1, 3])
def test_history_reconnect_and_duplicate_confirmation(pg_session_factory, monkeypatch, sales):
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    assert settings.offline_test_mode
    monkeypatch.setattr(settings, "admin_api_token", "p13-synthetic-only")
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    monkeypatch.setitem(app.dependency_overrides, get_db, _override_pg_db(factory))
    cases = []
    with factory() as db:
        ensure_desk_sync_tables(db)
        for n in range(sales):
            account, source, _ = _seed_zalo_conv(db, f"load{n}")
            _, target, _ = _seed_zalo_conv(db, f"dest{n}", account_id=account.id)
            ids = [f"m{n}_{i:03}" for i in range(60)]
            for i, mid in enumerate(ids):
                _add_zalo_msg(db, source, msg_id=mid, ext_id=str(10000 + i), text_body="Test")
            user, session, token = create_desk_user(
                db,
                username=f"sale_load_{n}",
                display_name=f"Test {n}",
                role="SALE",
                allowed_account_ids=[account.id],
                explicit_account_scope=True,
                permissions={"view": True, "send": True},
            )
            principal = build_principal_from_user(
                user,
                db.get(DeskUserPolicy, user.id),
                auth_kind="desk_token",
                session_id=session.id,
            )
            cases.append((principal, token, source.id, target.id, ids, []))
        db.commit()
        start = get_sync_cursor_state(db).latest_cursor
        for _ in range(6):
            for who, _, cid, _, _, cursors in cases:
                row = record_desk_sync_event(
                    db,
                    event_type="thread.updated",
                    conversation_id=cid,
                    account_id=who.allowed_account_ids[0],
                    defer_broadcast=False,
                )
                cursors.append(row["cursor"])
        db.commit()

    def client(token):
        # No lifespan, so no connectors or dispatch workers.
        return TestClient(app, headers={"Authorization": f"Bearer {token}"})

    tickets = []
    for n, (_, token, cid, target, ids, _) in enumerate(cases):
        http = client(token)
        try:
            if sales > 1:
                other = cases[(n + 1) % sales][2]
                assert http.get(f"/api/desk/v1/threads/{other}/messages").status_code == 403
            path = f"/api/desk/v1/threads/{cid}/messages/{ids[-1]}/forward"
            preview = http.post(path, json={"target_id": target, "confirmation": ""})
            assert preview.status_code == 200, preview.status_code
            tickets.append((token, path, target, preview.json()["confirmation"]))
        finally:
            http.close()

    lock = Lock()
    metrics = {"sql": 0, "peak_connections": 0, "history_bytes": 0, "sync_bytes": 0}
    arrivals = []
    gate = Barrier(4 * sales, timeout=20)

    @event.listens_for(engine, "before_cursor_execute")
    def query(*args):
        with lock:
            metrics["sql"] += 1
            metrics["peak_connections"] = max(metrics["peak_connections"], engine.pool.checkedout())

    def history(case):
        _, token, cid, _, ids, _ = case
        http = client(token)
        try:
            gate.wait()
            durations = []
            for _ in range(3):
                params = {"limit": 20}
                seen = []
                for _ in range(3):
                    t = perf_counter()
                    response = http.get(f"/api/desk/v1/threads/{cid}/messages", params=params)
                    durations.append(1000 * (perf_counter() - t))
                    with lock:
                        metrics["history_bytes"] += len(response.content)
                    assert response.status_code == 200
                    page = response.json()
                    assert page["conversation"]["id"] == cid
                    seen.extend(m["id"] for m in page["messages"])
                    params["before"] = page["next_cursor"]
                assert not page["has_more"] and sorted(seen) == ids
            return durations
        finally:
            http.close()

    def confirm(ticket):
        token, path, target, confirmation = ticket
        http = client(token)
        try:
            gate.wait()
            r = http.post(path, json={"target_id": target, "confirmation": confirmation})
            assert r.status_code == 200, r.status_code
            return r.json()["created_task_id"]
        finally:
            http.close()

    async def replay(case):
        who, _, cid, _, _, cursors = case
        gate.wait()
        after = start
        t = perf_counter()
        for expected in (cursors[:2], cursors[2:]):
            with factory() as db:
                stream = desk_sse_stream_endpoint(
                    db=db,
                    principal=who,
                    last_event_id=after,
                    limit=2,
                    once=False,
                ).body_iterator
                try:
                    await anext(stream)
                    assert not db.in_transaction()
                    for cursor in expected:
                        waiting = perf_counter()
                        frame = await asyncio.wait_for(anext(stream), timeout=10)
                        elapsed = 1000 * (perf_counter() - waiting)
                        with lock:
                            arrivals.append(elapsed)
                            metrics["sync_bytes"] += len(frame.encode())
                        payload = json.loads(frame.split("data: ")[1])
                        assert payload["conversation_id"] == cid and payload["cursor"] == cursor
                        after = cursor
                finally:
                    await stream.aclose()
        return 1000 * (perf_counter() - t)

    rss = _default_system_probe()["process_rss_mb"]
    wall, cpu = perf_counter(), process_time()
    with ThreadPoolExecutor(max_workers=4 * sales) as pool:
        reads = [pool.submit(history, case) for case in cases]
        streams = [pool.submit(asyncio.run, replay(case)) for case in cases]
        sends = [[pool.submit(confirm, ticket) for _ in range(2)] for ticket in tickets]
        times = [f.result(timeout=60) for f in reads]
        recovery = [f.result(timeout=60) for f in streams]
        for pair in sends:
            assert len({f.result(timeout=60) for f in pair}) == 1
    event.remove(engine, "before_cursor_execute", query)
    metrics["wall_ms"] = round(1000 * (perf_counter() - wall))
    metrics["cpu_ms"] = round(1000 * (process_time() - cpu))
    assert engine.pool.checkedout() == 0
    with factory() as db:
        tasks = db.query(Task).all()
        assert sorted(t.conversation_id for t in tasks) == sorted(case[3] for case in cases)
        assert all(t.status == "PENDING" for t in tasks)
        metrics["pending_max_ms"] = round(1000 * max((utcnow() - t.created_at).total_seconds() for t in tasks))
    for name, samples in (
        ("open", [t for group in times for t in group[::3]]),
        ("older", [t for group in times for i, t in enumerate(group) if i % 3]),
        ("sync", arrivals),
    ):
        for pct in (50, 95):
            metrics[f"{name}_p{pct}_ms"] = round(sorted(samples)[ceil(pct * len(samples) / 100) - 1], 1)
    metrics.update(
        sales=sales,
        pages=sum(map(len, times)),
        replay_max_ms=round(max(recovery)),
        rss_start_mb=rss,
        rss_end_mb=_default_system_probe()["process_rss_mb"],
    )
    # Pause at a page boundary and revoke via another connection. Even the
    # first row of the fast catch-up path must see the committed revocation.
    async def revoke():
        who = cases[0][0]
        with factory() as db:
            stream = desk_sse_stream_endpoint(
                db=db, principal=who, last_event_id=start, limit=1, once=False,
            ).body_iterator
            try:
                await anext(stream)
                assert (await anext(stream)).startswith(f"id: {cases[0][5][0]}\n")
                assert engine.pool.checkedout() == 0
                with factory() as writer:
                    writer.get(DeskSession, who.session_id).revoked_at = utcnow()
                    writer.commit()
                assert (await anext(stream)).startswith("event: auth_revoked")
                assert await anext(stream, None) is None
            finally:
                await stream.aclose()

    asyncio.run(revoke())
    assert engine.pool.checkedout() == 0
    print("P13", json.dumps(metrics, sort_keys=True))
