"""Deterministic offline tests for Phase 9.2b per-nick Zalo ctdozlite process supervision."""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import app
from app.api.routes_connections import _supervisor_status_view
from app.config import settings
from app.connectors import ctdozlite
from app.connectors.ctdozlite_supervisor import (
    ATTEMPT_WINDOW_SECONDS,
    STARTUP_GRACE_SECONDS,
    ZaloProcessSupervisor,
    enroll_managed_connection,
    unenroll_managed_connection,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import ExternalConnection, Task
from app.core.worker import BackgroundWorkerManager
from app.db import get_db


class _WindowsOs:
    """Simulate only the launcher branch without mutating pathlib's platform."""
    name = "nt"

    def __getattr__(self, name):
        return getattr(os, name)


class FakeClock:
    def __init__(self, mono: float = 1000.0, wall: int = 1_700_000_000) -> None:
        self.mono = mono
        self.wall = wall

    def get_mono(self) -> float:
        return self.mono

    def get_wall(self) -> int:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += int(seconds)


class FakeProcess:
    def __init__(
        self,
        *,
        pid: int,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> None:
        self.pid = pid
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.returncode: int | None = None
        self.terminated = False
        self.poll_error: Exception | None = None

    def poll(self) -> int | None:
        if self.poll_error is not None:
            raise self.poll_error
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def _setup_local_fork_and_state(tmp_path: Path, monkeypatch: Any) -> Path:
    state_dir = tmp_path / "connectors_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fake_bin = tmp_path / "ctdozlite.exe"
    fake_bin.write_bytes(b"fake-local-desk-fork")
    monkeypatch.setattr(settings, "connectors_state_dir", str(state_dir))
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_bin,))
    return fake_bin


def _bind_via_api(client: TestClient, uin: str, port: int, *, relay: bool = False) -> None:
    resp = client.post(
        "/api/desk/v1/zalo/auto-bind",
        json={"uin": uin, "api_port": port, "relay_mode": relay},
    )
    assert resp.status_code == 200


def _get_csrf(client: TestClient) -> str:
    page = client.get("/connections?tab=zalo")
    assert page.status_code == 200
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert match is not None
    return match.group(1)


