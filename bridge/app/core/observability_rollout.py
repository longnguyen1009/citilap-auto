"""Phase 16 · Observability & Rollout (`2 -> 5 -> 10 -> 20` nicks with per-nick rollback).

Composes read-only `desk_health()` telemetry with:
- Rollout stage persistence (`STAGE_2`, `STAGE_5`, `STAGE_10`, `STAGE_20`)
- 72h soak & test-message reconciliation checkpoints
- Per-nick rollback & restore isolation (never deletes history or retries UNCERTAIN tasks)
- Commit-to-display latency, per-Sale SLA/WON/LOST/AI-draft approval metrics, and injectable host CPU/RAM probe

All ORM tables inherit from `DeskSyncBase` so frozen baseline Alembic migrations (`0001`/`0002`)
and `Base.metadata` remain strictly untouched.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import uuid
from collections.abc import Callable
from ctypes import wintypes
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, func, inspect, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import settings
from app.core.desk_collab import ConversationAssignment, DeskDraftLearningCandidate, DeskUser
from app.core.desk_health import desk_health
from app.core.desk_sync import DeskSyncBase, DeskSyncEvent, ensure_desk_sync_tables
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    AuditLog,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    Task,
    TaskStatus,
    utcnow,
)

ROLLOUT_STAGES: tuple[tuple[str, int], ...] = (
    ("STAGE_2", 2),
    ("STAGE_5", 5),
    ("STAGE_10", 10),
    ("STAGE_20", 20),
)
STAGE_CAPS: dict[str, int] = dict(ROLLOUT_STAGES)
STAGE_ORDER: tuple[str, ...] = tuple(stage for stage, _ in ROLLOUT_STAGES)
_STAGE_ALIASES: dict[str, str] = {
    "2": "STAGE_2",
    "STAGE_2": "STAGE_2",
    "5": "STAGE_5",
    "STAGE_5": "STAGE_5",
    "10": "STAGE_10",
    "STAGE_10": "STAGE_10",
    "20": "STAGE_20",
    "STAGE_20": "STAGE_20",
}

_ZALO_LOCAL_CONNECTOR_TYPES = frozenset({"zalo_ctdozlite", "zalo_personal"})
_UNCERTAIN_TASK_STATUSES = (
    TaskStatus.UNCERTAIN.value,
    TaskStatus.QUARANTINED_RESTORE.value,
)
_COMMIT_TO_DISPLAY_WINDOW_HOURS = 24
_COMMIT_TO_DISPLAY_MAX_SAMPLES = 500
_SALES_WINDOW_DAYS = 7
_SOAK_MIN_HOURS = 72.0
_QR_VALIDATION_WARN_AGE_SECONDS = 20 * 3600  # Warn 4h before 24h reboot-validation expiry

_BLOCKER_LABELS: dict[str, str] = {
    "STOP_ALL_ACTIVE": "Hệ thống đang bật STOP_ALL (tạm dừng toàn cục)",
    "UNCERTAIN_TASKS_PRESENT": "Còn tác vụ UNCERTAIN / QUARANTINED_RESTORE chưa đối soát",
    "UNHEALTHY_ACTIVE_NICKS": "Có nick đang bật bị NEEDS_QR, WRONG_UIN hoặc ERROR",
    "SOAK_72H_NOT_VERIFIED": "Chưa có nhật ký soak 72 giờ đạt đối soát (0 trùng, 0 sai nguồn) cho mốc hiện tại",
    "STAGE_CAP_EXCEEDED": "Số nick Zalo đang bật vượt quá trần của mốc hiện tại",
}


class RolloutGateError(RuntimeError):
    """Raised when a rollout stage change or connection restore fails a safety gate (HTTP 409)."""

    def __init__(self, code: str, message: str, *, blockers: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.blockers = blockers or [{"code": code, "label": _BLOCKER_LABELS.get(code, message)}]


class RolloutStageState(DeskSyncBase):
    """Singleton row tracking the active rollout stage (`STAGE_2`..`STAGE_20`)."""

    __tablename__ = "rollout_stage_state"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    stage: Mapped[str] = mapped_column(String(16), default="STAGE_2")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(64), default="system")
    last_reason: Mapped[str] = mapped_column(String(240), default="")


class RolloutSoakLog(DeskSyncBase):
    """Operator-recorded 72h soak & test-message reconciliation checkpoint per rollout stage."""

    __tablename__ = "rollout_soak_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    stage: Mapped[str] = mapped_column(String(16), index=True)
    soak_hours: Mapped[float] = mapped_column(Float, default=0.0)
    active_nicks: Mapped[int] = mapped_column(Integer, default=0)
    active_desks: Mapped[int] = mapped_column(Integer, default=0)
    expected_msgs: Mapped[int] = mapped_column(Integer, default=0)
    received_msgs: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_msgs: Mapped[int] = mapped_column(Integer, default=0)
    wrong_source_msgs: Mapped[int] = mapped_column(Integer, default=0)
    p95_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    peak_ram_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    recorded_by: Mapped[str] = mapped_column(String(64), default="admin_ui")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)


class RolloutConnectionRollback(DeskSyncBase):
    """Per-nick rollback & restore isolation state."""

    __tablename__ = "rollout_connection_rollbacks"

    connection_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    rolled_back: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(String(240), default="")
    previous_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    previous_perm_level: Mapped[str] = mapped_column(String(16), default="safe")
    previous_managed: Mapped[bool] = mapped_column(Boolean, default=False)
    rolled_back_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    restored_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def normalize_rollout_stage(raw: str | int) -> str:
    key = str(raw or "").strip().upper()
    resolved = _STAGE_ALIASES.get(key)
    if resolved is None:
        raise ValueError(f"Mốc rollout không hợp lệ: {raw!r}. Chỉ chấp nhận 2, 5, 10, 20.")
    return resolved


def _to_utc(dt: datetime | str | int | float | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, bool):
        return None
    if isinstance(dt, (int, float)):
        if dt <= 0:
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


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _percentile_ms(samples: list[int], pct: float) -> int | None:
    ordered = sorted(int(v) for v in samples if v is not None and int(v) >= 0)
    if not ordered:
        return None
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _has_table(db: Session, table_name: str) -> bool:
    try:
        return bool(inspect(db.connection()).has_table(table_name))
    except Exception:
        return False


def _default_system_probe() -> dict[str, Any]:
    """Read process RSS & host RAM/CPU without shelling out or failing on Windows/Linux."""
    process_rss_mb: float | None = None
    host_ram_used_mb: float | None = None
    host_ram_total_mb: float | None = None
    host_ram_pct: float | None = None
    cpu_pct: float | None = None
    probe_source = "unavailable"

    try:
        import psutil  # type: ignore[import-untyped]

        proc = psutil.Process(os.getpid())
        process_rss_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
        vm = psutil.virtual_memory()
        host_ram_total_mb = round(vm.total / (1024 * 1024), 1)
        host_ram_used_mb = round((vm.total - vm.available) / (1024 * 1024), 1)
        host_ram_pct = round(float(vm.percent), 1)
        cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)
        probe_source = "psutil"
        return {
            "process_rss_mb": process_rss_mb,
            "host_ram_used_mb": host_ram_used_mb,
            "host_ram_total_mb": host_ram_total_mb,
            "host_ram_pct": host_ram_pct,
            "cpu_pct": cpu_pct,
            "probe_source": probe_source,
        }
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            mem = _MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            kernel32 = ctypes.WinDLL("kernel32")
            global_memory_status = kernel32.GlobalMemoryStatusEx
            global_memory_status.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
            global_memory_status.restype = wintypes.BOOL
            if global_memory_status(ctypes.byref(mem)):
                host_ram_total_mb = round(mem.ullTotalPhys / (1024 * 1024), 1)
                host_ram_used_mb = round((mem.ullTotalPhys - mem.ullAvailPhys) / (1024 * 1024), 1)
                host_ram_pct = round(float(mem.dwMemoryLoad), 1)
                probe_source = "win32_ctypes"

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            get_current_process = kernel32.GetCurrentProcess
            get_current_process.argtypes = []
            # The borrowed pseudo-handle is pointer-sized, not ctypes' default int.
            get_current_process.restype = wintypes.HANDLE
            get_process_memory_info = kernel32.K32GetProcessMemoryInfo
            get_process_memory_info.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD,
            ]
            get_process_memory_info.restype = wintypes.BOOL
            if get_process_memory_info(get_current_process(), ctypes.byref(pmc), pmc.cb):
                process_rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 1)
                probe_source = "win32_ctypes"
        except Exception:
            pass
    else:
        try:
            with open("/proc/self/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        process_rss_mb = round(kb / 1024.0, 1)
                        probe_source = "procfs"
                        break
        except Exception:
            pass
        try:
            meminfo: dict[str, int] = {}
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].endswith(":"):
                        meminfo[parts[0][:-1]] = int(parts[1])
            total_kb = meminfo.get("MemTotal", 0)
            avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if total_kb > 0:
                host_ram_total_mb = round(total_kb / 1024.0, 1)
                host_ram_used_mb = round(max(0, total_kb - avail_kb) / 1024.0, 1)
                host_ram_pct = round((max(0, total_kb - avail_kb) / total_kb) * 100.0, 1)
                probe_source = "procfs"
        except Exception:
            pass
        try:
            if hasattr(os, "getloadavg"):
                load1 = os.getloadavg()[0]
                cpus = max(1, os.cpu_count() or 1)
                cpu_pct = round(min(100.0, (load1 / cpus) * 100.0), 1)
        except Exception:
            pass

    return {
        "process_rss_mb": process_rss_mb,
        "host_ram_used_mb": host_ram_used_mb,
        "host_ram_total_mb": host_ram_total_mb,
        "host_ram_pct": host_ram_pct,
        "cpu_pct": cpu_pct,
        "probe_source": probe_source,
    }


def _derive_qr_telemetry(
    conn: ExternalConnection,
    now_utc: datetime,
) -> tuple[str, bool, int | None]:
    """Derive `(qr_state, qr_expiry_warning, qr_checked_age_seconds)` without exposing secrets/PII."""
    health = _safe_json_dict(conn.health_json)
    raw_lp = health.get("local_poll")
    local_poll: dict[str, Any] = raw_lp if isinstance(raw_lp, dict) else {}
    raw_sup = health.get("supervisor")
    sup: dict[str, Any] = raw_sup if isinstance(raw_sup, dict) else {}

    lp_state = str(local_poll.get("state") or "").strip().upper()
    sup_state = str(sup.get("state") or "").strip().upper()
    conn_status = str(conn.status or "").strip().upper()

    lp_checked = _to_utc(local_poll.get("checked_at"))
    sup_checked = _to_utc(sup.get("checked_at"))
    checked_candidates = [dt for dt in (lp_checked, sup_checked) if dt is not None]
    freshest_checked = max(checked_candidates) if checked_candidates else None

    checked_age: int | None = None
    clock_skew_future = False
    if freshest_checked is not None:
        raw_delta = (now_utc - freshest_checked).total_seconds()
        if raw_delta < -60:
            clock_skew_future = True
            checked_age = 0
        else:
            checked_age = max(0, int(raw_delta))

    if sup_state == "WRONG_UIN" or lp_state == "WRONG_UIN":
        return "WRONG_UIN", True, checked_age
    if sup_state == "NEEDS_QR" or lp_state == "NEEDS_QR" or conn_status == "NEEDS_AUTH":
        return "NEEDS_QR", True, checked_age

    retry_s = 0
    try:
        retry_s = max(0, int(local_poll.get("retry_seconds") or 0))
    except (TypeError, ValueError):
        retry_s = 0
    stale_threshold = retry_s + max(30, int(3 * float(settings.connector_sync_interval_seconds)))

    if clock_skew_future or (checked_age is not None and checked_age > stale_threshold):
        return "STALE", True, checked_age

    if sup_state == "CONNECTED" or lp_state == "OK":
        last_val_dt = _to_utc(sup.get("last_validated_at"))
        warn = False
        if last_val_dt is not None:
            val_age = (now_utc - last_val_dt).total_seconds()
            if val_age >= _QR_VALIDATION_WARN_AGE_SECONDS:
                warn = True
        return "OK", warn, checked_age

    return "UNKNOWN", False, checked_age


def _is_local_zalo_connection(conn: ExternalConnection) -> bool:
    if conn.connector_type not in _ZALO_LOCAL_CONNECTOR_TYPES:
        return False
    meta = _safe_json_dict(conn.meta_json)
    return not bool(meta.get("relay_mode"))


def _is_soak_log_passing(log: RolloutSoakLog) -> bool:
    return bool(
        log.verified
        and float(log.soak_hours or 0.0) >= _SOAK_MIN_HOURS
        and int(log.expected_msgs or 0) > 0
        and int(log.received_msgs or 0) >= int(log.expected_msgs or 0)
        and int(log.duplicate_msgs or 0) == 0
        and int(log.wrong_source_msgs or 0) == 0
    )


def _serialize_soak_log(log: RolloutSoakLog) -> dict[str, Any]:
    rec_dt = _to_utc(log.recorded_at)
    return {
        "id": log.id,
        "stage": log.stage,
        "soak_hours": float(log.soak_hours or 0.0),
        "active_nicks": int(log.active_nicks or 0),
        "active_desks": int(log.active_desks or 0),
        "expected_msgs": int(log.expected_msgs or 0),
        "received_msgs": int(log.received_msgs or 0),
        "duplicate_msgs": int(log.duplicate_msgs or 0),
        "wrong_source_msgs": int(log.wrong_source_msgs or 0),
        "p95_ms": int(log.p95_ms) if log.p95_ms is not None else None,
        "peak_ram_mb": float(log.peak_ram_mb) if log.peak_ram_mb is not None else None,
        "notes": log.notes or "",
        "recorded_by": log.recorded_by or "admin_ui",
        "recorded_at": rec_dt.isoformat() if rec_dt is not None else None,
        "verified": bool(log.verified),
        "passes_gate": _is_soak_log_passing(log),
    }


def _compute_commit_to_display_latency(
    db: Session,
    *,
    now_utc: datetime,
    allowed_set: set[str] | None,
    base_connections: list[dict[str, Any]],
) -> dict[str, Any]:
    cutoff = now_utc - timedelta(hours=_COMMIT_TO_DISPLAY_WINDOW_HOURS)
    c2d_samples: list[int] = []
    message_to_event_samples: list[int] = []

    if _has_table(db, DeskSyncEvent.__tablename__) and (allowed_set is None or len(allowed_set) > 0):
        stmt = (
            select(DeskSyncEvent.created_at, DeskSyncEvent.payload_json, Message.created_at)
            .outerjoin(Message, Message.id == DeskSyncEvent.entity_id)
            .where(
                DeskSyncEvent.event_type == "message.created",
                DeskSyncEvent.created_at >= cutoff,
            )
            .order_by(DeskSyncEvent.cursor.desc())
            .limit(_COMMIT_TO_DISPLAY_MAX_SAMPLES)
        )
        if allowed_set is not None:
            stmt = stmt.where(DeskSyncEvent.account_id.in_(list(allowed_set)))

        for ev_created, payload_raw, msg_created in db.execute(stmt).all():
            payload = _safe_json_dict(payload_raw)
            explicit_ms = payload.get("commit_to_display_ms")
            if (
                isinstance(explicit_ms, (int, float))
                and not isinstance(explicit_ms, bool)
                and 0 <= explicit_ms <= 3_600_000
            ):
                c2d_samples.append(int(explicit_ms))
            # These timestamps say when the provider message and server event
            # were recorded, not when a Desk or Web client rendered the message.
            ev_dt = _to_utc(ev_created)
            msg_dt = _to_utc(msg_created)
            if ev_dt is not None and msg_dt is not None:
                delta_ms = int((ev_dt - msg_dt).total_seconds() * 1000)
                if 0 <= delta_ms <= 3_600_000:
                    message_to_event_samples.append(delta_ms)

    poll_p50_vals = [int(c["p50_ms"]) for c in base_connections if c.get("p50_ms") is not None]
    poll_p95_vals = [int(c["p95_ms"]) for c in base_connections if c.get("p95_ms") is not None]

    return {
        "window_hours": _COMMIT_TO_DISPLAY_WINDOW_HOURS,
        "commit_to_display_p50_ms": _percentile_ms(c2d_samples, 50.0),
        "commit_to_display_p95_ms": _percentile_ms(c2d_samples, 95.0),
        "sample_count": len(c2d_samples),
        "message_to_event_p50_ms": _percentile_ms(message_to_event_samples, 50.0),
        "message_to_event_p95_ms": _percentile_ms(message_to_event_samples, 95.0),
        "message_to_event_sample_count": len(message_to_event_samples),
        "poll_p50_ms": _percentile_ms(poll_p50_vals, 50.0),
        "poll_p95_ms": _percentile_ms(poll_p95_vals, 95.0),
    }


def _compute_sales_telemetry(
    db: Session,
    *,
    now_utc: datetime,
    allowed_set: set[str] | None,
) -> dict[str, Any]:
    cutoff = now_utc - timedelta(days=_SALES_WINDOW_DAYS)
    has_assign = _has_table(db, ConversationAssignment.__tablename__)
    has_users = _has_table(db, DeskUser.__tablename__)
    has_drafts = _has_table(db, DeskDraftLearningCandidate.__tablename__)

    user_map: dict[str, DeskUser] = {}
    if has_users:
        for u in db.execute(select(DeskUser).order_by(DeskUser.username.asc())).scalars().all():
            user_map[u.id] = u

    per_sale: dict[str, dict[str, Any]] = {}

    def _bucket(uid: str, name: str = "") -> dict[str, Any]:
        if uid not in per_sale:
            u = user_map.get(uid)
            per_sale[uid] = {
                "user_id": uid,
                "display_name": (u.display_name if u else name) or uid,
                "availability_status": u.availability_status if u else "OFFLINE",
                "active_conversations": 0,
                "sla_overdue_count": 0,
                "won_count": 0,
                "lost_count": 0,
                "_assign_approved": 0,
                "_cand_approved": 0,
                "_cand_edited": 0,
            }
        return per_sale[uid]

    if has_assign and (allowed_set is None or len(allowed_set) > 0):
        stmt = (
            select(ConversationAssignment, Conversation)
            .join(Conversation, Conversation.id == ConversationAssignment.conversation_id)
            .where(ConversationAssignment.updated_at >= cutoff)
        )
        if allowed_set is not None:
            stmt = stmt.where(Conversation.account_id.in_(list(allowed_set)))

        for assign, conv in db.execute(stmt).all():
            owner_uid = assign.assigned_user_id or assign.closed_by_user_id
            if not owner_uid:
                continue
            b = _bucket(owner_uid, assign.assigned_display_name)
            outcome = (conv.lead_outcome or "").strip().upper()
            if outcome == "WON":
                target_b = _bucket(assign.closed_by_user_id or owner_uid, assign.assigned_display_name)
                target_b["won_count"] += 1
            elif outcome == "LOST":
                target_b = _bucket(assign.closed_by_user_id or owner_uid, assign.assigned_display_name)
                target_b["lost_count"] += 1
            else:
                b["active_conversations"] += 1

            sla_dt = _to_utc(assign.sla_deadline_at)
            if (
                sla_dt is not None
                and assign.first_human_response_at is None
                and sla_dt < now_utc
                and outcome not in ("WON", "LOST")
                and conv.handoff_state != HandoffState.AI_AUTO.value
            ):
                b["sla_overdue_count"] += 1

            b["_assign_approved"] += int(assign.ai_draft_approved_count or 0)

    if has_drafts and (allowed_set is None or len(allowed_set) > 0):
        d_stmt = (
            select(
                DeskDraftLearningCandidate.sale_user_id,
                DeskDraftLearningCandidate.sale_display_name,
                DeskDraftLearningCandidate.was_verbatim,
                func.count(DeskDraftLearningCandidate.id),
            )
            .join(Conversation, Conversation.id == DeskDraftLearningCandidate.conversation_id)
            .where(DeskDraftLearningCandidate.created_at >= cutoff)
            .group_by(
                DeskDraftLearningCandidate.sale_user_id,
                DeskDraftLearningCandidate.sale_display_name,
                DeskDraftLearningCandidate.was_verbatim,
            )
        )
        if allowed_set is not None:
            d_stmt = d_stmt.where(Conversation.account_id.in_(list(allowed_set)))
        for uid, name, was_verbatim, cnt in db.execute(d_stmt).all():
            if not uid:
                continue
            b = _bucket(str(uid), str(name or ""))
            if bool(was_verbatim):
                b["_cand_approved"] += int(cnt or 0)
            else:
                b["_cand_edited"] += int(cnt or 0)

    sales_list: list[dict[str, Any]] = []
    sla_overdue_total = 0
    won_total = 0
    lost_total = 0
    drafts_total_all = 0
    drafts_approved_all = 0

    for item in sorted(per_sale.values(), key=lambda r: (r["won_count"], r["active_conversations"], r["display_name"]), reverse=True):
        approved = max(int(item["_assign_approved"]), int(item["_cand_approved"]))
        edited = int(item["_cand_edited"])
        total = approved + edited
        rate = round(approved / total, 4) if total > 0 else None

        sla_overdue_total += int(item["sla_overdue_count"])
        won_total += int(item["won_count"])
        lost_total += int(item["lost_count"])
        drafts_total_all += total
        drafts_approved_all += approved

        sales_list.append({
            "user_id": item["user_id"],
            "display_name": item["display_name"],
            "availability_status": item["availability_status"],
            "active_conversations": int(item["active_conversations"]),
            "sla_overdue_count": int(item["sla_overdue_count"]),
            "won_count": int(item["won_count"]),
            "lost_count": int(item["lost_count"]),
            "ai_drafts_total": total,
            "ai_drafts_approved": approved,
            "ai_draft_approval_rate": rate,
        })

    global_rate = round(drafts_approved_all / drafts_total_all, 4) if drafts_total_all > 0 else None
    return {
        "window_days": _SALES_WINDOW_DAYS,
        "sla_overdue_total": sla_overdue_total,
        "won_total": won_total,
        "lost_total": lost_total,
        "ai_drafts_total": drafts_total_all,
        "ai_drafts_approved": drafts_approved_all,
        "ai_draft_approval_rate": global_rate,
        "items": sales_list,
    }


def _get_current_stage_row(db: Session) -> tuple[str, datetime | None, str, str]:
    if not _has_table(db, RolloutStageState.__tablename__):
        return "STAGE_2", None, "system", ""
    row = db.get(RolloutStageState, "default")
    if row is None or row.stage not in STAGE_CAPS:
        return "STAGE_2", None, "system", ""
    return row.stage, _to_utc(row.updated_at), row.updated_by or "system", row.last_reason or ""


def _evaluate_rollout_state(
    db: Session,
    *,
    now_utc: datetime,
    stop_all: bool,
    all_conns: list[ExternalConnection],
    enriched_by_id: dict[str, dict[str, Any]],
    rollback_map: dict[str, RolloutConnectionRollback],
) -> dict[str, Any]:
    current_stage, stage_updated_at, stage_updated_by, stage_reason = _get_current_stage_row(db)
    current_cap = STAGE_CAPS[current_stage]
    stage_idx = STAGE_ORDER.index(current_stage)
    next_stage = STAGE_ORDER[stage_idx + 1] if stage_idx + 1 < len(STAGE_ORDER) else None
    prev_stage = STAGE_ORDER[stage_idx - 1] if stage_idx > 0 else None

    active_enabled_zalo_nicks = sum(
        1 for c in all_conns if bool(c.enabled) and _is_local_zalo_connection(c)
    )
    total_enabled_connections = sum(1 for c in all_conns if bool(c.enabled))
    rolled_back_count = sum(1 for rb in rollback_map.values() if bool(rb.rolled_back))

    uncertain_tasks_count = int(
        db.execute(
            select(func.count(Task.id)).where(Task.status.in_(_UNCERTAIN_TASK_STATUSES))
        ).scalar()
        or 0
    )

    unhealthy_active_nicks: list[str] = []
    for c in all_conns:
        if not c.enabled:
            continue
        enr = enriched_by_id.get(c.id)
        qr_state = enr["qr_state"] if enr else "UNKNOWN"
        eff_state = enr["state"] if enr else str(c.status or "UNKNOWN")
        if (
            qr_state in ("NEEDS_QR", "WRONG_UIN")
            or c.status in ("NEEDS_AUTH", "ERROR")
            or eff_state in ("NEEDS_AUTH", "ERROR")
        ):
            unhealthy_active_nicks.append(c.id)

    recent_soak_logs: list[dict[str, Any]] = []
    latest_verified_soak: dict[str, Any] | None = None
    if _has_table(db, RolloutSoakLog.__tablename__):
        soak_rows = list(
            db.scalars(
                select(RolloutSoakLog)
                .order_by(RolloutSoakLog.recorded_at.desc())
                .limit(10)
            ).all()
        )
        recent_soak_logs = [_serialize_soak_log(r) for r in soak_rows]

        stage_soak_rows = list(
            db.scalars(
                select(RolloutSoakLog)
                .where(RolloutSoakLog.stage == current_stage)
                .order_by(RolloutSoakLog.recorded_at.desc())
                .limit(50)
            ).all()
        )
        for r in stage_soak_rows:
            if not _is_soak_log_passing(r):
                continue
            rec_dt = _to_utc(r.recorded_at)
            if stage_updated_at is not None and (rec_dt is None or rec_dt < stage_updated_at):
                continue
            latest_verified_soak = _serialize_soak_log(r)
            break

    blockers: list[dict[str, str]] = []
    if stop_all:
        blockers.append({"code": "STOP_ALL_ACTIVE", "label": _BLOCKER_LABELS["STOP_ALL_ACTIVE"]})
    if uncertain_tasks_count > 0:
        blockers.append({"code": "UNCERTAIN_TASKS_PRESENT", "label": _BLOCKER_LABELS["UNCERTAIN_TASKS_PRESENT"]})
    if unhealthy_active_nicks:
        blockers.append({"code": "UNHEALTHY_ACTIVE_NICKS", "label": _BLOCKER_LABELS["UNHEALTHY_ACTIVE_NICKS"]})
    if latest_verified_soak is None:
        blockers.append({"code": "SOAK_72H_NOT_VERIFIED", "label": _BLOCKER_LABELS["SOAK_72H_NOT_VERIFIED"]})
    if active_enabled_zalo_nicks > current_cap:
        blockers.append({"code": "STAGE_CAP_EXCEEDED", "label": _BLOCKER_LABELS["STAGE_CAP_EXCEEDED"]})

    can_advance = bool(next_stage is not None and len(blockers) == 0)

    return {
        "current_stage": current_stage,
        "current_cap": current_cap,
        "updated_at": stage_updated_at.isoformat() if stage_updated_at is not None else None,
        "updated_by": stage_updated_by,
        "last_reason": stage_reason,
        "stages": [
            {
                "stage": st,
                "cap": cap,
                "is_current": st == current_stage,
                "is_completed": STAGE_ORDER.index(st) < stage_idx,
            }
            for st, cap in ROLLOUT_STAGES
        ],
        "active_enabled_zalo_nicks": active_enabled_zalo_nicks,
        "total_enabled_connections": total_enabled_connections,
        "rolled_back_count": rolled_back_count,
        "uncertain_tasks_total": uncertain_tasks_count,
        "unhealthy_active_nicks": unhealthy_active_nicks,
        "prev_stage": prev_stage,
        "latest_verified_soak": latest_verified_soak,
        "recent_soak_logs": recent_soak_logs[:10],
        "next_stage_gate": {
            "can_advance": can_advance,
            "next_stage": next_stage,
            "next_cap": STAGE_CAPS[next_stage] if next_stage is not None else None,
            "blockers": blockers,
        },
    }


def build_observability_snapshot(
    db: Session,
    *,
    now: datetime | None = None,
    allowed_account_ids: tuple[str, ...] | None = None,
    system_probe: Callable[[], dict[str, Any]] | None = None,
    include_host_resources: bool = True,
) -> dict[str, Any]:
    """Assemble full Phase 16 observability & rollout snapshot (strictly read-only & offline-safe)."""
    now_utc = _to_utc(now) if now is not None else utcnow()
    assert now_utc is not None
    allowed_set = set(allowed_account_ids) if allowed_account_ids is not None else None

    base = desk_health(db, now=now_utc, allowed_account_ids=allowed_account_ids)
    stop_all = bool(base["stop_all"])

    conn_stmt = select(ExternalConnection).order_by(
        ExternalConnection.connector_type.asc(), ExternalConnection.id.asc()
    )
    if allowed_set is not None:
        if not allowed_set:
            conn_models: list[ExternalConnection] = []
        else:
            conn_models = list(
                db.scalars(conn_stmt.where(ExternalConnection.account_id.in_(list(allowed_set)))).all()
            )
    else:
        conn_models = list(db.scalars(conn_stmt).all())
    conn_by_id = {c.id: c for c in conn_models}

    rollback_map: dict[str, RolloutConnectionRollback] = {}
    if _has_table(db, RolloutConnectionRollback.__tablename__):
        rb_stmt = select(RolloutConnectionRollback)
        if allowed_set is not None:
            if allowed_set:
                rb_rows = list(
                    db.scalars(
                        rb_stmt.where(RolloutConnectionRollback.account_id.in_(list(allowed_set)))
                    ).all()
                )
            else:
                rb_rows = []
        else:
            rb_rows = list(db.scalars(rb_stmt).all())
        rollback_map = {r.connection_id: r for r in rb_rows}

    enriched_connections: list[dict[str, Any]] = []
    enriched_by_id: dict[str, dict[str, Any]] = {}
    for entry in base["connections"]:
        cid = str(entry["id"])
        model = conn_by_id.get(cid)
        rb = rollback_map.get(cid)
        if model is not None:
            qr_state, qr_warn, qr_age = _derive_qr_telemetry(model, now_utc)
            meta = _safe_json_dict(model.meta_json)
            managed_cfg = meta.get("managed_supervisor")
            managed_enabled = bool(isinstance(managed_cfg, dict) and managed_cfg.get("enabled"))
            relay_mode = bool(meta.get("relay_mode"))
            account_id = model.account_id
            enabled = bool(model.enabled)
        else:
            qr_state, qr_warn, qr_age = "UNKNOWN", False, None
            managed_enabled = False
            relay_mode = False
            account_id = None
            enabled = entry.get("state") != "DISABLED"

        merged = {
            **entry,
            "account_id": account_id,
            "enabled": enabled,
            "relay_mode": relay_mode,
            "managed_enabled": managed_enabled,
            "qr_state": qr_state,
            "qr_expiry_warning": qr_warn,
            "qr_checked_age_seconds": qr_age,
            "rolled_back": bool(rb.rolled_back) if rb is not None else False,
            "rollback_reason": (rb.reason or "") if (rb is not None and rb.rolled_back) else "",
        }
        enriched_connections.append(merged)
        enriched_by_id[cid] = merged

    latency = _compute_commit_to_display_latency(
        db,
        now_utc=now_utc,
        allowed_set=allowed_set,
        base_connections=base["connections"],
    )
    sales = _compute_sales_telemetry(db, now_utc=now_utc, allowed_set=allowed_set)

    # For admin (unscoped) calls, evaluate rollout stage & gates globally; for scoped Desk calls, omit global stage mutation details.
    rollout: dict[str, Any] | None = None
    if allowed_set is None:
        rollout = _evaluate_rollout_state(
            db,
            now_utc=now_utc,
            stop_all=stop_all,
            all_conns=conn_models,
            enriched_by_id=enriched_by_id,
            rollback_map=rollback_map,
        )

    result: dict[str, Any] = {
        "ok": True,
        "generated_at": now_utc.isoformat(),
        "stop_all": stop_all,
        "latest_seq": base["latest_seq"],
        "sse": base["sse"],
        "queue": base["queue"],
        "delivery_receipts": base["delivery_receipts"],
        "latency": latency,
        "providers": base["providers"],
        "connections": enriched_connections,
        "sales": sales,
    }
    if include_host_resources:
        if allowed_set is None:
            from app.core.mini_pc import enrich_admin_snapshot

            enrich_admin_snapshot(db, result)
        probe_fn = system_probe or _default_system_probe
        try:
            raw_probe = probe_fn() or {}
        except Exception:
            raw_probe = {}
        result["host_resources"] = {
            "process_rss_mb": raw_probe.get("process_rss_mb"),
            "host_ram_used_mb": raw_probe.get("host_ram_used_mb"),
            "host_ram_total_mb": raw_probe.get("host_ram_total_mb"),
            "host_ram_pct": raw_probe.get("host_ram_pct"),
            "cpu_pct": raw_probe.get("cpu_pct"),
            "probe_source": str(raw_probe.get("probe_source") or "custom"),
        }
    if rollout is not None:
        result["rollout"] = rollout
    return result


def rollback_connection(
    db: Session,
    conn_id: str,
    *,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """Isolate and disable a single ExternalConnection without touching other nicks, messages, or UNCERTAIN tasks."""
    ensure_desk_sync_tables(db)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None:
        raise KeyError(f"Không tìm thấy kết nối {conn_id}")

    now_utc = utcnow()
    clean_reason = (reason or "").strip()[:240] or "Manual per-nick rollback"
    prev_enabled = bool(conn.enabled)
    prev_perm = str(conn.perm_level or "safe")

    meta = _safe_json_dict(conn.meta_json)
    managed = meta.get("managed_supervisor")
    prev_managed = bool(isinstance(managed, dict) and managed.get("enabled"))
    meta_changed = False
    if isinstance(managed, dict):
        managed["enabled"] = False
        managed["reboot_auto_recovery"] = False
        meta["managed_supervisor"] = managed
        meta_changed = True
    reboot_cfg = meta.get("reboot_auto_recovery")
    if isinstance(reboot_cfg, dict):
        reboot_cfg["enabled"] = False
        meta["reboot_auto_recovery"] = reboot_cfg
        meta_changed = True
    elif reboot_cfg is True:
        meta["reboot_auto_recovery"] = False
        meta_changed = True
    if meta_changed:
        conn.meta_json = json.dumps(meta, ensure_ascii=False)

    conn.enabled = False
    conn.updated_at = now_utc

    rb = db.get(RolloutConnectionRollback, conn.id)
    if rb is None:
        rb = RolloutConnectionRollback(
            connection_id=conn.id,
            account_id=conn.account_id,
            rolled_back=True,
            reason=clean_reason,
            previous_enabled=prev_enabled,
            previous_perm_level=prev_perm,
            previous_managed=prev_managed,
            rolled_back_by=actor[:64],
            rolled_back_at=now_utc,
            restored_by=None,
            restored_at=None,
        )
        db.add(rb)
    else:
        rb.account_id = conn.account_id
        rb.rolled_back = True
        rb.reason = clean_reason
        if prev_enabled:
            rb.previous_enabled = prev_enabled
        rb.previous_perm_level = prev_perm
        if prev_managed:
            rb.previous_managed = prev_managed
        rb.rolled_back_by = actor[:64]
        rb.rolled_back_at = now_utc

    db.add(
        AuditLog(
            actor=actor[:64],
            action="ROLLOUT_CONNECTION_ROLLBACK",
            account_id=conn.account_id,
            result="OK",
            details_json=json.dumps(
                {
                    "connection_id": conn.id,
                    "provider": conn.connector_type,
                    "previous_enabled": prev_enabled,
                    "previous_managed": prev_managed,
                    "reason": clean_reason,
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    if conn.connector_type == "zalo_ctdozlite":
        try:
            from app.core.worker import worker_manager

            worker_manager.zalo_supervisor.stop_owned(conn.id)
        except Exception:
            pass
    return {
        "ok": True,
        "connection_id": conn.id,
        "account_id": conn.account_id,
        "rolled_back": True,
        "enabled": False,
        "managed_enabled": False,
        "reason": clean_reason,
    }


def _count_connection_uncertain_tasks(db: Session, conn: ExternalConnection) -> int:
    """Count unresolved UNCERTAIN / QUARANTINED_RESTORE tasks belonging to this connection's account."""
    if not conn.account_id:
        return 0
    return int(
        db.execute(
            select(func.count(Task.id)).where(
                Task.account_id == conn.account_id,
                Task.status.in_(_UNCERTAIN_TASK_STATUSES),
            )
        ).scalar()
        or 0
    )


