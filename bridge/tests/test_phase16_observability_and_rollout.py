"""Phase 16 · Offline Observability & Rollout (`2 -> 5 -> 10 -> 20` nicks + per-nick rollback) tests."""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    DeskDraftLearningCandidate,
    create_desk_user,
)
from app.core.desk_sync import DeskSyncEvent, ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    OutboundDispatch,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
)
from app.core.observability_rollout import (
    RolloutGateError,
    _default_system_probe,
    build_observability_snapshot,
    change_rollout_stage,
    record_soak_log,
    restore_connection,
    rollback_connection,
)
from app.core.realtime_bus import reset_sse_metrics
from app.core.worker import worker_manager
from app.db import get_db


@pytest.fixture(autouse=True)
def _clean_runtime_state():
    worker_manager.reset_channel_health()
    reset_sse_metrics()
    yield
    worker_manager.reset_channel_health()
    reset_sse_metrics()


def _seed_zalo_pair(db: Session, now: datetime) -> dict[str, str]:
    ensure_desk_sync_tables(db)
    acc_a = Account(
        id="acc_zalo_a",
        name="Zalo Shop 01",
        channel_type=ChannelType.ZALO.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
    )
    acc_b = Account(
        id="acc_zalo_b",
        name="Zalo Shop 02",
        channel_type=ChannelType.ZALO.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
    )
    conn_a = ExternalConnection(
        id="conn_zalo_a",
        connector_type="zalo_ctdozlite",
        label="Zalo Shop 01",
        external_id="100001",
        account_id="acc_zalo_a",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="SECRET_ENC_TOKEN_SHOULD_NEVER_LEAK_A",
        meta_json=json.dumps(
            {
                "api_port": 17890,
                "managed_supervisor": {"enabled": True, "connection_id": "conn_zalo_a", "account_id": "acc_zalo_a"},
            }
        ),
        health_json=json.dumps(
            {
                "local_poll": {
                    "state": "OK",
                    "port": 17890,
                    "checked_at": int(now.timestamp()) - 10,
                    "duration_ms": 120,
                    "retry_seconds": 0,
                },
                "supervisor": {
                    "state": "CONNECTED",
                    "checked_at": int(now.timestamp()) - 8,
                    "last_validated_at": int(now.timestamp()) - 120,
                },
            }
        ),
        last_synced_at=now - timedelta(seconds=10),
    )
    conn_b = ExternalConnection(
        id="conn_zalo_b",
        connector_type="zalo_ctdozlite",
        label="Zalo Shop 02",
        external_id="100002",
        account_id="acc_zalo_b",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="SECRET_ENC_TOKEN_SHOULD_NEVER_LEAK_B",
        meta_json=json.dumps({"api_port": 17891}),
        health_json=json.dumps(
            {
                "local_poll": {
                    "state": "OK",
                    "port": 17891,
                    "checked_at": int(now.timestamp()) - 12,
                    "duration_ms": 180,
                    "retry_seconds": 0,
                },
                "supervisor": {
                    "state": "CONNECTED",
                    "checked_at": int(now.timestamp()) - 12,
                    "last_validated_at": int(now.timestamp()) - 22 * 3600,  # approaching 24h -> qr_expiry_warning
                },
            }
        ),
        last_synced_at=now - timedelta(seconds=12),
    )
    db.add_all([acc_a, acc_b, conn_a, conn_b])
    db.commit()
    return {
        "acc_a": acc_a.id,
        "acc_b": acc_b.id,
        "conn_a": conn_a.id,
        "conn_b": conn_b.id,
    }


def _admin_client(db_session: Session, monkeypatch: pytest.MonkeyPatch, token: str = "p16-admin-secret") -> tuple[TestClient, str]:
    monkeypatch.setattr(settings, "admin_api_token", token)
    app.dependency_overrides[get_db] = lambda: db_session
    csrf = issue_csrf_token(token)
    client = TestClient(
        app,
        headers={"X-Admin-Token": token},
        cookies={CSRF_COOKIE_NAME: csrf},
    )
    return client, csrf


