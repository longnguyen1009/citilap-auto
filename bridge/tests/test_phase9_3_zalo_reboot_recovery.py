"""Deterministic offline tests for Phase 9.3 safe reboot recovery & per-account alerts."""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import app
from app.api.routes_connections import _supervisor_status_view, _zalo_alert_view
from app.config import settings
from app.connectors import ctdozlite
from app.connectors.ctdozlite_supervisor import (
    ATTEMPT_WINDOW_SECONDS,
    HEALTH_SUPERVISOR_KEY,
    MANAGED_META_KEY,
    POST_RESTORE_QUARANTINE_FLAG,
    REBOOT_META_KEY,
    ZaloProcessSupervisor,
    enroll_managed_connection,
    ensure_managed_api_token,
    set_reboot_recovery_opt_in,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import acquire_account_lock, is_stop_all_enabled, post_restore_quarantine, set_stop_all
from app.core.models import AccountLock, ExternalConnection, SystemFlag, Task
from app.core.worker import BackgroundWorkerManager
from app.db import get_db


class FakeClock:
    def __init__(self, mono: float = 2000.0, wall: int = 1_750_000_000) -> None:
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
    def __init__(self, *, pid: int, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.pid = pid
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.returncode: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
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


def _setup_local_fork(tmp_path: Path, monkeypatch: Any) -> Path:
    state_dir = tmp_path / "connectors_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fake_bin = tmp_path / "ctdozlite.exe"
    fake_bin.write_bytes(b"fake-desk-fork")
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
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert m is not None
    return m.group(1)


def _connected_status(uin: str) -> Any:
    def _probe(port: int, token: str) -> tuple[int, dict[str, Any] | None, str | None]:
        assert port >= 17890 and token
        return (
            200,
            {
                "ok": True,
                "app": "ctdozlite",
                "logged_in": True,
                "uin": uin,
                "managed_mode": True,
                "managed_state": "CONNECTED",
                "listener_active": True,
            },
            None,
        )

    return _probe


def test_explicit_reboot_opt_in_auth_csrf_no_implicit_upgrade_and_no_secrets(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    anon = TestClient(app)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})
    _bind_via_api(admin, "9301", 17890, relay=False)
    _bind_via_api(admin, "9302", 17891, relay=False)
    _bind_via_api(admin, "9303", 17890, relay=True)
    csrf = _get_csrf(admin)

    # Unauthenticated & missing CSRF rejected.
    assert anon.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable_reboot_recovery"},
    ).status_code == 401
    assert admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable_reboot_recovery"},
    ).status_code == 403

    # Cannot opt in before managed supervision enrollment or on Relay.
    assert admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable_reboot_recovery", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    ).status_code == 400
    assert admin.post(
        "/api/connections/zalo/conn_ctdo_9303/managed",
        data={"action": "enable_reboot_recovery", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    ).status_code == 400

    # Enrolling managed supervision does NOT implicitly upgrade to reboot recovery.
    r_enr = admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_enr.status_code == 200
    conn = db.get(ExternalConnection, "conn_ctdo_9301")
    assert conn is not None
    meta = json.loads(conn.meta_json)
    assert meta[MANAGED_META_KEY]["enrolled"] is True
    assert REBOOT_META_KEY not in meta[MANAGED_META_KEY]

    # A one-boot restart reauthorizes this binding without enabling future cold starts.
    health = json.loads(conn.health_json)
    health["supervisor"].update(state="STOPPED", reason="REBOOT_RECOVERY_NOT_ENABLED")
    conn.health_json = json.dumps(health)
    db.commit()
    page = admin.get("/connections?tab=zalo").text
    assert 'value="enable">Khởi động Host lần này</button>' in page
    restart = admin.post("/api/connections/zalo/conn_ctdo_9301/managed",
                         data={"action": "enable", "csrf_token": csrf}, headers={"Accept": "application/json"})
    assert restart.status_code == 200
    db.refresh(conn)
    enrollment = json.loads(conn.meta_json)[MANAGED_META_KEY]
    assert enrollment["generation"] != meta[MANAGED_META_KEY]["generation"]
    assert REBOOT_META_KEY not in enrollment
    assert "Khởi động Host lần này" not in admin.get("/connections?tab=zalo").text

    # Opt-in requires existing api.key (fails closed if missing).
    r_no_key = admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable_reboot_recovery", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_no_key.status_code == 400

    # Create per-port api.key, then opt-in succeeds and binds conn/account/uin/port/home/host without secrets.
    token = ensure_managed_api_token(ctdozlite._home(17890))
    r_rr = admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "enable_reboot_recovery", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_rr.status_code == 200
    assert r_rr.json()["reboot_recovery_enabled"] is True
    db.refresh(conn)
    meta = json.loads(conn.meta_json)
    rr = meta[MANAGED_META_KEY][REBOOT_META_KEY]
    assert rr["enabled"] is True
    assert rr["connection_id"] == "conn_ctdo_9301"
    assert rr["account_id"] == "acc_zalo_9301"
    assert rr["uin"] == "9301"
    assert rr["port"] == 17890
    assert rr["host_id"]
    assert token not in conn.meta_json
    assert "adm-tok-93" not in conn.meta_json

    # HTML shows reboot recovery control ONLY for enrolled local binding, never for unmanaged or Relay.
    page = admin.get("/connections?tab=zalo").text
    assert "Tắt tự phục hồi sau reboot" in page
    assert "Tự phục hồi sau reboot: Bật" in page
    assert "/api/connections/zalo/conn_ctdo_9303/managed" not in page
    assert token not in page
    assert "adm-tok-93" not in page

    # Explicit disable clears reboot_recovery while keeping managed enrollment.
    r_off = admin.post(
        "/api/connections/zalo/conn_ctdo_9301/managed",
        data={"action": "disable_reboot_recovery", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert r_off.status_code == 200
    db.refresh(conn)
    assert REBOOT_META_KEY not in json.loads(conn.meta_json)[MANAGED_META_KEY]


@pytest.mark.parametrize("graceful", [False, True])
def test_cold_boot_vs_same_boot_two_supervisors_and_stagger(db_session, tmp_path, monkeypatch, graceful):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})

    # 9311: managed + reboot recovery opted in
    # 9312: managed + reboot recovery opted in (for stagger check)
    # 9313: managed ONLY (NO reboot recovery opt-in)
    _bind_via_api(admin, "9311", 17890, relay=False)
    _bind_via_api(admin, "9312", 17891, relay=False)
    _bind_via_api(admin, "9313", 17892, relay=False)

    clock = FakeClock()
    boot = {"id": "winboot:boot_1"}
    host = {"id": "winhost:host_A"}

    for cid, port in (("conn_ctdo_9311", 17890), ("conn_ctdo_9312", 17891), ("conn_ctdo_9313", 17892)):
        enroll_managed_connection(
            db,
            cid,
            now_epoch=clock.get_wall(),
            host_id_fn=lambda: host["id"],
            boot_marker_fn=lambda: boot["id"],
        )
        ensure_managed_api_token(ctdozlite._home(port))

    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9311", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9312", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )

    spawned_w1: list[FakeProcess] = []
    factory = sessionmaker(bind=db.get_bind())

    def popen_w1(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        p = FakeProcess(pid=1000 + len(spawned_w1), argv=list(argv), cwd=cwd, env=dict(env))
        spawned_w1.append(p)
        return p

    status_by_port = {17890: "9311", 17891: "9312", 17892: "9313"}

    def status_all(port: int, token: str) -> tuple[int, dict[str, Any] | None, str | None]:
        return _connected_status(status_by_port[port])(port, token)

    # Worker 1 starts on boot_1, launches all 3 and verifies CONNECTED.
    sup1 = ZaloProcessSupervisor(
        popen_fn=popen_w1,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=status_all,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
        boot_stagger_seconds=10.0,
    )
    sup1.reconcile_tick(factory)
    assert len(spawned_w1) == 3
    clock.advance(2)
    res1 = sup1.reconcile_tick(factory)
    assert all(res1[cid]["state"] == "CONNECTED" for cid in ("conn_ctdo_9311", "conn_ctdo_9312", "conn_ctdo_9313"))

    # Case A: Same-boot worker restart while children are STILL RUNNING (lock/port occupied).
    # Independent Worker 2 MUST NOT adopt by PID/probe, MUST NOT kill, MUST NOT spawn duplicates.
    spawned_same: list[FakeProcess] = []
    sup_same = ZaloProcessSupervisor(
        popen_fn=lambda argv, *, cwd, env, **kw: spawned_same.append(FakeProcess(pid=2000, argv=list(argv), cwd=cwd, env=dict(env))) or spawned_same[-1],
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=status_all,
        port_probe_fn=lambda _p: True,
        instance_lock_probe_fn=lambda _h: True,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    res_same = sup_same.reconcile_tick(factory)
    assert spawned_same == []
    for cid in ("conn_ctdo_9311", "conn_ctdo_9312", "conn_ctdo_9313"):
        assert res_same[cid]["state"] == "CONFLICT"
        assert res_same[cid]["reason"] == "SAME_BOOT_CHILD_RUNNING"
        assert sup_same.get_owned_child(cid) is None
    assert all(p.terminated is False for p in spawned_w1)

    # Restore CONNECTED snapshot before testing cold boot (advance past 10s heartbeat persist window).
    clock.advance(12)
    res1_ok = sup1.reconcile_tick(factory)
    assert res1_ok["conn_ctdo_9311"]["state"] == "CONNECTED"
    if graceful:
        sup1.stop_all_owned(factory)
        assert all(p.terminated for p in spawned_w1)
        db.expire_all()
        snap = json.loads(db.get(ExternalConnection, "conn_ctdo_9311").health_json)[HEALTH_SUPERVISOR_KEY]
        assert snap["state"] == "STOPPED" and snap["shutdown_from_connected"] is True
        for invalid in ({"shutdown_from_connected": False}, {"boot_id": "other"}, {"reason": "UNKNOWN"}):
            assert not sup1._is_cold_boot_prior_clear(
                {**snap, **invalid}, last_clear_boot_id=boot["id"], last_boot_id=boot["id"],
            )

    # Case B: Genuine cold reboot -> boot marker changes to boot_2, ports/locks are free.
    boot["id"] = "winboot:boot_2"
    clock.advance(60)
    spawned_w2: list[FakeProcess] = []

    def popen_w2(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        p = FakeProcess(pid=3000 + len(spawned_w2), argv=list(argv), cwd=cwd, env=dict(env))
        spawned_w2.append(p)
        return p

    sup2 = ZaloProcessSupervisor(
        popen_fn=popen_w2,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=status_all,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
        boot_stagger_seconds=10.0,
    )
    # First tick after reboot:
    # - 9311 auto-recovers (REBOOT_AUTO_STARTING)
    # - 9312 waits for stagger (REBOOT_STAGGER_WAIT) to avoid reconnect burst
    # - 9313 is NOT opted in -> STOPPED / REBOOT_RECOVERY_NOT_ENABLED
    res_boot_1 = sup2.reconcile_tick(factory)
    assert len(spawned_w2) == 1
    assert res_boot_1["conn_ctdo_9311"]["state"] == "STARTING"
    assert res_boot_1["conn_ctdo_9311"]["reason"] == "REBOOT_AUTO_STARTING"
    assert res_boot_1["conn_ctdo_9311"]["recovery_mode"] == "REBOOT_AUTO"
    assert res_boot_1["conn_ctdo_9311"]["recovered_boot_id"] == "winboot:boot_2"
    assert res_boot_1["conn_ctdo_9312"]["state"] == "STARTING"
    assert res_boot_1["conn_ctdo_9312"]["reason"] == "REBOOT_STAGGER_WAIT"
    assert res_boot_1["conn_ctdo_9313"]["state"] == "STOPPED"
    assert res_boot_1["conn_ctdo_9313"]["reason"] == "REBOOT_RECOVERY_NOT_ENABLED"

    # After stagger elapses: 9311 transitions to CONNECTED (preserving recovery metadata), 9312 launches, 9313 stays STOPPED.
    clock.advance(11)
    res_boot_2 = sup2.reconcile_tick(factory)
    assert len(spawned_w2) == 2
    assert res_boot_2["conn_ctdo_9311"]["state"] == "CONNECTED"
    assert res_boot_2["conn_ctdo_9311"]["recovery_mode"] == "REBOOT_AUTO"
    assert res_boot_2["conn_ctdo_9311"]["recovered_at"] is not None
    assert res_boot_2["conn_ctdo_9312"]["reason"] == "REBOOT_AUTO_STARTING"
    assert res_boot_2["conn_ctdo_9313"]["reason"] == "REBOOT_RECOVERY_NOT_ENABLED"
    assert db.query(Task).count() == 0


def test_same_boot_unknown_child_and_two_simultaneous_workers_race(db_session, tmp_path, monkeypatch):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})
    _bind_via_api(admin, "9321", 17893, relay=False)

    clock = FakeClock()
    boot = {"id": "winboot:b1"}
    host = {"id": "winhost:h1"}
    enroll_managed_connection(
        db, "conn_ctdo_9321", now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    ensure_managed_api_token(ctdozlite._home(17893))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9321", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    factory = sessionmaker(bind=db.get_bind())

    # 1) Same-boot unknown/HUNG prior child -> fresh worker fails closed with zero spawns.
    conn = db.get(ExternalConnection, "conn_ctdo_9321")
    assert conn is not None
    health = json.loads(conn.health_json)
    health[HEALTH_SUPERVISOR_KEY].update(
        state="HUNG", reason="PROCESS_UNRESPONSIVE", attempts_5m=1, boot_id="winboot:b1"
    )
    conn.health_json = json.dumps(health)
    db.commit()

    spawned_hung: list[FakeProcess] = []
    sup_hung = ZaloProcessSupervisor(
        popen_fn=lambda *a, **kw: spawned_hung.append(FakeProcess(pid=1, argv=[], cwd=tmp_path, env={})) or spawned_hung[-1],
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    res_h = sup_hung.reconcile_tick(factory)
    assert res_h["conn_ctdo_9321"]["state"] == "HUNG"
    assert spawned_hung == []

    # 2) Two simultaneous workers racing on genuine cold boot -> exactly ONE spawns, other gets CONFLICT.
    health[HEALTH_SUPERVISOR_KEY].update(
        state="CONNECTED", reason="OK", last_validated_at=clock.get_wall(), boot_id="winboot:b1",
        attempts_5m=0, attempt_epochs=[], next_launch_epoch=0,
    )
    conn.health_json = json.dumps(health)
    db.commit()

    boot["id"] = "winboot:b2"
    clock.advance(20)
    entered_popen = threading.Event()
    release_popen = threading.Event()
    race_spawned: list[FakeProcess] = []
    race_lock = threading.Lock()

    def slow_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        entered_popen.set()
        release_popen.wait(timeout=5)
        with race_lock:
            p = FakeProcess(pid=4100 + len(race_spawned), argv=list(argv), cwd=cwd, env=dict(env))
            race_spawned.append(p)
            return p

    # Share a cross-worker lock gate to simulate two OS worker processes racing on the same home lock.
    file_gate = threading.Lock()

    def acquire_gate(_h: Path) -> Any | None:
        return file_gate if file_gate.acquire(blocking=False) else None

    def release_gate(tok: Any | None) -> None:
        if tok is file_gate:
            file_gate.release()

    sup_a = ZaloProcessSupervisor(
        popen_fn=slow_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        launch_lock_acquire_fn=acquire_gate,
        launch_lock_release_fn=release_gate,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    sup_b = ZaloProcessSupervisor(
        popen_fn=slow_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        launch_lock_acquire_fn=acquire_gate,
        launch_lock_release_fn=release_gate,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(sup_a.reconcile_tick, factory)
        assert entered_popen.wait(timeout=5)
        fut_b = pool.submit(sup_b.reconcile_tick, factory)
        res_b = fut_b.result(timeout=5)
        release_popen.set()
        res_a = fut_a.result(timeout=5)

    assert len(race_spawned) == 1
    assert res_a["conn_ctdo_9321"]["state"] == "STARTING"
    assert res_b["conn_ctdo_9321"]["state"] == "CONFLICT"
    assert res_b["conn_ctdo_9321"]["reason"] == "LAUNCH_IN_FLIGHT"


def test_restore_quarantine_zero_tasks_invalidates_opt_in_and_preserves_legacy_inbound_under_stop_all(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})

    _bind_via_api(admin, "9331", 17894, relay=False)
    _bind_via_api(admin, "9332", 17895, relay=False)
    # Disable 9332 and hold an AccountLock on 9331 to verify restore never re-enables or releases locks.
    conn_disabled = db.get(ExternalConnection, "conn_ctdo_9332")
    assert conn_disabled is not None
    conn_disabled.enabled = False
    db.commit()
    lock = acquire_account_lock(db, "acc_zalo_9331", "existing_worker", ttl_seconds=60)
    assert lock is not None

    clock = FakeClock()
    enroll_managed_connection(
        db, "conn_ctdo_9331", now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:h1", boot_marker_fn=lambda: "winboot:b1",
    )
    ensure_managed_api_token(ctdozlite._home(17894))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9331", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:h1", boot_marker_fn=lambda: "winboot:b1",
    )

    # Zero tasks in DB! Run post_restore_quarantine.
    assert db.query(Task).count() == 0
    quarantined = post_restore_quarantine(db, enforce_stop_all=True)
    assert quarantined == 0
    assert is_stop_all_enabled(db) is True
    assert db.get(SystemFlag, POST_RESTORE_QUARANTINE_FLAG) is not None

    # Opt-in & managed enrollment are invalidated; disabled binding stays disabled; lock stays intact; 0 tasks.
    db.expire_all()
    conn_1 = db.get(ExternalConnection, "conn_ctdo_9331")
    conn_2 = db.get(ExternalConnection, "conn_ctdo_9332")
    assert conn_1 is not None and conn_2 is not None
    assert MANAGED_META_KEY not in json.loads(conn_1.meta_json)
    assert json.loads(conn_1.health_json)[HEALTH_SUPERVISOR_KEY]["reason"] == "RESTORE_QUARANTINE_INVALIDATED"
    assert conn_2.enabled is False
    lock_after = db.get(AccountLock, "acc_zalo_9331")
    assert lock_after is not None and lock_after.lock_owner == "existing_worker"
    assert db.query(Task).count() == 0

    # Legacy inbound polling under STOP_ALL still runs while supervisor stays blocked!
    polled: list[str] = []
    monkeypatch.setattr(settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite, "poll_messages", lambda c, **kw: polled.append(c.external_id) or {"ok": True, "messages": []})
    mgr = BackgroundWorkerManager()
    factory = sessionmaker(bind=db.get_bind())
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)
    assert polled == ["9331"]


def test_persisted_cooldown_across_restart_and_rebind_and_cold_boot_guardrails(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})
    _bind_via_api(admin, "9341", 17896, relay=False)

    clock = FakeClock()
    boot = {"id": "winboot:b1"}
    host = {"id": "winhost:h1"}
    enroll_managed_connection(
        db, "conn_ctdo_9341", now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    ensure_managed_api_token(ctdozlite._home(17896))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9341", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    factory = sessionmaker(bind=db.get_bind())

    # 1) Worker 1 launches and child exits -> enters 10s BACKOFF persisted in DB.
    spawned: list[FakeProcess] = []

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        p = FakeProcess(pid=5100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(p)
        return p

    sup1 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    sup1.reconcile_tick(factory)
    assert len(spawned) == 1
    spawned[0].returncode = 1
    res_bo = sup1.reconcile_tick(factory)
    assert res_bo["conn_ctdo_9341"]["state"] == "BACKOFF"
    assert res_bo["conn_ctdo_9341"]["cooldown_seconds"] == 10

    # 2) Worker 2 (fresh instance) starts 3s later -> honors persisted cooldown without launching!
    clock.advance(3)
    sup2 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    res_w2 = sup2.reconcile_tick(factory)
    assert res_w2["conn_ctdo_9341"]["state"] == "BACKOFF"
    assert res_w2["conn_ctdo_9341"]["cooldown_seconds"] == 7
    assert len(spawned) == 1

    # 3) Rebind port -> clears managed/reboot opt-in; re-enrolling within active cooldown preserves cooldown!
    _bind_via_api(admin, "9341", 17897, relay=False)
    conn = db.get(ExternalConnection, "conn_ctdo_9341")
    assert conn is not None
    assert MANAGED_META_KEY not in json.loads(conn.meta_json)
    enroll_managed_connection(
        db, "conn_ctdo_9341", now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    sup3 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    res_rebind = sup3.reconcile_tick(factory)
    assert res_rebind["conn_ctdo_9341"]["state"] == "BACKOFF"
    assert len(spawned) == 1

    # 4) Advance past cooldown & verify cold-boot guardrails:
    clock.advance(ATTEMPT_WINDOW_SECONDS + 10)
    ensure_managed_api_token(ctdozlite._home(17897))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9341", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    # Mark CONNECTED with recent validation on boot b1.
    def _reset_clean_connected_b1() -> None:
        db.expire_all()
        row = db.get(ExternalConnection, "conn_ctdo_9341")
        assert row is not None
        h_obj = json.loads(row.health_json)
        h_obj[HEALTH_SUPERVISOR_KEY].update(
            state="CONNECTED", reason="OK", last_validated_at=clock.get_wall(),
            last_clear_boot_id="winboot:b1", boot_id="winboot:b1",
            attempts_5m=0, attempt_epochs=[], next_launch_epoch=0,
        )
        row.health_json = json.dumps(h_obj)
        db.commit()

    def _make_cold_sup(**kw: Any) -> ZaloProcessSupervisor:
        return ZaloProcessSupervisor(
            popen_fn=fake_popen,
            mono_clock=clock.get_mono,
            wall_clock=clock.get_wall,
            port_probe_fn=lambda _p: False,
            instance_lock_probe_fn=lambda _h: False,
            **kw,
        )

    before_spawns = len(spawned)
    # Unknown boot marker -> blocked
    _reset_clean_connected_b1()
    r_unk = _make_cold_sup(boot_marker_fn=lambda: None, host_id_fn=lambda: "winhost:h1").reconcile_tick(factory)
    assert r_unk["conn_ctdo_9341"]["reason"] == "BOOT_MARKER_UNKNOWN"

    # Stale DB on another host -> blocked
    _reset_clean_connected_b1()
    r_host = _make_cold_sup(boot_marker_fn=lambda: "winboot:b2", host_id_fn=lambda: "winhost:OTHER").reconcile_tick(factory)
    assert r_host["conn_ctdo_9341"]["reason"] == "HOST_MISMATCH"

    # api_only mode -> no-op, zero spawns
    _reset_clean_connected_b1()
    monkeypatch.setattr(settings, "bridge_process_role", "api_only")
    assert _make_cold_sup(boot_marker_fn=lambda: "winboot:b2", host_id_fn=lambda: "winhost:h1").reconcile_tick(factory) == {}
    monkeypatch.setattr(settings, "bridge_process_role", "all")

    # STOP_ALL active -> blocked
    _reset_clean_connected_b1()
    set_stop_all(db, True, actor="test")
    r_stop = _make_cold_sup(boot_marker_fn=lambda: "winboot:b2", host_id_fn=lambda: "winhost:h1").reconcile_tick(factory)
    assert r_stop["conn_ctdo_9341"]["reason"] == "STOP_ALL_ACTIVE"
    set_stop_all(db, False, actor="test")

    # Missing api.key -> blocked
    _reset_clean_connected_b1()
    (ctdozlite._home(17897) / "api.key").unlink()
    r_key = _make_cold_sup(boot_marker_fn=lambda: "winboot:b2", host_id_fn=lambda: "winhost:h1").reconcile_tick(factory)
    assert r_key["conn_ctdo_9341"]["reason"] == "API_KEY_MISSING_OR_INVALID"
    ensure_managed_api_token(ctdozlite._home(17897))

    # Stale validation evidence (>24h old) -> blocked
    _reset_clean_connected_b1()
    clock.advance(90_000)
    r_stale = _make_cold_sup(boot_marker_fn=lambda: "winboot:b2", host_id_fn=lambda: "winhost:h1").reconcile_tick(factory)
    assert r_stale["conn_ctdo_9341"]["reason"] == "VALIDATION_STALE_OR_MISSING"

    assert len(spawned) == before_spawns


def test_per_nick_sanitized_alerts_isolation_stale_disabled_rebound_and_malformed(
    db_session, tmp_path, monkeypatch
):
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})

    _bind_via_api(admin, "9351", 17898, relay=False)
    _bind_via_api(admin, "9352", 17899, relay=False)
    now = 1_750_000_000

    # Nick A unplugged (OFFLINE), Nick B healthy (OK) -> alert ONLY for Nick A, zero spam on Nick B.
    meta_a = {"api_port": 17898}
    meta_b = {"api_port": 17899}
    health_a_off = {"local_poll": {"port": 17898, "state": "OFFLINE", "checked_at": now - 5, "retry_seconds": 8}}
    health_b_ok = {"local_poll": {"port": 17899, "state": "OK", "checked_at": now - 3, "retry_seconds": 0}}
    sup_a = _supervisor_status_view(health_a_off, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, now_epoch=now)
    sup_b = _supervisor_status_view(health_b_ok, meta_b, conn_id="c_b", account_id="acc_zalo_9352", uin="9352", enabled=True, now_epoch=now)
    alert_a = _zalo_alert_view(health_a_off, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    alert_b = _zalo_alert_view(health_b_ok, meta_b, conn_id="c_b", account_id="acc_zalo_9352", uin="9352", enabled=True, supervisor_view=sup_b, now_epoch=now)
    assert alert_a["show_alert"] is True
    assert alert_a["severity"] == "danger"
    assert alert_a["timestamp"] != ""
    assert alert_a["next_action"] != ""
    assert alert_b["show_alert"] is False

    # Nick A reconnects (OK) -> alert clears automatically (no lingering spam).
    health_a_ok = {"local_poll": {"port": 17898, "state": "OK", "checked_at": now - 1, "retry_seconds": 0}}
    alert_a_rec = _zalo_alert_view(health_a_ok, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    assert alert_a_rec["show_alert"] is False

    # Stale sample -> clear stale warning.
    health_stale = {"local_poll": {"port": 17898, "state": "OK", "checked_at": now - 1000, "retry_seconds": 0}}
    alert_stale = _zalo_alert_view(health_stale, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    assert alert_stale["show_alert"] is True
    assert "cũ" in alert_stale["cause"]

    # Rebound nick (health from old port 17890, current port 17898) -> ignored, no false alarm.
    health_old_port = {"local_poll": {"port": 17890, "state": "ERROR", "checked_at": now - 2, "retry_seconds": 4}}
    alert_rebound = _zalo_alert_view(health_old_port, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    assert alert_rebound["show_alert"] is False

    # Disabled nick -> no alert spam; restore-invalidated disabled nick -> clear reauthorization notice.
    alert_dis = _zalo_alert_view(health_a_off, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=False, supervisor_view=sup_a, now_epoch=now)
    assert alert_dis["show_alert"] is False
    health_q = {"supervisor": {"reason": "RESTORE_QUARANTINE_INVALIDATED", "checked_at": now - 10}}
    alert_q = _zalo_alert_view(health_q, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=False, supervisor_view=sup_a, now_epoch=now)
    assert alert_q["show_alert"] is True
    assert "Restore Quarantine" in alert_q["cause"]

    # Missing or malformed metadata/health -> handled safely without crashing.
    alert_bad_meta = _zalo_alert_view("not-a-dict", {"api_port": "bad"}, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    assert alert_bad_meta["show_alert"] is True
    assert "cổng cục bộ" in alert_bad_meta["cause"]
    alert_bad_health = _zalo_alert_view({"local_poll": {"port": 17898, "state": "OK", "checked_at": "bad"}}, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, supervisor_view=sup_a, now_epoch=now)
    assert alert_bad_health["show_alert"] is False

    # Finding #3 regression: restore-quarantine invalidation alert MUST surface on ENABLED rows even when local_poll is OK.
    health_q_enabled = {
        "local_poll": {"port": 17898, "state": "OK", "checked_at": now - 2, "retry_seconds": 0},
        "supervisor": {"managed": False, "state": "STOPPED", "reason": "RESTORE_QUARANTINE_INVALIDATED", "checked_at": now - 10},
    }
    sup_unenrolled = _supervisor_status_view(health_q_enabled, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351", enabled=True, now_epoch=now)
    assert sup_unenrolled["enrolled"] is False
    alert_q_enabled = _zalo_alert_view(
        health_q_enabled, meta_a, conn_id="c_a", account_id="acc_zalo_9351", uin="9351",
        enabled=True, supervisor_view=sup_unenrolled, now_epoch=now,
    )
    assert alert_q_enabled["show_alert"] is True
    assert "Restore Quarantine" in alert_q_enabled["cause"]


def test_finding1_pre_listen_reservation_cached_read_race_repeat_ticks_and_authorized_restart(
    db_session, tmp_path, monkeypatch
):
    """Regressions for Finding #1: pre-listen double-start, cached-read race, repeat ticks, lost handle, authorized restart."""
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})
    _bind_via_api(admin, "9361", 17900, relay=False)

    clock = FakeClock()
    boot = {"id": "winboot:b1"}
    host = {"id": "winhost:h1"}
    enroll_managed_connection(
        db, "conn_ctdo_9361", now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    ensure_managed_api_token(ctdozlite._home(17900))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9361", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: host["id"], boot_marker_fn=lambda: boot["id"],
    )
    factory = sessionmaker(bind=db.get_bind())
    # Seed clean CONNECTED state on boot b1.
    conn = db.get(ExternalConnection, "conn_ctdo_9361")
    assert conn is not None
    h = json.loads(conn.health_json)
    h[HEALTH_SUPERVISOR_KEY].update(
        state="CONNECTED", reason="OK", last_validated_at=clock.get_wall(),
        last_clear_boot_id="winboot:b1", boot_id="winboot:b1",
        attempts_5m=0, attempt_epochs=[], next_launch_epoch=0,
    )
    conn.health_json = json.dumps(h)
    db.commit()

    # Genuine cold boot b2: port and lock are NOT yet listening (pre-listen window).
    boot["id"] = "winboot:b2"
    clock.advance(20)
    spawned: list[FakeProcess] = []

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        p = FakeProcess(pid=6100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(p)
        return p

    # 1) Worker 1 launches on b2 and releases file lock before port listens.
    sup1 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    r1 = sup1.reconcile_tick(factory)
    assert len(spawned) == 1
    assert r1["conn_ctdo_9361"]["state"] == "STARTING"
    assert r1["conn_ctdo_9361"]["reason"] == "REBOOT_AUTO_STARTING"

    # 2) Worker 2 ticks REPEATEDLY (3 times, already hydrated) while port is STILL not listening!
    sup2 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    for _ in range(3):
        r2 = sup2.reconcile_tick(factory)
        assert r2["conn_ctdo_9361"]["state"] == "CONFLICT"
        assert r2["conn_ctdo_9361"]["reason"] == "SAME_BOOT_CHILD_RUNNING"
        assert len(spawned) == 1
        # Observer conflict MUST NOT overwrite Worker 1's DB evidence!
        db.expire_all()
        db_sup = json.loads(db.get(ExternalConnection, "conn_ctdo_9361").health_json)[HEALTH_SUPERVISOR_KEY]  # type: ignore[union-attr]
        assert db_sup["state"] == "STARTING"
        assert db_sup["reason"] == "REBOOT_AUTO_STARTING"

    # 3) Two managers racing with cached reads: Worker 3 enters _attempt_launch with stale is_cold_boot=True
    #    after Worker 1 already reserved b2 -> under lock re-read blocks launch and preserves Worker 1's DB record!
    sup3 = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        boot_marker_fn=lambda: boot["id"],
        host_id_fn=lambda: host["id"],
    )
    with factory() as tmp_db:
        from app.connectors.ctdozlite_supervisor import _ConnSupervisorState, extract_valid_enrollment

        binding = extract_valid_enrollment(tmp_db.get(ExternalConnection, "conn_ctdo_9361"))
        assert binding is not None
    stale_st = _ConnSupervisorState(binding=binding)
    r3 = sup3._attempt_launch(
        factory,
        stale_st,
        binding,
        clock.get_mono(),
        is_cold_boot=True,
        current_boot_id="winboot:b2",
        last_boot_id="winboot:b1",
        current_host_id="winhost:h1",
    )
    assert r3 is not None
    assert r3["state"] == "CONFLICT"
    assert r3["reason"] == "SAME_BOOT_CHILD_RUNNING"
    assert len(spawned) == 1
    db.expire_all()
    db_sup_after = json.loads(db.get(ExternalConnection, "conn_ctdo_9361").health_json)[HEALTH_SUPERVISOR_KEY]  # type: ignore[union-attr]
    assert db_sup_after["state"] == "STARTING"
    assert db_sup_after["reason"] == "REBOOT_AUTO_STARTING"

    # 4) Authorized worker restart after actual owner (sup1) observes child exit!
    spawned[0].returncode = 1
    r1_exit = sup1.reconcile_tick(factory)
    assert r1_exit["conn_ctdo_9361"]["state"] == "BACKOFF"
    assert r1_exit["conn_ctdo_9361"]["cooldown_seconds"] == 10

    # Already-hydrated sup2 re-syncs backoff from DB on repeat tick (does NOT bypass 10s cooldown).
    clock.advance(4)
    r2_bo = sup2.reconcile_tick(factory)
    assert r2_bo["conn_ctdo_9361"]["state"] == "BACKOFF"
    assert r2_bo["conn_ctdo_9361"]["cooldown_seconds"] == 6
    assert len(spawned) == 1

    # Once backoff elapses, authorized restarted worker (sup2) launches recovery cleanly!
    clock.advance(7)
    r2_rec = sup2.reconcile_tick(factory)
    assert r2_rec["conn_ctdo_9361"]["state"] == "STARTING"
    assert len(spawned) == 2


def test_finding2_and_finding4_stale_last_clear_blocked_and_toggle_preserves_budget(
    db_session, tmp_path, monkeypatch
):
    """Regressions for Finding #2 (degraded states after CONNECTED) & Finding #4 (toggle preserves 5m budget)."""
    db = db_session
    ensure_desk_sync_tables(db)
    _setup_local_fork(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "admin_api_token", "adm-tok-93")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    admin = TestClient(app, headers={"Authorization": "Bearer adm-tok-93"})
    _bind_via_api(admin, "9371", 17901, relay=False)

    clock = FakeClock()
    enroll_managed_connection(
        db, "conn_ctdo_9371", now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:h1", boot_marker_fn=lambda: "winboot:b1",
    )
    ensure_managed_api_token(ctdozlite._home(17901))
    set_reboot_recovery_opt_in(
        db, "conn_ctdo_9371", enabled=True, now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:h1", boot_marker_fn=lambda: "winboot:b1",
    )
    factory = sessionmaker(bind=db.get_bind())
    spawned: list[FakeProcess] = []

    def fake_popen(argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> FakeProcess:
        del kwargs
        p = FakeProcess(pid=7100 + len(spawned), argv=list(argv), cwd=cwd, env=dict(env))
        spawned.append(p)
        return p

    # Finding #2: Even with stale last_clear_boot_id="winboot:b1", prior ERROR/BACKOFF/STOPPED/HUNG MUST block on cold boot!
    for degraded_state, degraded_reason in (
        ("ERROR", "MANAGED_RUNTIME_ERROR"),
        ("ERROR", "API_AUTH_FAILED"),
        ("BACKOFF", "RESTART_BACKOFF"),
        ("STOPPED", "OWNER_DISABLED"),
        ("HUNG", "PROCESS_UNRESPONSIVE"),
    ):
        conn = db.get(ExternalConnection, "conn_ctdo_9371")
        assert conn is not None
        h = json.loads(conn.health_json)
        h[HEALTH_SUPERVISOR_KEY].update(
            state=degraded_state,
            reason=degraded_reason,
            last_validated_at=clock.get_wall(),
            last_clear_boot_id="winboot:b1",
            boot_id="winboot:b1",
            attempts_5m=0,
            attempt_epochs=[],
            next_launch_epoch=0,
        )
        conn.health_json = json.dumps(h)
        db.commit()

        sup = ZaloProcessSupervisor(
            popen_fn=fake_popen,
            mono_clock=clock.get_mono,
            wall_clock=clock.get_wall,
            port_probe_fn=lambda _p: False,
            instance_lock_probe_fn=lambda _h: False,
            boot_marker_fn=lambda: "winboot:b2",
            host_id_fn=lambda: "winhost:h1",
        )
        res = sup.reconcile_tick(factory)
        assert res["conn_ctdo_9371"]["state"] == "ERROR"
        assert res["conn_ctdo_9371"]["reason"] == "UNCLEAR_PRIOR_STATE"
        assert spawned == []

    # Finding #4: Disabling via /api/connections/{id}/toggle preserves 5m attempt_epochs and next_launch_epoch!
    real_now = int(__import__("time").time())
    conn = db.get(ExternalConnection, "conn_ctdo_9371")
    assert conn is not None
    h = json.loads(conn.health_json)
    h[HEALTH_SUPERVISOR_KEY].update(
        state="BACKOFF",
        reason="RESTART_BACKOFF",
        attempts_5m=3,
        attempt_epochs=[real_now - 20, real_now - 10, real_now - 5],
        next_launch_epoch=real_now + 25,
        cooldown_seconds=25,
        checked_at=real_now,
    )
    conn.health_json = json.dumps(h)
    db.commit()

    csrf = _get_csrf(admin)
    r_off = admin.post(
        "/api/connections/conn_ctdo_9371/toggle",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_off.is_redirect
    db.refresh(conn)
    assert not conn.enabled
    assert MANAGED_META_KEY not in json.loads(conn.meta_json)
    sup_after_toggle = json.loads(conn.health_json)[HEALTH_SUPERVISOR_KEY]
    assert sup_after_toggle["attempts_5m"] == 3
    assert len(sup_after_toggle["attempt_epochs"]) == 3
    assert sup_after_toggle["next_launch_epoch"] == real_now + 25
    assert sup_after_toggle["cooldown_seconds"] > 0

    # Re-enabling + re-enrolling STILL carries forward the 3 attempts and cooldown!
    r_on = admin.post(
        "/api/connections/conn_ctdo_9371/toggle",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_on.is_redirect
    enroll_managed_connection(
        db, "conn_ctdo_9371", now_epoch=real_now,
        host_id_fn=lambda: "winhost:h1", boot_marker_fn=lambda: "winboot:b1",
    )
    db.refresh(conn)
    sup_reenrolled = json.loads(conn.health_json)[HEALTH_SUPERVISOR_KEY]
    assert sup_reenrolled["attempts_5m"] == 3
    assert sup_reenrolled["next_launch_epoch"] == real_now + 25

