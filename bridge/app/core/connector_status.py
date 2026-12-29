"""Read-only P0.5B admin connector operational status aggregation.

Strictly read-only, admin-only, and served via the dedicated
`GET /api/system/connectors/status` endpoint (never piggybacked onto hot
`/system` or `/api/system/observability` dashboard requests):
- Executes a constant O(1) number of bounded SQL-grouped aggregate queries
  with zero per-connection N+1 lookups.
- Never selects credentials_encrypted, home_dir, task payloads, raw errors,
  raw cursors, or customer/message text, and never exposes raw UINs or
  `account_id` (`acc_zalo_<UIN>`).
- Exposes explicit evidence age (`last_ingress_evidence_at`,
  `last_ingress_evidence_age_seconds`) rather than conflating idle time with
  actual ingress latency; reports latency ONLY from supported measured
  telemetry (`measured_ingress_processing_ms`, `measured_poll_duration_ms`).
- Excludes non-ingress actions (outbound/self/AI messages, historical
  backfills, unacked pushes, private notes, read watermarks, echo events) and
  future timestamps (`> now_utc`) BEFORE selecting evidence.
- Keeps `state`, `ready`, `effective_writable`, and `stopped_reason` mutually
  consistent across blocked owners, `readonly` permissions, offline
  supervisor/manual-poll health, and relay transitions (ignoring stale
  local/supervisor quarantine or poll failures once moved to `DESK_RELAY`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, inspect, literal, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors.zalo_ownership import (
    ZaloConnectionSnapshot,
    ZaloSessionOwnerKind,
    ZaloSessionOwnership,
    classify_zalo_session_owner,
    parse_strict_meta_json,
)
from app.core.desk_health import (
    _ACTIVE_QUEUE_STATUSES,
    _UNCERTAIN_STATUSES,
    _WRITABLE_MESSAGING_PROVIDERS,
    _ConnRow,
    _resolve_attribution,
)
from app.core.desk_sync import DeskSyncEvent
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    ConversationContext,
    ExternalConnection,
    Message,
    SenderOrigin,
    SyncCheckpoint,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.observability_rollout import RolloutConnectionRollback
from app.core.worker import worker_manager

INGRESS_EVIDENCE_WINDOW_HOURS = 24

_CONNECTOR_COMMAND_TYPES: tuple[str, ...] = (
    TaskType.MESSENGER_SEND.value,
    TaskType.ZALO_REACTION.value,
)
_UNRESOLVED_COMMAND_STATUSES: tuple[str, ...] = _ACTIVE_QUEUE_STATUSES + _UNCERTAIN_STATUSES

# Only sources emitted when a connector ingests inbound channel message events.
_CONNECTOR_INGRESS_EVENT_SOURCES: tuple[str, ...] = (
    "zalo_personal",
    "zalo_poll",
    "meta_poll",
    "meta_webhook",
    "meta_webhook_comment",
    "pancake_poll",
    "pancake_webhook",
)

# Controlled allowlist of supervisor stopped/degraded reason codes (ctdozlite_supervisor.py).
_ALLOWED_SUPERVISOR_STOP_REASONS: frozenset[str] = frozenset({
    "RESTORE_QUARANTINE_INVALIDATED",
    "RESTORE_QUARANTINE_ACTIVE",
    "OWNER_DISABLED",
    "CONNECTION_DISABLED",
    "STOP_ALL_ACTIVE",
    "NEEDS_QR",
    "WRONG_UIN",
    "OFFLINE",
    "PROCESS_UNRESPONSIVE",
    "RECOVERY_CAP_REACHED",
    "PORT_OR_HOME_IN_USE",
    "SAME_BOOT_CHILD_RUNNING",
    "LAUNCH_IN_FLIGHT",
    "OWNERSHIP_CHECK_FAILED",
    "UNSUPPORTED_BINARY",
    "UNSUPPORTED_STATUS_CONTRACT",
    "API_AUTH_FAILED",
    "API_KEY_MISSING_OR_INVALID",
    "LAUNCH_FAILED",
    "PORT_PROBE_FAILED",
    "SUPERVISOR_ERROR",
    "RESTART_BACKOFF",
    "CHILD_EXITED",
    "REBOOT_RECOVERY_NOT_ENABLED",
    "HOST_MISMATCH",
    "BOOT_MARKER_UNKNOWN",
    "HOST_ID_UNKNOWN",
    "REBOOT_BINDING_MISMATCH",
    "BINDING_INVALID",
    "MISSING_RECOVERY_EVIDENCE",
    "UNCLEAR_PRIOR_STATE",
    "VALIDATION_STALE_OR_MISSING",
    "REBOOT_STAGGER_WAIT",
    "MANAGED_RUNTIME_ERROR",
})

# Controlled allowlist of P0.5A ownership block reason codes (zalo_ownership.py).
_ALLOWED_OWNERSHIP_REASONS: frozenset[str] = frozenset({
    "OK",
    "CONNECTION_NOT_FOUND",
    "UNSUPPORTED_CONNECTOR",
    "CONNECTION_DISABLED",
    "INVALID_UIN",
    "ACCOUNT_UIN_MISMATCH",
    "META_JSON_INVALID",
    "MALFORMED_RELAY_MODE",
    "AMBIGUOUS_LOCAL_RELAY_SPLIT",
    "AMBIGUOUS_ACCOUNT_AND_UIN",
    "AMBIGUOUS_ACCOUNT_BINDING",
    "AMBIGUOUS_UIN_BINDING",
    "MANAGED_METADATA_INVALID",
    "CONFLICTING_RELAY_AND_MANAGED",
    "INVALID_LOCAL_PORT",
    "LOCAL_PORT_CONFLICT",
    "MANAGED_BINDING_MISMATCH",
})

_SUPERVISOR_STOPPED_STATES: frozenset[str] = frozenset({
    "STOPPED",
    "OFFLINE",
    "CONFLICT",
    "ERROR",
    "NEEDS_QR",
    "WRONG_UIN",
    "BACKOFF",
    "HUNG",
})

_SUPERVISOR_STATE_FALLBACK_REASON: dict[str, str] = {
    "STOPPED": "SUPERVISOR_STOPPED",
    "OFFLINE": "OFFLINE",
    "CONFLICT": "SUPERVISOR_CONFLICT",
    "ERROR": "SUPERVISOR_ERROR",
    "NEEDS_QR": "NEEDS_QR",
    "WRONG_UIN": "WRONG_UIN",
    "BACKOFF": "RESTART_BACKOFF",
    "HUNG": "PROCESS_UNRESPONSIVE",
}

_POLL_STOP_STATE_MAP: dict[str, str] = {
    "NEEDS_QR": "NEEDS_QR",
    "WRONG_UIN": "WRONG_UIN",
    "NEEDS_AUTH": "NEEDS_AUTH",
    "OFFLINE": "OFFLINE",
    "ERROR": "CONNECTOR_ERROR",
}

_NON_READY_STATES: frozenset[str] = frozenset({
    "DISABLED",
    "BLOCKED",
    "STOPPED",
    "OFFLINE",
    "ERROR",
    "NEEDS_AUTH",
    "NEEDS_QR",
    "WRONG_UIN",
    "CONFLICT",
    "BACKOFF",
    "HUNG",
    "STALE",
    "STARTING",
})

_EVIDENCE_PRECEDENCE: dict[str, int] = {
    "host_push": 3,
    "desk_sync_event": 2,
    "zalo_live_push": 1,
}


@dataclass(frozen=True)
class _FullConnRow:
    id: str
    connector_type: str
    label: str
    external_id: str | None
    account_id: str | None
    perm_level: str
    enabled: bool
    status: str
    meta_json: str | None
    health_json: str | None
    last_synced_at: datetime | None


@dataclass(frozen=True)
class _AccRow:
    id: str
    status: str
    stop_flag: bool


def _to_utc(dt: datetime | str | int | float | None) -> datetime | None:
    if dt is None or isinstance(dt, bool):
        return None
    if isinstance(dt, (int, float)):
        if not math.isfinite(float(dt)) or dt <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(dt), tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(dt, str):
        text = dt.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _finite_non_negative_ms(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0:
        return None
    return round(val, 3)


def _compute_age_seconds(now_utc: datetime, event_dt: datetime | None) -> int | None:
    """Compute non-negative age in seconds; reject future timestamps strictly."""
    if event_dt is None or event_dt > now_utc:
        return None
    return int((now_utc - event_dt).total_seconds())


def _perm_allows_write(connector_type: str, perm_level: str) -> bool:
    if connector_type == "pancake_chat":
        return perm_level == "full"
    return perm_level in ("safe", "full")


def _sanitize_supervisor_reason(raw_reason: Any, state: str) -> str:
    code = str(raw_reason or "").strip().upper()
    if code in _ALLOWED_SUPERVISOR_STOP_REASONS:
        return code
    return _SUPERVISOR_STATE_FALLBACK_REASON.get(state, "SUPERVISOR_ERROR")


def _sanitize_ownership_reason(raw_reason: Any) -> str:
    code = str(raw_reason or "").strip().upper()
    if code in _ALLOWED_OWNERSHIP_REASONS:
        return code
    return "OWNERSHIP_BLOCKED"


def _empty_command_bucket() -> dict[str, Any]:
    return {
        "total": 0,
        "active_total": 0,
        "reconcile_total": 0,
        "pending": 0,
        "leased": 0,
        "sending": 0,
        "uncertain": 0,
        "quarantined_restore": 0,
        "oldest_active_dt": None,
        "oldest_reconcile_dt": None,
        "by_type": {t: 0 for t in _CONNECTOR_COMMAND_TYPES},
    }


def _add_command_count(
    bucket: dict[str, Any],
    *,
    task_type: str,
    task_status: str,
    count: int,
    oldest_dt: datetime | None,
) -> None:
    if count <= 0:
        return
    bucket["total"] += count
    if task_type in bucket["by_type"]:
        bucket["by_type"][task_type] += count
    if task_status in _ACTIVE_QUEUE_STATUSES:
        bucket["active_total"] += count
        if task_status == TaskStatus.PENDING.value:
            bucket["pending"] += count
        elif task_status == TaskStatus.LEASED.value:
            bucket["leased"] += count
        elif task_status == TaskStatus.SENDING.value:
            bucket["sending"] += count
        if oldest_dt is not None and (
            bucket["oldest_active_dt"] is None or oldest_dt < bucket["oldest_active_dt"]
        ):
            bucket["oldest_active_dt"] = oldest_dt
    elif task_status in _UNCERTAIN_STATUSES:
        bucket["reconcile_total"] += count
        if task_status == TaskStatus.UNCERTAIN.value:
            bucket["uncertain"] += count
        elif task_status == TaskStatus.QUARANTINED_RESTORE.value:
            bucket["quarantined_restore"] += count
        if oldest_dt is not None and (
            bucket["oldest_reconcile_dt"] is None or oldest_dt < bucket["oldest_reconcile_dt"]
        ):
            bucket["oldest_reconcile_dt"] = oldest_dt


def _serialize_command_bucket(bucket: dict[str, Any], now_utc: datetime) -> dict[str, Any]:
    return {
        "total": int(bucket["total"]),
        "active_total": int(bucket["active_total"]),
        "reconcile_total": int(bucket["reconcile_total"]),
        "pending": int(bucket["pending"]),
        "leased": int(bucket["leased"]),
        "sending": int(bucket["sending"]),
        "uncertain": int(bucket["uncertain"]),
        "quarantined_restore": int(bucket["quarantined_restore"]),
        "oldest_active_age_seconds": _compute_age_seconds(now_utc, bucket["oldest_active_dt"]),
        "oldest_reconcile_age_seconds": _compute_age_seconds(now_utc, bucket["oldest_reconcile_dt"]),
        "by_type": {k: int(v) for k, v in bucket["by_type"].items()},
    }


def _matched_acked_host_push_sample(
    push_info: dict[str, Any] | None,
    now_utc: datetime,
) -> tuple[datetime | None, float | None, datetime | None]:
    """Extract `(last_valid_acked_dt, matched_total_ms, newer_pending_dt)` from host_push.

    - Only acknowledged samples (`acked_samples`) with `received_dt <= now_utc` and
      a non-empty `ack_ready_at` can contribute to acknowledged ingress evidence.
    - Latency (`matched_total_ms`) is derived solely from the winning acknowledged
      sample's own completed stages (`total_ms` finite non-negative, and no malformed
      stage metrics on that sample); unacked pushes or older samples never overwrite it.
    - Pending unacked pushes (`pending_samples`) with `pending_dt <= now_utc` strictly
      newer than `last_valid_acked_dt` are reported separately as `newer_pending_dt`.
    """
    if not isinstance(push_info, dict):
        return None, None, None

    valid_acked: list[tuple[int, datetime, dict[str, Any]]] = []
    raw_acked = push_info.get("acked_samples")
    if isinstance(raw_acked, list):
        for idx, sample in enumerate(raw_acked):
            if not isinstance(sample, dict) or not sample.get("ack_ready_at"):
                continue
            dt = _to_utc(sample.get("received_at"))
            if dt is None or dt > now_utc:
                continue
            stages = sample.get("stages")
            valid_acked.append((idx, dt, stages if isinstance(stages, dict) else {}))

    best_acked_dt: datetime | None = None
    matched_total_ms: float | None = None
    if valid_acked:
        _idx, best_acked_dt, best_stages = max(valid_acked, key=lambda item: (item[1], item[0]))
        total_ms = _finite_non_negative_ms(best_stages.get("total_ms"))
        if total_ms is not None:
            stages_valid = True
            for stage_key in ("lock_wait_ms", "tx_hold_ms", "commit_ms"):
                raw_stage = best_stages.get(stage_key)
                if raw_stage is not None and _finite_non_negative_ms(raw_stage) is None:
                    stages_valid = False
                    break
            if stages_valid:
                matched_total_ms = total_ms

    newer_pending_dt: datetime | None = None
    raw_pending = push_info.get("pending_samples")
    if isinstance(raw_pending, list):
        valid_pending: list[datetime] = []
        for sample in raw_pending:
            if not isinstance(sample, dict):
                continue
            p_dt = _to_utc(sample.get("received_at"))
            if p_dt is None or p_dt > now_utc:
                continue
            if best_acked_dt is None or p_dt > best_acked_dt:
                valid_pending.append(p_dt)
        if valid_pending:
            newer_pending_dt = max(valid_pending)

    return best_acked_dt, matched_total_ms, newer_pending_dt


def _select_valid_ingress_evidence(
    candidates: list[tuple[datetime, str]],
    now_utc: datetime,
) -> tuple[datetime | None, str | None]:
    """Exclude future timestamps BEFORE selecting the freshest valid ingress evidence."""
    valid = [(dt, src) for dt, src in candidates if dt <= now_utc]
    if not valid:
        return None, None
    best_dt, best_src = max(
        valid,
        key=lambda item: (item[0], _EVIDENCE_PRECEDENCE.get(item[1], 0)),
    )
    return best_dt, best_src


def _is_local_poll_fresh(lp: dict[str, Any], now_utc: datetime) -> bool:
    checked = lp.get("checked_at")
    delay = lp.get("retry_seconds", 0)
    if type(checked) is not int or type(delay) is not int or not (0 <= delay <= 60):
        return False
    checked_dt = _to_utc(checked)
    if checked_dt is None or checked_dt > now_utc:
        return False
    age = (now_utc - checked_dt).total_seconds()
    max_age = delay + max(30, 3 * int(settings.connector_sync_interval_seconds))
    return age <= max_age


def _effective_zalo_signals(
    conn: _FullConnRow,
    *,
    ownership: ZaloSessionOwnership | None,
    meta: dict[str, Any],
    health: dict[str, Any],
    raw_live: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Filter live/supervisor/local_poll health strictly to the connection's active mode.

    When a `zalo_ctdozlite` connection transitions to `DESK_RELAY` (or is blocked/disabled),
    stale Mini PC supervisor states (including `RESTORE_QUARANTINE_INVALIDATED`), stale
    `local_poll` failures, and stale in-memory worker poll entries are ignored rather than
    contradicting the active relay mode.
    """
    if conn.connector_type != "zalo_ctdozlite":
        return (raw_live if conn.enabled else None), None, None

    sup_raw = health.get("supervisor")
    sup: dict[str, Any] | None = sup_raw if isinstance(sup_raw, dict) else None
    lp_raw = health.get("local_poll")
    lp: dict[str, Any] | None = lp_raw if isinstance(lp_raw, dict) else None

    if not conn.enabled:
        eff_sup = None
        if (
            meta.get("relay_mode") is not True
            and sup is not None
            and str(sup.get("state") or "").strip().upper() == "STOPPED"
            and str(sup.get("reason") or "").strip().upper() in _ALLOWED_SUPERVISOR_STOP_REASONS
        ):
            eff_sup = sup
        return None, eff_sup, None

    if ownership is None or ownership.owner_kind == ZaloSessionOwnerKind.BLOCKED:
        return None, None, None

    if ownership.owner_kind == ZaloSessionOwnerKind.DESK_RELAY:
        # Desk relay does not run under Mini PC supervisor or local port polling.
        return None, None, None

    # Local modes: SUPERVISED_HEADLESS or LEGACY_LOCAL with an active local port.
    port = ownership.port
    eff_lp = lp if (lp is not None and type(port) is int and lp.get("port") == port) else None

    eff_sup = None
    if sup is not None and type(port) is int and sup.get("port") == port:
        if ownership.owner_kind == ZaloSessionOwnerKind.SUPERVISED_HEADLESS:
            eff_sup = sup
        elif (
            ownership.owner_kind == ZaloSessionOwnerKind.LEGACY_LOCAL
            and str(sup.get("state") or "").strip().upper() == "STOPPED"
            and str(sup.get("reason") or "").strip().upper() == "RESTORE_QUARANTINE_INVALIDATED"
        ):
            eff_sup = sup

    return raw_live, eff_sup, eff_lp


