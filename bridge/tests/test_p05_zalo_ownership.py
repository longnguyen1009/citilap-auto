"""Isolated offline tests for P0.5A Zalo connector session ownership classification & enforcement."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import app
from app.config import settings
from app.connectors import ctdozlite
from app.connectors.ctdozlite_supervisor import (
    ZaloProcessSupervisor,
    enroll_managed_connection,
)
from app.connectors.zalo_ownership import (
    ZaloSessionOwnerKind,
    classify_all_enabled_zalo_sessions,
    classify_zalo_session_owner,
)
from app.core.desk_collab import create_desk_user
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import get_db


class _FakeClock:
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


class _FakeProc:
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


def _seed_account_by_id(
    db, acc_id: str, *, status: str = AccountStatus.ACTIVE.value, stop_flag: bool = False
) -> Account:
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Zalo Test {acc_id}",
            channel_type=ChannelType.ZALO.value,
            status=status,
            stop_flag=stop_flag,
            created_at=utcnow(),
        )
        db.add(acc)
        db.flush()
    else:
        acc.status = status
        acc.stop_flag = stop_flag
    return acc


def _seed_account(db, uin: str, *, status: str = AccountStatus.ACTIVE.value, stop_flag: bool = False) -> Account:
    return _seed_account_by_id(db, f"acc_zalo_{uin}", status=status, stop_flag=stop_flag)


def _seed_conn(
    db,
    *,
    conn_id: str,
    uin: str,
    account_id: str | None = None,
    meta: dict[str, Any] | str | None = None,
    enabled: bool = True,
    status: str = "CONNECTED",
    connector_type: str = "zalo_ctdozlite",
) -> ExternalConnection:
    acc_id = f"acc_zalo_{uin}" if account_id is None else account_id
    _seed_account_by_id(db, acc_id)
    raw_meta = meta if isinstance(meta, str) else json.dumps(meta if meta is not None else {})
    row = ExternalConnection(
        id=conn_id,
        connector_type=connector_type,
        label=f"Conn {conn_id}",
        account_id=acc_id,
        external_id=uin,
        perm_level="full",
        enabled=enabled,
        status=status,
        meta_json=raw_meta,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def _seed_conv(db, conn: ExternalConnection, thread_id: str = "222001") -> Conversation:
    conv = Conversation(
        id=f"conv_{conn.id}_{thread_id}",
        channel_type=ChannelType.ZALO.value,
        account_id=conn.account_id,
        external_thread_id=f"zalo:{conn.id}:{thread_id}",
        customer_name="Khach Thu P05",
        source_tag=f"src:zalo:{conn.id}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db.add(conv)
    db.flush()
    ctx = ConversationContext(
        conversation_id=conv.id,
        peer_kind="PERSON",
        thread_type="user",
        native_thread_id=thread_id,
        display_name="Khach Thu P05",
        provider="ctdozlite",
        updated_at=utcnow(),
    )
    db.add(ctx)
    db.flush()
    return conv


def _prepare_local_binary(tmp_path: Path, monkeypatch) -> Path:
    state_dir = tmp_path / "connectors"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "connectors_state_dir", str(state_dir))
    fake_bin = tmp_path / "citilap-desk.exe"
    fake_bin.write_bytes(b"MZ-synthetic-desk-binary")
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_bin,))
    return fake_bin


def _make_png_bytes() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )


@pytest.mark.parametrize("action, conflict_at", [("poll", 0), ("poll", 1), ("poll", 2), ("read", 0), ("read", 1)])
def test_receive_owner_conflict(db_session, monkeypatch, action, conflict_at):
    meta = {"api_port": 17893, "api_version": "0.2.0", "supports_v2_api": True, "offset": 3}
    conn = _seed_conn(db_session, conn_id="receive", uin="401001", meta=meta)
    conv = _seed_conv(db_session, conn)
    db_session.commit()
    calls = []

    def conflict():
        _seed_conn(db_session, conn_id="relay", uin="401001", meta={"relay_mode": True})
        db_session.commit()

    def handler(request):
        assert request.method == "GET"
        calls.append(request.url.path)
        if request.url.path == "/threads":
            return httpx.Response(200, json={"threads": []})
        assert request.url.path == "/status"
        if calls.count("/status") == conflict_at:
            conflict()
        return httpx.Response(200, json={"app": "ctdozlite", "uin": "401001", "logged_in": True, "version": "0.2.1"})

    monkeypatch.setattr(ctdozlite, "_client", lambda port: httpx.Client(
        base_url="http://127.0.0.1/", transport=httpx.MockTransport(handler),
    ))
    if not conflict_at:
        conflict()
    if action == "poll":
        with pytest.raises(ctdozlite.NativeError, match="CTDOZLITE_OWNER_"):
            ctdozlite.poll_messages(conn, history=True)
        assert json.loads(conn.meta_json) == meta
    else:
        assert ctdozlite.mark_read(db_session, conn, conv, msg_id="123") == {
            "ok": False, "error": "CTDOZLITE_READ_BLOCKED",
        }
    assert calls == [[], ["/status"], ["/status", "/threads", "/status"]][conflict_at]


def test_native_history_audit_scopes_owner_and_counts_without_writes(db_session, tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from app.core.models import Message, MessageContent
    from scripts.native_history_audit import audit

    monkeypatch.setattr(settings, "connectors_state_dir", str(tmp_path))
    folder = tmp_path / "ctdozlite" / "17890" / "accounts"
    folder.mkdir(parents=True)
    path = folder / "101001_history.db"
    with closing(sqlite3.connect(path)) as native:
        native.executescript("""
            CREATE TABLE storage_meta(key TEXT, value TEXT);
            INSERT INTO storage_meta VALUES ('owner_uin','101001');
            CREATE TABLE threads(thread_id TEXT, is_group INTEGER);
            INSERT INTO threads VALUES ('222001',0),('333',1);
            CREATE TABLE messages(thread_id TEXT,msg_id TEXT,sender_id TEXT,is_outgoing INTEGER);
            INSERT INTO messages VALUES ('222001','11','22',0),('333','12','33',0),('333','13','44',1);
        """)
    conn = _seed_conn(db_session, conn_id="audit", uin="101001", meta={
        "api_port": 17890, "managed_supervisor": {
            "enrolled": True, "generation": "gen", "connection_id": "audit",
            "account_id": "acc_zalo_101001", "uin": "101001", "port": 17890,
        },
    })
    other = _seed_conn(db_session, conn_id="other", uin="101002", meta={"api_port": 17891})
    for row, mid in [(conn, "11"), (other, "12")]:
        conv = _seed_conv(db_session, row)
        db_session.add(Message(id=mid, external_msg_id=mid, account_id=row.account_id,
                               channel_type=ChannelType.ZALO.value, conversation_id=conv.id))
        db_session.flush()
        db_session.add(MessageContent(message_id=mid, sender_id="99"))
    db_session.commit()
    before = path.read_bytes()
    counts = audit(db_session, 17890)
    assert counts["matched"] == counts["sender_conflict"] == 1
    assert counts["missing"] == counts["missing_group"] == 2
    assert counts["missing_in"] == counts["missing_out"] == 1
    assert audit(db_session, 17890) == counts
    assert path.read_bytes() == before and db_session.query(Message).count() == 2
    with pytest.raises(ValueError, match="managed owner"):
        audit(db_session, 17891)
    with closing(sqlite3.connect(path)) as native:
        native.execute("UPDATE storage_meta SET value='101002'")
        native.commit()
    with pytest.raises(ValueError, match="Wrong history owner"):
        audit(db_session, 17890)


def test_ownership_classification_matrix_and_stale_contradictory_cases(db_session):
    """Verify full read-only ownership matrix, ambiguity, malformed flags, stale objects, and contradictory metadata."""
    # 1) Valid supervised headless
    c_sup = _seed_conn(
        db_session,
        conn_id="conn_sup_101",
        uin="101001",
        meta={
            "api_port": 17890,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_101",
                "connection_id": "conn_sup_101",
                "account_id": "acc_zalo_101001",
                "uin": "101001",
                "port": 17890,
            },
        },
    )
    # 2) Valid legacy local
    c_leg = _seed_conn(
        db_session,
        conn_id="conn_leg_102",
        uin="102002",
        meta={"api_port": 17891},
    )
    # 3) Valid Desk relay
    c_rel = _seed_conn(
        db_session,
        conn_id="conn_rel_103",
        uin="103003",
        meta={"relay_mode": True, "api_port": 17892},
    )
    # 4) Local + relay split across two rows on same account & UIN
    c_split_local = _seed_conn(
        db_session,
        conn_id="conn_split_local_104",
        uin="104004",
        meta={"api_port": 17893},
    )
    c_split_relay = _seed_conn(
        db_session,
        conn_id="conn_split_relay_104",
        uin="104004",
        meta={"relay_mode": True},
    )
    # 5) Malformed relay_mode flag (string "true" / int / None)
    c_bad_relay = _seed_conn(
        db_session,
        conn_id="conn_bad_relay_105",
        uin="105005",
        meta={"api_port": 17894, "relay_mode": "true"},
    )
    # 6) Explicitly enrolled mismatched managed metadata (must be BLOCKED, NOT silently LEGACY_LOCAL)
    c_bad_managed = _seed_conn(
        db_session,
        conn_id="conn_bad_managed_106",
        uin="106006",
        meta={
            "api_port": 17895,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_bad",
                "connection_id": "conn_bad_managed_106",
                "account_id": "acc_zalo_106006",
                "uin": "106006",
                "port": 17899,  # mismatched port
            },
        },
    )
    # 7) Contradictory mixed relay_mode=True + managed_supervisor.enrolled=True on same row
    c_mixed = _seed_conn(
        db_session,
        conn_id="conn_mixed_107",
        uin="107007",
        meta={
            "relay_mode": True,
            "api_port": 17896,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_mix",
                "connection_id": "conn_mixed_107",
                "account_id": "acc_zalo_107007",
                "uin": "107007",
                "port": 17896,
            },
        },
    )
    # 7b) Relay with non-bool managed_supervisor.enrolled (string / int) -> BLOCKED(MANAGED_METADATA_INVALID)
    c_rel_bad_str = _seed_conn(
        db_session,
        conn_id="conn_rel_bad_str_111",
        uin="111011",
        meta={"relay_mode": True, "managed_supervisor": {"enrolled": "true"}},
    )
    c_rel_bad_int = _seed_conn(
        db_session,
        conn_id="conn_rel_bad_int_112",
        uin="112012",
        meta={"relay_mode": True, "managed_supervisor": {"enrolled": 1}},
    )
    # 7c) Relay with explicit valid managed_supervisor.enrolled=False -> preserved as DESK_RELAY
    c_rel_enrolled_false = _seed_conn(
        db_session,
        conn_id="conn_rel_enr_false_113",
        uin="113013",
        meta={"relay_mode": True, "managed_supervisor": {"enrolled": False}},
    )
    # 8) Malformed whitespace self IDs (must NOT be trimmed into valid binding)
    _seed_account(db_session, "108008")
    c_ws_uin = _seed_conn(
        db_session,
        conn_id="conn_ws_uin_108",
        uin=" 108008 ",
        account_id="acc_zalo_108008",
        meta={"api_port": 17897},
    )
    _seed_account(db_session, "109009")
    c_ws_acc = _seed_conn(
        db_session,
        conn_id="conn_ws_acc_109",
        uin="109009",
        account_id=" acc_zalo_109009 ",
        meta={"api_port": 17898},
    )
    # 9) Same UIN conflict across two enabled rows with different account_ids
    _seed_account(db_session, "110010")
    c_uin_a = _seed_conn(
        db_session,
        conn_id="conn_uin_a_110",
        uin="110010",
        account_id="acc_zalo_110010",
        meta={"api_port": 17900},
    )
    c_uin_b = _seed_conn(
        db_session,
        conn_id="conn_uin_b_110",
        uin="110010",
        account_id="acc_zalo_other",
        meta={"api_port": 17901},
    )
    db_session.commit()

    matrix = classify_all_enabled_zalo_sessions(db_session)

    sup = matrix[c_sup.id]
    assert sup.owner_kind == ZaloSessionOwnerKind.SUPERVISED_HEADLESS
    assert sup.allows_managed_supervisor is True
    assert sup.allows_direct_http is True
    assert sup.allows_relay_lease is False
    assert sup.command_path == "DIRECT_HTTP"
    assert sup.receive_path == "BRIDGE_MANAGED_HEADLESS_POLL"
    assert sup.port == 17890 and sup.binding is not None

    leg = matrix[c_leg.id]
    assert leg.owner_kind == ZaloSessionOwnerKind.LEGACY_LOCAL
    assert leg.allows_managed_supervisor is False
    assert leg.allows_direct_http is True
    assert leg.allows_relay_lease is False
    assert leg.command_path == "DIRECT_HTTP"
    assert leg.receive_path == "BRIDGE_LOCAL_POLL"
    assert leg.port == 17891

    rel = matrix[c_rel.id]
    assert rel.owner_kind == ZaloSessionOwnerKind.DESK_RELAY
    assert rel.allows_managed_supervisor is False
    assert rel.allows_direct_http is False
    assert rel.allows_relay_lease is True
    assert rel.command_path == "DESK_RELAY_LEASE"
    assert rel.receive_path == "DESK_RELAY_PUSH"

    for cid in (c_split_local.id, c_split_relay.id):
        item = matrix[cid]
        assert item.owner_kind == ZaloSessionOwnerKind.BLOCKED
        assert item.reason == "AMBIGUOUS_LOCAL_RELAY_SPLIT"
        assert not item.allows_managed_supervisor
        assert not item.allows_direct_http
        assert not item.allows_relay_lease

    bad_rel = matrix[c_bad_relay.id]
    assert bad_rel.owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert bad_rel.reason == "MALFORMED_RELAY_MODE"
    assert not bad_rel.allows_direct_http and not bad_rel.allows_managed_supervisor

    bad_mgr = matrix[c_bad_managed.id]
    assert bad_mgr.owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert bad_mgr.reason == "MANAGED_BINDING_MISMATCH"
    assert not bad_mgr.allows_direct_http and not bad_mgr.allows_managed_supervisor

    mixed = matrix[c_mixed.id]
    assert mixed.owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert mixed.reason == "CONFLICTING_RELAY_AND_MANAGED"
    assert not mixed.allows_direct_http and not mixed.allows_managed_supervisor and not mixed.allows_relay_lease

    for cid in (c_rel_bad_str.id, c_rel_bad_int.id):
        bad_enr = matrix[cid]
        assert bad_enr.owner_kind == ZaloSessionOwnerKind.BLOCKED
        assert bad_enr.reason == "MANAGED_METADATA_INVALID"
        assert not bad_enr.allows_direct_http and not bad_enr.allows_managed_supervisor and not bad_enr.allows_relay_lease

    rel_false = matrix[c_rel_enrolled_false.id]
    assert rel_false.owner_kind == ZaloSessionOwnerKind.DESK_RELAY
    assert rel_false.allows_relay_lease is True
    assert not rel_false.allows_direct_http and not rel_false.allows_managed_supervisor

    assert matrix[c_ws_uin.id].owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert matrix[c_ws_uin.id].reason == "INVALID_UIN"
    assert matrix[c_ws_acc.id].owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert matrix[c_ws_acc.id].reason == "ACCOUNT_UIN_MISMATCH"

    assert matrix[c_uin_a.id].owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert matrix[c_uin_a.id].reason == "AMBIGUOUS_UIN_BINDING"
    assert c_uin_b.id in matrix[c_uin_a.id].conflicting_connection_ids

    # Stale detached local ExternalConnection object after DB transitions to relay or disabled
    stale_local = ExternalConnection(
        id=c_leg.id,
        connector_type="zalo_ctdozlite",
        label="Stale",
        account_id=c_leg.account_id,
        external_id=c_leg.external_id,
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"api_port": 17891}),
    )
    c_leg.meta_json = json.dumps({"relay_mode": True, "api_port": 17891})
    db_session.commit()
    res_after_relay = classify_zalo_session_owner(db_session, stale_local)
    assert res_after_relay.owner_kind == ZaloSessionOwnerKind.DESK_RELAY
    assert res_after_relay.allows_direct_http is False

    c_leg.enabled = False
    db_session.commit()
    res_after_disable = classify_zalo_session_owner(db_session, stale_local)
    assert res_after_disable.owner_kind == ZaloSessionOwnerKind.BLOCKED
    assert res_after_disable.reason == "CONNECTION_DISABLED"
    assert res_after_disable.allows_direct_http is False

    # Preserve unsaved pending ORM edits on an unrelated account when autoflush=False
    c_sup.enabled = False
    c_sup.label = "Unsaved Pending Edit"
    with db_session.no_autoflush:
        rel_check = classify_zalo_session_owner(db_session, c_rel)
        all_check = classify_all_enabled_zalo_sessions(db_session)
    assert rel_check.owner_kind == ZaloSessionOwnerKind.DESK_RELAY
    assert c_rel.id in all_check
    assert c_sup.enabled is False
    assert c_sup.label == "Unsaved Pending Edit"
    db_session.rollback()


@pytest.mark.parametrize("scenario", ["relay", "shutdown", "stale_launch", "unconfirmed"])
def test_supervisor_gui_absent_managed_tick_transition_conflict_no_duplicate_no_foreign_kill(
    db_session, tmp_path, monkeypatch, scenario
):
    """GUI-absent managed tick spawns once, stops ONLY its own child on relay conflict, and never kills foreign PIDs."""
    _prepare_local_binary(tmp_path, monkeypatch)
    sf = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    clock = _FakeClock()

    # Seed managed connection (UIN 201001) + separate foreign/legacy local connection (UIN 202002)
    c_managed = _seed_conn(db_session, conn_id="conn_mgr_201", uin="201001", meta={"api_port": 17890})
    _seed_conn(db_session, conn_id="conn_leg_202", uin="202002", meta={"api_port": 17891})
    db_session.commit()

    enroll_managed_connection(
        db_session,
        c_managed.id,
        now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:p05test",
        boot_marker_fn=lambda: "winboot:p05boot1",
    )

    spawned: list[_FakeProc] = []
    foreign_proc = _FakeProc(pid=99999, argv=["foreign-gui.exe"], cwd=tmp_path, env={})

    def fake_popen(argv, *, cwd, env, stdin, stdout, stderr):
        del stdin, stdout, stderr
        proc = _FakeProc(pid=5000 + len(spawned) + 1, argv=list(argv), cwd=Path(cwd), env=dict(env))
        spawned.append(proc)
        return proc

    def fake_status(port: int, _token: str):
        if port == 17890:
            return (
                200,
                {
                    "app": "ctdozlite",
                    "uin": "201001",
                    "logged_in": True,
                    "managed_mode": True,
                    "managed_state": "CONNECTED",
                    "listener_active": True,
                    "version": "0.2.1",
                },
                None,
            )
        return 0, None, "CONNECT_ERROR"

    sup = ZaloProcessSupervisor(
        popen_fn=fake_popen,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        status_probe_fn=fake_status,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        launch_lock_acquire_fn=lambda _h: object(),
        launch_lock_release_fn=lambda _f: None,
        boot_marker_fn=lambda: "winboot:p05boot1",
        host_id_fn=lambda: "winhost:p05test",
    )

    # Tick 1 (GUI absent): spawns exactly 1 headless child for conn_mgr_201, ignores legacy conn_leg_202.
    r1 = sup.reconcile_tick(sf)
    assert list(r1.keys()) == [c_managed.id]
    assert r1[c_managed.id]["state"] == "STARTING"
    assert len(spawned) == 1
    assert "--api-only" in spawned[0].argv
    assert "--gui" not in spawned[0].argv

    # Tick 2: transitions to CONNECTED, no duplicate process spawned.
    clock.advance(5)
    r2 = sup.reconcile_tick(sf)
    assert r2[c_managed.id]["state"] == "CONNECTED"
    assert len(spawned) == 1

    if scenario != "relay":
        child = sup.get_owned_child(c_managed.id)
        assert child is not None
        if scenario == "stale_launch":
            child.launch_id = "not-current"
        elif scenario == "unconfirmed":
            monkeypatch.setattr(spawned[0], "poll", lambda: None)
        sup.stop_all_owned(sf)
        assert spawned[0].terminated and not foreign_proc.terminated
        clock.advance(5)
        resumed = sup.reconcile_tick(sf)[c_managed.id]
        if scenario == "shutdown":
            assert resumed["state"] == "STARTING" and len(spawned) == 2
            assert sup.reconcile_tick(sf)[c_managed.id]["state"] == "CONNECTED"
            assert len(spawned) == 2
        else:
            assert resumed["reason"] == "SAME_BOOT_CHILD_RUNNING" and len(spawned) == 1
        return

    # Introduce conflicting enabled relay row on same account/UIN (local+relay split).
    with sf() as s2:
        _seed_conn(
            s2,
            conn_id="conn_rel_conflict_201",
            uin="201001",
            account_id="acc_zalo_201001",
            meta={"relay_mode": True},
        )
        s2.commit()

    # Tick 3: supervisor detects conflict, stops ONLY its own child, does NOT respawn, does NOT touch foreign_proc.
    clock.advance(5)
    r3 = sup.reconcile_tick(sf)
    assert r3 == {}
    assert spawned[0].terminated is True
    assert foreign_proc.terminated is False
    assert sup.get_owned_child(c_managed.id) is None

    # Tick 4: still conflicting -> no duplicate spawn.
    clock.advance(5)
    r4 = sup.reconcile_tick(sf)
    assert r4 == {}
    assert len(spawned) == 1


def test_supervisor_post_spawn_fence_and_foreign_port_no_kill(db_session, tmp_path, monkeypatch):
    """Post-spawn fence terminates only its just-spawned child on mid-spawn relay conflict; foreign busy port never killed."""
    _prepare_local_binary(tmp_path, monkeypatch)
    sf = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    clock = _FakeClock()

    c_fence = _seed_conn(db_session, conn_id="conn_fence_301", uin="301001", meta={"api_port": 17892})
    db_session.commit()
    enroll_managed_connection(
        db_session,
        c_fence.id,
        now_epoch=clock.get_wall(),
        host_id_fn=lambda: "winhost:p05test",
        boot_marker_fn=lambda: "winboot:p05boot1",
    )

    # First verify foreign busy port causes CONFLICT without spawning or killing anything.
    spawned_busy: list[_FakeProc] = []
    sup_busy = ZaloProcessSupervisor(
        popen_fn=lambda *a, **kw: spawned_busy.append(_FakeProc(pid=6001, argv=[], cwd=tmp_path, env={})) or spawned_busy[-1],
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: True,
        instance_lock_probe_fn=lambda _h: False,
        launch_lock_acquire_fn=lambda _h: object(),
        launch_lock_release_fn=lambda _f: None,
        boot_marker_fn=lambda: "winboot:p05boot1",
        host_id_fn=lambda: "winhost:p05test",
    )
    res_busy = sup_busy.reconcile_tick(sf)
    assert res_busy[c_fence.id]["state"] == "CONFLICT"
    assert res_busy[c_fence.id]["reason"] == "PORT_OR_HOME_IN_USE"
    assert spawned_busy == []

    # Now test post-spawn fence: flip to conflicting relay DURING popen_fn!
    spawned_fence: list[_FakeProc] = []

    def popen_with_concurrent_relay_conflict(argv, *, cwd, env, stdin, stdout, stderr):
        del stdin, stdout, stderr
        proc = _FakeProc(pid=6101, argv=list(argv), cwd=Path(cwd), env=dict(env))
        spawned_fence.append(proc)
        with sf() as s2:
            _seed_conn(
                s2,
                conn_id="conn_fence_relay_301",
                uin="301001",
                account_id="acc_zalo_301001",
                meta={"relay_mode": True},
            )
            s2.commit()
        return proc

    sup_fence = ZaloProcessSupervisor(
        popen_fn=popen_with_concurrent_relay_conflict,
        mono_clock=clock.get_mono,
        wall_clock=clock.get_wall,
        port_probe_fn=lambda _p: False,
        instance_lock_probe_fn=lambda _h: False,
        launch_lock_acquire_fn=lambda _h: object(),
        launch_lock_release_fn=lambda _f: None,
        boot_marker_fn=lambda: "winboot:p05boot1",
        host_id_fn=lambda: "winhost:p05test",
    )
    res_fence = sup_fence.reconcile_tick(sf)
    assert res_fence == {}
    assert len(spawned_fence) == 1
    assert spawned_fence[0].terminated is True
    assert sup_fence.get_owned_child(c_fence.id) is None


def test_direct_dispatch_text_and_file_ownership_guards_mode_flip_and_uncertain(
    db_session, tmp_path, monkeypatch
):
    """Direct dispatch_text/dispatch_file enforce preflight + post-identity ownership, allow legacy valid send, and preserve UNCERTAIN."""
    media_dir = tmp_path / "media_cache"
    spec_dir = tmp_path / "spec_cards"
    media_dir.mkdir(parents=True, exist_ok=True)
    spec_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "media_cache_dir", str(media_dir))
    monkeypatch.setattr(settings, "spec_cards_dir", str(spec_dir))
    monkeypatch.setattr(settings, "connectors_state_dir", str(tmp_path / "connectors"))
    monkeypatch.setattr(settings, "offline_test_mode", False)

    img = media_dir / "quote.png"
    img.write_bytes(_make_png_bytes())

    conn = _seed_conn(
        db_session,
        conn_id="conn_leg_401",
        uin="401001",
        meta={"api_port": 17893, "api_version": "0.2.1", "supports_v2_api": True},
    )
    conv = _seed_conv(db_session, conn, "888001")
    db_session.commit()

    http_calls: list[tuple[str, str]] = []
    state: dict[str, Any] = {
        "on_status": None,
        "send_mode": "ok",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        http_calls.append((request.method, path))
        if path == "status":
            cb = state["on_status"]
            if callable(cb):
                cb()
            return httpx.Response(
                200,
                json={"app": "ctdozlite", "uin": "401001", "logged_in": True, "version": "0.2.1"},
            )
        if path in ("messages/send", "messages/send-file"):
            if state["send_mode"] == "timeout":
                raise httpx.ReadTimeout("simulated post-send timeout")
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "to_id": "888001",
                    "response": {"error_code": 0, "data": {"msgId": "900001"}},
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    monkeypatch.setattr(
        ctdozlite,
        "_client",
        lambda port: httpx.Client(
            base_url=f"http://127.0.0.1:{port}/api/v1/",
            transport=httpx.MockTransport(handler),
        ),
    )

    # 1) Legacy single local binding: valid text & file sends succeed (1 POST each).
    r_txt = ctdozlite.dispatch_text(db_session, conn, conv, "Xin chao legacy")
    assert r_txt == {"ok": True, "message_id": "900001"}
    r_file = ctdozlite.dispatch_file(db_session, conn, conv, img, caption="Anh bao gia")
    assert r_file == {"ok": True, "message_id": "900001"}
    assert [p for _m, p in http_calls].count("messages/send") == 1
    assert [p for _m, p in http_calls].count("messages/send-file") == 1

    # 2) Ambiguous UNCERTAIN result on post-send timeout: single attempt, no automatic retry.
    http_calls.clear()
    state["send_mode"] = "timeout"
    r_unc = ctdozlite.dispatch_text(db_session, conn, conv, "Tin cho bien nhan")
    assert r_unc == {"ok": False, "uncertain": True, "error": "CTDOZLITE_UNCONFIRMED"}
    assert [p for _m, p in http_calls].count("messages/send") == 1
    state["send_mode"] = "ok"

    # 3) Mode flip to Desk relay DURING _identity probe blocks both text and file before POST!
    http_calls.clear()

    def flip_to_relay_during_status() -> None:
        conn.meta_json = json.dumps({"relay_mode": True, "api_port": 17893, "api_version": "0.2.1", "supports_v2_api": True})
        db_session.commit()

    state["on_status"] = flip_to_relay_during_status
    r_flip_txt = ctdozlite.dispatch_text(db_session, conn, conv, "Bi chan sau status")
    assert r_flip_txt == {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    assert [p for _m, p in http_calls] == ["status"]

    # Reset to local, then test mode flip during _identity for dispatch_file too.
    conn.meta_json = json.dumps({"api_port": 17893, "api_version": "0.2.1", "supports_v2_api": True})
    db_session.commit()
    http_calls.clear()
    r_flip_file = ctdozlite.dispatch_file(db_session, conn, conv, img)
    assert r_flip_file == {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    assert [p for _m, p in http_calls] == ["status"]

    # 4) Preflight block when already in relay mode (0 HTTP calls).
    state["on_status"] = None
    http_calls.clear()
    assert ctdozlite.dispatch_text(db_session, conn, conv, "Khong gui qua HTTP") == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert ctdozlite.dispatch_file(db_session, conn, conv, img) == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert http_calls == []

    # 5) Changed account_id during _identity probe blocks send before POST.
    conn.meta_json = json.dumps({"api_port": 17893, "api_version": "0.2.1", "supports_v2_api": True})
    db_session.commit()
    _seed_account(db_session, "499999")
    db_session.commit()

    def change_account_during_status() -> None:
        conn.account_id = "acc_zalo_499999"
        db_session.commit()

    state["on_status"] = change_account_during_status
    http_calls.clear()
    assert ctdozlite.dispatch_text(db_session, conn, conv, "Doi account giua chung") == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert [p for _m, p in http_calls] == ["status"]

    # 6) Changed supervisor generation during _identity probe blocks direct send before POST.
    conn.account_id = "acc_zalo_401001"
    conn.meta_json = json.dumps({
        "api_port": 17893,
        "api_version": "0.2.1",
        "supports_v2_api": True,
        "managed_supervisor": {
            "enrolled": True,
            "generation": "gen_v1",
            "connection_id": conn.id,
            "account_id": "acc_zalo_401001",
            "uin": "401001",
            "port": 17893,
        },
    })
    db_session.commit()

    def bump_supervisor_generation_during_status() -> None:
        conn.meta_json = json.dumps({
            "api_port": 17893,
            "api_version": "0.2.1",
            "supports_v2_api": True,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_v2",
                "connection_id": conn.id,
                "account_id": "acc_zalo_401001",
                "uin": "401001",
                "port": 17893,
            },
        })
        db_session.commit()

    state["on_status"] = bump_supervisor_generation_during_status
    http_calls.clear()
    assert ctdozlite.dispatch_text(db_session, conn, conv, "Doi generation giua chung") == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert [p for _m, p in http_calls] == ["status"]

    # 7) Ambiguous local+relay split blocks preflight with 0 HTTP calls.
    conn.meta_json = json.dumps({"api_port": 17893, "api_version": "0.2.1", "supports_v2_api": True})
    state["on_status"] = None
    _seed_conn(
        db_session,
        conn_id="conn_rel_split_401",
        uin="401001",
        account_id="acc_zalo_401001",
        meta={"relay_mode": True},
    )
    db_session.commit()
    http_calls.clear()
    assert ctdozlite.dispatch_text(db_session, conn, conv, "Ambiguous split") == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert ctdozlite.dispatch_file(db_session, conn, conv, img) == {
        "ok": False,
        "error": "CTDOZLITE_SEND_BLOCKED",
    }
    assert http_calls == []


def test_desk_relay_lease_blocks_contradictory_managed_and_relay_and_preserves_guards(db_session, monkeypatch):
    """routes_desk outbound-lease refuses mixed managed+relay flags while preserving valid relay, STOP_ALL, and AccountLock."""
    ensure_desk_sync_tables(db_session.get_bind())
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    _user, _session, token = create_desk_user(
        db_session,
        username="p05_relay_admin",
        display_name="Admin P05",
        role="ADMIN",
    )
    db_session.commit()

    uin = "505001"
    conn = _seed_conn(
        db_session,
        conn_id="conn_rel_505",
        uin=uin,
        meta={
            "relay_mode": True,
            "api_port": 17894,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_505",
                "connection_id": "conn_rel_505",
                "account_id": f"acc_zalo_{uin}",
                "uin": uin,
                "port": 17894,
            },
        },
    )
    conv = _seed_conv(db_session, conn, "505999")
    task = Task(
        id="task_p05_relay_1",
        type=TaskType.MESSENGER_SEND.value,
        account_id=conn.account_id,
        conversation_id=conv.id,
        idempotency_key="idem_p05_relay_1",
        status=TaskStatus.PENDING.value,
        origin=TaskOrigin.HUMAN.value,
        payload_json=json.dumps({"text": "Test relay lease", "external_thread_id": conv.external_thread_id}),
        created_at=utcnow(),
    )
    db_session.add(task)
    db_session.commit()

    with closing(TestClient(app)) as client:
        headers = {"Authorization": f"Bearer {token}"}

        # 1) Mixed managed_supervisor.enrolled=True + relay_mode=True -> refused by classifier!
        r_mixed = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers=headers,
            json={"uin": uin, "lease_seconds": 60},
        )
        assert r_mixed.status_code == 200
        assert r_mixed.json()["leased"] is None
        assert r_mixed.json()["reason"] == "CONFLICTING_RELAY_AND_MANAGED"

        # 2) Clean DESK_RELAY with STOP_ALL enabled -> still blocked by STOP_ALL!
        conn.meta_json = json.dumps({"relay_mode": True})
        db_session.commit()
        set_stop_all(db_session, enabled=True, actor="test")
        r_stop = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers=headers,
            json={"uin": uin, "lease_seconds": 60},
        )
        assert r_stop.status_code == 200
        assert r_stop.json()["leased"] is None
        assert r_stop.json()["reason"] == "STOP_ALL"
        set_stop_all(db_session, enabled=False, actor="test")

        # 3) Clean DESK_RELAY with STOP_ALL off -> leases cleanly under AccountLock generation.
        r_ok = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers=headers,
            json={"uin": uin, "lease_seconds": 60},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["leased"] is not None
        assert body["leased"]["task_id"] == task.id
        lock = db_session.get(AccountLock, conn.account_id)
        assert lock is not None and lock.lock_generation == body["leased"]["account_lock_generation"]