def test_observability_snapshot_metrics_qr_sales_and_no_secret_leak(db_session: Session) -> None:
    now = datetime(2026, 12, 24, 15, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)

    # Add a third connection with NEEDS_QR and a fourth with WRONG_UIN (disabled so stage cap check is isolated)
    db_session.add_all([
        ExternalConnection(
            id="conn_zalo_qr",
            connector_type="zalo_ctdozlite",
            label="Zalo Needs QR",
            external_id="100003",
            account_id=ids["acc_a"],
            enabled=False,
            status="NEEDS_AUTH",
            health_json=json.dumps({"supervisor": {"state": "NEEDS_QR", "checked_at": int(now.timestamp()) - 5}}),
        ),
        ExternalConnection(
            id="conn_zalo_wrong",
            connector_type="zalo_ctdozlite",
            label="Zalo Wrong UIN",
            external_id="100004",
            account_id=ids["acc_b"],
            enabled=False,
            status="ERROR",
            health_json=json.dumps({"local_poll": {"state": "WRONG_UIN", "checked_at": int(now.timestamp()) - 5}}),
        ),
    ])

    # Create conversations, messages, sync events for commit-to-display latency, outbound receipts, and per-Sale KPIs
    sale_a, _, _ = create_desk_user(
        db_session,
        username="sale_a",
        display_name="Sale An",
        role="SALE",
        allowed_account_ids=[ids["acc_a"]],
        explicit_account_scope=True,
    )
    sale_b, _, _ = create_desk_user(
        db_session,
        username="sale_b",
        display_name="Sale Bình",
        role="SALE",
        allowed_account_ids=[ids["acc_b"]],
        explicit_account_scope=True,
    )

    conv_a1 = Conversation(
        id="conv_a1",
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_a"],
        external_thread_id=f"zalo:{ids['conn_a']}:peer_1",
        customer_name="Khách 0912345678",
        handoff_state=HandoffState.WAITING_HUMAN.value,
        created_at=now - timedelta(hours=2),
    )
    conv_a2 = Conversation(
        id="conv_a2",
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_a"],
        external_thread_id=f"zalo:{ids['conn_a']}:peer_2",
        customer_name="Khách A2",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="WON",
        created_at=now - timedelta(hours=4),
    )
    conv_b1 = Conversation(
        id="conv_b1",
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_b"],
        external_thread_id=f"zalo:{ids['conn_b']}:peer_3",
        customer_name="Khách B1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="LOST",
        created_at=now - timedelta(hours=3),
    )
    db_session.add_all([conv_a1, conv_a2, conv_b1])
    db_session.flush()

    # Provider message-to-event timestamp deltas: 150ms, 350ms, 900ms.
    for idx, delta_ms in enumerate((150, 350, 900), start=1):
        msg_ts = now - timedelta(minutes=10 - idx)
        ev_ts = msg_ts + timedelta(milliseconds=delta_ms)
        msg_id = f"msg_lat_{idx}"
        db_session.add(
            Message(
                id=msg_id,
                conversation_id=conv_a1.id,
                channel_type=ChannelType.ZALO.value,
                account_id=ids["acc_a"],
                external_msg_id=f"ext_{idx}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tư vấn laptop 0987654321",
                created_at=msg_ts,
            )
        )
        db_session.add(
            DeskSyncEvent(
                event_type="message.created",
                conversation_id=conv_a1.id,
                account_id=ids["acc_a"],
                entity_id=msg_id,
                source="zalo_poll",
                payload_json="{}",
                created_at=ev_ts,
            )
        )

    # Delivery receipts: 2 sent with receipt, 1 failed -> 2/3 = 0.6667
    for idx, (d_status, ext_id) in enumerate([("sent", "z_rcpt_1"), ("sent", "z_rcpt_2"), ("failed", None)], start=1):
        t = Task(
            id=f"t_disp_{idx}",
            account_id=ids["acc_a"],
            conversation_id=conv_a1.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key=f"idem_disp_{idx}",
            status=TaskStatus.SUCCEEDED.value if d_status == "sent" else TaskStatus.FAILED.value,
            created_at=now - timedelta(minutes=30),
        )
        db_session.add(t)
        db_session.flush()
        db_session.add(
            OutboundDispatch(
                dispatch_id=f"disp_{idx}",
                task_id=t.id,
                channel_type=ChannelType.ZALO.value,
                account_id=ids["acc_a"],
                source_id=f"br:disp_{idx}",
                delivery_status=d_status,
                external_msg_id=ext_id,
                created_at=now - timedelta(minutes=29),
            )
        )

    # Assignments & AI draft feedback
    db_session.add_all([
        ConversationAssignment(
            conversation_id=conv_a1.id,
            assigned_user_id=sale_a.id,
            assigned_display_name=sale_a.display_name,
            assigned_at=now - timedelta(minutes=20),
            sla_deadline_at=now - timedelta(minutes=5),  # SLA overdue!
            first_human_response_at=None,
            ai_draft_approved_count=3,
            updated_at=now - timedelta(minutes=1),
        ),
        ConversationAssignment(
            conversation_id=conv_a2.id,
            assigned_user_id=sale_a.id,
            assigned_display_name=sale_a.display_name,
            closed_by_user_id=sale_a.id,
            ai_draft_approved_count=0,
            updated_at=now - timedelta(minutes=10),
        ),
        ConversationAssignment(
            conversation_id=conv_b1.id,
            assigned_user_id=sale_b.id,
            assigned_display_name=sale_b.display_name,
            closed_by_user_id=sale_b.id,
            ai_draft_approved_count=0,
            updated_at=now - timedelta(minutes=15),
        ),
        DeskDraftLearningCandidate(
            id="dlc_1",
            conversation_id=conv_a1.id,
            sale_user_id=sale_a.id,
            sale_display_name=sale_a.display_name,
            was_verbatim=False,
            created_at=now - timedelta(minutes=10),
        ),
    ])
    db_session.commit()

    def fake_probe() -> dict[str, Any]:
        return {
            "process_rss_mb": 256.5,
            "host_ram_used_mb": 4096.0,
            "host_ram_total_mb": 16384.0,
            "host_ram_pct": 25.0,
            "cpu_pct": 14.2,
            "probe_source": "test_probe",
        }

    snap = build_observability_snapshot(db_session, now=now, system_probe=fake_probe)
    assert snap["ok"] is True
    assert snap["host_resources"]["process_rss_mb"] == 256.5
    assert snap["host_resources"]["cpu_pct"] == 14.2
    assert snap["latency"]["sample_count"] == 0
    assert snap["latency"]["commit_to_display_p50_ms"] is None
    assert snap["latency"]["commit_to_display_p95_ms"] is None
    assert snap["latency"]["message_to_event_sample_count"] == 3
    assert snap["latency"]["message_to_event_p50_ms"] == 350
    assert snap["latency"]["message_to_event_p95_ms"] == 900

    explicit_event = db_session.query(DeskSyncEvent).filter_by(entity_id="msg_lat_1").one()
    explicit_event.payload_json = '{"commit_to_display_ms": 725}'
    invalid_event = db_session.query(DeskSyncEvent).filter_by(entity_id="msg_lat_2").one()
    invalid_event.payload_json = '{"commit_to_display_ms": 1e309}'
    db_session.commit()
    mixed = build_observability_snapshot(db_session, now=now, system_probe=fake_probe)["latency"]
    assert mixed["sample_count"] == 1
    assert mixed["commit_to_display_p50_ms"] == 725
    assert mixed["commit_to_display_p95_ms"] == 725
    assert mixed["message_to_event_sample_count"] == 3
    assert mixed["message_to_event_p95_ms"] == 900
    assert snap["delivery_receipts"]["receipt_rate"] == pytest.approx(2 / 3, abs=1e-4)

    by_conn = {c["id"]: c for c in snap["connections"]}
    assert by_conn["conn_zalo_a"]["qr_state"] == "OK"
    assert by_conn["conn_zalo_a"]["qr_expiry_warning"] is False
    assert by_conn["conn_zalo_b"]["qr_state"] == "OK"
    assert by_conn["conn_zalo_b"]["qr_expiry_warning"] is True
    assert by_conn["conn_zalo_qr"]["qr_state"] == "NEEDS_QR"
    assert by_conn["conn_zalo_wrong"]["qr_state"] == "WRONG_UIN"

    sales = snap["sales"]
    assert sales["sla_overdue_total"] == 1
    assert sales["won_total"] == 1
    assert sales["lost_total"] == 1
    assert sales["ai_drafts_approved"] == 3
    assert sales["ai_drafts_total"] == 4
    assert sales["ai_draft_approval_rate"] == pytest.approx(0.75, abs=1e-4)

    # Zero secret / PII leakage in serialized snapshot
    serialized = json.dumps(snap, ensure_ascii=False)
    assert "SECRET_ENC_TOKEN_SHOULD_NEVER_LEAK" not in serialized
    assert "0912345678" not in serialized
    assert "0987654321" not in serialized


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises the native Windows fallback")
def test_windows_resource_probe_without_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    probe = _default_system_probe()
    assert probe["probe_source"] == "win32_ctypes"
    assert probe["process_rss_mb"] > 0
    assert 0 <= probe["host_ram_used_mb"] <= probe["host_ram_total_mb"]
    assert 0 < probe["host_ram_total_mb"]


