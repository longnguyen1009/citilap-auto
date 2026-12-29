"""Isolated offline tests for P0.5B admin-only connector operational status."""
from __future__ import annotations

import base64
import json
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import (
    SALE_SESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    issue_sale_session_cookie_value,
    issue_session_cookie_value,
)
from app.config import settings
from app.core import connector_status as connector_status_mod
from app.core import mini_pc
from app.core.connector_status import build_admin_connector_status
from app.core.desk_collab import create_desk_user
from app.core.desk_sync import DeskSyncEvent, ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
    SenderOrigin,
    SyncCheckpoint,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.observability_rollout import RolloutConnectionRollback
from app.core.worker import worker_manager
from app.db import get_db

ADMIN_ONLY_CONN_KEYS = {
    "session_ownership",
    "last_ingress_evidence_at",
    "last_ingress_evidence_age_seconds",
    "ingress_evidence_source",
    "pending_ingress_at",
    "pending_ingress_age_seconds",
    "measured_ingress_processing_ms",
    "measured_poll_duration_ms",
    "stopped_reason",
    "stopped_reasons",
    "unresolved_commands",
}


@pytest.fixture(autouse=True)
def _reset_runtime_health(monkeypatch: pytest.MonkeyPatch):
    worker_manager.reset_channel_health()
    monkeypatch.setattr(mini_pc, "_push", OrderedDict())
    yield
    worker_manager.reset_channel_health()
    app.dependency_overrides.clear()


def _assert_state_invariants(snap: dict[str, Any]) -> None:
    """Assert mutual consistency across state, ready, effective_writable, and stopped_reason."""
    for conn in snap["connections"]:
        assert "ingress_lag_seconds" not in conn
        assert "sync_lag_seconds" not in conn
        assert "account_id" not in conn
        if conn["effective_writable"]:
            assert conn["ready"] is True, f"Writable connection must be ready: {conn}"
            assert conn["stopped_reason"] is None, f"Writable connection must not be stopped: {conn}"
        if conn["stopped_reason"] is not None:
            assert conn["ready"] is False, f"Stopped connection must not be ready: {conn}"
            assert conn["effective_writable"] is False, f"Stopped connection must not be writable: {conn}"
            assert conn["stopped_reason"] in conn["stopped_reasons"]
        else:
            assert conn["stopped_reasons"] == []
        if conn["session_ownership"] is not None and conn["session_ownership"]["owner_kind"] == "BLOCKED":
            assert conn["ready"] is False
            assert conn["effective_writable"] is False
            assert conn["stopped_reason"] is not None


def _seed_account(
    db: Session,
    acc_id: str,
    *,
    channel_type: str = ChannelType.ZALO.value,
    status: str = AccountStatus.ACTIVE.value,
    stop_flag: bool = False,
) -> Account:
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Synthetic {acc_id}",
            channel_type=channel_type,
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