def restore_connection(
    db: Session,
    conn_id: str,
    *,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """Re-enable a rolled-back connection after verifying STOP_ALL, UNCERTAIN tasks, and stage cap."""
    ensure_desk_sync_tables(db)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None:
        raise KeyError(f"Không tìm thấy kết nối {conn_id}")

    if is_stop_all_enabled(db):
        raise RolloutGateError("STOP_ALL_ACTIVE", _BLOCKER_LABELS["STOP_ALL_ACTIVE"])

    if _count_connection_uncertain_tasks(db, conn) > 0:
        raise RolloutGateError(
            "UNCERTAIN_TASKS_PRESENT",
            "Không thể mở lại nick khi vẫn còn tác vụ UNCERTAIN / QUARANTINED_RESTORE chưa đối soát.",
        )

    current_stage, _, _, _ = _get_current_stage_row(db)
    current_cap = STAGE_CAPS[current_stage]
    if conn.connector_type == "zalo_ctdozlite":
        from app.connectors import ctdozlite

        ctdozlite.lock_zalo_registry(db)
        db.refresh(conn)
        meta = ctdozlite._safe_meta_dict(conn.meta_json)
        if not conn.enabled and meta.get("relay_mode") is not True:
            try:
                ctdozlite.ensure_local_port_available(db, meta.get("api_port"), conn)
            except ctdozlite.PortConflict as exc:
                raise RolloutGateError("ZALO_PORT_CONFLICT", str(exc)) from exc

    if not conn.enabled and _is_local_zalo_connection(conn):
        all_conns = list(db.scalars(select(ExternalConnection)).all())
        active_zalo = sum(1 for c in all_conns if bool(c.enabled) and _is_local_zalo_connection(c))
        if active_zalo + 1 > current_cap:
            raise RolloutGateError(
                "STAGE_CAP_EXCEEDED",
                f"Mở lại nick sẽ vượt trần {current_cap} nick của mốc {current_stage}.",
            )

    now_utc = utcnow()
    clean_reason = (reason or "").strip()[:240] or "Manual per-nick restore"
    conn.enabled = True
    conn.updated_at = now_utc

    rb = db.get(RolloutConnectionRollback, conn.id)
    if rb is not None:
        rb.rolled_back = False
        rb.restored_by = actor[:64]
        rb.restored_at = now_utc

    db.add(
        AuditLog(
            actor=actor[:64],
            action="ROLLOUT_CONNECTION_RESTORE",
            account_id=conn.account_id,
            result="OK",
            details_json=json.dumps(
                {
                    "connection_id": conn.id,
                    "provider": conn.connector_type,
                    "stage": current_stage,
                    "reason": clean_reason,
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return {
        "ok": True,
        "connection_id": conn.id,
        "account_id": conn.account_id,
        "rolled_back": False,
        "enabled": True,
        "reason": clean_reason,
    }


def change_rollout_stage(
    db: Session,
    target_stage: str | int,
    *,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """Advance sequentially (when all gates pass) or roll back immediately to a lower rollout stage."""
    ensure_desk_sync_tables(db)
    normalized = normalize_rollout_stage(target_stage)
    current_stage, _, _, _ = _get_current_stage_row(db)
    cur_idx = STAGE_ORDER.index(current_stage)
    tgt_idx = STAGE_ORDER.index(normalized)
    now_utc = utcnow()
    clean_reason = (reason or "").strip()[:240]

    if tgt_idx == cur_idx:
        return {
            "ok": True,
            "previous_stage": current_stage,
            "current_stage": current_stage,
            "current_cap": STAGE_CAPS[current_stage],
            "direction": "unchanged",
        }

    if tgt_idx > cur_idx:
        if tgt_idx != cur_idx + 1:
            expected_next = STAGE_ORDER[cur_idx + 1]
            raise RolloutGateError(
                "STAGE_SKIP_NOT_ALLOWED",
                f"Không được nhảy cóc từ {current_stage} lên {normalized}. Phải đi tuần tự qua {expected_next}.",
                blockers=[
                    {
                        "code": "STAGE_SKIP_NOT_ALLOWED",
                        "label": f"Phải nâng tuần tự từ {current_stage} lên {expected_next}",
                    }
                ],
            )
        snap = build_observability_snapshot(db, now=now_utc, include_host_resources=False)
        gate = snap["rollout"]["next_stage_gate"]
        if not gate["can_advance"]:
            raise RolloutGateError(
                "ROLLOUT_GATE_BLOCKED",
                "Chưa đạt điều kiện nâng mốc rollout.",
                blockers=list(gate["blockers"]),
            )
        direction = "advance"
    else:
        direction = "rollback"

    # Ensure transition timestamp is strictly after any prior soak log so pre-rollback logs never re-unlock advancing.
    transition_ts = now_utc
    if _has_table(db, RolloutSoakLog.__tablename__):
        latest_soak_raw = db.execute(select(func.max(RolloutSoakLog.recorded_at))).scalar()
        latest_soak_dt = _to_utc(latest_soak_raw)
        if latest_soak_dt is not None and transition_ts <= latest_soak_dt:
            transition_ts = latest_soak_dt + timedelta(microseconds=1)

    row = db.get(RolloutStageState, "default")
    if row is None:
        row = RolloutStageState(
            id="default",
            stage=normalized,
            updated_at=transition_ts,
            updated_by=actor[:64],
            last_reason=clean_reason,
        )
        db.add(row)
    else:
        row.stage = normalized
        row.updated_at = transition_ts
        row.updated_by = actor[:64]
        row.last_reason = clean_reason

    db.add(
        AuditLog(
            actor=actor[:64],
            action="ROLLOUT_STAGE_ADVANCE" if direction == "advance" else "ROLLOUT_STAGE_ROLLBACK",
            account_id=None,
            result="OK",
            details_json=json.dumps(
                {
                    "previous_stage": current_stage,
                    "target_stage": normalized,
                    "direction": direction,
                    "reason": clean_reason,
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return {
        "ok": True,
        "previous_stage": current_stage,
        "current_stage": normalized,
        "current_cap": STAGE_CAPS[normalized],
        "direction": direction,
    }


def record_soak_log(
    db: Session,
    *,
    stage: str | int | None = None,
    soak_hours: float,
    active_nicks: int,
    active_desks: int,
    expected_msgs: int,
    received_msgs: int,
    duplicate_msgs: int = 0,
    wrong_source_msgs: int = 0,
    p95_ms: int | None = None,
    peak_ram_mb: float | None = None,
    notes: str = "",
    verified: bool = True,
    actor: str = "admin_ui",
) -> dict[str, Any]:
    """Validate and persist an operator 72h soak & test-message reconciliation checkpoint."""
    ensure_desk_sync_tables(db)
    current_stage, stage_updated_at, _, _ = _get_current_stage_row(db)
    if stage is None or str(stage).strip() == "":
        resolved_stage = current_stage
    else:
        resolved_stage = normalize_rollout_stage(stage)
        if resolved_stage != current_stage:
            raise RolloutGateError(
                "STAGE_MISMATCH",
                f"Chỉ được ghi nhật ký soak cho mốc hiện tại ({current_stage}), không thể ghi trước cho {resolved_stage}.",
            )

    if isinstance(soak_hours, bool) or not math.isfinite(float(soak_hours)) or float(soak_hours) < 0:
        raise ValueError("Thời lượng soak phải là số hữu hạn >= 0.")
    if active_nicks < 0 or active_desks < 0:
        raise ValueError("Số nick và số Desk phải >= 0.")
    if expected_msgs < 0 or received_msgs < 0 or duplicate_msgs < 0 or wrong_source_msgs < 0:
        raise ValueError("Các chỉ số tin nhắn đối soát phải >= 0.")
    if p95_ms is not None and p95_ms < 0:
        raise ValueError("p95_ms phải >= 0.")
    if peak_ram_mb is not None and (
        isinstance(peak_ram_mb, bool) or not math.isfinite(float(peak_ram_mb)) or float(peak_ram_mb) < 0
    ):
        raise ValueError("peak_ram_mb phải là số hữu hạn >= 0.")

    now_utc = utcnow()
    recorded_ts = max(now_utc, stage_updated_at) if stage_updated_at is not None else now_utc
    entry = RolloutSoakLog(
        id=f"soak_{uuid.uuid4().hex[:16]}",
        stage=resolved_stage,
        soak_hours=round(float(soak_hours), 2),
        active_nicks=int(active_nicks),
        active_desks=int(active_desks),
        expected_msgs=int(expected_msgs),
        received_msgs=int(received_msgs),
        duplicate_msgs=int(duplicate_msgs),
        wrong_source_msgs=int(wrong_source_msgs),
        p95_ms=int(p95_ms) if p95_ms is not None else None,
        peak_ram_mb=round(float(peak_ram_mb), 1) if peak_ram_mb is not None else None,
        notes=(notes or "").strip()[:1000],
        recorded_by=actor[:64],
        recorded_at=recorded_ts,
        verified=bool(verified),
    )
    db.add(entry)
    db.add(
        AuditLog(
            actor=actor[:64],
            action="ROLLOUT_SOAK_LOG_RECORDED",
            account_id=None,
            result="OK",
            details_json=json.dumps(
                {
                    "soak_log_id": entry.id,
                    "stage": entry.stage,
                    "soak_hours": entry.soak_hours,
                    "expected_msgs": entry.expected_msgs,
                    "received_msgs": entry.received_msgs,
                    "duplicate_msgs": entry.duplicate_msgs,
                    "wrong_source_msgs": entry.wrong_source_msgs,
                    "verified": entry.verified,
                    "passes_gate": _is_soak_log_passing(entry),
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return {"ok": True, "soak_log": _serialize_soak_log(entry)}


def build_canary_17b_preflight(
    db: Session,
    *,
    system_probe: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only preflight snapshot for Phase 17B live canary on real Zalo/Fanpage accounts.

    Never sends messages, never creates tasks, and never bypasses STOP_ALL.
    """
    ensure_desk_sync_tables(db)
    probe_fn = system_probe or _default_system_probe
    host_resources = probe_fn()
    health = desk_health(db)
    stop_all = is_stop_all_enabled(db)

    zalo_conns = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type.in_(sorted(_ZALO_LOCAL_CONNECTOR_TYPES)),
            ExternalConnection.enabled.is_(True),
        )
        .all()
    )
    meta_conns = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "meta_page",
            ExternalConnection.enabled.is_(True),
        )
        .all()
    )
    unhealthy_conns: list[dict[str, str]] = []
    ready_zalo_count = 0
    ready_meta_count = 0

    for conn in zalo_conns:
        st = str(conn.status or "").strip().upper()
        if st in {"CONNECTED", "READY", "ONLINE", "OK"}:
            ready_zalo_count += 1
        elif st in {"NEEDS_QR", "WRONG_UIN", "ERROR", "DISCONNECTED"}:
            unhealthy_conns.append(
                {
                    "connection_id": conn.id,
                    "connector_type": conn.connector_type,
                    "status": st,
                }
            )

    for conn in meta_conns:
        st = str(conn.status or "").strip().upper()
        if st in {"CONNECTED", "READY", "ONLINE", "OK"}:
            ready_meta_count += 1
        elif st in {"ERROR", "DISCONNECTED", "TOKEN_EXPIRED"}:
            unhealthy_conns.append(
                {
                    "connection_id": conn.id,
                    "connector_type": conn.connector_type,
                    "status": st,
                }
            )

    active_sale_users = (
        db.query(DeskUser).filter(DeskUser.is_active.is_(True)).count()
        if _has_table(db, DeskUser.__tablename__)
        else 0
    )
    uncertain_task_count = (
        db.query(func.count(Task.id))
        .filter(Task.status.in_(_UNCERTAIN_TASK_STATUSES))
        .scalar()
        or 0
    )

    blockers: list[dict[str, str]] = []
    if stop_all:
        blockers.append(
            {
                "code": "STOP_ALL_ACTIVE",
                "label": _BLOCKER_LABELS["STOP_ALL_ACTIVE"],
            }
        )
    if int(uncertain_task_count) > 0:
        blockers.append(
            {
                "code": "UNCERTAIN_TASKS_PRESENT",
                "label": f"{_BLOCKER_LABELS['UNCERTAIN_TASKS_PRESENT']} ({int(uncertain_task_count)})",
            }
        )
    if ready_zalo_count == 0 and ready_meta_count == 0:
        blockers.append(
            {
                "code": "NO_READY_ZALO_OR_FANPAGE_CONNECTION",
                "label": "Chưa có kết nối Zalo hoặc Fanpage đang bật ở trạng thái sẵn sàng.",
            }
        )
    if unhealthy_conns:
        blockers.append(
            {
                "code": "UNHEALTHY_ACTIVE_NICKS",
                "label": f"{_BLOCKER_LABELS['UNHEALTHY_ACTIVE_NICKS']} ({len(unhealthy_conns)})",
            }
        )

    retention_info = {
        "row_cap": int(settings.desk_sync_event_retention),
        "target_hours": int(settings.desk_sync_retention_target_hours),
        "desk_sync_events_count": (
            int(db.query(func.count(DeskSyncEvent.cursor)).scalar() or 0)
            if _has_table(db, DeskSyncEvent.__tablename__)
            else 0
        ),
        "health_sync": health.get("sync") if isinstance(health, dict) else {},
    }

    return {
        "ok": True,
        "ready_for_live_canary": len(blockers) == 0,
        "blockers": blockers,
        "stop_all": stop_all,
        "bridge_process_role": settings.bridge_process_role,
        "active_sale_users": int(active_sale_users),
        "uncertain_task_count": int(uncertain_task_count),
        "channels_summary": {
            "zalo_enabled_count": len(zalo_conns),
            "zalo_ready_count": ready_zalo_count,
            "meta_page_enabled_count": len(meta_conns),
            "meta_page_ready_count": ready_meta_count,
            "unhealthy_connections": unhealthy_conns,
        },
        "retention": retention_info,
        "host_resources": host_resources,
        "suggested_marker": f"CANARY17B-{uuid.uuid4().hex[:8].upper()}",
        "checked_at": utcnow().isoformat(),
        "honesty_notice": (
            "Kết quả preflight này chỉ kiểm tra trạng thái cục bộ/DB ở chế độ chỉ đọc; "
            "KHÔNG chứng minh giao nhận tin nhắn thực tế Zalo/Fanpage hoặc soak 72 giờ trên Mini PC."
        ),
    }


def verify_canary_17b_marker_receipt(
    db: Session,
    marker: str,
    *,
    expected_channels: list[str] | None = None,
) -> dict[str, Any]:
    """Audit inbound/outbound receipt and deduplication for a canary marker (read-only).

    Never sends messages, never creates tasks, and never modifies STOP_ALL or conversation state.
    """
    clean_marker = (marker or "").strip()
    if len(clean_marker) < 6:
        raise ValueError("Mã marker canary phải có ít nhất 6 ký tự.")

    matched_messages = (
        db.query(Message)
        .filter(Message.content_text.contains(clean_marker))
        .order_by(Message.created_at.asc())
        .all()
    )
    matched_tasks = (
        db.query(Task)
        .filter(Task.payload_json.contains(clean_marker))
        .order_by(Task.created_at.asc())
        .all()
    )

    conv_ids: set[str] = set()
    inbound_count = 0
    outbound_count = 0
    outbound_by_conv: dict[str, int] = {}
    inbound_by_conv: dict[str, int] = {}
    conv_summaries: dict[str, dict[str, Any]] = {}

    for msg in matched_messages:
        cid = str(msg.conversation_id or "")
        if cid:
            conv_ids.add(cid)
        origin = str(msg.sender_origin or "").strip().upper()
        if origin == "CUSTOMER":
            inbound_count += 1
            inbound_by_conv[cid] = inbound_by_conv.get(cid, 0) + 1
        else:
            outbound_count += 1
            outbound_by_conv[cid] = outbound_by_conv.get(cid, 0) + 1

    sent_tasks_by_conv: dict[str, int] = {}
    uncertain_task_ids: list[str] = []
    for task in matched_tasks:
        payload = _safe_json_dict(task.payload_json)
        t_conv_id = str(payload.get("conversation_id") or "")
        if t_conv_id:
            conv_ids.add(t_conv_id)
        if task.status in _UNCERTAIN_TASK_STATUSES:
            uncertain_task_ids.append(task.id)
        if task.status == TaskStatus.SUCCEEDED.value:
            sent_tasks_by_conv[t_conv_id] = sent_tasks_by_conv.get(t_conv_id, 0) + 1

    duplicate_outbound_msgs = sum(max(0, c - 1) for c in outbound_by_conv.values())
    duplicate_sent_tasks = sum(max(0, c - 1) for c in sent_tasks_by_conv.values())
    duplicate_outbound_count = duplicate_outbound_msgs + duplicate_sent_tasks

    channels_seen: set[str] = set()
    if conv_ids:
        convs = db.query(Conversation).filter(Conversation.id.in_(sorted(conv_ids))).all()
        for conv in convs:
            ch = str(conv.channel_type or "").strip().upper()
            if ch:
                channels_seen.add(ch)
            conv_summaries[conv.id] = {
                "conversation_id": conv.id,
                "account_id": conv.account_id,
                "channel": ch,
                "inbound_count": inbound_by_conv.get(conv.id, 0),
                "outbound_count": outbound_by_conv.get(conv.id, 0),
                "sent_task_count": sent_tasks_by_conv.get(conv.id, 0),
            }

    normalized_expected = [
        str(c or "").strip().upper() for c in (expected_channels or []) if str(c or "").strip()
    ]
    missing_expected_channels = [ch for ch in normalized_expected if ch not in channels_seen]

    sync_events_count = 0
    if conv_ids and _has_table(db, DeskSyncEvent.__tablename__):
        sync_events_count = int(
            db.query(func.count(DeskSyncEvent.cursor))
            .filter(DeskSyncEvent.conversation_id.in_(sorted(conv_ids)))
            .scalar()
            or 0
        )

    failure_reasons: list[str] = []
    if inbound_count < 1:
        failure_reasons.append("MISSING_INBOUND_RECEIPT")
    if outbound_count < 1:
        failure_reasons.append("MISSING_OUTBOUND_RECEIPT")
    if duplicate_outbound_count > 0:
        failure_reasons.append("DUPLICATE_OUTBOUND_DETECTED")
    if uncertain_task_ids:
        failure_reasons.append("UNCERTAIN_TASK_DETECTED")
    if missing_expected_channels:
        failure_reasons.append("MISSING_EXPECTED_CHANNELS")

    passed = len(failure_reasons) == 0
    return {
        "ok": True,
        "marker": clean_marker,
        "passed": passed,
        "failure_reasons": failure_reasons,
        "inbound_count": inbound_count,
        "outbound_count": outbound_count,
        "duplicate_outbound_count": duplicate_outbound_count,
        "duplicate_outbound_messages": duplicate_outbound_msgs,
        "duplicate_sent_tasks": duplicate_sent_tasks,
        "uncertain_task_count": len(uncertain_task_ids),
        "uncertain_task_ids": uncertain_task_ids,
        "channels_seen": sorted(channels_seen),
        "expected_channels": normalized_expected,
        "missing_expected_channels": missing_expected_channels,
        "sync_events_count": sync_events_count,
        "conversations": list(conv_summaries.values()),
        "checked_at": utcnow().isoformat(),
        "honesty_notice": (
            "Đối soát marker chỉ đọc dữ liệu DB cục bộ; cần xác nhận trực tiếp trên thiết bị Zalo/Fanpage "
            "khi nghiệm thu Phase 17B thực tế."
        ),
    }
