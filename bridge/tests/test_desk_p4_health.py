"""Focused offline P4 Desk read-only health metrics tests."""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.core.desk_health import desk_health, hash_opaque_cursor, normalize_error_code
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    OutboundDispatch,
    SyncCheckpoint,
    SystemFlag,
    Task,
    TaskStatus,
    TaskType,
)
from app.core.realtime_bus import (
    get_latest_inbox_seq,
    publish_inbox_event,
    record_sse_reconnect,
    record_sse_resync,
    reset_sse_metrics,
    subscribe_inbox_events,
    unsubscribe_inbox_events,
)
from app.core.worker import worker_manager

REQUIRED_CONNECTION_KEYS = {
    "id",
    "provider",
    "label",
    "status",
    "state",
    "perm_level",
    "effective_writable",
    "last_success_at",
    "sync_lag_seconds",
    "cursor",
    "last_error_code",
    "p50_ms",
    "p95_ms",
    "queue_depth",
    "oldest_queue_age_seconds",
    "uncertain_count",
    "receipt_rate",
    "dedup_rate",
}


@pytest.fixture(autouse=True)
def _clean_in_memory_health_state():
    worker_manager.reset_channel_health()
    reset_sse_metrics()
    yield
    worker_manager.reset_channel_health()
    reset_sse_metrics()