def _seed_conn(
    db: Session,
    *,
    conn_id: str,
    connector_type: str = "zalo_ctdozlite",
    label: str | None = None,
    external_id: str | None = "101001",
    account_id: str | None = "acc_zalo_101001",
    perm_level: str = "full",
    enabled: bool = True,
    status: str = "CONNECTED",
    meta: dict[str, Any] | str | None = None,
    health: dict[str, Any] | str | None = None,
    last_synced_at: datetime | None = None,
    credentials_encrypted: str = "",
    home_dir: str | None = None,
) -> ExternalConnection:
    if account_id is not None:
        ch = ChannelType.ZALO.value if connector_type.startswith("zalo") else ChannelType.FANPAGE.value
        _seed_account(db, account_id, channel_type=ch)
    raw_meta = meta if isinstance(meta, str) else json.dumps(meta if meta is not None else {})
    raw_health = (
        health
        if isinstance(health, str) or health is None
        else json.dumps(health)
    )
    row = ExternalConnection(
        id=conn_id,
        connector_type=connector_type,
        label=label or f"Connector {conn_id}",
        external_id=external_id,
        account_id=account_id,
        perm_level=perm_level,
        enabled=enabled,
        status=status,
        meta_json=raw_meta,
        health_json=raw_health,
        last_synced_at=last_synced_at,
        credentials_encrypted=credentials_encrypted,
        home_dir=home_dir,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def _seed_conv(
    db: Session,
    *,
    conv_id: str,
    account_id: str,
    external_thread_id: str,
    channel_type: str = ChannelType.ZALO.value,
    provider: str = "ctdozlite",
    customer_name: str = "Synthetic Customer 0900111222",
) -> Conversation:
    conv = Conversation(
        id=conv_id,
        channel_type=channel_type,
        account_id=account_id,
        external_thread_id=external_thread_id,
        customer_name=customer_name,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=utcnow(),
    )
    db.add(conv)
    db.flush()
    db.add(
        ConversationContext(
            conversation_id=conv_id,
            peer_kind="PERSON",
            thread_type="user",
            native_thread_id="peer_synth",
            display_name=customer_name,
            provider=provider,
            updated_at=utcnow(),
        )
    )
    db.flush()
    return conv


def test_p05b_admin_only_authorization_and_non_admin_isolation(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed 503/401 for unauthenticated or Desk Sale callers; 200 only for authorized admins."""
    ensure_desk_sync_tables(db_session)
    _seed_conn(
        db_session,
        conn_id="conn_auth_101",
        external_id="101001",
        account_id="acc_zalo_101001",
        meta={"relay_mode": True},
    )
    _sale, sale_sess, sale_token = create_desk_user(
        db_session,
        username="p05b_sale",
        display_name="Sale P05B",
        role="SALE",
        allowed_account_ids=["acc_zalo_101001"],
        explicit_account_scope=True,
        device_label="DeskSale",
    )
    assert sale_sess is not None and sale_token is not None
    db_session.commit()

    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)

    # 1. Fail-closed 503 when ADMIN_API_TOKEN is empty.
    monkeypatch.setattr(settings, "admin_api_token", "")
    r_503 = client.get("/api/system/connectors/status")
    assert r_503.status_code == 503
    assert r_503.json()["detail"] == "ADMIN_AUTH_NOT_CONFIGURED"

    # 2. Configure admin token -> unauthenticated / wrong token / Sale token / Sale cookie must get 401.
    admin_secret = "p05b-admin-test-secret"
    monkeypatch.setattr(settings, "admin_api_token", admin_secret)

    assert client.get("/api/system/connectors/status").status_code == 401
    assert client.get(
        "/api/system/connectors/status",
        headers={"X-Admin-Token": "wrong-token"},
    ).status_code == 401
    assert client.get(
        "/api/system/connectors/status",
        headers={"Authorization": f"Bearer {sale_token}"},
    ).status_code == 401
    assert client.get(
        "/api/system/observability",
        headers={"Authorization": f"Bearer {sale_token}"},
    ).status_code == 401

    sale_cookie = issue_sale_session_cookie_value(sale_sess.id, admin_secret)
    sale_cookie_client = TestClient(app, cookies={SALE_SESSION_COOKIE_NAME: sale_cookie})
    assert sale_cookie_client.get("/api/system/connectors/status").status_code == 401

    # 3. Non-admin Desk endpoints remain accessible to Sale and MUST NOT expose admin-only P0.5B metadata.
    desk_headers = {"Authorization": f"Bearer {sale_token}"}
    r_desk_health = client.get("/api/desk/v1/health", headers=desk_headers)
    assert r_desk_health.status_code == 200
    for c in r_desk_health.json()["connections"]:
        assert not (ADMIN_ONLY_CONN_KEYS & set(c.keys()))

    r_desk_obs = client.get("/api/desk/v1/observability/summary", headers=desk_headers)
    assert r_desk_obs.status_code == 200
    desk_obs_body = r_desk_obs.json()
    assert "connector_status_summary" not in desk_obs_body
    for c in desk_obs_body["connections"]:
        assert not (ADMIN_ONLY_CONN_KEYS & set(c.keys()))
        assert "host_push" not in c

    # 4. Authorized admins succeed via X-Admin-Token, Bearer, Basic, and signed admin session cookie.
    r_header = client.get("/api/system/connectors/status", headers={"X-Admin-Token": admin_secret})
    assert r_header.status_code == 200
    body = r_header.json()
    assert body["ok"] is True
    _assert_state_invariants(body)

    r_bearer = client.get(
        "/api/system/connectors/status",
        headers={"Authorization": f"Bearer {admin_secret}"},
    )
    assert r_bearer.status_code == 200

    basic_val = base64.b64encode(f"{settings.admin_username}:{admin_secret}".encode("utf-8")).decode("ascii")
    r_basic = client.get(
        "/api/system/connectors/status",
        headers={"Authorization": f"Basic {basic_val}"},
    )
    assert r_basic.status_code == 200

    admin_cookie = issue_session_cookie_value(settings.admin_username, admin_secret)
    admin_cookie_client = TestClient(app, cookies={SESSION_COOKIE_NAME: admin_cookie})
    r_cookie = admin_cookie_client.get("/api/system/connectors/status")
    assert r_cookie.status_code == 200


def test_p05b_evidence_age_measured_latency_and_non_ingress_future_exclusions(
    db_session: Session,
) -> None:
    """Expose explicit evidence age and measured latency only; exclude non-ingress & future timestamps BEFORE selection."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)

    # 1. Completely unpolled, never-ingested connection -> all evidence/age/latency fields are None.
    _seed_conn(
        db_session,
        conn_id="conn_unpolled",
        external_id="201001",
        account_id="acc_zalo_201001",
        meta={"api_port": 17890},
        last_synced_at=None,
    )

    # 2. Poll-only connection (fresh local_poll + last_synced_at, NO ingress events) -> sync & measured poll duration only.
    _seed_conn(
        db_session,
        conn_id="conn_poll_only",
        external_id="202002",
        account_id="acc_zalo_202002",
        meta={"api_port": 17891},
        health={
            "local_poll": {
                "state": "OK",
                "port": 17891,
                "checked_at": int(now.timestamp()) - 10,
                "duration_ms": 84,
                "retry_seconds": 0,
            }
        },
        last_synced_at=now - timedelta(seconds=25),
    )

    # 3. Acked Desk host_push -> evidence age + measured_ingress_processing_ms from host_push.stages.total_ms.
    _seed_conn(
        db_session,
        conn_id="conn_host_push",
        external_id="203003",
        account_id="acc_zalo_203003",
        meta={"relay_mode": True},
        last_synced_at=now - timedelta(seconds=90),
    )
    mini_pc.record_push("conn_host_push", now - timedelta(seconds=42), {"total_ms": 11.5}, True)

    # 4. Unacked Desk host_push only (acked=False) -> excluded as non-ingress / unaccepted push.
    _seed_conn(
        db_session,
        conn_id="conn_unacked_push",
        external_id="203103",
        account_id="acc_zalo_203103",
        meta={"relay_mode": True},
    )
    mini_pc.record_push("conn_unacked_push", now - timedelta(seconds=12), {"total_ms": 7.0}, False)

    # 5. Persisted DeskSyncEvent filtering:
    #    - valid inbound customer message at now - 120s -> MUST be selected
    #    - newer desk_private_reply at now - 5s -> MUST be excluded
    #    - newer outbound HUMAN_CHATWOOT message at now - 10s -> MUST be excluded
    #    - newer historical backfill message ("is_historical": true) at now - 15s -> MUST be excluded
    #    - newer future DeskSyncEvent at now + 300s -> MUST be excluded BEFORE selection
    #    - newer future host_push at now + 60s -> MUST be excluded BEFORE selection (must NOT hide valid now - 120s!)
    _seed_conn(
        db_session,
        conn_id="conn_sync_ev",
        external_id="204004",
        account_id="acc_zalo_204004",
        meta={"api_port": 17892},
    )
    conv_ev = _seed_conv(
        db_session,
        conv_id="conv_ev_204",
        account_id="acc_zalo_204004",
        external_thread_id="zalo:conn_sync_ev:peer_204",
    )
    db_session.add_all([
        Message(
            id="msg_in_valid",
            conversation_id=conv_ev.id,
            channel_type=ChannelType.ZALO.value,
            account_id=conv_ev.account_id,
            external_msg_id="ext_valid_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Inbound customer message",
            created_at=now - timedelta(seconds=125),
        ),
        Message(
            id="msg_out_human",
            conversation_id=conv_ev.id,
            channel_type=ChannelType.ZALO.value,
            account_id=conv_ev.account_id,
            external_msg_id="ext_out_1",
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            content_text="Outbound sale reply",
            created_at=now - timedelta(seconds=10),
        ),
        Message(
            id="msg_hist_backfill",
            conversation_id=conv_ev.id,
            channel_type=ChannelType.ZALO.value,
            account_id=conv_ev.account_id,
            external_msg_id="ext_hist_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Historical backfill message",
            created_at=now - timedelta(days=3),
        ),
    ])
    db_session.flush()
    db_session.add_all([
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ev.id,
            account_id=conv_ev.account_id,
            entity_id="msg_in_valid",
            source="zalo_personal",
            payload_json='{"is_historical": false}',
            created_at=now - timedelta(seconds=120),
        ),
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ev.id,
            account_id=conv_ev.account_id,
            entity_id="msg_out_human",
            source="zalo_personal",
            payload_json='{"is_historical": false}',
            created_at=now - timedelta(seconds=10),
        ),
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ev.id,
            account_id=conv_ev.account_id,
            entity_id="msg_hist_backfill",
            source="zalo_personal",
            payload_json='{"is_historical": true}',
            created_at=now - timedelta(seconds=15),
        ),
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ev.id,
            account_id=conv_ev.account_id,
            entity_id="msg_priv_1",
            source="desk_private_reply",
            payload_json="{}",
            created_at=now - timedelta(seconds=5),
        ),
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ev.id,
            account_id=conv_ev.account_id,
            entity_id="msg_in_valid",
            source="zalo_personal",
            payload_json='{"is_historical": false}',
            created_at=now + timedelta(seconds=300),
        ),
    ])
    mini_pc.record_push("conn_sync_ev", now + timedelta(seconds=60), {"total_ms": 99.0}, True)

    # 6. Future-only timestamp -> excluded completely (no evidence selected).
    _seed_conn(
        db_session,
        conn_id="conn_future_only",
        external_id="205005",
        account_id="acc_zalo_205005",
        meta={"relay_mode": True},
        last_synced_at=now + timedelta(seconds=120),
    )
    mini_pc.record_push("conn_future_only", now + timedelta(seconds=30), {"total_ms": 5.0}, True)

    # 7. Event older than bounded 24h window -> excluded by indexed range bound.
    _seed_conn(
        db_session,
        conn_id="conn_old_window",
        external_id="206006",
        account_id="acc_zalo_206006",
        meta={"api_port": 17893},
    )
    conv_old = _seed_conv(
        db_session,
        conv_id="conv_old_206",
        account_id="acc_zalo_206006",
        external_thread_id="zalo:conn_old_window:peer_206",
    )
    db_session.add(
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_old.id,
            account_id=conv_old.account_id,
            entity_id="msg_old_1",
            source="zalo_personal",
            payload_json="{}",
            created_at=now - timedelta(hours=30),
        )
    )

    # 8. Ambiguous duplicate Meta page connections -> DeskSyncEvent must NOT be misattributed.
    _seed_conn(
        db_session,
        conn_id="conn_meta_dup1",
        connector_type="meta_page",
        external_id="page_dup_x",
        account_id="acc_fanpage",
    )
    _seed_conn(
        db_session,
        conn_id="conn_meta_dup2",
        connector_type="meta_page",
        external_id="page_dup_x",
        account_id="acc_fanpage",
    )
    conv_ambig = _seed_conv(
        db_session,
        conv_id="conv_meta_ambig",
        account_id="acc_fanpage",
        external_thread_id="meta_msg:page_dup_x:peer_a",
        channel_type=ChannelType.FANPAGE.value,
        provider="meta_page",
    )
    db_session.add(
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_ambig.id,
            account_id="acc_fanpage",
            entity_id="msg_meta_ambig",
            source="meta_webhook",
            payload_json="{}",
            created_at=now - timedelta(seconds=15),
        )
    )
    db_session.commit()

    snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(snap)
    assert snap["ingress_evidence_window_hours"] == 24
    by_id = {c["id"]: c for c in snap["connections"]}

    # Unpolled
    assert by_id["conn_unpolled"]["last_ingress_evidence_at"] is None
    assert by_id["conn_unpolled"]["last_ingress_evidence_age_seconds"] is None
    assert by_id["conn_unpolled"]["ingress_evidence_source"] is None
    assert by_id["conn_unpolled"]["measured_ingress_processing_ms"] is None
    assert by_id["conn_unpolled"]["measured_poll_duration_ms"] is None
    assert by_id["conn_unpolled"]["last_sync_at"] is None
    assert by_id["conn_unpolled"]["last_sync_age_seconds"] is None

    # Poll-only: sync age and measured poll duration populated; ingress evidence stays None
    assert by_id["conn_poll_only"]["last_sync_at"] == (now - timedelta(seconds=25)).isoformat()
    assert by_id["conn_poll_only"]["last_sync_age_seconds"] == 25
    assert by_id["conn_poll_only"]["measured_poll_duration_ms"] == 84.0
    assert by_id["conn_poll_only"]["measured_ingress_processing_ms"] is None
    assert by_id["conn_poll_only"]["last_ingress_evidence_at"] is None
    assert by_id["conn_poll_only"]["last_ingress_evidence_age_seconds"] is None
    assert by_id["conn_poll_only"]["ingress_evidence_source"] is None

    # Acked Desk host_push
    assert by_id["conn_host_push"]["last_ingress_evidence_at"] == (now - timedelta(seconds=42)).isoformat()
    assert by_id["conn_host_push"]["last_ingress_evidence_age_seconds"] == 42
    assert by_id["conn_host_push"]["ingress_evidence_source"] == "host_push"
    assert by_id["conn_host_push"]["measured_ingress_processing_ms"] == 11.5

    # Unacked host_push excluded from acknowledged ingress, separated into pending evidence
    assert by_id["conn_unacked_push"]["last_ingress_evidence_at"] is None
    assert by_id["conn_unacked_push"]["last_ingress_evidence_age_seconds"] is None
    assert by_id["conn_unacked_push"]["ingress_evidence_source"] is None
    assert by_id["conn_unacked_push"]["measured_ingress_processing_ms"] is None
    assert by_id["conn_unacked_push"]["pending_ingress_at"] == (now - timedelta(seconds=12)).isoformat()
    assert by_id["conn_unacked_push"]["pending_ingress_age_seconds"] == 12

    # Non-ingress actions and future timestamps excluded BEFORE selecting valid past DeskSyncEvent
    assert by_id["conn_sync_ev"]["last_ingress_evidence_at"] == (now - timedelta(seconds=120)).isoformat()
    assert by_id["conn_sync_ev"]["last_ingress_evidence_age_seconds"] == 120
    assert by_id["conn_sync_ev"]["ingress_evidence_source"] == "desk_sync_event"
    assert by_id["conn_sync_ev"]["measured_ingress_processing_ms"] is None

    # Future-only timestamps excluded completely
    assert by_id["conn_future_only"]["last_ingress_evidence_at"] is None
    assert by_id["conn_future_only"]["last_ingress_evidence_age_seconds"] is None
    assert by_id["conn_future_only"]["ingress_evidence_source"] is None
    assert by_id["conn_future_only"]["measured_ingress_processing_ms"] is None
    assert by_id["conn_future_only"]["last_sync_at"] is None
    assert by_id["conn_future_only"]["last_sync_age_seconds"] is None

    # Outside bounded 24h window -> excluded
    assert by_id["conn_old_window"]["last_ingress_evidence_at"] is None

    # Ambiguous multi-connection account never misattributes ingress
    assert by_id["conn_meta_dup1"]["last_ingress_evidence_at"] is None
    assert by_id["conn_meta_dup2"]["last_ingress_evidence_at"] is None