def test_admin_auth_csrf_enrollment_and_no_auto_enroll(db_session, tmp_path, monkeypatch):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "super-secret-admin-tok")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    anon = TestClient(app)
    admin = TestClient(app, headers={"Authorization": "Bearer super-secret-admin-tok"})

    _bind_via_api(admin, "301", 17890, relay=False)
    _bind_via_api(admin, "302", 17890, relay=True)

    # Auto-bind, enabled flag, and port metadata must NEVER auto-enroll.
    conn_local = db.get(ExternalConnection, "conn_ctdo_301")
    assert conn_local is not None
    assert "managed_supervisor" not in json.loads(conn_local.meta_json)

    # Unauthenticated request rejected.
    assert anon.post("/api/connections/zalo/conn_ctdo_301/managed", data={"action": "enable"}).status_code == 401

    # Missing CSRF rejected.
    assert admin.post("/api/connections/zalo/conn_ctdo_301/managed", data={"action": "enable"}).status_code == 403

    csrf = _get_csrf(admin)

    # Relay connection cannot be enrolled.
    r_relay = admin.post(
        "/api/connections/zalo/conn_ctdo_302/managed",
        data={"action": "enable", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_relay.status_code == 400

    # Missing local Desk fork binary fails closed (no download!).
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (tmp_path / "missing.exe",))
    r_missing_bin = admin.post(
        "/api/connections/zalo/conn_ctdo_301/managed",
        data={"action": "enable", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_missing_bin.status_code == 400
    db.refresh(conn_local)
    assert "managed_supervisor" not in json.loads(conn_local.meta_json)

    # Restore local fork binary -> explicit admin enrollment succeeds.
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    r_ok = admin.post(
        "/api/connections/zalo/conn_ctdo_301/managed",
        data={"action": "enable", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["enrolled"] is True

    # Disabling connection invalidates enrollment.
    r_toggle = admin.post(
        "/api/connections/conn_ctdo_301/toggle",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_toggle.is_redirect
    db.refresh(conn_local)
    assert not conn_local.enabled
    assert "managed_supervisor" not in json.loads(conn_local.meta_json)


def test_worker_tick_integration_local_ab_relay_secrets_and_no_queue_mutation(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    fake_bin = _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "admin-secret-999")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:dbsecret@localhost/citilap")
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-secret-999")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    admin = TestClient(app, headers={"Authorization": "Bearer admin-secret-999"})
    # Local A (enrolled), Local B (unmanaged manual port), Relay C (same port as A)
    _bind_via_api(admin, "401", 17890, relay=False)
    _bind_via_api(admin, "402", 17891, relay=False)
    _bind_via_api(admin, "403", 17890, relay=True)
    enroll_managed_connection(db, "conn_ctdo_401")

    clock = FakeClock()
    spawned: list[FakeProcess] = []

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=5000 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(proc)
        return proc

    def fake_status(port: int, token: str) -> tuple[int, dict[str, Any] | None, str | None]:
        assert port == 17890
        assert token
        return (
            200,
            {
                "ok": True,
                "app": "ctdozlite",
                "logged_in": True,
                "uin": "401",
                "managed_mode": True,
                "managed_state": "CONNECTED",
                "listener_active": True,
                "phone_lookup_v1": True,
            },
            None,
        )

    sup = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=fake_status,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    mgr = BackgroundWorkerManager()
    mgr.zalo_supervisor = sup

    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite, "poll_messages", lambda conn, **kw: {"ok": True, "messages": []})

    factory = sessionmaker(bind=db.get_bind())
    # Tick 1: launches ONLY enrolled Local A (401). Unmanaged Local B (402) and Relay C (403) are NOT launched!
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)

    assert len(spawned) == 1
    p = spawned[0]
    assert p.argv == [
        str(fake_bin),
        "--mode",
        "host",
        "--api-only",
        "--api-port",
        "17890",
        "--data-dir",
        str(ctdozlite._home(17890)),
    ]
    assert p.env["CTDOZLITE_MANAGED_UIN"] == "401"
    assert p.env["CTDOZLITE_API_TOKEN"]
    child = mgr.zalo_supervisor.get_owned_child("conn_ctdo_401")
    assert child and child.lookup_token == p.env["CTDOZLITE_LOOKUP_TOKEN"]
    assert len(child.lookup_token) >= 32 and child.lookup_token != p.env["CTDOZLITE_API_TOKEN"]
    assert child.lookup_token not in repr(child) + " ".join(p.argv)
    # Secret isolation: no admin token, bridge token, or DB secrets in child env or argv!
    for forbidden in ("ADMIN_API_TOKEN", "CITILAP_BRIDGE_TOKEN", "DATABASE_URL"):
        assert forbidden not in p.env
    assert "admin-secret-999" not in " ".join(p.argv)
    assert p.env["CTDOZLITE_API_TOKEN"] not in " ".join(p.argv)

    # Tick 2: inspects live child -> transitions to CONNECTED and preserves local_poll alongside supervisor.
    clock.advance(5)
    mgr._last_connector_sync_mono = 0
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)

    db.expire_all()
    conn_a = db.get(ExternalConnection, "conn_ctdo_401")
    conn_b = db.get(ExternalConnection, "conn_ctdo_402")
    assert conn_a is not None and conn_b is not None
    health_a = json.loads(conn_a.health_json)
    assert health_a["local_poll"]["state"] == "OK"
    assert health_a["supervisor"]["state"] == "CONNECTED"
    assert health_a["supervisor"]["reason"] == "OK"
    assert child.lookup_verified_at == clock.get_mono()
    assert child.lookup_token not in conn_a.health_json + conn_a.meta_json
    assert p.env["CTDOZLITE_API_TOKEN"] not in conn_a.health_json
    assert "admin-secret-999" not in conn_a.health_json
    assert "supervisor" not in json.loads(conn_b.health_json)

    # Task queue must remain untouched.
    assert db.query(Task).count() == 0

    # UI renders supervisor badge for enrolled connection and hides managed button on Relay.
    page = admin.get("/connections?tab=zalo").text
    assert "Tắt giám sát nền" in page
    assert "Bật giám sát nền" in page
    assert "/api/connections/zalo/conn_ctdo_403/managed" not in page


def test_hung_vs_exited_backoff_cap_and_no_auto_recover_qr_or_wrong_uin(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "tok-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer tok-offline"})
    _bind_via_api(admin, "501", 17892, relay=False)
    enroll_managed_connection(db, "conn_ctdo_501")

    clock = FakeClock()
    spawned: list[FakeProcess] = []
    status_resp: dict[str, Any] = {"code": 0, "data": None, "err": "TIMEOUT"}

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=6000 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(proc)
        return proc

    sup = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=lambda _p, _t: (status_resp["code"], status_resp["data"], status_resp["err"]),
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    factory = sessionmaker(bind=db.get_bind())

    # Attempt 1: initial launch.
    res = sup.reconcile_tick(factory)
    assert len(spawned) == 1
    assert res["conn_ctdo_501"]["state"] == "STARTING"

    # Alive process failing HTTP probe past startup grace -> HUNG warning only, NEVER restarted!
    clock.advance(STARTUP_GRACE_SECONDS + 2)
    res = sup.reconcile_tick(factory)
    assert len(spawned) == 1
    assert res["conn_ctdo_501"]["state"] == "HUNG"
    assert res["conn_ctdo_501"]["reason"] == "PROCESS_UNRESPONSIVE"

    # Missing managed_state (HTTP 200 without managed contract) -> fail closed ERROR, not CONNECTED.
    status_resp.update(code=200, data={"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "501"}, err=None)
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "ERROR"
    assert res["conn_ctdo_501"]["reason"] == "UNSUPPORTED_STATUS_CONTRACT"

    # HTTP 401 -> API_AUTH_FAILED, still alive, no restart.
    status_resp.update(code=401, data=None, err="HTTP_401")
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["reason"] == "API_AUTH_FAILED"
    assert len(spawned) == 1

    # Failed ownership inspection (poll raises) -> fail closed, no restart, no kill.
    spawned[0].poll_error = OSError("access denied")
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "ERROR"
    assert res["conn_ctdo_501"]["reason"] == "OWNERSHIP_CHECK_FAILED"
    assert len(spawned) == 1
    spawned[0].poll_error = None

    # Now child genuinely exits -> BACKOFF (10s), then attempt 2 launches after 10s.
    spawned[0].returncode = 1
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "BACKOFF"
    assert res["conn_ctdo_501"]["cooldown_seconds"] == 10
    assert len(spawned) == 1

    clock.advance(5)
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "BACKOFF"
    assert len(spawned) == 1

    clock.advance(6)
    res = sup.reconcile_tick(factory)
    assert len(spawned) == 2
    assert res["conn_ctdo_501"]["attempts_5m"] == 2

    # Exit again -> BACKOFF (30s), then attempt 3 fails to spawn (counts toward 3-in-5m cap!).
    spawned[1].returncode = 1
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "BACKOFF"
    assert res["conn_ctdo_501"]["cooldown_seconds"] == 30

    def failing_popen(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise OSError("spawn failed")

    sup._popen_fn = failing_popen
    clock.advance(31)
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "ERROR"
    assert res["conn_ctdo_501"]["reason"] == "RECOVERY_CAP_REACHED"
    assert res["conn_ctdo_501"]["attempts_5m"] == 3
    assert res["conn_ctdo_501"]["cooldown_seconds"] > 0

    # After 5-minute window expires, recovery is allowed again.
    sup._popen_fn = fake_popen
    clock.advance(ATTEMPT_WINDOW_SECONDS + 1)
    res = sup.reconcile_tick(factory)
    assert len(spawned) == 3

    # NEEDS_QR observed -> even after child exits, NEVER auto-recovers!
    status_resp.update(
        code=200,
        data={"ok": True, "app": "ctdozlite", "logged_in": False, "uin": "", "managed_state": "NEEDS_QR"},
        err=None,
    )
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "NEEDS_QR"
    spawned[2].returncode = 0
    clock.advance(60)
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_501"]["state"] == "NEEDS_QR"
    assert len(spawned) == 3

    # Stale status view on /connections.
    stale_health = {
        "supervisor": {
            "managed": True,
            "state": "CONNECTED",
            "reason": "OK",
            "port": 17892,
            "attempts_5m": 1,
            "max_attempts_5m": 3,
            "cooldown_seconds": 0,
            "checked_at": int(time.time()) - 1000,
        }
    }
    conn_row = db.get(ExternalConnection, "conn_ctdo_501")
    assert conn_row is not None
    view = _supervisor_status_view(
        stale_health,
        json.loads(conn_row.meta_json),
        conn_id=conn_row.id,
        account_id=str(conn_row.account_id),
        uin=str(conn_row.external_id),
        enabled=True,
    )
    assert "đã cũ" in view["badge"]


def test_contention_foreign_process_and_binding_revoke_while_pending(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "tok-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer tok-offline"})
    _bind_via_api(admin, "601", 17893, relay=False)
    enroll_managed_connection(db, "conn_ctdo_601")

    clock = FakeClock()
    spawned: list[FakeProcess] = []
    factory = sessionmaker(bind=db.get_bind())

    # 1) Launch lock busy (other worker in-flight) -> CONFLICT LAUNCH_IN_FLIGHT, zero spawns.
    sup_inflight = ZaloProcessSupervisor(
        popen_fn=lambda *a, **kw: spawned.append(FakeProcess(pid=7000, argv=[], cwd=tmp_path, env={})),
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        launch_lock_acquire_fn=lambda _h: None,
    )
    res = sup_inflight.reconcile_tick(factory)
    assert res["conn_ctdo_601"]["state"] == "CONFLICT"
    assert res["conn_ctdo_601"]["reason"] == "LAUNCH_IN_FLIGHT"
    assert not spawned

    # 2) Foreign GUI/manual process already holds instance lock or port -> PORT_OR_HOME_IN_USE, zero spawns.
    sup_foreign = ZaloProcessSupervisor(
        popen_fn=lambda *a, **kw: spawned.append(FakeProcess(pid=7001, argv=[], cwd=tmp_path, env={})),
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: True,
        instance_lock_probe_fn=lambda _h: False,
    )
    res = sup_foreign.reconcile_tick(factory)
    assert res["conn_ctdo_601"]["state"] == "CONFLICT"
    assert res["conn_ctdo_601"]["reason"] == "PORT_OR_HOME_IN_USE"
    assert not spawned

    # 3) Launch succeeds, then WRONG_UIN never auto-recovers, and unenroll/revoke stops owned child.
    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=7100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(proc)
        return proc

    sup = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=lambda _p, _t: (
            200,
            {"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "999", "managed_state": "WRONG_UIN"},
            None,
        ),
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    sup.reconcile_tick(factory)
    assert len(spawned) == 1
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_601"]["state"] == "WRONG_UIN"

    # Revoke enrollment -> next tick terminates ONLY our owned child and does not respawn.
    unenroll_managed_connection(db, "conn_ctdo_601", reason="OWNER_DISABLED")
    res = sup.reconcile_tick(factory)
    assert "conn_ctdo_601" not in res
    assert spawned[0].terminated is True
    assert len(spawned) == 1


def test_f1_gui_start_honors_shared_launch_lock_and_occupied_home_or_port(
    tmp_path, monkeypatch
):
    import pytest

    from app.connectors import ctdozlite_supervisor as sup_mod

    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite, "os", _WindowsOs())
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda _p: False)

    launches: list[Any] = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda *a, **kw: launches.append((a, kw)))

    home = ctdozlite._home(17895)
    # 1) Cross-worker file launch lock held -> GUI start fails closed, zero spawns.
    held = sup_mod._acquire_launch_file_lock(home)
    assert held is not None
    try:
        with pytest.raises(ctdozlite.NativeError):
            ctdozlite.start(17895)
    finally:
        sup_mod._release_launch_file_lock(held)
    assert launches == []

    # 2) In-process shared launch mutex held -> GUI start fails closed, zero spawns.
    mtx = sup_mod.get_shared_launch_mutex(home, 17895)
    assert mtx.acquire(blocking=False)
    try:
        with pytest.raises(ctdozlite.NativeError):
            ctdozlite.start(17895)
    finally:
        mtx.release()
    assert launches == []

    # 3) Headless managed process holds ctdozlite.lock (no GUI window to focus) -> GUI start fails closed.
    monkeypatch.setattr(sup_mod, "_is_desk_instance_lock_held", lambda _h: True)
    monkeypatch.setattr(sup_mod, "_is_loopback_port_listening", lambda _p: False)
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17895)
    assert launches == []

    # 4) Loopback port already listening (foreign/headless) -> GUI start fails closed.
    monkeypatch.setattr(sup_mod, "_is_desk_instance_lock_held", lambda _h: False)
    monkeypatch.setattr(sup_mod, "_is_loopback_port_listening", lambda _p: True)
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17895)
    assert launches == []