def test_rollout_stage_gating_advance_skip_and_immediate_rollback(db_session: Session) -> None:
    now = datetime(2026, 12, 24, 16, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)

    # Default STAGE_2, blocked initially because no verified 72h soak log
    snap0 = build_observability_snapshot(db_session, now=now)
    assert snap0["rollout"]["current_stage"] == "STAGE_2"
    assert snap0["rollout"]["current_cap"] == 2
    assert snap0["rollout"]["next_stage_gate"]["can_advance"] is False
    blocker_codes = {b["code"] for b in snap0["rollout"]["next_stage_gate"]["blockers"]}
    assert "SOAK_72H_NOT_VERIFIED" in blocker_codes

    # Add STOP_ALL, UNCERTAIN task, and unhealthy active nick -> all must show as blockers
    set_stop_all(db_session, enabled=True, actor="test")
    uncertain_task = Task(
        id="task_unc_gate",
        account_id=ids["acc_a"],
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="idem_unc_gate",
        status=TaskStatus.UNCERTAIN.value,
        created_at=now,
    )
    db_session.add(uncertain_task)
    conn_a = db_session.get(ExternalConnection, ids["conn_a"])
    assert conn_a is not None
    conn_a.health_json = json.dumps({"supervisor": {"state": "NEEDS_QR", "checked_at": int(now.timestamp())}})
    db_session.commit()

    snap_blocked = build_observability_snapshot(db_session, now=now)
    codes_blocked = {b["code"] for b in snap_blocked["rollout"]["next_stage_gate"]["blockers"]}
    assert {"STOP_ALL_ACTIVE", "UNCERTAIN_TASKS_PRESENT", "UNHEALTHY_ACTIVE_NICKS", "SOAK_72H_NOT_VERIFIED"} <= codes_blocked

    with pytest.raises(RolloutGateError) as exc_info:
        change_rollout_stage(db_session, "STAGE_5", actor="test_admin")
    assert exc_info.value.code == "ROLLOUT_GATE_BLOCKED"

    # Clear blockers and record a failing soak log (1 duplicate) -> still blocked
    set_stop_all(db_session, enabled=False, actor="test")
    uncertain_task.status = TaskStatus.SUCCEEDED.value
    conn_a.health_json = json.dumps({"supervisor": {"state": "CONNECTED", "checked_at": int(now.timestamp())}})
    db_session.commit()

    record_soak_log(
        db_session,
        stage="STAGE_2",
        soak_hours=72,
        active_nicks=2,
        active_desks=2,
        expected_msgs=50,
        received_msgs=50,
        duplicate_msgs=1,
        wrong_source_msgs=0,
        verified=True,
        actor="test_admin",
    )
    assert build_observability_snapshot(db_session, now=now)["rollout"]["next_stage_gate"]["can_advance"] is False

    # Record a passing 72h soak log -> unblocks STAGE_2 -> STAGE_5
    record_soak_log(
        db_session,
        stage="STAGE_2",
        soak_hours=72,
        active_nicks=2,
        active_desks=2,
        expected_msgs=50,
        received_msgs=50,
        duplicate_msgs=0,
        wrong_source_msgs=0,
        p95_ms=320,
        peak_ram_mb=980.0,
        verified=True,
        actor="test_admin",
    )
    snap_ready = build_observability_snapshot(db_session, now=now)
    assert snap_ready["rollout"]["next_stage_gate"]["can_advance"] is True

    # Skipping STAGE_2 -> STAGE_10 must be rejected
    with pytest.raises(RolloutGateError) as skip_exc:
        change_rollout_stage(db_session, "STAGE_10", actor="test_admin")
    assert skip_exc.value.code == "STAGE_SKIP_NOT_ALLOWED"

    # Sequential advance STAGE_2 -> STAGE_5 succeeds
    adv = change_rollout_stage(db_session, "STAGE_5", actor="test_admin", reason="72h soak passed")
    assert adv["current_stage"] == "STAGE_5"
    assert adv["current_cap"] == 5

    # Stage rollback STAGE_5 -> STAGE_2 succeeds immediately even with STOP_ALL enabled
    set_stop_all(db_session, enabled=True, actor="test")
    rb = change_rollout_stage(db_session, "STAGE_2", actor="test_admin", reason="Emergency step down")
    assert rb["current_stage"] == "STAGE_2"
    assert rb["direction"] == "rollback"