def test_p05b_no_hot_observability_duplication_and_constant_o1_queries(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hot /api/system/observability must not invoke P0.5B aggregation; /api/system/connectors/status has O(1) queries."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 10, 30, 0, tzinfo=UTC)

    # 1. Seed 2 connections (1 enabled, 1 disabled) and verify /api/system/observability does NOT call P0.5B builder.
    _seed_conn(
        db_session,
        conn_id="conn_q_1",
        external_id="601001",
        account_id="acc_zalo_601001",
        meta={"relay_mode": True},
        enabled=True,
    )
    _seed_conn(
        db_session,
        conn_id="conn_q_2",
        external_id="601002",
        account_id="acc_zalo_601002",
        meta={"api_port": 17890},
        enabled=False,
    )
    db_session.commit()

    def _forbid_p05b(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Hot /api/system/observability must not run P0.5B connector_status aggregation")

    monkeypatch.setattr(connector_status_mod, "build_admin_connector_status", _forbid_p05b)
    monkeypatch.setattr(settings, "admin_api_token", "p05b-obs-isolation-token")
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app, headers={"X-Admin-Token": "p05b-obs-isolation-token"})
    r_obs = client.get("/api/system/observability")
    assert r_obs.status_code == 200
    assert "connector_status_summary" not in r_obs.json()

    # 2. Restore builder and verify O(1) constant SQL query count (no per-connection N+1 as connections scale).
    monkeypatch.undo()
    engine = db_session.get_bind()

    def _count_queries() -> int:
        executed: list[str] = []

        def _before_exec(conn, cursor, statement, parameters, context, executemany):
            executed.append(statement)

        event.listen(engine, "before_cursor_execute", _before_exec)
        try:
            res = build_admin_connector_status(db_session, now=now)
            assert res["ok"] is True
        finally:
            event.remove(engine, "before_cursor_execute", _before_exec)
        return len(executed)

    queries_with_2 = _count_queries()

    # Add 14 more connections (mix of enabled relay, enabled local, and disabled zalo_ctdozlite).
    for idx in range(3, 17):
        uin = str(601000 + idx)
        is_disabled = idx % 2 == 0
        _seed_conn(
            db_session,
            conn_id=f"conn_q_{idx}",
            external_id=uin,
            account_id=f"acc_zalo_{uin}",
            meta={"relay_mode": True} if idx % 3 == 0 else {"api_port": 17890 + (idx % 10)},
            enabled=not is_disabled,
        )
    db_session.commit()

    queries_with_16 = _count_queries()
    assert queries_with_16 == queries_with_2, (
        f"Expected constant O(1) queries with no per-connection N+1, got {queries_with_2} -> {queries_with_16}"
    )


def test_p05b_state_readiness_writable_stopped_consistency_and_relay_transitions(
    db_session: Session,
) -> None:
    """Verify mutual consistency across blocked owner, readonly, offline supervisor/manual-poll, and relay transitions."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 11, 0, 0, tzinfo=UTC)

    # 1. Healthy supervised headless -> ready=True, effective_writable=True, stopped_reason=None
    _seed_conn(
        db_session,
        conn_id="conn_healthy_sup",
        external_id="301001",
        account_id="acc_zalo_301001",
        meta={
            "api_port": 17890,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_301",
                "connection_id": "conn_healthy_sup",
                "account_id": "acc_zalo_301001",
                "uin": "301001",
                "port": 17890,
            },
        },
        health={
            "supervisor": {
                "managed": True,
                "state": "CONNECTED",
                "reason": "OK",
                "port": 17890,
                "checked_at": int(now.timestamp()) - 5,
            }
        },
    )

    # 2. Healthy readonly Zalo & Meta + safe Pancake -> ready=True, effective_writable=False, stopped_reason=None
    _seed_conn(
        db_session,
        conn_id="conn_readonly_zalo",
        external_id="301101",
        account_id="acc_zalo_301101",
        perm_level="readonly",
        meta={"relay_mode": True},
    )
    _seed_conn(
        db_session,
        conn_id="conn_safe_pancake",
        connector_type="pancake_chat",
        external_id="pk_page_1",
        account_id="acc_fanpage",
        perm_level="safe",
    )

    # 3. P0.5A split conflict -> BLOCKED, ready=False, effective_writable=False, stopped_reason=AMBIGUOUS_LOCAL_RELAY_SPLIT
    _seed_conn(
        db_session,
        conn_id="conn_split_local",
        external_id="302002",
        account_id="acc_zalo_302002",
        meta={"api_port": 17891},
    )
    _seed_conn(
        db_session,
        conn_id="conn_split_relay",
        external_id="302002",
        account_id="acc_zalo_302002",
        meta={"relay_mode": True},
    )

    # 4. Offline / backoff supervisor (even with DB status=CONNECTED) -> ready=False, effective_writable=False
    _seed_conn(
        db_session,
        conn_id="conn_sup_cap",
        external_id="303003",
        account_id="acc_zalo_303003",
        status="CONNECTED",
        meta={
            "api_port": 17892,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_303",
                "connection_id": "conn_sup_cap",
                "account_id": "acc_zalo_303003",
                "uin": "303003",
                "port": 17892,
            },
        },
        health={
            "supervisor": {
                "managed": True,
                "state": "BACKOFF",
                "reason": "RECOVERY_CAP_REACHED",
                "port": 17892,
                "checked_at": int(now.timestamp()) - 3,
            }
        },
    )

    # 5. Supervisor stopped with untrusted injected reason -> sanitized fallback, NEVER echoed
    _seed_conn(
        db_session,
        conn_id="conn_sup_injected",
        external_id="304004",
        account_id="acc_zalo_304004",
        meta={
            "api_port": 17893,
            "managed_supervisor": {
                "enrolled": True,
                "generation": "gen_304",
                "connection_id": "conn_sup_injected",
                "account_id": "acc_zalo_304004",
                "uin": "304004",
                "port": 17893,
            },
        },
        health={
            "supervisor": {
                "managed": True,
                "state": "STOPPED",
                "reason": "INJECTED_SECRET_TOKEN_SHOULD_NOT_ECHO",
                "port": 17893,
                "checked_at": int(now.timestamp()) - 3,
            }
        },
    )

    # 6. Manual-poll (LEGACY_LOCAL) with local_poll OFFLINE -> state=OFFLINE, ready=False, writable=False, stopped_reason=OFFLINE
    _seed_conn(
        db_session,
        conn_id="conn_manual_offline",
        external_id="304505",
        account_id="acc_zalo_304505",
        status="CONNECTED",
        meta={"api_port": 17896},
        health={
            "local_poll": {
                "state": "OFFLINE",
                "port": 17896,
                "checked_at": int(now.timestamp()) - 5,
                "duration_ms": 15,
                "retry_seconds": 10,
            }
        },
    )

    # 7. Manual-poll (LEGACY_LOCAL) with stale local_poll OK -> state=STALE, ready=False, writable=False, poll duration None
    _seed_conn(
        db_session,
        conn_id="conn_manual_stale",
        external_id="304606",
        account_id="acc_zalo_304606",
        status="CONNECTED",
        meta={"api_port": 17897},
        health={
            "local_poll": {
                "state": "OK",
                "port": 17897,
                "checked_at": int(now.timestamp()) - 600,
                "duration_ms": 75,
                "retry_seconds": 0,
            }
        },
    )

    # 8. Restore quarantine invalidated on LEGACY_LOCAL -> stopped & unready, THEN transitioned to DESK_RELAY!
    conn_trans = _seed_conn(
        db_session,
        conn_id="conn_restore_inv",
        external_id="305005",
        account_id="acc_zalo_305005",
        meta={"api_port": 17894},
        health={
            "supervisor": {
                "managed": False,
                "state": "STOPPED",
                "reason": "RESTORE_QUARANTINE_INVALIDATED",
                "port": 17894,
                "checked_at": int(now.timestamp()) - 3,
            },
            "local_poll": {
                "state": "OFFLINE",
                "port": 17894,
                "checked_at": int(now.timestamp()) - 3,
                "duration_ms": 20,
                "retry_seconds": 5,
            },
        },
    )
    # Also seed a stale in-memory local-poll OFFLINE sample for conn_restore_inv.
    worker_manager.record_channel_health_sample(
        connection_id="conn_restore_inv",
        kind="zalo",
        label="Connector conn_restore_inv",
        state="OFFLINE",
        duration_ms=22,
        now_utc=now - timedelta(seconds=2),
    )

    # 9. Rolled-back disabled connection with sensitive operator prose in RolloutConnectionRollback.reason
    _seed_conn(
        db_session,
        conn_id="conn_rolled_back",
        external_id="306006",
        account_id="acc_zalo_306006",
        enabled=False,
        meta={"api_port": 17895},
    )
    db_session.add(
        RolloutConnectionRollback(
            connection_id="conn_rolled_back",
            account_id="acc_zalo_306006",
            rolled_back=True,
            reason="Customer phone 0912345678 complained about nick",
        )
    )

    # 10. Account stop_flag set
    _seed_conn(
        db_session,
        conn_id="conn_acc_stopped",
        external_id="307007",
        account_id="acc_zalo_307007",
        meta={"relay_mode": True},
    )
    _seed_account(db_session, "acc_zalo_307007", stop_flag=True)
    db_session.commit()

    snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(snap)
    by_id = {c["id"]: c for c in snap["connections"]}

    # Healthy supervised
    assert by_id["conn_healthy_sup"]["state"] == "CONNECTED"
    assert by_id["conn_healthy_sup"]["ready"] is True
    assert by_id["conn_healthy_sup"]["effective_writable"] is True
    assert by_id["conn_healthy_sup"]["stopped_reason"] is None
    assert by_id["conn_healthy_sup"]["session_ownership"]["owner_kind"] == "SUPERVISED_HEADLESS"

    # Readonly / non-writable permissions: ready=True, effective_writable=False, not stopped
    assert by_id["conn_readonly_zalo"]["ready"] is True
    assert by_id["conn_readonly_zalo"]["effective_writable"] is False
    assert by_id["conn_readonly_zalo"]["stopped_reason"] is None
    assert by_id["conn_readonly_zalo"]["perm_level"] == "readonly"

    assert by_id["conn_safe_pancake"]["ready"] is True
    assert by_id["conn_safe_pancake"]["effective_writable"] is False
    assert by_id["conn_safe_pancake"]["stopped_reason"] is None

    # Blocked owner
    assert by_id["conn_split_local"]["state"] == "BLOCKED"
    assert by_id["conn_split_local"]["ready"] is False
    assert by_id["conn_split_local"]["effective_writable"] is False
    assert by_id["conn_split_local"]["stopped_reason"] == "AMBIGUOUS_LOCAL_RELAY_SPLIT"
    assert by_id["conn_split_local"]["session_ownership"]["conflicting_connection_ids"] == ["conn_split_relay"]

    # Offline/backoff supervisor
    assert by_id["conn_sup_cap"]["state"] == "BACKOFF"
    assert by_id["conn_sup_cap"]["ready"] is False
    assert by_id["conn_sup_cap"]["effective_writable"] is False
    assert by_id["conn_sup_cap"]["stopped_reason"] == "RECOVERY_CAP_REACHED"

    assert by_id["conn_sup_injected"]["state"] == "STOPPED"
    assert by_id["conn_sup_injected"]["ready"] is False
    assert by_id["conn_sup_injected"]["effective_writable"] is False
    assert by_id["conn_sup_injected"]["stopped_reason"] == "SUPERVISOR_STOPPED"
    assert "INJECTED_SECRET_TOKEN_SHOULD_NOT_ECHO" not in json.dumps(snap)

    # Offline & stale manual-poll (LEGACY_LOCAL)
    assert by_id["conn_manual_offline"]["state"] == "OFFLINE"
    assert by_id["conn_manual_offline"]["ready"] is False
    assert by_id["conn_manual_offline"]["effective_writable"] is False
    assert by_id["conn_manual_offline"]["stopped_reason"] == "OFFLINE"

    assert by_id["conn_manual_stale"]["state"] == "STALE"
    assert by_id["conn_manual_stale"]["ready"] is False
    assert by_id["conn_manual_stale"]["effective_writable"] is False
    assert by_id["conn_manual_stale"]["measured_poll_duration_ms"] is None

    # Restore quarantine on LEGACY_LOCAL -> stopped & unready
    assert by_id["conn_restore_inv"]["state"] == "STOPPED"
    assert by_id["conn_restore_inv"]["ready"] is False
    assert by_id["conn_restore_inv"]["effective_writable"] is False
    assert by_id["conn_restore_inv"]["stopped_reason"] == "RESTORE_QUARANTINE_INVALIDATED"

    # Transition conn_restore_inv to DESK_RELAY while keeping stale local quarantine/offline health_json & live sample:
    # stale Mini PC artifacts MUST NOT poison the active DESK_RELAY state!
    conn_trans.meta_json = json.dumps({"relay_mode": True, "api_port": 17894})
    db_session.commit()
    relay_snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(relay_snap)
    moved = next(c for c in relay_snap["connections"] if c["id"] == "conn_restore_inv")
    assert moved["session_ownership"]["owner_kind"] == "DESK_RELAY"
    assert moved["state"] == "IDLE"
    assert moved["ready"] is True
    assert moved["effective_writable"] is True
    assert moved["stopped_reason"] is None
    assert moved["stopped_reasons"] == []
    assert moved["measured_poll_duration_ms"] is None

    # Disabling the DESK_RELAY connection must report CONNECTION_DISABLED, NOT stale RESTORE_QUARANTINE_INVALIDATED.
    conn_trans.enabled = False
    db_session.commit()
    disabled_relay_snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(disabled_relay_snap)
    disabled_moved = next(c for c in disabled_relay_snap["connections"] if c["id"] == "conn_restore_inv")
    assert disabled_moved["state"] == "DISABLED"
    assert disabled_moved["ready"] is False
    assert disabled_moved["effective_writable"] is False
    assert disabled_moved["stopped_reason"] == "CONNECTION_DISABLED"
    assert disabled_moved["stopped_reasons"] == ["CONNECTION_DISABLED"]

    # Rolled-back & account stopped
    assert by_id["conn_rolled_back"]["stopped_reason"] == "ROLLED_BACK"
    assert "CONNECTION_DISABLED" in by_id["conn_rolled_back"]["stopped_reasons"]
    assert "0912345678" not in json.dumps(snap)

    assert by_id["conn_acc_stopped"]["state"] == "STOPPED"
    assert by_id["conn_acc_stopped"]["ready"] is False
    assert by_id["conn_acc_stopped"]["effective_writable"] is False
    assert by_id["conn_acc_stopped"]["stopped_reason"] == "ACCOUNT_STOPPED"

    # Enabling STOP_ALL in isolated temporary DB makes STOP_ALL_ACTIVE primary while retaining underlying causes.
    set_stop_all(db_session, True, actor="p05b_test")
    db_session.commit()
    stopped_snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(stopped_snap)
    assert stopped_snap["stop_all"] is True
    assert stopped_snap["summary"]["connections_ready"] == 0
    assert stopped_snap["summary"]["connections_writable"] == 0
    stopped_by_id = {c["id"]: c for c in stopped_snap["connections"]}
    assert stopped_by_id["conn_healthy_sup"]["state"] == "STOPPED"
    assert stopped_by_id["conn_healthy_sup"]["stopped_reason"] == "STOP_ALL_ACTIVE"
    assert stopped_by_id["conn_split_local"]["state"] == "BLOCKED"
    assert stopped_by_id["conn_split_local"]["stopped_reason"] == "STOP_ALL_ACTIVE"
    assert "AMBIGUOUS_LOCAL_RELAY_SPLIT" in stopped_by_id["conn_split_local"]["stopped_reasons"]


def test_p05b_unresolved_commands_counts_and_zero_leakage_read_only(
    db_session: Session,
) -> None:
    """Count MESSENGER_SEND + ZALO_REACTION unresolved tasks accurately with zero secret/PII leakage or mutation."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)

    secret_token = "SECRET_CREDENTIAL_TOKEN_XYZ_999"
    secret_payload = "CUSTOMER_PRIVATE_PAYLOAD_0988777666"
    secret_error = "Bearer LEAKED_ERR_TOKEN_ABC"
    secret_cursor = "RAW_OPAQUE_CURSOR_SECRET_123"
    secret_home = "C:\\PrivateUsers\\SecretProfile\\zalo"
    secret_uin = "4099887766"

    _seed_conn(
        db_session,
        conn_id="conn_cmd_1",
        external_id=secret_uin,
        account_id=f"acc_zalo_{secret_uin}",
        meta={"relay_mode": True},
        credentials_encrypted=secret_token,
        home_dir=secret_home,
    )
    db_session.add(
        SyncCheckpoint(
            id="zalo_ctdozlite:conn_cmd_1",
            source_type="zalo_ctdozlite",
            target_id="conn_cmd_1",
            status="ERROR",
            last_cursor=secret_cursor,
            last_error=secret_error,
            last_synced_at=now - timedelta(minutes=5),
        )
    )
    conv = _seed_conv(
        db_session,
        conv_id="conv_cmd_1",
        account_id=f"acc_zalo_{secret_uin}",
        external_thread_id="zalo:conn_cmd_1:peer_secret_99",
        customer_name="Nguyen Van Secret 0988777666",
    )
    db_session.add(
        Message(
            id="msg_secret_1",
            conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value,
            account_id=conv.account_id,
            external_msg_id="ext_secret_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text=secret_payload,
            created_at=now - timedelta(minutes=2),
        )
    )

    tasks = [
        Task(
            id="t_p_send",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.PENDING.value,
            idempotency_key="k_p_send",
            payload_json=json.dumps({"text": secret_payload}),
            error_message=secret_error,
            created_at=now - timedelta(seconds=100),
        ),
        Task(
            id="t_s_send",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.SENDING.value,
            idempotency_key="k_s_send",
            payload_json=json.dumps({"text": secret_payload}),
            created_at=now - timedelta(seconds=50),
        ),
        Task(
            id="t_l_rx",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.ZALO_REACTION.value,
            status=TaskStatus.LEASED.value,
            idempotency_key="k_l_rx",
            payload_json=json.dumps({"icon": "heart"}),
            created_at=now - timedelta(seconds=70),
        ),
        Task(
            id="t_u_send",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.UNCERTAIN.value,
            idempotency_key="k_u_send",
            payload_json=json.dumps({"text": secret_payload}),
            created_at=now - timedelta(seconds=400),
        ),
        Task(
            id="t_q_rx",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.ZALO_REACTION.value,
            status=TaskStatus.QUARANTINED_RESTORE.value,
            idempotency_key="k_q_rx",
            payload_json=json.dumps({"icon": "like"}),
            created_at=now - timedelta(seconds=200),
        ),
        Task(
            id="t_done_send",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.SUCCEEDED.value,
            idempotency_key="k_done_send",
            created_at=now - timedelta(seconds=10),
        ),
        Task(
            id="t_fail_rx",
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.ZALO_REACTION.value,
            status=TaskStatus.FAILED.value,
            idempotency_key="k_fail_rx",
            created_at=now - timedelta(seconds=10),
        ),
        Task(
            id="t_group_scan",
            account_id=conv.account_id,
            conversation_id=None,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_SCAN.value,
            status=TaskStatus.PENDING.value,
            idempotency_key="k_group_scan",
            created_at=now - timedelta(seconds=10),
        ),
        Task(
            id="t_unattr_uncertain",
            account_id=conv.account_id,
            conversation_id=None,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.UNCERTAIN.value,
            idempotency_key="k_unattr_uncertain",
            created_at=now - timedelta(seconds=300),
        ),
    ]
    db_session.add_all(tasks)
    db_session.commit()

    # Keep an unrelated dirty ORM edit to prove build_admin_connector_status is strictly read-only.
    unrelated = db_session.get(Account, "acc_sale_1")
    assert unrelated is not None
    unrelated.name = "Uncommitted Local Edit"

    snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(snap)

    # Read-only guarantee: no new/deleted rows and unrelated uncommitted ORM edit untouched.
    assert len(db_session.new) == 0
    assert len(db_session.deleted) == 0
    assert unrelated in db_session.dirty
    assert unrelated.name == "Uncommitted Local Edit"
    db_session.rollback()

    conn_out = next(c for c in snap["connections"] if c["id"] == "conn_cmd_1")
    cmds = conn_out["unresolved_commands"]
    assert cmds["total"] == 5
    assert cmds["active_total"] == 3
    assert cmds["reconcile_total"] == 2
    assert cmds["pending"] == 1
    assert cmds["leased"] == 1
    assert cmds["sending"] == 1
    assert cmds["uncertain"] == 1
    assert cmds["quarantined_restore"] == 1
    assert cmds["oldest_active_age_seconds"] == 100
    assert cmds["oldest_reconcile_age_seconds"] == 400
    assert cmds["by_type"] == {"MESSENGER_SEND": 3, "ZALO_REACTION": 2}

    summary_cmds = snap["summary"]["unresolved_commands"]
    assert summary_cmds["total"] == 6
    assert summary_cmds["active_total"] == 3
    assert summary_cmds["reconcile_total"] == 3
    assert summary_cmds["uncertain"] == 2
    assert summary_cmds["quarantined_restore"] == 1
    assert summary_cmds["unattributed_total"] == 1
    assert summary_cmds["unattributed_active"] == 0
    assert summary_cmds["unattributed_reconcile"] == 1

    # Strict zero leakage check across serialized JSON (including raw UIN).
    serialized = json.dumps(snap, ensure_ascii=False)
    for forbidden in (
        secret_token,
        secret_payload,
        secret_error,
        secret_cursor,
        secret_home,
        secret_uin,
        "Nguyen Van Secret",
        "0988777666",
        "peer_secret_99",
    ):
        assert forbidden not in serialized, f"Forbidden data leaked into status JSON: {forbidden}"


def test_p05b_host_push_acked_unacked_acked_and_future_preservation(
    db_session: Session,
) -> None:
    """Unacked or future pushes must never overwrite the last valid acknowledged sample or its matched latency."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 14, 0, 0, tzinfo=UTC)

    _seed_conn(
        db_session,
        conn_id="conn_push_seq",
        external_id="701001",
        account_id="acc_zalo_701001",
        meta={"relay_mode": True},
    )
    db_session.commit()

    def _get_conn() -> dict[str, Any]:
        snap = build_admin_connector_status(db_session, now=now)
        _assert_state_invariants(snap)
        return next(c for c in snap["connections"] if c["id"] == "conn_push_seq")

    # 1. Valid acked push t1 -> populates acknowledged evidence and matched latency.
    t1 = now - timedelta(seconds=60)
    mini_pc.record_push(
        "conn_push_seq",
        t1,
        {"lock_wait_ms": 1.0, "tx_hold_ms": 4.0, "commit_ms": 2.5, "total_ms": 12.5},
        True,
    )
    c1 = _get_conn()
    assert c1["last_ingress_evidence_at"] == t1.isoformat()
    assert c1["last_ingress_evidence_age_seconds"] == 60
    assert c1["ingress_evidence_source"] == "host_push"
    assert c1["measured_ingress_processing_ms"] == 12.5
    assert c1["pending_ingress_at"] is None
    assert c1["pending_ingress_age_seconds"] is None

    # 2. Newer unacked push t2 -> MUST preserve t1 + 12.5ms, and separate t2 into pending_ingress_*.
    t2 = now - timedelta(seconds=30)
    mini_pc.record_push(
        "conn_push_seq",
        t2,
        {"lock_wait_ms": 5.0, "tx_hold_ms": 20.0, "commit_ms": 10.0, "total_ms": 99.9},
        False,
    )
    c2 = _get_conn()
    assert c2["last_ingress_evidence_at"] == t1.isoformat()
    assert c2["last_ingress_evidence_age_seconds"] == 60
    assert c2["ingress_evidence_source"] == "host_push"
    assert c2["measured_ingress_processing_ms"] == 12.5
    assert c2["pending_ingress_at"] == t2.isoformat()
    assert c2["pending_ingress_age_seconds"] == 30

    # 3. Future unacked push -> excluded; preserves t1/12.5ms and pending t2.
    mini_pc.record_push(
        "conn_push_seq",
        now + timedelta(seconds=120),
        {"total_ms": 88.8},
        False,
    )
    c3 = _get_conn()
    assert c3["last_ingress_evidence_at"] == t1.isoformat()
    assert c3["measured_ingress_processing_ms"] == 12.5
    assert c3["pending_ingress_at"] == t2.isoformat()
    assert c3["pending_ingress_age_seconds"] == 30

    # 4. Newer valid acked push t3 -> advances evidence to t3 + matched 18.25ms and clears pending t2.
    t3 = now - timedelta(seconds=10)
    mini_pc.record_push(
        "conn_push_seq",
        t3,
        {"lock_wait_ms": 2.0, "tx_hold_ms": 8.0, "commit_ms": 3.25, "total_ms": 18.25},
        True,
    )
    c4 = _get_conn()
    assert c4["last_ingress_evidence_at"] == t3.isoformat()
    assert c4["last_ingress_evidence_age_seconds"] == 10
    assert c4["ingress_evidence_source"] == "host_push"
    assert c4["measured_ingress_processing_ms"] == 18.25
    assert c4["pending_ingress_at"] is None
    assert c4["pending_ingress_age_seconds"] is None

    # 5. Future acked push -> excluded BEFORE selection; preserves t3 + 18.25ms.
    mini_pc.record_push(
        "conn_push_seq",
        now + timedelta(seconds=300),
        {"lock_wait_ms": 1.0, "tx_hold_ms": 2.0, "commit_ms": 1.0, "total_ms": 77.7},
        True,
    )
    c5 = _get_conn()
    assert c5["last_ingress_evidence_at"] == t3.isoformat()
    assert c5["last_ingress_evidence_age_seconds"] == 10
    assert c5["measured_ingress_processing_ms"] == 18.25
    assert c5["pending_ingress_at"] is None

    # 6. Newer valid acked push t4 with incomplete stages (no total_ms) -> updates evidence to t4, latency is None.
    t4 = now - timedelta(seconds=5)
    mini_pc.record_push("conn_push_seq", t4, {"commit_ms": 3.0}, True)
    c6 = _get_conn()
    assert c6["last_ingress_evidence_at"] == t4.isoformat()
    assert c6["last_ingress_evidence_age_seconds"] == 5
    assert c6["measured_ingress_processing_ms"] is None
    assert c6["pending_ingress_at"] is None


def test_p05b_matched_latency_not_borrowed_across_sources_or_invalid_stages(
    db_session: Session,
) -> None:
    """Latency must never be paired from an older host_push onto a newer desk_sync_event or invalid stage dict."""
    ensure_desk_sync_tables(db_session)
    now = datetime(2026, 12, 30, 14, 30, 0, tzinfo=UTC)

    # 1. Connection with acked host_push at now - 100s AND newer inbound DeskSyncEvent at now - 20s:
    #    desk_sync_event wins evidence, so measured_ingress_processing_ms MUST be None (not 15.0 from older push).
    _seed_conn(
        db_session,
        conn_id="conn_mix_src",
        external_id="702002",
        account_id="acc_zalo_702002",
        meta={"relay_mode": True},
    )
    conv_mix = _seed_conv(
        db_session,
        conv_id="conv_mix_702",
        account_id="acc_zalo_702002",
        external_thread_id="zalo:conn_mix_src:peer_702",
    )
    db_session.add(
        Message(
            id="msg_mix_702",
            conversation_id=conv_mix.id,
            channel_type=ChannelType.ZALO.value,
            account_id=conv_mix.account_id,
            external_msg_id="ext_mix_702",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Inbound mix test",
            created_at=now - timedelta(seconds=22),
        )
    )
    db_session.flush()
    db_session.add(
        DeskSyncEvent(
            event_type="message.created",
            conversation_id=conv_mix.id,
            account_id=conv_mix.account_id,
            entity_id="msg_mix_702",
            source="zalo_personal",
            payload_json='{"is_historical": false}',
            created_at=now - timedelta(seconds=20),
        )
    )
    mini_pc.record_push("conn_mix_src", now - timedelta(seconds=100), {"total_ms": 15.0}, True)

    # 2. Connection with acked push having invalid negative stage alongside total_ms -> latency rejected as None.
    _seed_conn(
        db_session,
        conn_id="conn_bad_stage",
        external_id="703003",
        account_id="acc_zalo_703003",
        meta={"relay_mode": True},
    )
    mini_pc.record_push(
        "conn_bad_stage",
        now - timedelta(seconds=15),
        {"commit_ms": -2.0, "total_ms": 10.0},
        True,
    )
    db_session.commit()

    snap = build_admin_connector_status(db_session, now=now)
    _assert_state_invariants(snap)
    by_id = {c["id"]: c for c in snap["connections"]}

    assert by_id["conn_mix_src"]["ingress_evidence_source"] == "desk_sync_event"
    assert by_id["conn_mix_src"]["last_ingress_evidence_at"] == (now - timedelta(seconds=20)).isoformat()
    assert by_id["conn_mix_src"]["last_ingress_evidence_age_seconds"] == 20
    assert by_id["conn_mix_src"]["measured_ingress_processing_ms"] is None

    assert by_id["conn_bad_stage"]["ingress_evidence_source"] == "host_push"
    assert by_id["conn_bad_stage"]["last_ingress_evidence_age_seconds"] == 15
    assert by_id["conn_bad_stage"]["measured_ingress_processing_ms"] is None
