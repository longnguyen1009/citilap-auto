"""Read-only P4 Desk observability & health metrics aggregation.

Strictly read-only: executes bounded SQL-grouped queries against existing tables
and reads bounded in-memory worker/SSE counters without network calls, probes,
mutations, giant IN-lists, or raw error/secret/PII exposure.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, inspect, literal, select
from sqlalchemy.orm import Session

from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    ConversationContext,
    ExternalConnection,
    OutboundDispatch,
    SyncCheckpoint,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.realtime_bus import get_sse_metrics
from app.core.worker import BackgroundWorkerManager, worker_manager

RECEIPT_WINDOW_HOURS = 24

_ACTIVE_QUEUE_STATUSES = (
    TaskStatus.PENDING.value,
    TaskStatus.LEASED.value,
    TaskStatus.SENDING.value,
)
_UNCERTAIN_STATUSES = (
    TaskStatus.UNCERTAIN.value,
    TaskStatus.QUARANTINED_RESTORE.value,
)
_QUERY_TASK_STATUSES = _ACTIVE_QUEUE_STATUSES + _UNCERTAIN_STATUSES

_PREFIX_TO_CONNECTOR_TYPES: dict[str, tuple[str, ...]] = {
    "meta_msg": ("meta_page",),
    "meta_cmt": ("meta_page",),
    "meta": ("meta_page",),
    "pancake": ("pancake_chat",),
    "zalo": ("zalo_ctdozlite", "zalo_personal"),
    "zalo_oa": ("zalo_oa",),
    "tiktok": ("tiktok_business",),
}
_WRITABLE_MESSAGING_PROVIDERS = frozenset({
    "meta_page",
    "pancake_chat",
    "zalo_personal",
    "zalo_ctdozlite",
    "zalo_oa",
})


@dataclass(frozen=True)
class _ConnRow:
    id: str
    connector_type: str
    label: str
    external_id: str | None
    account_id: str | None
    perm_level: str
    enabled: bool
    status: str
    last_synced_at: datetime | None
    meta_json: str | None = None
    health_json: str | None = None


def _safe_json_obj(raw: str | None) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _epoch_to_utc(raw: Any) -> datetime | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        return datetime.fromtimestamp(val, tz=UTC)
    if isinstance(raw, str):
        return _to_utc(raw)
    return None


@dataclass(frozen=True)
class _AccountRow:
    id: str
    status: str
    stop_flag: bool


def _to_utc(dt: datetime | str | None) -> datetime | None:
    if dt is None:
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


def hash_opaque_cursor(raw_cursor: str | None) -> str | None:
    """Hash a raw sync cursor into a short opaque token so raw cursors never leave the server."""
    if not raw_cursor:
        return None
    clean = raw_cursor.strip()
    if not clean:
        return None
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


def normalize_error_code(raw: Any) -> str | None:
    """Delegate to strict non-secret error code normalization."""
    return BackgroundWorkerManager.normalize_health_error_code(raw)


def _percentile_ms(samples: list[int], pct: float) -> int | None:
    ordered = sorted(int(v) for v in samples if v is not None and int(v) >= 0)
    if not ordered:
        return None
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _resolve_attribution(
    account_id: str | None,
    external_thread_id: str | None,
    ctx_provider: str | None,
    connections: list[_ConnRow],
) -> tuple[str | None, str | None]:
    """Resolve `(connection_id, provider)` strictly without misattributing multi-connection rows."""
    ext_tid = (external_thread_id or "").strip()
    if not account_id or not ext_tid:
        return None, None
    prefix, _, tail = ext_tid.partition(":")
    ref, _, _peer = tail.partition(":")
    kinds = _PREFIX_TO_CONNECTOR_TYPES.get(prefix, ())

    if kinds and ref:
        matches = [
            c
            for c in connections
            if c.connector_type in kinds
            and c.account_id == account_id
            and (c.id == ref or (prefix != "zalo" and c.external_id == ref))
        ]
        if len(matches) == 1:
            return matches[0].id, matches[0].connector_type
        if len(matches) > 1:
            uniq_providers = {c.connector_type for c in matches}
            return None, (next(iter(uniq_providers)) if len(uniq_providers) == 1 else None)

    if len(kinds) == 1:
        return None, kinds[0]
    if prefix == "zalo":
        if ctx_provider == "ctdozlite":
            return None, "zalo_ctdozlite"
        if ctx_provider in ("zalo_personal", "zalo_ctdozlite"):
            return None, ctx_provider
    return None, None


def _is_effective_writable(
    conn: _ConnRow,
    acc: _AccountRow | None,
    *,
    stop_all: bool,
) -> bool:
    return bool(
        not stop_all
        and conn.enabled
        and conn.connector_type in _WRITABLE_MESSAGING_PROVIDERS
        and conn.status == "CONNECTED"
        and acc is not None
        and not acc.stop_flag
        and acc.status == AccountStatus.ACTIVE.value
    )


def _compute_rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _compute_dedup_rate(ingested: int | None, deduped: int | None) -> float | None:
    if ingested is None or deduped is None:
        return None
    return _compute_rate(deduped, ingested + deduped)


def desk_health(
    db: Session,
    *,
    now: datetime | None = None,
    allowed_account_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Assemble read-only P4 Desk health metrics across connections, providers, queue, and SSE."""
    now_utc = _to_utc(now) if now is not None else utcnow()
    assert now_utc is not None
    stop_all = is_stop_all_enabled(db)
    allowed_set = set(allowed_account_ids) if allowed_account_ids is not None else None

    conn_query = select(
        ExternalConnection.id,
        ExternalConnection.connector_type,
        ExternalConnection.label,
        ExternalConnection.external_id,
        ExternalConnection.account_id,
        ExternalConnection.perm_level,
        ExternalConnection.enabled,
        ExternalConnection.status,
        ExternalConnection.last_synced_at,
        ExternalConnection.meta_json,
        ExternalConnection.health_json,
    )
    if allowed_set is not None:
        if not allowed_set:
            conn_rows = []
        else:
            conn_rows = [
                _ConnRow(
                    id=c_row.id,
                    connector_type=c_row.connector_type,
                    label=c_row.label or c_row.id,
                    external_id=c_row.external_id,
                    account_id=c_row.account_id,
                    perm_level=c_row.perm_level or "readonly",
                    enabled=bool(c_row.enabled),
                    status=c_row.status or "UNKNOWN",
                    last_synced_at=_to_utc(c_row.last_synced_at),
                    meta_json=c_row.meta_json,
                    health_json=c_row.health_json,
                )
                for c_row in db.execute(
                    conn_query.where(ExternalConnection.account_id.in_(list(allowed_set))).order_by(
                        ExternalConnection.connector_type.asc(), ExternalConnection.id.asc()
                    )
                ).all()
            ]
    else:
        conn_rows = [
            _ConnRow(
                id=c_row.id,
                connector_type=c_row.connector_type,
                label=c_row.label or c_row.id,
                external_id=c_row.external_id,
                account_id=c_row.account_id,
                perm_level=c_row.perm_level or "readonly",
                enabled=bool(c_row.enabled),
                status=c_row.status or "UNKNOWN",
                last_synced_at=_to_utc(c_row.last_synced_at),
                meta_json=c_row.meta_json,
                health_json=c_row.health_json,
            )
            for c_row in db.execute(
                conn_query.order_by(ExternalConnection.connector_type.asc(), ExternalConnection.id.asc())
            ).all()
        ]

    accounts_map: dict[str, _AccountRow] = {
        acc_row.id: _AccountRow(
            id=acc_row.id,
            status=acc_row.status or "UNKNOWN",
            stop_flag=bool(acc_row.stop_flag),
        )
        for acc_row in db.execute(
            select(Account.id, Account.status, Account.stop_flag)
            .join(ExternalConnection, ExternalConnection.account_id == Account.id)
            .distinct()
        ).all()
    }

    insp = inspect(db.connection())
    checkpoints_by_conn: dict[str, tuple[str, str | None, datetime | None, str | None]] = {}
    if insp.has_table(SyncCheckpoint.__tablename__):
        for cp_row in db.execute(
            select(
                SyncCheckpoint.id,
                SyncCheckpoint.source_type,
                SyncCheckpoint.target_id,
                SyncCheckpoint.status,
                SyncCheckpoint.last_cursor,
                SyncCheckpoint.last_synced_at,
                SyncCheckpoint.last_error,
            )
        ).all():
            cp_entry = (
                cp_row.status or "IDLE",
                cp_row.last_cursor,
                _to_utc(cp_row.last_synced_at),
                cp_row.last_error,
            )
            if cp_row.target_id:
                checkpoints_by_conn[f"{cp_row.source_type}:{cp_row.target_id}"] = cp_entry
            checkpoints_by_conn[cp_row.id] = cp_entry

    has_ctx = insp.has_table(ConversationContext.__tablename__)

    # SQL-grouped active/uncertain MESSENGER_SEND tasks (zero task-ID fanout, zero IN-lists).
    task_ctx_col: Any = ConversationContext.provider if has_ctx else literal(None).label("ctx_provider")
    task_stmt = (
        select(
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
    task_group_cols: list[Any] = [Task.status, Conversation.account_id, Conversation.external_thread_id]
    if has_ctx:
        task_group_cols.append(ConversationContext.provider)
    task_groups: list[Any]
    if allowed_set is not None and not allowed_set:
        task_groups = []
    else:
        task_where = [
            Task.type == TaskType.MESSENGER_SEND.value,
            Task.status.in_(_QUERY_TASK_STATUSES),
        ]
        if allowed_set is not None:
            task_where.append(Task.account_id.in_(list(allowed_set)))
        task_groups = list(
            db.execute(
                task_stmt.where(*task_where).group_by(*task_group_cols)
            ).all()
        )

    conn_queue_depth: dict[str, int] = {c.id: 0 for c in conn_rows}
    conn_oldest_dt: dict[str, datetime] = {}
    conn_uncertain: dict[str, int] = {c.id: 0 for c in conn_rows}
    prov_queue_depth: dict[str, int] = {}
    prov_oldest_dt: dict[str, datetime] = {}
    prov_uncertain: dict[str, int] = {}

    pending_cnt = 0
    leased_cnt = 0
    sending_cnt = 0
    uncertain_total = 0
    quarantined_total = 0
    unattributed_queue = 0
    unattributed_uncertain = 0
    global_oldest_dt: datetime | None = None

    for t_row in task_groups:
        cnt = int(t_row.cnt or 0)
        if cnt <= 0:
            continue
        cid, provider = _resolve_attribution(
            t_row.account_id, t_row.external_thread_id, t_row[3], conn_rows
        )
        oldest_utc = _to_utc(t_row.oldest_created_at)

        if t_row.status in _ACTIVE_QUEUE_STATUSES:
            if t_row.status == TaskStatus.PENDING.value:
                pending_cnt += cnt
            elif t_row.status == TaskStatus.LEASED.value:
                leased_cnt += cnt
            else:
                sending_cnt += cnt
            if oldest_utc is not None and (global_oldest_dt is None or oldest_utc < global_oldest_dt):
                global_oldest_dt = oldest_utc
            if cid is not None:
                conn_queue_depth[cid] = conn_queue_depth.get(cid, 0) + cnt
                if oldest_utc is not None and (cid not in conn_oldest_dt or oldest_utc < conn_oldest_dt[cid]):
                    conn_oldest_dt[cid] = oldest_utc
            else:
                unattributed_queue += cnt
            if provider is not None:
                prov_queue_depth[provider] = prov_queue_depth.get(provider, 0) + cnt
                if oldest_utc is not None and (
                    provider not in prov_oldest_dt or oldest_utc < prov_oldest_dt[provider]
                ):
                    prov_oldest_dt[provider] = oldest_utc
        elif t_row.status in _UNCERTAIN_STATUSES:
            uncertain_total += cnt
            if t_row.status == TaskStatus.QUARANTINED_RESTORE.value:
                quarantined_total += cnt
            if cid is not None:
                conn_uncertain[cid] = conn_uncertain.get(cid, 0) + cnt
            else:
                unattributed_uncertain += cnt
            if provider is not None:
                prov_uncertain[provider] = prov_uncertain.get(provider, 0) + cnt

    # SQL-grouped OutboundDispatch receipts over the bounded 24h window (MESSENGER_SEND only).
    window_cutoff = now_utc - timedelta(hours=RECEIPT_WINDOW_HOURS)
    norm_status_expr = func.lower(func.trim(OutboundDispatch.delivery_status))
    has_receipt_expr = case(
        (
            and_(
                norm_status_expr == "sent",
                OutboundDispatch.external_msg_id.is_not(None),
                func.trim(OutboundDispatch.external_msg_id) != "",
                func.lower(func.trim(OutboundDispatch.external_msg_id)).notin_(
                    ("none", "null", "undefined")
                ),
            ),
            1,
        ),
        else_=0,
    )
    disp_ctx_col: Any = ConversationContext.provider if has_ctx else literal(None).label("ctx_provider")
    disp_stmt = (
        select(
            norm_status_expr.label("delivery_status"),
            Conversation.account_id,
            Conversation.external_thread_id,
            disp_ctx_col,
            func.count(OutboundDispatch.dispatch_id).label("cnt"),
            func.sum(has_receipt_expr).label("confirmed_cnt"),
        )
        .join(Task, OutboundDispatch.task_id == Task.id)
        .outerjoin(Conversation, Task.conversation_id == Conversation.id)
    )
    if has_ctx:
        disp_stmt = disp_stmt.outerjoin(
            ConversationContext, ConversationContext.conversation_id == Conversation.id
        )
    disp_group_cols: list[Any] = [norm_status_expr, Conversation.account_id, Conversation.external_thread_id]
    if has_ctx:
        disp_group_cols.append(ConversationContext.provider)
    dispatch_groups: list[Any]
    if allowed_set is not None and not allowed_set:
        dispatch_groups = []
    else:
        disp_where = [
            Task.type == TaskType.MESSENGER_SEND.value,
            OutboundDispatch.created_at >= window_cutoff,
        ]
        if allowed_set is not None:
            disp_where.append(Task.account_id.in_(list(allowed_set)))
        dispatch_groups = list(
            db.execute(
                disp_stmt.where(*disp_where).group_by(*disp_group_cols)
            ).all()
        )

    conn_receipt_confirmed: dict[str, int] = {c.id: 0 for c in conn_rows}
    conn_receipt_terminal: dict[str, int] = {c.id: 0 for c in conn_rows}
    prov_receipt_confirmed: dict[str, int] = {}
    prov_receipt_terminal: dict[str, int] = {}
    receipt_counts = {
        "queued": 0,
        "sending": 0,
        "sent": 0,
        "failed": 0,
        "uncertain": 0,
        "sent_with_receipt": 0,
    }
    global_receipt_terminal = 0

    for d_row in dispatch_groups:
        cnt = int(d_row.cnt or 0)
        confirmed = int(d_row.confirmed_cnt or 0)
        if cnt <= 0:
            continue
        status = str(d_row.delivery_status or "")
        if status in receipt_counts:
            receipt_counts[status] += cnt
        receipt_counts["sent_with_receipt"] += confirmed
        if status in ("sent", "failed", "uncertain"):
            global_receipt_terminal += cnt
            cid, provider = _resolve_attribution(
                d_row.account_id, d_row.external_thread_id, d_row[3], conn_rows
            )
            if cid is not None:
                conn_receipt_terminal[cid] = conn_receipt_terminal.get(cid, 0) + cnt
                conn_receipt_confirmed[cid] = conn_receipt_confirmed.get(cid, 0) + confirmed
            if provider is not None:
                prov_receipt_terminal[provider] = prov_receipt_terminal.get(provider, 0) + cnt
                prov_receipt_confirmed[provider] = prov_receipt_confirmed.get(provider, 0) + confirmed

    live_health = worker_manager.channel_health_snapshot()
    sse_metrics = get_sse_metrics()

    connections_out: list[dict[str, Any]] = []
    provider_buckets: dict[str, dict[str, Any]] = {}

    for conn in conn_rows:
        acc = accounts_map.get(conn.account_id) if conn.account_id else None
        live = live_health.get(conn.id)
        cp_val = checkpoints_by_conn.get(f"{conn.connector_type}:{conn.id}")
        cp_status, cp_cursor, cp_synced_at, cp_error = cp_val if cp_val is not None else (None, None, None, None)

        health_obj = _safe_json_obj(conn.health_json) if conn.connector_type == "zalo_ctdozlite" else {}
        sup_obj = health_obj.get("supervisor") if isinstance(health_obj.get("supervisor"), dict) else {}
        lp_obj = health_obj.get("local_poll") if isinstance(health_obj.get("local_poll"), dict) else {}
        sup_state = str(sup_obj.get("state") or "").strip().upper()
        sup_reason = str(sup_obj.get("reason") or "").strip().upper()
        sup_checked_dt = _epoch_to_utc(sup_obj.get("last_validated_at")) or _epoch_to_utc(sup_obj.get("checked_at"))
        lp_state = str(lp_obj.get("state") or "").strip().upper()
        lp_checked_dt = _epoch_to_utc(lp_obj.get("checked_at"))
        sup_fresh_ok = (
            conn.connector_type == "zalo_ctdozlite"
            and sup_state == "CONNECTED"
            and not sup_reason
            and sup_checked_dt is not None
            and (now_utc - sup_checked_dt).total_seconds() <= 300
        )
        lp_fresh_ok = (
            conn.connector_type == "zalo_ctdozlite"
            and lp_state == "OK"
            and lp_checked_dt is not None
            and (now_utc - lp_checked_dt).total_seconds() <= 300
        )

        if not conn.enabled:
            state = "DISABLED"
        elif live is not None:
            state = str(live["state"])
        elif conn.status == "NEEDS_AUTH" or sup_state == "NEEDS_QR" or lp_state == "NEEDS_QR":
            state = "NEEDS_AUTH"
        elif (
            conn.status == "ERROR"
            or cp_status == "ERROR"
            or sup_state in ("WRONG_UIN", "ERROR")
            or lp_state in ("WRONG_UIN", "ERROR")
        ):
            state = "ERROR"
        elif sup_fresh_ok or lp_fresh_ok:
            state = "OK"
        elif cp_status == "SYNCING":
            state = "SYNCING"
        else:
            state = "IDLE"

        success_candidates = [
            dt
            for dt in (
                _to_utc(live.get("last_success_at")) if live is not None else None,
                conn.last_synced_at,
                cp_synced_at,
                sup_checked_dt if sup_fresh_ok else None,
                lp_checked_dt if lp_fresh_ok else None,
            )
            if dt is not None
        ]
        last_success_dt = max(success_candidates) if success_candidates else None
        last_success_at = last_success_dt.isoformat() if last_success_dt is not None else None

        if last_success_dt is not None:
            sync_lag_seconds: int | None = max(0, int((now_utc - last_success_dt).total_seconds()))
        elif live is not None and live.get("age") is not None:
            sync_lag_seconds = max(0, int(live["age"]))
        else:
            sync_lag_seconds = None

        last_error_code: str | None = None
        if live is not None and live.get("last_error_code"):
            last_error_code = normalize_error_code(live["last_error_code"])
        elif sup_state in ("NEEDS_QR", "WRONG_UIN", "ERROR"):
            last_error_code = normalize_error_code(sup_reason or sup_state)
        elif lp_state in ("NEEDS_QR", "WRONG_UIN", "ERROR"):
            last_error_code = normalize_error_code(lp_state)
        elif (cp_status == "ERROR" or conn.status == "ERROR") and cp_error:
            last_error_code = normalize_error_code(cp_error)
        elif conn.status == "NEEDS_AUTH":
            last_error_code = "NEEDS_AUTH"
        elif conn.status == "ERROR":
            last_error_code = "CONNECTION_ERROR"

        durations = list(live["durations_ms"]) if live is not None else []
        ingested = live.get("ingested_count") if live is not None else None
        deduped = live.get("deduped_count") if live is not None else None
        oldest_dt = conn_oldest_dt.get(conn.id)
        writable = _is_effective_writable(conn, acc, stop_all=stop_all)

        connections_out.append({
            "id": conn.id,
            "provider": conn.connector_type,
            "label": conn.label,
            "status": conn.status,
            "state": state,
            "perm_level": conn.perm_level,
            "effective_writable": writable,
            "last_success_at": last_success_at,
            "sync_lag_seconds": sync_lag_seconds,
            "cursor": hash_opaque_cursor(cp_cursor),
            "last_error_code": last_error_code,
            "p50_ms": _percentile_ms(durations, 50.0),
            "p95_ms": _percentile_ms(durations, 95.0),
            "queue_depth": conn_queue_depth.get(conn.id, 0),
            "oldest_queue_age_seconds": (
                max(0, int((now_utc - oldest_dt).total_seconds())) if oldest_dt is not None else None
            ),
            "uncertain_count": conn_uncertain.get(conn.id, 0),
            "receipt_rate": _compute_rate(
                conn_receipt_confirmed.get(conn.id, 0),
                conn_receipt_terminal.get(conn.id, 0),
            ),
            "dedup_rate": _compute_dedup_rate(ingested, deduped),
        })

        bucket = provider_buckets.setdefault(
            conn.connector_type,
            {
                "connections_total": 0,
                "connections_enabled": 0,
                "connections_ok": 0,
                "connections_writable": 0,
                "lags": [],
                "durations": [],
                "ingested": 0,
                "deduped": 0,
                "has_dedup": False,
            },
        )
        bucket["connections_total"] += 1
        if conn.enabled:
            bucket["connections_enabled"] += 1
        if state == "OK":
            bucket["connections_ok"] += 1
        if writable:
            bucket["connections_writable"] += 1
        if sync_lag_seconds is not None:
            bucket["lags"].append(sync_lag_seconds)
        if durations:
            bucket["durations"].extend(durations)
        if ingested is not None and deduped is not None:
            bucket["ingested"] += ingested
            bucket["deduped"] += deduped
            bucket["has_dedup"] = True

    all_provider_names = sorted(
        set(provider_buckets.keys())
        | set(prov_queue_depth.keys())
        | set(prov_uncertain.keys())
        | set(prov_receipt_terminal.keys())
    )
    providers_out: list[dict[str, Any]] = []
    for pname in all_provider_names:
        b = provider_buckets.get(pname)
        p_oldest = prov_oldest_dt.get(pname)
        providers_out.append({
            "provider": pname,
            "connections_total": b["connections_total"] if b else 0,
            "connections_enabled": b["connections_enabled"] if b else 0,
            "connections_ok": b["connections_ok"] if b else 0,
            "connections_writable": b["connections_writable"] if b else 0,
            "max_sync_lag_seconds": max(b["lags"]) if (b and b["lags"]) else None,
            "p50_ms": _percentile_ms(b["durations"], 50.0) if b else None,
            "p95_ms": _percentile_ms(b["durations"], 95.0) if b else None,
            "queue_depth": prov_queue_depth.get(pname, 0),
            "oldest_queue_age_seconds": (
                max(0, int((now_utc - p_oldest).total_seconds())) if p_oldest is not None else None
            ),
            "uncertain_count": prov_uncertain.get(pname, 0),
            "receipt_rate": _compute_rate(
                prov_receipt_confirmed.get(pname, 0),
                prov_receipt_terminal.get(pname, 0),
            ),
            "dedup_rate": _compute_dedup_rate(b["ingested"], b["deduped"]) if (b and b["has_dedup"]) else None,
        })

    return {
        "ok": True,
        "generated_at": now_utc.isoformat(),
        "stop_all": stop_all,
        "latest_seq": sse_metrics["latest_seq"],
        "sse": {
            "active_subscribers": sse_metrics["active_subscribers"],
            "active_realtime_subscribers": sse_metrics["active_realtime_subscribers"],
            "reconnect_count": sse_metrics["reconnect_count"],
            "resync_count": sse_metrics["resync_count"],
            "overflow_count": sse_metrics["overflow_count"],
        },
        "queue": {
            "depth": pending_cnt + leased_cnt + sending_cnt,
            "pending_count": pending_cnt,
            "leased_count": leased_cnt,
            "sending_count": sending_cnt,
            "oldest_queue_age_seconds": (
                max(0, int((now_utc - global_oldest_dt).total_seconds()))
                if global_oldest_dt is not None
                else None
            ),
            "uncertain_count": uncertain_total,
            "quarantined_count": quarantined_total,
            "unattributed_queue_depth": unattributed_queue,
            "unattributed_uncertain_count": unattributed_uncertain,
        },
        "delivery_receipts": {
            "window_hours": RECEIPT_WINDOW_HOURS,
            "queued": receipt_counts["queued"],
            "sending": receipt_counts["sending"],
            "sent": receipt_counts["sent"],
            "failed": receipt_counts["failed"],
            "uncertain": receipt_counts["uncertain"],
            "sent_with_receipt": receipt_counts["sent_with_receipt"],
            "receipt_rate": _compute_rate(
                receipt_counts["sent_with_receipt"],
                global_receipt_terminal,
            ),
        },
        "providers": providers_out,
        "connections": connections_out,
    }