def _local_poll_superseded_by_live_ok(
    eff_live: dict[str, Any] | None,
    eff_lp: dict[str, Any] | None,
    now_utc: datetime,
) -> bool:
    if eff_live is None or str(eff_live.get("state") or "").strip().upper() != "OK":
        return False
    live_ok_dt = _to_utc(eff_live.get("last_success_at"))
    if live_ok_dt is None or live_ok_dt > now_utc:
        return False
    lp_checked_dt = _to_utc(eff_lp.get("checked_at")) if eff_lp is not None else None
    return lp_checked_dt is None or live_ok_dt > lp_checked_dt


def _collect_stopped_reasons(
    conn: _FullConnRow,
    *,
    acc: _AccRow | None,
    stop_all: bool,
    rolled_back: bool,
    ownership: ZaloSessionOwnership | None,
    eff_live: dict[str, Any] | None,
    eff_sup: dict[str, Any] | None,
    eff_lp: dict[str, Any] | None,
    cp_status: str | None,
    now_utc: datetime,
) -> list[str]:
    reasons: list[str] = []

    def _add(code: str | None) -> None:
        if code and code not in reasons:
            reasons.append(code)

    if stop_all:
        _add("STOP_ALL_ACTIVE")
    if rolled_back:
        _add("ROLLED_BACK")

    if not conn.enabled:
        if eff_sup is not None:
            sup_reason_raw = str(eff_sup.get("reason") or "").strip().upper()
            if sup_reason_raw in _ALLOWED_SUPERVISOR_STOP_REASONS:
                _add(sup_reason_raw)
        _add("CONNECTION_DISABLED")

    if (
        ownership is not None
        and ownership.owner_kind == ZaloSessionOwnerKind.BLOCKED
        and (conn.enabled or ownership.reason != "CONNECTION_DISABLED")
    ):
        _add(_sanitize_ownership_reason(ownership.reason))

    if acc is None:
        _add("ACCOUNT_UNLINKED")
    else:
        if acc.stop_flag:
            _add("ACCOUNT_STOPPED")
        if acc.status != AccountStatus.ACTIVE.value:
            _add("ACCOUNT_PAUSED")

    if eff_sup is not None and conn.enabled:
        sup_state = str(eff_sup.get("state") or "").strip().upper()
        if sup_state in _SUPERVISOR_STOPPED_STATES:
            _add(_sanitize_supervisor_reason(eff_sup.get("reason"), sup_state))

    if conn.status == "NEEDS_AUTH":
        _add("NEEDS_AUTH")
    elif conn.status == "ERROR":
        _add("CONNECTION_ERROR")

    if eff_live is not None:
        live_state = str(eff_live.get("state") or "").strip().upper()
        mapped_live = _POLL_STOP_STATE_MAP.get(live_state)
        if mapped_live:
            _add(mapped_live)

    if eff_lp is not None and not _local_poll_superseded_by_live_ok(eff_live, eff_lp, now_utc):
        lp_state = str(eff_lp.get("state") or "").strip().upper()
        mapped_lp = _POLL_STOP_STATE_MAP.get(lp_state)
        if mapped_lp:
            _add(mapped_lp)

    if (
        cp_status == "ERROR"
        and conn.enabled
        and (ownership is None or ownership.owner_kind != ZaloSessionOwnerKind.DESK_RELAY)
        and (eff_live is None or str(eff_live.get("state") or "").strip().upper() != "OK")
    ):
        _add("CONNECTOR_ERROR")

    return reasons