def test_f3_revoke_during_popen_and_split_reenroll_generation(db_session, tmp_path, monkeypatch):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "tok-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer tok-offline"})
    _bind_via_api(admin, "701", 17896, relay=False)
    enroll_managed_connection(db, "conn_ctdo_701")

    clock = FakeClock()
    factory = sessionmaker(bind=db.get_bind())
    spawned: list[FakeProcess] = []

    # Case A: unenroll + stop_owned invoked while Popen is in flight.
    sup: ZaloProcessSupervisor | None = None

    def popen_with_in_flight_revoke(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=8100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(proc)
        with factory() as race_db:
            unenroll_managed_connection(race_db, "conn_ctdo_701", reason="RACE_REVOKE")
        assert sup is not None
        sup.stop_owned("conn_ctdo_701")
        return proc

    sup = ZaloProcessSupervisor(
        popen_fn=popen_with_in_flight_revoke,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    res = sup.reconcile_tick(factory)
    assert "conn_ctdo_701" not in res
    assert len(spawned) == 1
    assert spawned[0].terminated is True
    assert sup.get_owned_child("conn_ctdo_701") is None

    # Case B: split API/worker revoke in DB only during Popen (no in-process stop_owned).
    enroll_managed_connection(db, "conn_ctdo_701")
    spawned_b: list[FakeProcess] = []

    def popen_with_split_db_revoke(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=8200 + len(spawned_b), argv=list(argv), cwd=cwd, env=dict(env))
        spawned_b.append(proc)
        with factory() as race_db:
            unenroll_managed_connection(race_db, "conn_ctdo_701", reason="SPLIT_API_REVOKE")
        return proc

    sup_b = ZaloProcessSupervisor(
        popen_fn=popen_with_split_db_revoke,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    res_b = sup_b.reconcile_tick(factory)
    assert "conn_ctdo_701" not in res_b
    assert len(spawned_b) == 1
    assert spawned_b[0].terminated is True
    assert sup_b.get_owned_child("conn_ctdo_701") is None

    # Case C: split disable + re-enable between ticks produces new generation -> replaces old NEEDS_QR child.
    enroll_managed_connection(db, "conn_ctdo_701")
    spawned_c: list[FakeProcess] = []
    status_state = {"managed_state": "NEEDS_QR", "logged_in": False, "listener_active": False}

    def popen_c(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=8300 + len(spawned_c), argv=list(argv), cwd=cwd, env=dict(env))
        spawned_c.append(proc)
        return proc

    sup_c = ZaloProcessSupervisor(
        popen_fn=popen_c,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=lambda _p, _t: (
            200,
            {
                "ok": True,
                "app": "ctdozlite",
                "uin": "701",
                "managed_mode": True,
                **status_state,
            },
            None,
        ),
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    sup_c.reconcile_tick(factory)
    res_qr = sup_c.reconcile_tick(factory)
    assert res_qr["conn_ctdo_701"]["state"] == "NEEDS_QR"
    assert len(spawned_c) == 1

    # Owner disables & re-enables on separate API process between worker ticks.
    unenroll_managed_connection(db, "conn_ctdo_701", reason="OWNER_DISABLED")
    enroll_managed_connection(db, "conn_ctdo_701")
    status_state.update(managed_state="CONNECTED", logged_in=True, listener_active=True)

    sup_c.reconcile_tick(factory)
    assert spawned_c[0].terminated is True
    assert len(spawned_c) == 2
    res_connected = sup_c.reconcile_tick(factory)
    assert res_connected["conn_ctdo_701"]["state"] == "CONNECTED"


def test_f4_identity_honors_managed_state_and_rejects_missing_state_while_keeping_legacy():
    import httpx
    import pytest

    def _call(payload: dict[str, Any], expected: str = "501") -> dict[str, Any]:
        with httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=payload)),
            base_url="http://localhost",
        ) as client:
            return ctdozlite._identity(client, expected)

    # Managed NEEDS_QR surfaces SessionProblem("NEEDS_QR") even if logged_in is True.
    with pytest.raises(ctdozlite.SessionProblem, match="NEEDS_QR"):
        _call({"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "501", "managed_mode": True, "managed_state": "NEEDS_QR"})

    # Managed WRONG_UIN surfaces SessionProblem("WRONG_UIN").
    with pytest.raises(ctdozlite.SessionProblem, match="WRONG_UIN"):
        _call({"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "501", "managed_mode": True, "managed_state": "WRONG_UIN"})

    # Managed child lacking managed_state fails closed (NativeError).
    with pytest.raises(ctdozlite.NativeError):
        _call({"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "501", "managed_mode": True})

    # Legacy unmanaged client without managed_mode/managed_state remains backwards compatible.
    ok_legacy = _call({"ok": True, "app": "ctdozlite", "logged_in": True, "uin": "501"})
    assert ok_legacy["uin"] == "501"


def test_f5_auto_bind_clears_stale_managed_enrollment_across_port_and_relay_cycles(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "tok-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer tok-offline"})

    _bind_via_api(admin, "801", 17897, relay=False)
    enroll_managed_connection(db, "conn_ctdo_801")
    conn = db.get(ExternalConnection, "conn_ctdo_801")
    assert conn is not None
    assert "managed_supervisor" in json.loads(conn.meta_json)

    # Port changes 17897 -> 17898 -> back to 17897: stale enrollment must NOT silently reactivate.
    _bind_via_api(admin, "801", 17898, relay=False)
    db.refresh(conn)
    assert "managed_supervisor" not in json.loads(conn.meta_json)

    _bind_via_api(admin, "801", 17897, relay=False)
    db.refresh(conn)
    assert "managed_supervisor" not in json.loads(conn.meta_json)

    # Re-enroll, then switch to Relay -> clears enrollment.
    enroll_managed_connection(db, "conn_ctdo_801")
    _bind_via_api(admin, "801", 17897, relay=True)
    db.refresh(conn)
    assert "managed_supervisor" not in json.loads(conn.meta_json)


def test_n1_real_port_probe_semantics_and_gui_start_lock_release(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import pytest

    from app.connectors import ctdozlite_supervisor as sup_mod

    # 1) Actual _is_loopback_port_listening outcomes:
    # - ConnectionRefusedError -> False (ONLY proof port is free)
    captured_timeouts: list[float | None] = []

    def _refused(*_a: Any, **kw: Any) -> Any:
        captured_timeouts.append(kw.get("timeout"))
        raise ConnectionRefusedError("refused")

    actual_sys = sup_mod.sys
    monkeypatch.setattr(sup_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(sup_mod.socket, "create_connection", _refused)
    assert sup_mod._is_loopback_port_listening(17899) is False
    assert captured_timeouts and captured_timeouts[-1] is not None and captured_timeouts[-1] >= 2.5

    # - Connected socket -> True (occupied)
    monkeypatch.setattr(sup_mod.socket, "create_connection", lambda *_a, **_kw: nullcontext())
    assert sup_mod._is_loopback_port_listening(17899) is True

    # - TimeoutError, PermissionError, generic OSError -> fail closed (PortProbeError)
    for err in (TimeoutError("timed out"), PermissionError("denied"), OSError("net down")):
        def _raise(*_a: Any, _e: BaseException = err, **_kw: Any) -> Any:
            raise _e

        monkeypatch.setattr(sup_mod.socket, "create_connection", _raise)
        with pytest.raises(sup_mod.PortProbeError):
            sup_mod._is_loopback_port_listening(17899)

    # Restore real OS before exercising cross-process file locks.
    monkeypatch.setattr(sup_mod, "sys", actual_sys)

    # 2) ctdozlite.start() wraps probe errors (and unknown non-bool results) in NativeError
    #    and ALWAYS releases both in-process mutex and cross-process file lock.
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite, "os", _WindowsOs())
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda _p: False)
    monkeypatch.setattr(sup_mod, "_is_desk_instance_lock_held", lambda _h: False)
    launches: list[Any] = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda *a, **kw: launches.append((a, kw)))

    def _timeout(*_a: Any, **_kw: Any) -> Any:
        raise TimeoutError("probe timeout")

    monkeypatch.setattr(sup_mod.socket, "create_connection", _timeout)
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17899)
    assert launches == []

    # Verify locks were released after error: mutex and file lock can be acquired immediately.
    home = ctdozlite._home(17899)
    mtx = sup_mod.get_shared_launch_mutex(home, 17899)
    assert mtx.acquire(blocking=False)
    mtx.release()
    flock = sup_mod._acquire_launch_file_lock(home)
    assert flock is not None
    sup_mod._release_launch_file_lock(flock)

    # Non-NativeError exception from probe is also wrapped in NativeError and releases locks.
    monkeypatch.setattr(sup_mod, "_is_loopback_port_listening", lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17899)
    assert launches == []
    assert mtx.acquire(blocking=False)
    mtx.release()

    # Unknown non-bool result from probe fails closed with NativeError.
    monkeypatch.setattr(sup_mod, "_is_loopback_port_listening", lambda _p: None)
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17899)
    assert launches == []


def test_n1_supervisor_fails_closed_on_unknown_probe_and_isolates_account_a_from_account_b(
    db_session, tmp_path, monkeypatch
):
    from app.connectors import ctdozlite_supervisor as sup_mod

    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork_and_state(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "tok-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer tok-offline"})

    _bind_via_api(admin, "901", 17900, relay=False)
    _bind_via_api(admin, "902", 17901, relay=False)
    enroll_managed_connection(db, "conn_ctdo_901")
    enroll_managed_connection(db, "conn_ctdo_902")

    clock = FakeClock()
    factory = sessionmaker(bind=db.get_bind())
    spawned: list[FakeProcess] = []

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        proc = FakeProcess(pid=9100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(proc)
        return proc

    # 1) Using actual _is_loopback_port_listening: Account A port 17900 times out, Account B port 17901 is refused (free).
    def fake_connect(addr: tuple[str, int], timeout: float = 0.2) -> Any:
        del timeout
        if addr[1] == 17900:
            raise TimeoutError("loopback probe timed out")
        raise ConnectionRefusedError("port free")

    monkeypatch.setattr(sup_mod.socket, "create_connection", fake_connect)
    sup = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        instance_lock_probe_fn=lambda _h: False,
    )
    res = sup.reconcile_tick(factory)
    assert res["conn_ctdo_901"]["state"] == "ERROR"
    assert res["conn_ctdo_901"]["reason"] == "PORT_PROBE_FAILED"
    assert res["conn_ctdo_902"]["state"] == "STARTING"
    assert len(spawned) == 1
    assert spawned[0].env["CTDOZLITE_MANAGED_UIN"] == "902"

    # 2) Unknown non-bool probe result for Account A -> fail closed, no child launched.
    # Re-authorize Account B cleanly between independent supervisor instances (9.3 pre-listen reservation).
    unenroll_managed_connection(db, "conn_ctdo_902", reason="TEST_NEXT_CASE")
    enroll_managed_connection(db, "conn_ctdo_902")
    sup_unknown = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda p: None if p == 17900 else False,  # type: ignore[arg-type,return-value]
        instance_lock_probe_fn=lambda _h: False,
    )
    res_u = sup_unknown.reconcile_tick(factory)
    assert res_u["conn_ctdo_901"]["state"] == "ERROR"
    assert res_u["conn_ctdo_901"]["reason"] == "PORT_PROBE_FAILED"
    assert res_u["conn_ctdo_902"]["state"] == "STARTING"
    assert len(spawned) == 2
    assert spawned[1].env["CTDOZLITE_MANAGED_UIN"] == "902"

    # 3) Unexpected exception inside _reconcile_one for Account A does NOT abort Account B.
    unenroll_managed_connection(db, "conn_ctdo_902", reason="TEST_NEXT_CASE")
    enroll_managed_connection(db, "conn_ctdo_902")
    sup_exc = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
    )
    orig_reconcile_one = sup_exc._reconcile_one

    def flaky_reconcile_one(sf: Any, binding: tuple[str, str, str, int, str]) -> dict[str, Any] | None:
        if binding[0] == "conn_ctdo_901":
            raise RuntimeError("unexpected account A failure")
        return orig_reconcile_one(sf, binding)

    monkeypatch.setattr(sup_exc, "_reconcile_one", flaky_reconcile_one)
    res_exc = sup_exc.reconcile_tick(factory)
    assert res_exc["conn_ctdo_901"]["state"] == "ERROR"
    assert res_exc["conn_ctdo_901"]["reason"] == "SUPERVISOR_ERROR"
    assert res_exc["conn_ctdo_902"]["state"] == "STARTING"
    assert len(spawned) == 3
    assert spawned[2].env["CTDOZLITE_MANAGED_UIN"] == "902"