def test_desk_health_empty_and_missing_measurements_are_null(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    empty = desk_health(db_session, now=now)
    assert empty["ok"] is True
    assert empty["stop_all"] is False
    assert empty["connections"] == []
    assert empty["providers"] == []
    assert empty["queue"]["depth"] == 0
    assert empty["queue"]["oldest_queue_age_seconds"] is None
    assert empty["queue"]["uncertain_count"] == 0
    assert empty["delivery_receipts"]["receipt_rate"] is None
    assert empty["sse"]["reconnect_count"] == 0

    db_session.add(
        ExternalConnection(
            id="conn_meta_unpolled",
            connector_type="meta_page",
            label="Fanpage Chính",
            external_id="page_100",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        )
    )
    db_session.commit()

    payload = desk_health(db_session, now=now)
    assert len(payload["connections"]) == 1
    conn = payload["connections"][0]
    assert set(conn.keys()) == REQUIRED_CONNECTION_KEYS
    assert conn["id"] == "conn_meta_unpolled"
    assert conn["provider"] == "meta_page"
    assert conn["state"] == "IDLE"
    assert conn["effective_writable"] is True
    assert conn["queue_depth"] == 0
    assert conn["uncertain_count"] == 0
    # Unmeasured fields must remain null rather than fabricated zeros.
    for nullable_key in (
        "last_success_at",
        "sync_lag_seconds",
        "cursor",
        "last_error_code",
        "p50_ms",
        "p95_ms",
        "oldest_queue_age_seconds",
        "receipt_rate",
        "dedup_rate",
    ):
        assert conn[nullable_key] is None, f"{nullable_key} should be None when unmeasured"


def test_effective_writable_fail_closed_gates(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    db_session.add_all([
        Account(
            id="acc_stopped",
            name="Stopped Sale",
            channel_type=ChannelType.FANPAGE.value,
            stop_flag=True,
            status=AccountStatus.ACTIVE.value,
        ),
        Account(
            id="acc_paused",
            name="Paused Sale",
            channel_type=ChannelType.FANPAGE.value,
            stop_flag=False,
            status=AccountStatus.PAUSED.value,
        ),
        ExternalConnection(
            id="c_ok",
            connector_type="meta_page",
            label="Writable",
            account_id="acc_fanpage",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_ro",
            connector_type="meta_page",
            label="Readonly",
            account_id="acc_fanpage",
            perm_level="readonly",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_disabled",
            connector_type="meta_page",
            label="Disabled",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=False,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_needs_auth",
            connector_type="meta_page",
            label="Needs Auth",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="NEEDS_AUTH",
        ),
        ExternalConnection(
            id="c_acc_stopped",
            connector_type="meta_page",
            label="Acc Stopped",
            account_id="acc_stopped",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_acc_paused",
            connector_type="meta_page",
            label="Acc Paused",
            account_id="acc_paused",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_unlinked",
            connector_type="meta_page",
            label="Unlinked",
            account_id=None,
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_tiktok",
            connector_type="tiktok_business",
            label="TikTok",
            account_id="acc_fanpage",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="c_unknown_provider",
            connector_type="future_unlisted_channel",
            label="Future Unlisted",
            account_id="acc_fanpage",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    db_session.commit()

    by_id = {c["id"]: c for c in desk_health(db_session, now=now)["connections"]}
    assert by_id["c_ok"]["effective_writable"] is True
    assert by_id["c_ro"]["effective_writable"] is True
    assert by_id["c_disabled"]["effective_writable"] is False
    assert by_id["c_disabled"]["state"] == "DISABLED"
    assert by_id["c_needs_auth"]["effective_writable"] is False
    assert by_id["c_needs_auth"]["last_error_code"] == "NEEDS_AUTH"
    assert by_id["c_acc_stopped"]["effective_writable"] is False
    assert by_id["c_acc_paused"]["effective_writable"] is False
    assert by_id["c_unlinked"]["effective_writable"] is False
    assert by_id["c_tiktok"]["effective_writable"] is False
    assert by_id["c_unknown_provider"]["effective_writable"] is False

    # Enabling STOP_ALL must force every connection to non-writable.
    flag = db_session.get(SystemFlag, "STOP_ALL")
    assert flag is not None
    flag.value = "TRUE"
    db_session.commit()

    stopped_res = desk_health(db_session, now=now)
    assert stopped_res["stop_all"] is True
    assert all(c["effective_writable"] is False for c in stopped_res["connections"])


def test_multi_connection_attribution_never_misattributes(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    db_session.add(
        Account(
            id="acc_zalo",
            name="Zalo Sale",
            channel_type=ChannelType.ZALO.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
        )
    )
    db_session.add_all([
        ExternalConnection(
            id="conn_meta_a",
            connector_type="meta_page",
            label="Meta A",
            external_id="page_a",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_meta_b",
            connector_type="meta_page",
            label="Meta B",
            external_id="page_b",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_meta_dup1",
            connector_type="meta_page",
            label="Meta Dup 1",
            external_id="page_dup",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_meta_dup2",
            connector_type="meta_page",
            label="Meta Dup 2",
            external_id="page_dup",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_pk_a",
            connector_type="pancake_chat",
            label="Pancake A",
            external_id="page_a",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_zalo_cli",
            connector_type="zalo_personal",
            label="Zalo CLI",
            external_id="84999",
            account_id="acc_zalo",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_zalo_native",
            connector_type="zalo_ctdozlite",
            label="Zalo Native",
            external_id="84999",
            account_id="acc_zalo",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    db_session.add_all([
        Conversation(
            id="conv_meta_a",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage",
            external_thread_id="meta_msg:page_a:peer1",
        ),
        Conversation(
            id="conv_meta_dup",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage",
            external_thread_id="meta_msg:page_dup:peer_dup",
        ),
        Conversation(
            id="conv_pk_a",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage",
            external_thread_id="pancake:page_a:peer2",
        ),
        Conversation(
            id="conv_zalo_native",
            channel_type=ChannelType.ZALO.value,
            account_id="acc_zalo",
            external_thread_id="zalo:conn_zalo_native:u1",
        ),
        Conversation(
            id="conv_zalo_ambig",
            channel_type=ChannelType.ZALO.value,
            account_id="acc_zalo",
            external_thread_id="zalo:84999:u2",
        ),
    ])
    db_session.add(
        ConversationContext(
            conversation_id="conv_zalo_native",
            provider="ctdozlite",
            native_thread_id="u1",
        )
    )
    db_session.add_all([
        Task(
            id="t_meta_pending",
            account_id="acc_fanpage",
            conversation_id="conv_meta_a",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k1",
            status=TaskStatus.PENDING.value,
            created_at=now - timedelta(seconds=300),
        ),
        Task(
            id="t_pk_sending",
            account_id="acc_fanpage",
            conversation_id="conv_pk_a",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k2",
            status=TaskStatus.SENDING.value,
            created_at=now - timedelta(seconds=120),
        ),
        Task(
            id="t_zalo_uncertain",
            account_id="acc_zalo",
            conversation_id="conv_zalo_native",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k3",
            status=TaskStatus.UNCERTAIN.value,
            created_at=now - timedelta(seconds=60),
        ),
        Task(
            id="t_zalo_quarantined",
            account_id="acc_zalo",
            conversation_id="conv_zalo_native",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k4",
            status=TaskStatus.QUARANTINED_RESTORE.value,
            created_at=now - timedelta(seconds=50),
        ),
        # Unattributable MESSENGER_SEND tasks on multi-connection accounts must never be misattributed.
        Task(
            id="t_no_conv",
            account_id="acc_fanpage",
            conversation_id=None,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k5",
            status=TaskStatus.PENDING.value,
            created_at=now - timedelta(seconds=600),
        ),
        # Non-messaging tasks (PAGE_POST / GROUP_COMMENT) must be excluded from Desk messaging metrics.
        Task(
            id="t_non_messenger_page_post",
            account_id="acc_fanpage",
            conversation_id="conv_meta_a",
            type=TaskType.PAGE_POST.value,
            idempotency_key="k5_post",
            status=TaskStatus.PENDING.value,
            created_at=now - timedelta(seconds=900),
        ),
        Task(
            id="t_non_messenger_uncertain",
            account_id="acc_fanpage",
            conversation_id="conv_meta_a",
            type=TaskType.GROUP_COMMENT.value,
            idempotency_key="k5_cmt",
            status=TaskStatus.UNCERTAIN.value,
            created_at=now - timedelta(seconds=800),
        ),
        Task(
            id="t_meta_dup_ambig",
            account_id="acc_fanpage",
            conversation_id="conv_meta_dup",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k6",
            status=TaskStatus.LEASED.value,
            created_at=now - timedelta(seconds=45),
        ),
        Task(
            id="t_zalo_ambig_uncertain",
            account_id="acc_zalo",
            conversation_id="conv_zalo_ambig",
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="k7",
            status=TaskStatus.UNCERTAIN.value,
            created_at=now - timedelta(seconds=30),
        ),
    ])
    db_session.commit()

    res = desk_health(db_session, now=now)
    by_id = {c["id"]: c for c in res["connections"]}
    by_prov = {p["provider"]: p for p in res["providers"]}

    assert by_id["conn_meta_a"]["queue_depth"] == 1
    assert by_id["conn_meta_a"]["oldest_queue_age_seconds"] == 300
    assert by_id["conn_meta_b"]["queue_depth"] == 0
    assert by_id["conn_meta_b"]["oldest_queue_age_seconds"] is None
    assert by_id["conn_meta_dup1"]["queue_depth"] == 0
    assert by_id["conn_meta_dup2"]["queue_depth"] == 0

    assert by_id["conn_pk_a"]["queue_depth"] == 1
    assert by_id["conn_pk_a"]["oldest_queue_age_seconds"] == 120

    assert by_id["conn_zalo_native"]["uncertain_count"] == 2
    assert by_id["conn_zalo_cli"]["uncertain_count"] == 0

    # Provider rollup counts unambiguous meta_page tasks (conn_meta_a + page_dup both meta_page).
    assert by_prov["meta_page"]["queue_depth"] == 2
    assert by_prov["pancake_chat"]["queue_depth"] == 1
    assert by_prov["zalo_ctdozlite"]["uncertain_count"] == 2
    assert by_prov["zalo_personal"]["uncertain_count"] == 0

    # Global queue preserves full visibility including unattributed tasks.
    assert res["queue"]["depth"] == 4
    assert res["queue"]["pending_count"] == 2
    assert res["queue"]["leased_count"] == 1
    assert res["queue"]["sending_count"] == 1
    assert res["queue"]["oldest_queue_age_seconds"] == 600
    assert res["queue"]["uncertain_count"] == 3
    assert res["queue"]["quarantined_count"] == 1
    assert res["queue"]["unattributed_queue_depth"] == 2
    assert res["queue"]["unattributed_uncertain_count"] == 1


def test_receipt_rate_24h_window_and_read_only_guarantee(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    db_session.add(
        ExternalConnection(
            id="conn_meta_r",
            connector_type="meta_page",
            label="Meta Receipt",
            external_id="page_r",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        )
    )
    db_session.add(
        Conversation(
            id="conv_r",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage",
            external_thread_id="meta_msg:page_r:peer_r",
        )
    )
    specs = [
        ("d1", "sent", "mid_1", now - timedelta(hours=1)),
        ("d2", "sent", "mid_2", now - timedelta(hours=2)),
        ("d3", "sent", "mid_3", now - timedelta(hours=3)),
        ("d4", "sent", None, now - timedelta(hours=4)),
        ("d5", "failed", None, now - timedelta(hours=5)),
        ("d6", "uncertain", None, now - timedelta(hours=6)),
        ("d7", "queued", None, now - timedelta(minutes=5)),
        ("d_old", "sent", "mid_old", now - timedelta(hours=30)),
    ]
    for did, dstatus, ext_id, ts in specs:
        tid = f"task_{did}"
        db_session.add(
            Task(
                id=tid,
                account_id="acc_fanpage",
                conversation_id="conv_r",
                type=TaskType.MESSENGER_SEND.value,
                idempotency_key=f"ik_{did}",
                status=TaskStatus.SUCCEEDED.value if dstatus == "sent" else TaskStatus.FAILED.value,
                created_at=ts,
            )
        )
    # Non-messaging task/dispatch must be excluded from receipt metrics.
    db_session.add(
        Task(
            id="task_non_msg",
            account_id="acc_fanpage",
            conversation_id="conv_r",
            type=TaskType.GROUP_COMMENT.value,
            idempotency_key="ik_non_msg",
            status=TaskStatus.SUCCEEDED.value,
            created_at=now - timedelta(minutes=10),
        )
    )
    db_session.flush()
    for did, dstatus, ext_id, ts in specs:
        db_session.add(
            OutboundDispatch(
                dispatch_id=did,
                task_id=f"task_{did}",
                channel_type=ChannelType.FANPAGE.value,
                account_id="acc_fanpage",
                source_id=f"br:{did}",
                external_msg_id=ext_id,
                delivery_status=dstatus,
                created_at=ts,
            )
        )
    db_session.add(
        OutboundDispatch(
            dispatch_id="d_non_msg",
            task_id="task_non_msg",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_fanpage",
            source_id="br:d_non_msg",
            external_msg_id="mid_non_msg",
            delivery_status="sent",
            created_at=now - timedelta(minutes=10),
        )
    )
    db_session.commit()

    res = desk_health(db_session, now=now)
    assert not db_session.new
    assert not db_session.dirty
    assert not db_session.deleted

    conn = res["connections"][0]
    assert conn["receipt_rate"] == 0.5
    dr = res["delivery_receipts"]
    assert dr["window_hours"] == 24
    assert dr["sent"] == 4
    assert dr["sent_with_receipt"] == 3
    assert dr["failed"] == 1
    assert dr["uncertain"] == 1
    assert dr["queued"] == 1
    assert dr["receipt_rate"] == 0.5


def test_latency_percentiles_bounded_window_dedup_and_stale(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    db_session.add_all([
        ExternalConnection(
            id="conn_p1",
            connector_type="meta_page",
            label="Meta Fast",
            external_id="p1",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_p2",
            connector_type="meta_page",
            label="Meta Stale",
            external_id="p2",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    db_session.commit()

    base_mono = time.monotonic()
    # Record 80 samples (1..80 ms); bounded window keeps last 64 (17..80 ms).
    for ms in range(1, 81):
        worker_manager.record_channel_health_sample(
            connection_id="conn_p1",
            kind="meta",
            label="Meta Fast",
            state="OK",
            duration_ms=ms,
            ingested=1,
            deduped=None,
            now_mono=base_mono,
            now_utc=now - timedelta(seconds=5),
        )
    # Record stale sample on conn_p2 with measured dedup (3 ingested, 1 deduped -> 0.25).
    worker_manager.record_channel_health_sample(
        connection_id="conn_p2",
        kind="meta",
        label="Meta Stale",
        state="OK",
        duration_ms=200,
        ingested=3,
        deduped=1,
        now_mono=base_mono - 120.0,
        now_utc=now - timedelta(seconds=120),
    )

    snap = worker_manager.channel_health_snapshot(now_mono=base_mono)
    assert len(snap["conn_p1"]["durations_ms"]) == 64
    assert snap["conn_p1"]["durations_ms"][0] == 17
    assert snap["conn_p1"]["durations_ms"][-1] == 80
    assert snap["conn_p2"]["state"] == "STALE"

    # Legacy inbox_channel_health stays backwards-compatible.
    legacy = worker_manager.inbox_channel_health()
    assert len(legacy) == 2
    assert set(legacy[0].keys()) == {"label", "kind", "state", "age", "duration_ms"}

    res = desk_health(db_session, now=now)
    by_id = {c["id"]: c for c in res["connections"]}
    # Last 64 samples are [17..80]: ceil(0.5*64)-1 = 31 -> 17+31 = 48; ceil(0.95*64)-1 = 60 -> 17+60 = 77.
    assert by_id["conn_p1"]["p50_ms"] == 48
    assert by_id["conn_p1"]["p95_ms"] == 77
    assert by_id["conn_p1"]["dedup_rate"] is None
    assert by_id["conn_p1"]["sync_lag_seconds"] == 5

    assert by_id["conn_p2"]["state"] == "STALE"
    assert by_id["conn_p2"]["p50_ms"] == 200
    assert by_id["conn_p2"]["p95_ms"] == 200
    assert by_id["conn_p2"]["dedup_rate"] == 0.25
    assert by_id["conn_p2"]["sync_lag_seconds"] == 120

    prov = res["providers"][0]
    assert prov["provider"] == "meta_page"
    assert prov["connections_total"] == 2
    assert prov["connections_ok"] == 1
    assert prov["max_sync_lag_seconds"] == 120
    assert prov["dedup_rate"] == 0.25


def test_opaque_cursor_and_strict_secret_pii_redaction(db_session: Session) -> None:
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    raw_cursor = "https://graph.facebook.com/v20.0/me/conversations?after=SECRET_CURSOR_TOKEN_123"
    db_session.add(
        ExternalConnection(
            id="conn_secret_1",
            connector_type="meta_page",
            label="Meta Secret Check",
            external_id="page_sec",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="ERROR",
            home_dir=r"C:\Users\Admin\PrivateZaloProfile",
            credentials_encrypted="ENC_SECRET_CIPHERTEXT_999",
            meta_json=json.dumps({"access_token": "EAAB_LIVE_TOKEN_999"}),
            health_json=json.dumps({
                "error": "https://graph.facebook.com/me?access_token=EAAB_SECRET_XYZ",
                "phone": "0901234567",
            }),
        )
    )
    db_session.add(
        SyncCheckpoint(
            id="meta_page:conn_secret_1",
            source_type="meta_page",
            target_id="conn_secret_1",
            status="ERROR",
            last_cursor=raw_cursor,
            last_error="HTTP 401: access_token=EAAB_SECRET_XYZ phone 0901234567",
        )
    )
    db_session.commit()

    res_cp = desk_health(db_session, now=now)
    conn_cp = res_cp["connections"][0]
    assert conn_cp["cursor"] == hash_opaque_cursor(raw_cursor)
    assert conn_cp["cursor"].startswith("sha256:")
    assert len(conn_cp["cursor"]) == 23
    assert conn_cp["last_error_code"] == "AUTH_ERROR"

    # Also test live exception redaction and secret-looking uppercase prefix blocking.
    worker_manager.record_channel_health_sample(
        connection_id="conn_secret_1",
        kind="meta",
        label="Meta Secret Check",
        state="ERROR",
        duration_ms=42,
        error_code=RuntimeError("Bearer SUPER_SECRET_999 customer 0901234567"),
    )
    res_live = desk_health(db_session, now=now)
    assert res_live["connections"][0]["last_error_code"] == "CONNECTOR_EXCEPTION"

    serialized = json.dumps(res_cp) + json.dumps(res_live)
    for forbidden in (
        "SECRET_CURSOR_TOKEN_123",
        "PrivateZaloProfile",
        "ENC_SECRET_CIPHERTEXT_999",
        "EAAB_LIVE_TOKEN_999",
        "EAAB_SECRET_XYZ",
        "SUPER_SECRET_999",
        "0901234567",
        "graph.facebook.com",
    ):
        assert forbidden not in serialized

    assert normalize_error_code("CTDOZLITE_NOT_READY") == "CTDOZLITE_NOT_READY"
    assert normalize_error_code("ZALO_CONNECTION_NOT_FOUND:conn_123") == "ZALO_CONNECTION_NOT_FOUND"
    assert normalize_error_code("SECRET_API_TOKEN:xyz") == "AUTH_ERROR"
    assert normalize_error_code(TimeoutError("read timed out on 10.0.0.1")) == "TIMEOUT"


def test_sse_metrics_reconnect_resync_and_overflow(db_session: Session) -> None:
    sub_id, _q = subscribe_inbox_events()
    try:
        record_sse_reconnect(resynced=False)
        record_sse_reconnect(resynced=True)
        record_sse_resync()
        for idx in range(65):
            publish_inbox_event(conv_id=f"c_{idx}", source="test", imported=1)

        res = desk_health(db_session)
        assert res["latest_seq"] == get_latest_inbox_seq()
        sse = res["sse"]
        assert sse["active_subscribers"] >= 1
        assert sse["reconnect_count"] == 2
        assert sse["resync_count"] == 2
        assert sse["overflow_count"] == 1
    finally:
        unsubscribe_inbox_events(sub_id)


def test_desk_health_http_endpoint_sse_reconnect_and_bootstrap_connections(
    db_session: Session,
) -> None:
    from fastapi.testclient import TestClient

    from app.api import app
    from app.config import settings
    from app.db import get_db

    db_session.add(
        ExternalConnection(
            id="conn_http_meta",
            connector_type="meta_page",
            label="Meta HTTP Check",
            external_id="page_http_1",
            account_id="acc_fanpage",
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        )
    )
    db_session.commit()

    token = settings.admin_api_token.strip() or "test-admin-token"
    settings.admin_api_token = token
    headers = {"Authorization": f"Bearer {token}"}

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)
    try:
        assert client.get("/api/desk/v1/health").status_code == 401

        boot_resp = client.get("/api/desk/v1/bootstrap", headers=headers)
        assert boot_resp.status_code == 200
        boot = boot_resp.json()
        assert isinstance(boot["connections"], list)
        assert any(
            c["id"] == "conn_http_meta"
            and c["connector_type"] == "meta_page"
            and c["external_id"] == "page_http_1"
            for c in boot["connections"]
        )

        seq = get_latest_inbox_seq()
        sse_resp = client.get(
            "/api/desk/v1/stream?once=true",
            headers={**headers, "Last-Event-ID": str(seq + 5)},
        )
        assert sse_resp.status_code == 200
        assert '"type": "resync"' in sse_resp.text

        health_resp = client.get("/api/desk/v1/health", headers=headers)
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert set(health.keys()) == {
            "ok",
            "generated_at",
            "stop_all",
            "latest_seq",
            "sse",
            "queue",
            "delivery_receipts",
            "providers",
            "connections",
        }
        assert health["ok"] is True
        assert health["stop_all"] is False
        assert health["latest_seq"] == seq
        assert health["sse"]["reconnect_count"] == 1
        assert health["sse"]["resync_count"] == 1
        assert any(c["id"] == "conn_http_meta" for c in health["connections"])
    finally:
        app.dependency_overrides.clear()


def test_connector_sync_reports_deduped_messages_on_replay(db_session: Session) -> None:
    import httpx

    from app.connectors.meta_graph import sync_meta_page_conversations_to_inbox
    from app.connectors.pancake_chat import sync_pancake_to_inbox_and_kb
    from app.connectors.secrets_store import encrypt_credentials_dict
    from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox

    db_session.add_all([
        Account(
            id="acc_dedup_pk",
            name="Pancake Dedup",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
        ),
        Account(
            id="acc_dedup_zalo",
            name="Zalo Dedup",
            channel_type=ChannelType.ZALO.value,
            status=AccountStatus.ACTIVE.value,
        ),
    ])
    db_session.flush()
    db_session.add_all([
        ExternalConnection(
            id="conn_dedup_meta",
            connector_type="meta_page",
            label="Meta Dedup",
            external_id="pg_dedup_m",
            account_id="acc_fanpage",
            credentials_encrypted=encrypt_credentials_dict({"page_id": "pg_dedup_m", "page_token": "tok_m"}),
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_dedup_pk",
            connector_type="pancake_chat",
            label="Pancake Dedup",
            external_id="pg_dedup_p",
            account_id="acc_dedup_pk",
            credentials_encrypted=encrypt_credentials_dict({"page_id": "pg_dedup_p", "page_access_token": "tok_p"}),
            perm_level="safe",
            enabled=True,
            status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_dedup_zalo",
            connector_type="zalo_ctdozlite",
            label="Zalo Dedup",
            external_id="889900",
            account_id="acc_dedup_zalo",
            perm_level="readonly",
            enabled=True,
            status="CONNECTED",
        ),
    ])
    db_session.commit()

    meta_peer = {"id": "buyer_m", "name": "Khách M"}
    meta_msgs = [
        {"id": "m_dup_1", "from": meta_peer, "message": "Xin giá", "created_time": "2026-12-21T09:00:00Z"},
    ]

    def meta_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"id": "th_m", "senders": {"data": [meta_peer]}, "messages": {"data": meta_msgs}}]},
        )

    with httpx.Client(transport=httpx.MockTransport(meta_handler)) as cli_m:
        m1 = sync_meta_page_conversations_to_inbox(db_session, connection_id="conn_dedup_meta", client=cli_m)
        m2 = sync_meta_page_conversations_to_inbox(db_session, connection_id="conn_dedup_meta", client=cli_m)
    assert m1["imported_messages"] == 1 and m1["deduped_messages"] == 0
    assert m2["imported_messages"] == 0 and m2["deduped_messages"] == 1

    pk_msgs = [
        {
            "id": "pk_dup_1",
            "from": {"id": "buyer_p", "name": "Khách P"},
            "message": "Còn hàng không?",
            "inserted_at": "2026-12-21T09:00:00Z",
        }
    ]

    def pk_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": pk_msgs})
        return httpx.Response(200, json={"conversations": [{"id": "pk_th_1"}]})

    with httpx.Client(transport=httpx.MockTransport(pk_handler)) as cli_p:
        p1 = sync_pancake_to_inbox_and_kb(db_session, connection_id="conn_dedup_pk", client=cli_p, also_ingest_kb=False)
        p2 = sync_pancake_to_inbox_and_kb(db_session, connection_id="conn_dedup_pk", client=cli_p, also_ingest_kb=False)
    assert p1["messages_imported"] == 1 and p1["deduped_messages"] == 0
    assert p2["messages_imported"] == 0 and p2["deduped_messages"] == 1

    raw_z = [
        {
            "threadId": "z_cust_1",
            "threadName": "Khách Z",
            "threadType": 0,
            "msgId": "z_dup_1",
            "isSelf": False,
            "ts": 1766300000000,
            "senderId": "z_cust_1",
            "senderName": "Khách Z",
            "msgType": "webchat",
            "text": "Shop tư vấn ạ",
        }
    ]
    z1 = sync_zalo_messages_to_inbox(db_session, connection_id="conn_dedup_zalo", raw_messages=raw_z, allow_desk_push=True)
    z2 = sync_zalo_messages_to_inbox(db_session, connection_id="conn_dedup_zalo", raw_messages=raw_z, allow_desk_push=True)
    assert z1["imported_messages"] == 1 and z1["deduped_messages"] == 0
    assert z2["imported_messages"] == 0 and z2["deduped_messages"] == 1


def test_desk_health_zalo_ctdozlite_fresh_supervisor_and_sse_overflow_semantics(db_session: Session) -> None:
    now = datetime(2027, 1, 2, 0, 20, 0, tzinfo=UTC)
    stale_167h = now - timedelta(hours=167, minutes=34)
    fresh_epoch = int((now - timedelta(seconds=15)).timestamp())
    stale_sup_epoch = int((now - timedelta(seconds=600)).timestamp())

    db_session.add_all([
        Account(id="acc_z_sup_1", name="Zalo Nick 1", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_z_sup_2", name="Zalo Nick 2", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_z_sup_3", name="Zalo Stale", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value),
        Account(id="acc_z_sup_4", name="Zalo QR", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value),
        ExternalConnection(
            id="conn_z_sup_1",
            connector_type="zalo_ctdozlite",
            label="Zalo Nick 1",
            external_id="100001",
            account_id="acc_z_sup_1",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            last_synced_at=stale_167h,
            health_json=json.dumps({"supervisor": {"state": "CONNECTED", "last_validated_at": fresh_epoch}}),
        ),
        ExternalConnection(
            id="conn_z_sup_2",
            connector_type="zalo_ctdozlite",
            label="Zalo Nick 2",
            external_id="100002",
            account_id="acc_z_sup_2",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            last_synced_at=stale_167h,
            health_json=json.dumps({"local_poll": {"state": "OK", "checked_at": fresh_epoch}}),
        ),
        ExternalConnection(
            id="conn_z_sup_3",
            connector_type="zalo_ctdozlite",
            label="Zalo Stale",
            external_id="100003",
            account_id="acc_z_sup_3",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            last_synced_at=stale_167h,
            health_json=json.dumps({"supervisor": {"state": "CONNECTED", "last_validated_at": stale_sup_epoch}}),
        ),
        ExternalConnection(
            id="conn_z_sup_4",
            connector_type="zalo_ctdozlite",
            label="Zalo QR",
            external_id="100004",
            account_id="acc_z_sup_4",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            last_synced_at=stale_167h,
            health_json=json.dumps({"supervisor": {"state": "NEEDS_QR", "reason": "NEEDS_QR", "checked_at": fresh_epoch}}),
        ),
    ])
    db_session.commit()

    # Simulate slow SSE subscriber queue burst >64 events: increments overflow_count without reconnect/resync
    sub_id, _sub_q = subscribe_inbox_events()
    try:
        for idx in range(70):
            publish_inbox_event(event_type="msg_burst", conv_id=f"c_{idx}")
    finally:
        unsubscribe_inbox_events(sub_id)

    payload = desk_health(db_session, now=now)
    by_id = {c["id"]: c for c in payload["connections"]}
    for cid in ("conn_z_sup_1", "conn_z_sup_2", "conn_z_sup_3", "conn_z_sup_4"):
        assert set(by_id[cid].keys()) == REQUIRED_CONNECTION_KEYS

    assert by_id["conn_z_sup_1"]["state"] == "OK"
    assert by_id["conn_z_sup_1"]["sync_lag_seconds"] == 15
    assert by_id["conn_z_sup_2"]["state"] == "OK"
    assert by_id["conn_z_sup_2"]["sync_lag_seconds"] == 15
    assert by_id["conn_z_sup_3"]["state"] == "IDLE"
    assert by_id["conn_z_sup_3"]["sync_lag_seconds"] == int((now - stale_167h).total_seconds())
    assert by_id["conn_z_sup_4"]["state"] == "NEEDS_AUTH"
    assert by_id["conn_z_sup_4"]["last_error_code"] == "NEEDS_QR"

    prov = next(p for p in payload["providers"] if p["provider"] == "zalo_ctdozlite")
    assert prov["connections_ok"] == 2
    assert prov["connections_total"] == 4

    assert payload["sse"]["overflow_count"] >= 1
    assert payload["sse"]["reconnect_count"] == 0
    assert payload["sse"]["resync_count"] == 0