def test_per_nick_rollback_and_restore_isolation(db_session: Session) -> None:
    now = datetime(2026, 12, 24, 17, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)

    conv_a = Conversation(
        id="conv_iso_a",
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_a"],
        external_thread_id=f"zalo:{ids['conn_a']}:p1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    db_session.add(conv_a)
    db_session.flush()
    msg_a = Message(
        id="msg_iso_a",
        conversation_id=conv_a.id,
        channel_type=ChannelType.ZALO.value,
        account_id=ids["acc_a"],
        external_msg_id="ext_iso_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Lịch sử cần giữ nguyên",
    )
    unc_a = Task(
        id="task_iso_unc",
        account_id=ids["acc_a"],
        conversation_id=conv_a.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key="idem_iso_unc",
        status=TaskStatus.UNCERTAIN.value,
    )
    db_session.add_all([msg_a, unc_a])
    db_session.commit()

    # Rollback Nick A
    res = rollback_connection(db_session, ids["conn_a"], actor="owner_1", reason="Rate limit spike on Nick A")
    assert res["rolled_back"] is True
    assert res["enabled"] is False
    assert res["managed_enabled"] is False

    conn_a = db_session.get(ExternalConnection, ids["conn_a"])
    conn_b = db_session.get(ExternalConnection, ids["conn_b"])
    assert conn_a is not None and conn_b is not None
    assert conn_a.enabled is False
    assert json.loads(conn_a.meta_json)["managed_supervisor"]["enabled"] is False
    # Nick B stays enabled and untouched
    assert conn_b.enabled is True
    # History and UNCERTAIN task preserved untouched
    assert db_session.get(Message, "msg_iso_a") is not None
    assert db_session.get(Task, "task_iso_unc").status == TaskStatus.UNCERTAIN.value  # type: ignore[union-attr]
    # AuditLog recorded
    audit = db_session.query(AuditLog).filter(AuditLog.action == "ROLLOUT_CONNECTION_ROLLBACK").first()
    assert audit is not None and audit.account_id == ids["acc_a"]

    # Restore blocked when STOP_ALL=True
    set_stop_all(db_session, enabled=True, actor="test")
    with pytest.raises(RolloutGateError) as e_stop:
        restore_connection(db_session, ids["conn_a"], actor="owner_1")
    assert e_stop.value.code == "STOP_ALL_ACTIVE"
    set_stop_all(db_session, enabled=False, actor="test")

    # Restore blocked when Nick A still has UNCERTAIN task
    with pytest.raises(RolloutGateError) as e_unc:
        restore_connection(db_session, ids["conn_a"], actor="owner_1")
    assert e_unc.value.code == "UNCERTAIN_TASKS_PRESENT"

    # Resolve UNCERTAIN task, then saturate STAGE_2 cap with another enabled Zalo nick -> blocked by STAGE_CAP_EXCEEDED
    unc_a.status = TaskStatus.SUCCEEDED.value
    db_session.add(
        ExternalConnection(
            id="conn_zalo_c",
            connector_type="zalo_ctdozlite",
            label="Zalo Shop 03",
            external_id="100003",
            account_id=ids["acc_b"],
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps({"api_port": 17892}),
        )
    )
    db_session.commit()
    with pytest.raises(RolloutGateError) as e_cap:
        restore_connection(db_session, ids["conn_a"], actor="owner_1")
    assert e_cap.value.code == "STAGE_CAP_EXCEEDED"

    # Disable conn_zalo_c -> restore Nick A succeeds (and does NOT auto-enable managed_supervisor)
    conn_c = db_session.get(ExternalConnection, "conn_zalo_c")
    assert conn_c is not None
    conn_c.enabled = False
    db_session.commit()

    restored = restore_connection(db_session, ids["conn_a"], actor="owner_1", reason="Verified clean")
    assert restored["enabled"] is True
    assert restored["rolled_back"] is False
    db_session.refresh(conn_a)
    assert conn_a.enabled is True
    assert json.loads(conn_a.meta_json)["managed_supervisor"]["enabled"] is False


def test_auth_csrf_and_desk_rbac_scoping(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 24, 18, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)
    client, csrf = _admin_client(db_session, monkeypatch)
    try:
        # Missing CSRF on POST rollout routes -> 403
        no_csrf_client = TestClient(app, headers={"X-Admin-Token": "p16-admin-secret", "Accept": "application/json"})
        r_stage = no_csrf_client.post("/api/system/rollout/stage", json={"target_stage": "STAGE_2"})
        assert r_stage.status_code == 403
        r_soak = no_csrf_client.post("/api/system/rollout/soak-log", json={"soak_hours": 72})
        assert r_soak.status_code == 403
        r_rb = no_csrf_client.post(f"/api/system/rollout/connections/{ids['conn_a']}/rollback", json={"reason": "x"})
        assert r_rb.status_code == 403
        r_rs = no_csrf_client.post(f"/api/system/rollout/connections/{ids['conn_a']}/restore", json={"reason": "x"})
        assert r_rs.status_code == 403

        # Valid admin GET /api/system/observability -> 200
        r_obs = client.get("/api/system/observability")
        assert r_obs.status_code == 200
        obs_body = r_obs.json()
        assert obs_body["ok"] is True
        assert "rollout" in obs_body
        assert "host_resources" in obs_body
        assert len(obs_body["connections"]) == 2

        # Valid CSRF POST rollback & restore via JSON
        r_rb_ok = client.post(
            f"/api/system/rollout/connections/{ids['conn_a']}/rollback",
            headers={"Accept": "application/json", "X-CSRF-Token": csrf},
            json={"reason": "API rollback check"},
        )
        assert r_rb_ok.status_code == 200
        assert r_rb_ok.json()["rolled_back"] is True

        # Desk RBAC: Sale A scoped strictly to acc_zalo_a cannot see acc_zalo_b or host_resources
        _sale_a, _sess, raw_token = create_desk_user(
            db_session,
            username="desk_sale_a",
            display_name="Desk Sale A",
            role="SALE",
            allowed_account_ids=[ids["acc_a"]],
            explicit_account_scope=True,
            device_label="TestDesk",
        )
        assert raw_token is not None
        db_session.commit()

        desk_client = TestClient(app, headers={"Authorization": f"Bearer {raw_token}"})
        r_desk = desk_client.get("/api/desk/v1/observability/summary")
        assert r_desk.status_code == 200
        desk_body = r_desk.json()
        assert desk_body["ok"] is True
        assert "host_resources" not in desk_body
        assert "rollout" not in desk_body
        conn_ids = [c["id"] for c in desk_body["connections"]]
        assert conn_ids == [ids["conn_a"]]
        assert ids["conn_b"] not in conn_ids
    finally:
        app.dependency_overrides.clear()


def test_system_ui_playwright_responsive_and_per_nick_rollback(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline headless Chromium check on /system at 1440x900, 1024x768, 390x844 + per-nick rollback."""
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright = playwright.sync_playwright

    now = datetime(2026, 12, 24, 19, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)
    client, csrf = _admin_client(db_session, monkeypatch, token="p16-pw-secret")
    static_dir = Path(__file__).resolve().parents[1] / "app/web/static"

    try:
        resp = client.get("/system")
        assert resp.status_code == 200
        system_html = resp.text
        assert "Giám sát Vận hành &amp; Rollout (2 → 5 → 10 → 20 nick)" in system_html
        assert "SOAK_72H_NOT_VERIFIED" in system_html

        def handle_route(route: Any) -> None:
            req = route.request
            url = urlsplit(req.url)
            if url.hostname == "fixture.test" and url.path == "/system":
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=system_html)
            elif url.hostname == "fixture.test" and url.path.startswith("/static/"):
                rel = url.path[len("/static/"):]
                fpath = static_dir / rel
                if fpath.is_file():
                    ctype = "text/css; charset=utf-8" if rel.endswith(".css") else "application/javascript; charset=utf-8"
                    route.fulfill(status=200, content_type=ctype, body=fpath.read_bytes())
                else:
                    route.fulfill(status=404, body="not found")
            elif url.hostname == "fixture.test" and url.path.startswith("/api/system/rollout/"):
                post_resp = client.post(
                    url.path,
                    headers={"Accept": "application/json", "X-CSRF-Token": csrf},
                    json={"reason": "Playwright UI rollback"},
                )
                route.fulfill(
                    status=post_resp.status_code,
                    content_type="application/json; charset=utf-8",
                    body=post_resp.text,
                )
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(5000)
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.route("**/*", handle_route)
            page.add_init_script("window.EventSource = undefined;")

            page.goto("http://fixture.test/system", wait_until="domcontentloaded")
            page.wait_for_selector("#obs-rollout-section")

            # Verify stage gate blocker badge renders cleanly
            assert page.locator("#obs-stage-gate-badges [data-blocker-code='SOAK_72H_NOT_VERIFIED']").count() == 1

            # Check responsive horizontal overflow <= 2px across 1440x900, 1024x768, 390x844
            for width, height in ((1440, 900), (1024, 768), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                overflow = page.evaluate(
                    "() => Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth)"
                )
                assert overflow <= 2, f"Horizontal overflow {overflow}px at {width}x{height}"

            # Exercise per-nick rollback button for conn_zalo_a
            page.set_viewport_size({"width": 1440, "height": 900})
            row_a = page.locator(f"tr[data-obs-conn-row='{ids['conn_a']}']")
            row_b = page.locator(f"tr[data-obs-conn-row='{ids['conn_b']}']")
            row_a.locator("button[type='submit']").click()
            page.wait_for_function(
                f"() => document.querySelector(\"tr[data-obs-conn-row='{ids['conn_a']}'] [data-obs-conn-state-badge]\")?.textContent?.includes('Đã rollback')"
            )
            assert "Đã rollback (Cô lập)" in (row_a.locator("[data-obs-conn-state-badge]").text_content() or "")
            assert "Đã rollback" not in (row_b.locator("[data-obs-conn-state-badge]").text_content() or "")
            assert page_errors == []
            browser.close()

        # Confirm DB state reflects Nick A disabled & Nick B still enabled
        conn_a = db_session.get(ExternalConnection, ids["conn_a"])
        conn_b = db_session.get(ExternalConnection, ids["conn_b"])
        assert conn_a is not None and conn_a.enabled is False
        assert conn_b is not None and conn_b.enabled is True
    finally:
        app.dependency_overrides.clear()


def test_restore_connection_rejects_local_zalo_port_conflict_and_rollback_stops_owned(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 1 regression: restore_connection must enforce local Zalo api_port uniqueness (409)
    and rollback_connection must disable reboot_auto_recovery and stop_owned child process.
    """
    now = datetime(2026, 12, 24, 20, 0, 0, tzinfo=UTC)
    ids = _seed_zalo_pair(db_session, now)

    # Enable reboot_auto_recovery on conn_a and advance to STAGE_5 so stage cap is not the blocker
    conn_a = db_session.get(ExternalConnection, ids["conn_a"])
    assert conn_a is not None
    meta_a = json.loads(conn_a.meta_json)
    meta_a["managed_supervisor"]["reboot_auto_recovery"] = True
    conn_a.meta_json = json.dumps(meta_a)
    db_session.commit()

    record_soak_log(
        db_session,
        stage="STAGE_2",
        soak_hours=72,
        active_nicks=2,
        active_desks=2,
        expected_msgs=20,
        received_msgs=20,
        duplicate_msgs=0,
        wrong_source_msgs=0,
        verified=True,
        actor="admin",
    )
    change_rollout_stage(db_session, "STAGE_5", actor="admin", reason="Ready for 5")

    stopped_ids: list[str] = []
    monkeypatch.setattr(worker_manager.zalo_supervisor, "stop_owned", lambda cid: stopped_ids.append(cid))

    rollback_connection(db_session, ids["conn_a"], actor="admin", reason="Port conflict drill")
    assert stopped_ids == [ids["conn_a"]]
    db_session.refresh(conn_a)
    assert conn_a.enabled is False
    assert json.loads(conn_a.meta_json)["managed_supervisor"]["reboot_auto_recovery"] is False

    # Enable conn_c occupying the same local api_port 17890
    db_session.add(
        ExternalConnection(
            id="conn_zalo_port_dup",
            connector_type="zalo_ctdozlite",
            label="Zalo Port 17890 Replacement",
            external_id="100099",
            account_id=ids["acc_b"],
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps({"api_port": 17890}),
        )
    )
    db_session.commit()

    with pytest.raises(RolloutGateError) as exc_info:
        restore_connection(db_session, ids["conn_a"], actor="admin")
    assert exc_info.value.code == "ZALO_PORT_CONFLICT"

    # Also verify HTTP 409 via API and conn_a.enabled remains False
    client, csrf = _admin_client(db_session, monkeypatch, token="p16-port-secret")
    try:
        resp = client.post(
            f"/api/system/rollout/connections/{ids['conn_a']}/restore",
            headers={"Accept": "application/json", "X-CSRF-Token": csrf},
            json={"reason": "Attempt conflicting restore"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "ZALO_PORT_CONFLICT"
    finally:
        app.dependency_overrides.clear()

    db_session.refresh(conn_a)
    assert conn_a.enabled is False


def test_soak_log_form_unchecked_verified_defaults_false_and_blocks_advance(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 2 regression: omitting checkbox `verified` in form-urlencoded POST must fail-closed to False."""
    now = datetime(2026, 12, 24, 21, 0, 0, tzinfo=UTC)
    _seed_zalo_pair(db_session, now)
    client, csrf = _admin_client(db_session, monkeypatch, token="p16-checkbox-secret")
    try:
        # Omit `verified` (simulating unchecked HTML checkbox)
        resp = client.post(
            "/api/system/rollout/soak-log",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": csrf,
                "stage": "STAGE_2",
                "soak_hours": "72",
                "active_nicks": "2",
                "active_desks": "2",
                "expected_msgs": "20",
                "received_msgs": "20",
                "duplicate_msgs": "0",
                "wrong_source_msgs": "0",
            },
        )
        assert resp.status_code == 200
        sl = resp.json()["soak_log"]
        assert sl["verified"] is False
        assert sl["passes_gate"] is False

        # Stage advance must remain blocked
        adv_resp = client.post(
            "/api/system/rollout/stage",
            headers={"Accept": "application/json", "X-CSRF-Token": csrf},
            json={"target_stage": "STAGE_5"},
        )
        assert adv_resp.status_code == 409
        assert "SOAK_72H_NOT_VERIFIED" in {b["code"] for b in adv_resp.json()["detail"]["blockers"]}
    finally:
        app.dependency_overrides.clear()


def test_soak_log_rejects_future_stage_non_finite_floats_and_stale_pre_rollback_logs(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 3 regression: reject future-stage logs, inf/nan floats, and pre-rollback soak reuse."""
    now = datetime(2026, 12, 24, 22, 0, 0, tzinfo=UTC)
    _seed_zalo_pair(db_session, now)

    # 1. Recording a soak log for future stage STAGE_5 while in STAGE_2 is rejected
    with pytest.raises(RolloutGateError) as stage_exc:
        record_soak_log(
            db_session,
            stage="STAGE_5",
            soak_hours=72,
            active_nicks=5,
            active_desks=5,
            expected_msgs=50,
            received_msgs=50,
            verified=True,
            actor="admin",
        )
    assert stage_exc.value.code == "STAGE_MISMATCH"

    # 2. Non-finite floats (inf / nan) rejected cleanly via function & HTTP API
    with pytest.raises(ValueError):
        record_soak_log(
            db_session,
            stage="STAGE_2",
            soak_hours=float("inf"),
            active_nicks=2,
            active_desks=2,
            expected_msgs=20,
            received_msgs=20,
            verified=True,
            actor="admin",
        )
    with pytest.raises(ValueError):
        record_soak_log(
            db_session,
            stage="STAGE_2",
            soak_hours=72.0,
            active_nicks=2,
            active_desks=2,
            expected_msgs=20,
            received_msgs=20,
            peak_ram_mb=float("nan"),
            verified=True,
            actor="admin",
        )

    client, csrf = _admin_client(db_session, monkeypatch, token="p16-gate-secret")
    try:
        r_future = client.post(
            "/api/system/rollout/soak-log",
            headers={"Accept": "application/json", "X-CSRF-Token": csrf},
            json={
                "stage": "STAGE_5",
                "soak_hours": 72,
                "active_nicks": 5,
                "active_desks": 5,
                "expected_msgs": 20,
                "received_msgs": 20,
                "verified": True,
            },
        )
        assert r_future.status_code == 409
        assert r_future.json()["detail"]["code"] == "STAGE_MISMATCH"

        r_inf = client.post(
            "/api/system/rollout/soak-log",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": csrf,
                "stage": "STAGE_2",
                "soak_hours": "inf",
                "active_nicks": "2",
                "active_desks": "2",
                "expected_msgs": "20",
                "received_msgs": "20",
                "verified": "true",
            },
        )
        assert r_inf.status_code == 400

        # GET /api/system/observability must remain valid JSON
        r_obs = client.get("/api/system/observability")
        assert r_obs.status_code == 200
        assert r_obs.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()

    # 3. Advance STAGE_2 -> STAGE_5, roll back STAGE_5 -> STAGE_2, then re-advancing must be BLOCKED
    record_soak_log(
        db_session,
        stage="STAGE_2",
        soak_hours=72,
        active_nicks=2,
        active_desks=2,
        expected_msgs=20,
        received_msgs=20,
        duplicate_msgs=0,
        wrong_source_msgs=0,
        verified=True,
        actor="admin",
    )
    change_rollout_stage(db_session, "STAGE_5", actor="admin", reason="Initial advance")
    change_rollout_stage(db_session, "STAGE_2", actor="admin", reason="Emergency rollback")

    snap_after_rb = build_observability_snapshot(db_session)
    assert snap_after_rb["rollout"]["current_stage"] == "STAGE_2"
    assert snap_after_rb["rollout"]["next_stage_gate"]["can_advance"] is False
    assert "SOAK_72H_NOT_VERIFIED" in {
        b["code"] for b in snap_after_rb["rollout"]["next_stage_gate"]["blockers"]
    }
    with pytest.raises(RolloutGateError) as re_adv_exc:
        change_rollout_stage(db_session, "STAGE_5", actor="admin", reason="Premature re-advance")
    assert re_adv_exc.value.code == "ROLLOUT_GATE_BLOCKED"

    # Recording a NEW verified 72h soak log after the rollback unlocks STAGE_2 -> STAGE_5 again
    record_soak_log(
        db_session,
        stage="STAGE_2",
        soak_hours=72,
        active_nicks=2,
        active_desks=2,
        expected_msgs=25,
        received_msgs=25,
        duplicate_msgs=0,
        wrong_source_msgs=0,
        verified=True,
        actor="admin",
    )
    adv2 = change_rollout_stage(db_session, "STAGE_5", actor="admin", reason="Post-rollback re-verified")
    assert adv2["current_stage"] == "STAGE_5"