def _resolve_effective_state(
    conn: _FullConnRow,
    *,
    acc: _AccRow | None,
    stop_all: bool,
    rolled_back: bool,
    ownership: ZaloSessionOwnership | None,
    eff_live: dict[str, Any] | None,
    eff_sup: dict[str, Any] | None,
    eff_lp: dict[str, Any] | None,
    cp_status: str | None,
    now_utc: datetime,
) -> str:
    if not conn.enabled:
        return "DISABLED"
    if rolled_back:
        return "STOPPED"
    if ownership is not None and ownership.owner_kind == ZaloSessionOwnerKind.BLOCKED:
        return "BLOCKED"
    if stop_all:
        return "STOPPED"
    if acc is None or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        return "STOPPED"

    if eff_sup is not None:
        sup_state = str(eff_sup.get("state") or "").strip().upper()
        if sup_state in _SUPERVISOR_STOPPED_STATES:
            return sup_state

    if conn.status == "NEEDS_AUTH":
        return "NEEDS_AUTH"
    if conn.status == "ERROR":
        return "ERROR"

    if eff_lp is not None and not _local_poll_superseded_by_live_ok(eff_live, eff_lp, now_utc):
        lp_state = str(eff_lp.get("state") or "").strip().upper()
        if lp_state in _POLL_STOP_STATE_MAP:
            return lp_state

    if eff_live is not None and eff_live.get("state"):
        return str(eff_live["state"]).strip().upper()

    if eff_lp is not None:
        lp_state = str(eff_lp.get("state") or "").strip().upper()
        if lp_state in ("OK", "PARTIAL"):
            return lp_state if _is_local_poll_fresh(eff_lp, now_utc) else "STALE"

    if eff_sup is not None:
        sup_state = str(eff_sup.get("state") or "").strip().upper()
        if sup_state in ("CONNECTED", "STARTING"):
            return sup_state

    if cp_status == "ERROR" and (
        ownership is None or ownership.owner_kind != ZaloSessionOwnerKind.DESK_RELAY
    ):
        return "ERROR"
    if cp_status == "SYNCING":
        return "SYNCING"
    return "IDLE"


