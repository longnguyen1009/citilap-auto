"""Offline tests for low-latency real-time omnichannel sync (config, outbound wake, keep-alive, and non-blocking guard)."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.config import Settings, settings
from app.core.models import ExternalConnection
from app.core.realtime_bus import wait_connector_outbound, wake_connector_outbound
from app.core.worker import BackgroundWorkerManager


def test_default_connector_sync_interval_and_outbound_wakeup() -> None:
    fresh_settings = Settings(_env_file=None)
    assert fresh_settings.connector_sync_interval_seconds == 2
    # Lower bound >= 1s must validate cleanly
    fast_settings = Settings(_env_file=None, connector_sync_interval_seconds=1)
    assert fast_settings.connector_sync_interval_seconds == 1

    # Outbound wake event interrupts wait_connector_outbound almost immediately
    def _trigger_soon() -> None:
        time.sleep(0.03)
        wake_connector_outbound()

    t0 = time.monotonic()
    th = threading.Thread(target=_trigger_soon, daemon=True)
    th.start()
    woke = wait_connector_outbound(2.0)
    elapsed = time.monotonic() - t0
    th.join(timeout=1.0)
    assert woke is True
    assert elapsed < 0.8


def test_omnichannel_tick_uses_keepalive_lightweight_limits_and_skips_inflight(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add_all(
        [
            ExternalConnection(
                id="conn_rt_meta_1",
                connector_type="meta_page",
                label="Meta Page 1",
                external_id="pg_rt_1",
                enabled=True,
                status="CONNECTED",
                credentials_encrypted="",
            ),
            ExternalConnection(
                id="conn_rt_pk_1",
                connector_type="pancake_chat",
                label="Pancake 1",
                external_id="pk_rt_1",
                enabled=True,
                status="CONNECTED",
                credentials_encrypted="",
            ),
        ]
    )
    db_session.commit()

    meta_calls: list[dict[str, Any]] = []
    pk_calls: list[dict[str, Any]] = []

    def _fake_meta_sync(s: Any, **kwargs: Any) -> dict[str, Any]:
        meta_calls.append(kwargs)
        return {"ok": True, "imported_messages": 2, "partial_read": len(meta_calls) == 1, "page_cap": len(meta_calls) == 1}

    def _fake_pk_sync(s: Any, **kwargs: Any) -> dict[str, Any]:
        pk_calls.append(kwargs)
        return {"ok": True, "messages_imported": 1, "widen": True}

    monkeypatch.setattr("app.connectors.meta_graph.sync_meta_page_conversations_to_inbox", _fake_meta_sync)
    monkeypatch.setattr("app.connectors.pancake_chat.sync_pancake_to_inbox_and_kb", _fake_pk_sync)
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(settings, "connector_sync_interval_seconds", 1)

    SessionMaker = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    mgr = BackgroundWorkerManager()
    try:
        # Mark Pancake connector already in-flight -> tick must skip it without blocking Meta
        with mgr._in_flight_lock:
            mgr._in_flight_connectors.add("pk:conn_rt_pk_1")

        out1 = mgr._run_omnichannel_connectors_tick(SessionMaker)
        assert out1["meta_msgs"] == 2
        assert out1["pancake_msgs"] == 0
        assert len(meta_calls) == 1
        assert meta_calls[0]["limit_conversations"] == 8
        assert meta_calls[0]["limit_messages_per_conv"] == 8
        assert isinstance(meta_calls[0]["client"], httpx.Client)
        first_meta_client = meta_calls[0]["client"]

        # Release Pancake in-flight lock and run second fast tick
        with mgr._in_flight_lock:
            mgr._in_flight_connectors.discard("pk:conn_rt_pk_1")
        mgr._last_connector_sync_mono = 0.0
        mgr._last_pancake_kb_sync_mono = time.monotonic()  # KB recently synced -> skipped on fast tick

        out2 = mgr._run_omnichannel_connectors_tick(SessionMaker)
        assert out2["meta_msgs"] == 2
        assert out2["pancake_msgs"] == 1
        assert len(meta_calls) == 2
        assert meta_calls[1]["limit_conversations"] == 50
        assert meta_calls[1]["since_utc"] == meta_calls[0]["since_utc"]
        assert meta_calls[1]["client"] is first_meta_client  # Persistent keep-alive client reused!
        assert len(pk_calls) == 1
        assert pk_calls[0]["also_ingest_kb"] is False
        assert pk_calls[0]["limit_conversations"] == 8
        assert pk_calls[0]["limit_messages_per_conv"] == 12
        assert isinstance(pk_calls[0]["client"], httpx.Client)
        mgr._last_connector_sync_mono = 0
        mgr._run_omnichannel_connectors_tick(SessionMaker)
        assert pk_calls[1]["limit_conversations"] == pk_calls[1]["limit_messages_per_conv"] == 100
        assert meta_calls[2]["limit_conversations"] == 8
    finally:
        mgr.stop_omnichannel_sync_daemon()


def test_slow_zalo_does_not_block_page_and_errors_are_visible(db_session, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    db_session.add_all(ExternalConnection(id=kind, connector_type=kind, enabled=True, label=kind)
                       for kind in ("meta_page", "pancake_chat", "zalo_personal"))
    db_session.commit()
    gate = threading.Event()
    page = threading.Event()

    def slow(*args, **kwargs):
        gate.wait(5)
        return {"ok": True}

    def meta(*args, **kwargs):
        page.set()
        return {"ok": True, "partial_read": True}

    def fail(*args, **kwargs):
        raise RuntimeError("sensitive")

    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr("app.connectors.meta_graph.sync_meta_page_conversations_to_inbox", meta)
    monkeypatch.setattr("app.connectors.zalo_mcp.sync_zalo_messages_to_inbox", slow)
    monkeypatch.setattr("app.connectors.pancake_chat.sync_pancake_to_inbox_and_kb", fail)
    mgr = BackgroundWorkerManager()
    with ThreadPoolExecutor(max_workers=3) as pool:
        mgr._run_omnichannel_connectors_tick(sessionmaker(bind=db_session.get_bind()), pool=pool)
        assert page.wait(2)
        assert any(c["kind"] == "zalo" and c["state"] == "STARTING" for c in mgr.inbox_channel_health())
        gate.set()
    assert {c["kind"]: c["state"] for c in mgr.inbox_channel_health()} == {
        "meta": "PARTIAL", "pk": "ERROR", "zalo": "OK",
    }
    assert "sensitive" not in str(mgr.inbox_channel_health())
    mgr.stop_omnichannel_sync_daemon()


def test_overlapping_history_sync_returns_status():
    import threading

    from app.core.startup_sync import UnifiedSyncCoordinator

    coordinator = UnifiedSyncCoordinator()
    coordinator._running = True
    result = {}
    thread = threading.Thread(target=lambda: result.update(coordinator.run_7d_sync_once()), daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert result["already_running"]
