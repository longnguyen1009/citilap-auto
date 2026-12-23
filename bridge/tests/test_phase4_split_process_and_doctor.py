"""Phase 4 offline tests: Split api_only/worker_only lifecycle, DeskSyncDbTailer, Redis control wakes & doctor."""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import lifespan
from app.cli import main as cli_main
from app.config import settings
from app.core.desk_sync import DeskSyncDbTailer, ensure_desk_sync_tables, record_desk_sync_event
from app.core.realtime_bus import (
    handle_redis_envelope_for_test,
    subscribe_inbox_events,
    unsubscribe_inbox_events,
    wait_connector_outbound,
    wait_omnichannel_sync,
)
from app.db import init_db


def test_desk_sync_db_tailer_fans_out_external_events(tmp_path) -> None:
    db_file = tmp_path / "tailer.sqlite"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    init_db(eng)
    Factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    tailer = DeskSyncDbTailer(session_factory=Factory, poll_interval_seconds=0.1)
    assert tailer.seed_cursor() == 0

    sub_id, q = subscribe_inbox_events()
    try:
        # Simulate an external worker_only process committing a new event
        with Factory() as ext_db:
            ensure_desk_sync_tables(ext_db)
            ev = record_desk_sync_event(
                ext_db,
                event_type="thread.updated",
                conversation_id="conv_ext_1",
                account_id="acc_ext",
                entity_id="conv_ext_1",
                source="worker_only",
                payload={"handoff_state": "WAITING_HUMAN"},
                commit=True,
                defer_broadcast=False,
            )
            cur = int(ev["cursor"])

        assert tailer.poll_once() == 1
        assert tailer.poll_once() == 0  # Deduplicated on second poll

        received = q._queue.get(timeout=1.0) if hasattr(q, "_queue") else q.get(timeout=1.0)
        assert received["cursor"] == cur
        assert received["conv_id"] == "conv_ext_1"

        # Test clean stop latency < 0.5s
        tailer.start()
        t0 = time.monotonic()
        tailer.stop(timeout=0.5)
        assert (time.monotonic() - t0) < 0.5
    finally:
        unsubscribe_inbox_events(sub_id)
        eng.dispose()


def test_redis_control_wake_envelope_sets_events() -> None:
    # Clear any pre-existing wakes
    wait_connector_outbound(0.05)
    wait_omnichannel_sync(0.1)

    assert handle_redis_envelope_for_test(
        {"origin": "other_worker", "payload": {"kind": "control_wake", "target": "outbound"}}
    )
    assert wait_connector_outbound(0.2) is True

    assert handle_redis_envelope_for_test(
        {"origin": "other_worker", "payload": {"kind": "control_wake", "target": "omnichannel"}}
    )
    assert wait_omnichannel_sync(0.2) is True


def test_api_only_lifespan_skips_worker_daemons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from fastapi import FastAPI
    from app.core import startup_sync, worker

    called = {"omni": False, "sync7d": False}
    monkeypatch.setattr(settings, "bridge_process_role", "api_only")
    monkeypatch.setattr(
        worker.worker_manager,
        "start_omnichannel_sync_daemon",
        lambda: called.__setitem__("omni", True),
    )
    monkeypatch.setattr(
        startup_sync.sync_coordinator,
        "start_background_7d_sync",
        lambda: called.__setitem__("sync7d", True),
    )

    async def _run() -> None:
        async with lifespan(FastAPI()):
            assert called["omni"] is False
            assert called["sync7d"] is False

    asyncio.run(_run())


def test_doctor_reports_all_auxiliary_tables_present(
    tmp_path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "doctor.sqlite"
    db_url = f"sqlite:///{db_file}"
    eng = create_engine(db_url)
    init_db(eng)
    eng.dispose()

    monkeypatch.setattr(settings, "bridge_process_role", "worker_only")
    rc = cli_main(["doctor", "--database-url", db_url])
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 0
    assert report["ok"] is True
    assert report["missing_auxiliary_tables"] == []
    assert report["bridge_process_role"] == "worker_only"
    assert "redis_configured" in report