def build_admin_connector_status(
    db: Session,
    *,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Assemble strictly read-only, sanitized admin connector operational status (P0.5B)."""
    now_utc = _to_utc(now) if now is not None else utcnow()
    assert now_utc is not None
    stop_all = is_stop_all_enabled(db)

    raw_conn_rows = db.execute(
        select(
            ExternalConnection.id,
            ExternalConnection.connector_type,
            ExternalConnection.label,
            ExternalConnection.external_id,
            ExternalConnection.account_id,
            ExternalConnection.perm_level,
            ExternalConnection.enabled,
            ExternalConnection.status,
            ExternalConnection.meta_json,
            ExternalConnection.health_json,
            ExternalConnection.last_synced_at,
        ).order_by(ExternalConnection.connector_type.asc(), ExternalConnection.id.asc())
    ).all()

    conn_rows: list[_FullConnRow] = [
        _FullConnRow(
            id=str(r.id),
            connector_type=str(r.connector_type or ""),
            label=str(r.label or r.id),
            external_id=r.external_id,
            account_id=r.account_id,
            perm_level=str(r.perm_level or "readonly"),
            enabled=bool(r.enabled),
            status=str(r.status or "UNKNOWN"),
            meta_json=r.meta_json,
            health_json=r.health_json,
            last_synced_at=_to_utc(r.last_synced_at),
        )
        for r in raw_conn_rows
    ]

    attr_conn_rows: list[_ConnRow] = [
        _ConnRow(
            id=c.id,
            connector_type=c.connector_type,
            label=c.label,
            external_id=c.external_id,
            account_id=c.account_id,
            perm_level=c.perm_level,
            enabled=c.enabled,
            status=c.status,
            last_synced_at=c.last_synced_at,
        )
        for c in conn_rows
    ]

    conn_account_ids = sorted({c.account_id for c in conn_rows if c.account_id})
    accounts_map: dict[str, _AccRow] = {}
    if conn_account_ids:
        accounts_map = {
            str(r.id): _AccRow(
                id=str(r.id),
                status=str(r.status or "UNKNOWN"),
                stop_flag=bool(r.stop_flag),
            )
            for r in db.execute(
                select(Account.id, Account.status, Account.stop_flag).where(
                    Account.id.in_(conn_account_ids)
                )
            ).all()
        }

    insp = inspect(db.connection())
    has_ctx = insp.has_table(ConversationContext.__tablename__)
    has_cp = insp.has_table(SyncCheckpoint.__tablename__)
    has_sync_events = insp.has_table(DeskSyncEvent.__tablename__)
    has_rollbacks = insp.has_table(RolloutConnectionRollback.__tablename__)

    checkpoints_by_conn: dict[str, tuple[str, datetime | None]] = {}
    if has_cp and conn_rows:
        conn_types = sorted({c.connector_type for c in conn_rows if c.connector_type})
        for cp in db.execute(
            select(
                SyncCheckpoint.id,
                SyncCheckpoint.source_type,
                SyncCheckpoint.target_id,
                SyncCheckpoint.status,
                SyncCheckpoint.last_synced_at,
            ).where(SyncCheckpoint.source_type.in_(conn_types))
        ).all():
            entry = (str(cp.status or "IDLE"), _to_utc(cp.last_synced_at))
            if cp.target_id:
                checkpoints_by_conn[f"{cp.source_type}:{cp.target_id}"] = entry
            checkpoints_by_conn[str(cp.id)] = entry

    rolled_back_ids: set[str] = set()
    if has_rollbacks and conn_rows:
        for rb in db.execute(
            select(RolloutConnectionRollback.connection_id).where(
                RolloutConnectionRollback.rolled_back.is_(True)
            )
        ).all():
            rolled_back_ids.add(str(rb[0]))

    # P0.5A read-only ownership classification in O(1) DB queries (zero N+1 for disabled rows).
    enabled_zalo_snaps: list[ZaloConnectionSnapshot] = [
        ZaloConnectionSnapshot(
            id=c.id,
            connector_type=c.connector_type,
            enabled=True,
            account_id=c.account_id,
            external_id=c.external_id,
            meta_json=c.meta_json,
        )
        for c in conn_rows
        if c.connector_type == "zalo_ctdozlite" and c.enabled
    ]
    enabled_zalo_by_id = {s.id: s for s in enabled_zalo_snaps}
    ownership_by_id: dict[str, ZaloSessionOwnership] = {}
    for c in conn_rows:
        if c.connector_type != "zalo_ctdozlite":
            continue
        if c.enabled:
            ownership_by_id[c.id] = classify_zalo_session_owner(
                db, enabled_zalo_by_id[c.id], enabled_rows=enabled_zalo_snaps
            )
        else:
            ownership_by_id[c.id] = ZaloSessionOwnership(
                connection_id=c.id,
                account_id=c.account_id or "",
                uin=c.external_id or "",
                owner_kind=ZaloSessionOwnerKind.BLOCKED,
                command_path="NONE",
                receive_path="NONE",
                allows_managed_supervisor=False,
                allows_direct_http=False,
                allows_relay_lease=False,
                port=None,
                binding=None,
                reason="CONNECTION_DISABLED",
                conflicting_connection_ids=(),
            )

    # Bounded, indexed aggregate for direct connector-ingress DeskSyncEvent timestamps:
    # - Bounded to [now_utc - INGRESS_EVIDENCE_WINDOW_HOURS, now_utc] via ix_desk_sync_events_created_at
    # - Excludes future timestamps (> now_utc), non-ingress sources/event types,
    #   outbound/self/AI messages, and historical backfill imports.
    sync_event_ingress_by_conn: dict[str, datetime] = {}
    window_cutoff = now_utc - timedelta(hours=INGRESS_EVIDENCE_WINDOW_HOURS)
    if has_sync_events and attr_conn_rows and conn_account_ids:
        ev_ctx_col: Any = (
            ConversationContext.provider if has_ctx else literal(None).label("ctx_provider")
        )
        ev_stmt = (
            select(
                Conversation.account_id,
                Conversation.external_thread_id,
                ev_ctx_col,
                func.max(DeskSyncEvent.created_at).label("last_created_at"),
            )
            .join(Conversation, DeskSyncEvent.conversation_id == Conversation.id)
            .outerjoin(Message, Message.id == DeskSyncEvent.entity_id)
        )
        if has_ctx:
            ev_stmt = ev_stmt.outerjoin(
                ConversationContext, ConversationContext.conversation_id == Conversation.id
            )
        ev_group_cols: list[Any] = [Conversation.account_id, Conversation.external_thread_id]
        if has_ctx:
            ev_group_cols.append(ConversationContext.provider)
        ev_rows = db.execute(
            ev_stmt.where(
                DeskSyncEvent.event_type == "message.created",
                DeskSyncEvent.source.in_(_CONNECTOR_INGRESS_EVENT_SOURCES),
                DeskSyncEvent.created_at >= window_cutoff,
                DeskSyncEvent.created_at <= now_utc,
                Conversation.account_id.in_(conn_account_ids),
                or_(Message.id.is_(None), Message.sender_origin == SenderOrigin.CUSTOMER.value),
                ~DeskSyncEvent.payload_json.contains('"is_historical": true'),
                ~DeskSyncEvent.payload_json.contains('"is_historical":true'),
            ).group_by(*ev_group_cols)
        ).all()
        for row in ev_rows:
            ev_dt = _to_utc(row.last_created_at)
            if ev_dt is None or ev_dt > now_utc:
                continue
            cid, _provider = _resolve_attribution(
                row.account_id, row.external_thread_id, row[2], attr_conn_rows
            )
            if cid is not None and (
                cid not in sync_event_ingress_by_conn or ev_dt > sync_event_ingress_by_conn[cid]
            ):
                sync_event_ingress_by_conn[cid] = ev_dt

    # Single SQL-grouped aggregate for unresolved connector outbound commands
    # (MESSENGER_SEND + ZALO_REACTION across PENDING/LEASED/SENDING/UNCERTAIN/QUARANTINED_RESTORE).
    task_ctx_col: Any = (
        ConversationContext.provider if has_ctx else literal(None).label("ctx_provider")
    )
    task_stmt = (
        select(
            Task.type,
            Task.status,
            Conversation.account_id,
            Conversation.external_thread_id,
            task_ctx_col,
            func.count(Task.id).label("cnt"),
            func.min(Task.created_at).label("oldest_created_at"),
        )
        .outerjoin(Conversation, Task.conversation_id == Conversation.id)
    )
    if has_ctx:
        task_stmt = task_stmt.outerjoin(
            ConversationContext, ConversationContext.conversation_id == Conversation.id
        )
    task_group_cols: list[Any] = [
        Task.type,
        Task.status,
        Conversation.account_id,
        Conversation.external_thread_id,
    ]
    if has_ctx:
        task_group_cols.append(ConversationContext.provider)
    task_rows = db.execute(
        task_stmt.where(
            Task.type.in_(_CONNECTOR_COMMAND_TYPES),
            Task.status.in_(_UNRESOLVED_COMMAND_STATUSES),
        ).group_by(*task_group_cols)
    ).all()

    conn_cmd_buckets: dict[str, dict[str, Any]] = {c.id: _empty_command_bucket() for c in conn_rows}
    global_cmd_bucket = _empty_command_bucket()
    unattributed_active = 0
    unattributed_reconcile = 0

    for t_row in task_rows:
        cnt = int(t_row.cnt or 0)
        if cnt <= 0:
            continue
        t_type = str(t_row.type or "")
        t_status = str(t_row.status or "")
        oldest_dt = _to_utc(t_row.oldest_created_at)
        _add_command_count(
            global_cmd_bucket,
            task_type=t_type,
            task_status=t_status,
            count=cnt,
            oldest_dt=oldest_dt,
        )
        cid, _provider = _resolve_attribution(
            t_row.account_id, t_row.external_thread_id, t_row[4], attr_conn_rows
        )
        if cid is not None and cid in conn_cmd_buckets:
            _add_command_count(
                conn_cmd_buckets[cid],
                task_type=t_type,
                task_status=t_status,
                count=cnt,
                oldest_dt=oldest_dt,
            )
        else:
            if t_status in _ACTIVE_QUEUE_STATUSES:
                unattributed_active += cnt
            elif t_status in _UNCERTAIN_STATUSES:
                unattributed_reconcile += cnt

    from app.connectors import zalo_live_pool
    from app.core.mini_pc import get_host_push_snapshot

    live_health = worker_manager.channel_health_snapshot()
    host_push_map = get_host_push_snapshot()

    connections_out: list[dict[str, Any]] = []
    enabled_count = 0
    ready_count = 0
    writable_count = 0
    stopped_or_blocked_count = 0

    for conn in conn_rows:
        if conn.enabled:
            enabled_count += 1
        acc = accounts_map.get(conn.account_id) if conn.account_id else None
        ownership = ownership_by_id.get(conn.id)
        cp_val = checkpoints_by_conn.get(f"{conn.connector_type}:{conn.id}")
        cp_status, cp_synced_at = cp_val if cp_val is not None else (None, None)

        meta_parsed, _meta_err = parse_strict_meta_json(conn.meta_json)
        meta: dict[str, Any] = meta_parsed if meta_parsed is not None else {}
        health_parsed, _health_err = parse_strict_meta_json(conn.health_json)
        health: dict[str, Any] = health_parsed if health_parsed is not None else {}

        eff_live, eff_sup, eff_lp = _effective_zalo_signals(
            conn,
            ownership=ownership,
            meta=meta,
            health=health,
            raw_live=live_health.get(conn.id),
        )

        # Direct acknowledged ingress evidence ONLY (unacked pushes and future timestamps excluded).
        ingress_candidates: list[tuple[datetime, str]] = []
        acked_push_processing_ms: float | None = None
        pending_ingress_dt: datetime | None = None
        if conn.connector_type == "zalo_ctdozlite":
            acked_push_dt, acked_push_processing_ms, pending_ingress_dt = _matched_acked_host_push_sample(
                host_push_map.get(conn.id),
                now_utc,
            )
            if acked_push_dt is not None:
                ingress_candidates.append((acked_push_dt, "host_push"))
        ev_dt = sync_event_ingress_by_conn.get(conn.id)
        if ev_dt is not None and ev_dt <= now_utc:
            ingress_candidates.append((ev_dt, "desk_sync_event"))
        if conn.connector_type == "zalo_personal":
            live_pool_status = zalo_live_pool.get_status(conn.id)
            if int(live_pool_status.get("push_seq") or 0) > 0:
                lp_dt = _to_utc(live_pool_status.get("last_push_at"))
                if lp_dt is not None and lp_dt <= now_utc:
                    ingress_candidates.append((lp_dt, "zalo_live_push"))

        last_ingress_dt, ingress_source = _select_valid_ingress_evidence(ingress_candidates, now_utc)
        last_ingress_at = last_ingress_dt.isoformat() if last_ingress_dt is not None else None
        last_ingress_age_seconds = _compute_age_seconds(now_utc, last_ingress_dt)
        # Latency must match the selected completed acknowledged ingress sample only.
        measured_ingress_processing_ms = (
            acked_push_processing_ms if ingress_source == "host_push" else None
        )
        pending_ingress_at = pending_ingress_dt.isoformat() if pending_ingress_dt is not None else None
        pending_ingress_age_seconds = _compute_age_seconds(now_utc, pending_ingress_dt)

        # Measured poll round-trip duration ONLY from actual fresh measured telemetry.
        measured_poll_duration_ms: float | None = None
        if eff_live is not None and str(eff_live.get("state") or "").strip().upper() != "STALE":
            measured_poll_duration_ms = _finite_non_negative_ms(eff_live.get("duration_ms"))
        elif eff_lp is not None and _is_local_poll_fresh(eff_lp, now_utc):
            measured_poll_duration_ms = _finite_non_negative_ms(eff_lp.get("duration_ms"))

        # Last sync timestamp & explicit age (excluding future timestamps).
        sync_candidates = [
            dt
            for dt in (
                _to_utc(eff_live.get("last_success_at")) if eff_live is not None else None,
                conn.last_synced_at,
                cp_synced_at,
            )
            if dt is not None and dt <= now_utc
        ]
        last_sync_dt = max(sync_candidates) if sync_candidates else None
        last_sync_at = last_sync_dt.isoformat() if last_sync_dt is not None else None
        last_sync_age_seconds = _compute_age_seconds(now_utc, last_sync_dt)

        rolled_back = conn.id in rolled_back_ids
        stopped_reasons = _collect_stopped_reasons(
            conn,
            acc=acc,
            stop_all=stop_all,
            rolled_back=rolled_back,
            ownership=ownership,
            eff_live=eff_live,
            eff_sup=eff_sup,
            eff_lp=eff_lp,
            cp_status=cp_status,
            now_utc=now_utc,
        )
        stopped_reason = stopped_reasons[0] if stopped_reasons else None
        if stopped_reason is not None:
            stopped_or_blocked_count += 1

        state = _resolve_effective_state(
            conn,
            acc=acc,
            stop_all=stop_all,
            rolled_back=rolled_back,
            ownership=ownership,
            eff_live=eff_live,
            eff_sup=eff_sup,
            eff_lp=eff_lp,
            cp_status=cp_status,
            now_utc=now_utc,
        )
        is_zalo_blocked = ownership is not None and ownership.owner_kind == ZaloSessionOwnerKind.BLOCKED
        ready = bool(
            not stop_all
            and not rolled_back
            and conn.enabled
            and conn.status == "CONNECTED"
            and acc is not None
            and not acc.stop_flag
            and acc.status == AccountStatus.ACTIVE.value
            and not is_zalo_blocked
            and stopped_reason is None
            and state not in _NON_READY_STATES
        )
        effective_writable = bool(
            ready
            and conn.connector_type in _WRITABLE_MESSAGING_PROVIDERS
            and _perm_allows_write(conn.connector_type, conn.perm_level)
        )
        if ready:
            ready_count += 1
        if effective_writable:
            writable_count += 1

        ownership_out: dict[str, Any] | None = None
        if ownership is not None:
            ownership_out = {
                "owner_kind": ownership.owner_kind.value,
                "command_path": ownership.command_path,
                "receive_path": ownership.receive_path,
                "reason": _sanitize_ownership_reason(ownership.reason),
                "conflicting_connection_ids": list(ownership.conflicting_connection_ids),
            }

        connections_out.append({
            "id": conn.id,
            "provider": conn.connector_type,
            "label": conn.label,
            "perm_level": conn.perm_level,
            "enabled": conn.enabled,
            "status": conn.status,
            "state": state,
            "ready": ready,
            "effective_writable": effective_writable,
            "session_ownership": ownership_out,
            "last_ingress_evidence_at": last_ingress_at,
            "last_ingress_evidence_age_seconds": last_ingress_age_seconds,
            "ingress_evidence_source": ingress_source,
            "pending_ingress_at": pending_ingress_at,
            "pending_ingress_age_seconds": pending_ingress_age_seconds,
            "measured_ingress_processing_ms": measured_ingress_processing_ms,
            "measured_poll_duration_ms": measured_poll_duration_ms,
            "last_sync_at": last_sync_at,
            "last_sync_age_seconds": last_sync_age_seconds,
            "stopped_reason": stopped_reason,
            "stopped_reasons": stopped_reasons,
            "unresolved_commands": _serialize_command_bucket(conn_cmd_buckets[conn.id], now_utc),
        })

    global_cmds_out = _serialize_command_bucket(global_cmd_bucket, now_utc)
    global_cmds_out["unattributed_total"] = unattributed_active + unattributed_reconcile
    global_cmds_out["unattributed_active"] = unattributed_active
    global_cmds_out["unattributed_reconcile"] = unattributed_reconcile

    return {
        "ok": True,
        "generated_at": now_utc.isoformat(),
        "stop_all": stop_all,
        "process_role": settings.bridge_process_role,
        "ingress_evidence_window_hours": INGRESS_EVIDENCE_WINDOW_HOURS,
        "summary": {
            "connections_total": len(connections_out),
            "connections_enabled": enabled_count,
            "connections_ready": ready_count,
            "connections_writable": writable_count,
            "connections_stopped_or_blocked": stopped_or_blocked_count,
            "unresolved_commands": global_cmds_out,
        },
        "connections": connections_out,
    }
