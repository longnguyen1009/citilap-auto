"""Durable server-authoritative Desk sync event log & late-update convergence.

Uses a dedicated `DeskSyncBase` metadata registry so baseline Alembic tables and
`Base.metadata.tables` remain untouched (`0001`/`0002` frozen, `0020` contract preserved).
Tables are provisioned idempotently via `init_db()` or on write paths via
`ensure_desk_sync_tables()`.
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    delete,
    event,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.config import settings
from app.core.message_semantics import sanitize_message_media_url
from app.core.models import (
    Conversation,
    ConversationInboxState,
    Message,
    MessageContent,
    OutboundDispatch,
    SystemFlag,
    Task,
    TaskStatus,
    utcnow,
)

logger = logging.getLogger(__name__)

PRUNED_CURSOR_FLAG_KEY = "DESK_SYNC_PRUNED_CURSOR"
_PENDING_BROADCASTS_KEY = "_pending_desk_sync_broadcasts"
_PG_SAFE_VISIBILITY_SQL = (
    "age(desk_sync_events.xmin) > "
    "age(((pg_snapshot_xmin(pg_current_snapshot())::text::bigint % 4294967296)::text)::xid)"
)
_PG_DEFERRED_LOCK = threading.Lock()
_PG_DEFERRED_BROADCASTS: dict[int, dict[int, dict[str, Any]]] = {}
_PG_DEFERRED_MAX_PER_ENGINE = 512

_INVALID_RECEIPT_TOKENS = frozenset({"", "none", "null", "undefined"})

_DELIVERY_STATUS_RANK: dict[str, int] = {
    "queued": 10,
    "sending": 20,
    "uncertain": 30,
    "failed": 40,
    "blocked": 40,
    "cancelled": 40,
    "sent": 50,
}

_CALL_STATUS_RANK: dict[str, int] = {
    "ringing": 10,
    "answered": 20,
    "ongoing": 20,
    "completed": 30,
    "missed": 30,
    "rejected": 30,
    "failed": 30,
    "cancelled": 30,
}

_CONTENT_KIND_RANK: dict[str, int] = {
    "UNKNOWN": 0,
    "TEXT": 10,
    "LINK": 15,
    "LOCATION": 20,
    "STICKER": 20,
    "IMAGE": 30,
    "IMAGE_LIST": 35,
    "AUDIO": 35,
    "VIDEO": 35,
    "FILE": 35,
    "CALL": 40,
    "MIXED": 50,
}


class DeskSyncBase(DeclarativeBase):
    """Isolated SQLAlchemy metadata so `Base.metadata.tables` stays aligned with Alembic 0020."""


class DeskSyncEvent(DeskSyncBase):
    """Monotonic server-authoritative sync event log persisted in DB."""

    __tablename__ = "desk_sync_events"
    __table_args__ = (
        Index("ix_desk_sync_events_conv_cursor", "conversation_id", "cursor"),
        Index("ix_desk_sync_events_created_at", "created_at"),
        {"sqlite_autoincrement": True},
    )

    cursor: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@dataclass(frozen=True)
class SyncCursorState:
    latest_cursor: int
    min_available_cursor: int | None
    pruned_through_cursor: int
    retention_limit: int
    available_event_count: int = 0
    oldest_available_at: str | None = None
    newest_available_at: str | None = None
    measured_retention_seconds: float | None = None
    measured_events_per_minute: float | None = None
    retention_fill_ratio: float = 0.0
    retention_target_seconds: int = 0

    @property
    def retention_target_status(self) -> str:
        if self.retention_target_seconds <= 0:
            return "disabled"
        measured = self.measured_retention_seconds
        if measured is None:
            return "insufficient_history"
        if measured >= self.retention_target_seconds:
            return "met"
        if self.pruned_through_cursor > 0:
            return "shortfall_after_pruning"
        return "insufficient_history"

    def retention_coverage_dict(self) -> dict[str, Any]:
        return {
            "retention_limit": self.retention_limit,
            "available_event_count": self.available_event_count,
            "retention_fill_ratio": self.retention_fill_ratio,
            "oldest_available_at": self.oldest_available_at,
            "newest_available_at": self.newest_available_at,
            "measured_retention_seconds": self.measured_retention_seconds,
            "measured_events_per_minute": self.measured_events_per_minute,
            "retention_target_seconds": self.retention_target_seconds,
            "retention_target_status": self.retention_target_status,
            "pruned_through_cursor": self.pruned_through_cursor,
            "min_available_cursor": self.min_available_cursor,
            "latest_cursor": self.latest_cursor,
        }


def _is_postgresql_session(db: Session) -> bool:
    try:
        bind = db.get_bind()
        return getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"
    except Exception:
        return False


def _pg_safe_visibility_clause(db: Session) -> Any | None:
    """Return PG16 MVCC safe-visibility predicate (`xmin < snapshot_xmin`) or None on SQLite."""
    if not _is_postgresql_session(db):
        return None
    return text(_PG_SAFE_VISIBILITY_SQL)


def _session_engine(session: Session) -> Engine | None:
    try:
        bind = session.get_bind()
        if isinstance(bind, Engine):
            return bind
        if isinstance(bind, Connection):
            return bind.engine
    except Exception:
        return None
    return None


def _publish_event_dict(ev: dict[str, Any]) -> None:
    from app.core.realtime_bus import publish_inbox_event

    publish_inbox_event(
        conv_id=str(ev.get("conversation_id") or ""),
        source=str(ev.get("source") or ev.get("event_type") or "desk_sync"),
        event_type=str(ev.get("event_type") or "sync_event"),
        imported=1 if ev.get("event_type") == "message.created" else 0,
        cursor=int(ev["cursor"]),
        sync_event=ev,
    )


def _flush_pg_safe_broadcasts(engine: Engine) -> None:
    eng_key = id(engine)
    with _PG_DEFERRED_LOCK:
        bucket = _PG_DEFERRED_BROADCASTS.get(eng_key)
        if not bucket:
            return
        candidate_cursors = sorted(bucket.keys())
    try:
        with engine.connect() as conn:
            safe_rows = conn.execute(
                select(DeskSyncEvent.cursor).where(
                    DeskSyncEvent.cursor.in_(candidate_cursors),
                    text(_PG_SAFE_VISIBILITY_SQL),
                )
            ).scalars().all()
            safe_set = {int(c) for c in safe_rows}
    except Exception:
        logger.debug("PG safe broadcast check failed", exc_info=True)
        return
    if not safe_set:
        return
    to_emit: list[dict[str, Any]] = []
    with _PG_DEFERRED_LOCK:
        bucket = _PG_DEFERRED_BROADCASTS.get(eng_key)
        if bucket:
            for cur in sorted(safe_set):
                ev = bucket.pop(cur, None)
                if ev is not None:
                    to_emit.append(ev)
            if not bucket:
                _PG_DEFERRED_BROADCASTS.pop(eng_key, None)
    for ev in to_emit:
        try:
            _publish_event_dict(ev)
        except Exception:
            logger.debug("Post-commit desk sync broadcast failed", exc_info=True)


def _normalize_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_iso_utc(dt: datetime | None) -> str:
    norm = _normalize_utc(dt) or utcnow()
    return norm.isoformat()


def _has_desk_sync_table(db: Session) -> bool:
    """Pure read-only existence check for `desk_sync_events`."""
    try:
        return bool(inspect(db.connection()).has_table(DeskSyncEvent.__tablename__))
    except Exception:
        return False


def _has_system_flags_table(db: Session) -> bool:
    try:
        return bool(inspect(db.connection()).has_table(SystemFlag.__tablename__))
    except Exception:
        return False


def ensure_desk_sync_tables(bind_or_session: Engine | Connection | Session) -> None:
    """Idempotently create auxiliary DeskSyncBase tables on write paths or `init_db()`."""
    import app.autosale.ads_capi  # noqa: F401
    import app.autosale.comment_tools  # noqa: F401
    import app.autosale.pwa_push  # noqa: F401
    import app.autosale.sales_tools  # noqa: F401
    import app.core.desk_collab  # noqa: F401
    import app.core.desk_reads  # noqa: F401
    import app.core.observability_rollout  # noqa: F401

    required = (
        DeskSyncEvent.__tablename__,
        "desk_staff_reads",
        "desk_users",
        "desk_sessions",
        "desk_sale_tokens",
        "desk_conversation_assignments",
        "desk_user_policies",
        "desk_saved_views",
        "desk_sales_order_drafts",
        "desk_sales_appointments",
        "desk_serial_reservations",
        "desk_deposit_reconciliations",
        "desk_sales_shipments",
        "desk_comment_post_rules",
        "desk_comment_rule_events",
        "desk_capi_purchase_events",
        "desk_push_subscriptions",
        "rollout_stage_state",
        "rollout_soak_logs",
        "rollout_connection_rollbacks",
    )
    if isinstance(bind_or_session, Session):
        conn = bind_or_session.connection()
        insp = inspect(conn)
        if not all(insp.has_table(name) for name in required):
            DeskSyncBase.metadata.create_all(bind=conn, checkfirst=True)
        return
    DeskSyncBase.metadata.create_all(bind=bind_or_session, checkfirst=True)


def _on_session_after_commit(session: Session) -> None:
    queues = session.info.get(_PENDING_BROADCASTS_KEY, {})
    nested = session.get_nested_transaction()
    if nested is not None:
        # RELEASE SAVEPOINT is not a durable commit.
        events = queues.pop(nested, [])
        if events:
            queues.setdefault(nested.parent, []).extend(events)
        return
    pending = queues.get(session.get_transaction())
    session.info.pop(_PENDING_BROADCASTS_KEY, None)
    if _is_postgresql_session(session):
        engine = _session_engine(session)
        if engine is not None:
            if pending:
                eng_key = id(engine)
                with _PG_DEFERRED_LOCK:
                    bucket = _PG_DEFERRED_BROADCASTS.setdefault(eng_key, {})
                    for ev in pending:
                        bucket[int(ev["cursor"])] = ev
                    if len(bucket) > _PG_DEFERRED_MAX_PER_ENGINE:
                        overflow = len(bucket) - _PG_DEFERRED_MAX_PER_ENGINE
                        for old_cur in sorted(bucket.keys())[:overflow]:
                            bucket.pop(old_cur, None)
            # Defer the PG MVCC visibility check until after_transaction_end so
            # this session has already returned its pooled connection first.
            return
    if not pending:
        return

    for ev in sorted(pending, key=lambda item: int(item["cursor"])):
        try:
            _publish_event_dict(ev)
        except Exception:
            logger.debug("Post-commit desk sync broadcast failed", exc_info=True)


def _on_session_after_rollback(session: Session) -> None:
    nested = session.get_nested_transaction()
    if nested is not None:
        session.info.get(_PENDING_BROADCASTS_KEY, {}).pop(nested, None)
        return
    session.info.pop(_PENDING_BROADCASTS_KEY, None)


@event.listens_for(Session, "after_transaction_end")
def _discard_closed_queue(session: Session, transaction: Any) -> None:
    # Session.close() also ends transactions, without running after_rollback.
    # For top-level transactions, SQLAlchemy has already returned the session's
    # connection to the pool before firing after_transaction_end, preventing
    # nested-checkout QueuePool self-deadlocks when flushing PG broadcasts.
    if transaction.parent is None:
        session.info.pop(_PENDING_BROADCASTS_KEY, None)
        if _is_postgresql_session(session):
            engine = _session_engine(session)
            if engine is not None:
                _flush_pg_safe_broadcasts(engine)


if not event.contains(Session, "after_commit", _on_session_after_commit):
    event.listen(Session, "after_commit", _on_session_after_commit)
if not event.contains(Session, "after_rollback", _on_session_after_rollback):
    event.listen(Session, "after_rollback", _on_session_after_rollback)


def _read_pruned_through_cursor(db: Session) -> int:
    if not _has_system_flags_table(db):
        return 0
    row = db.execute(
        select(SystemFlag.value)
        .where(SystemFlag.key == PRUNED_CURSOR_FLAG_KEY)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not row:
        return 0
    try:
        return max(0, int(str(row).strip()))
    except (TypeError, ValueError):
        return 0


def _advance_pruned_through_cursor(db: Session, cutoff: int) -> None:
    if cutoff <= 0 or not _has_system_flags_table(db):
        return
    existing = db.get(SystemFlag, PRUNED_CURSOR_FLAG_KEY, populate_existing=True)
    now = utcnow()
    if existing is None:
        db.add(SystemFlag(key=PRUNED_CURSOR_FLAG_KEY, value=str(cutoff), updated_at=now))
        db.flush()
        return
    try:
        cur_val = int(str(existing.value or "0").strip())
    except (TypeError, ValueError):
        cur_val = 0
    if cutoff > cur_val:
        existing.value = str(cutoff)
        existing.updated_at = now
        db.flush()


def _serialize_event_row(row: DeskSyncEvent) -> dict[str, Any]:
    try:
        data = json.loads(row.payload_json or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    dt_utc = _normalize_utc(row.created_at) or utcnow()
    return {
        "cursor": int(row.cursor),
        "event_type": row.event_type,
        "conversation_id": row.conversation_id or "",
        "account_id": row.account_id or "",
        "entity_id": row.entity_id or "",
        "source": row.source or "",
        "created_at": dt_utc.isoformat(),
        "created_at_ms": int(dt_utc.timestamp() * 1000),
        "data": data,
    }


def get_sync_cursor_state(db: Session) -> SyncCursorState:
    """Return authoritative monotonic cursor bounds and measured retention coverage (strictly read-only)."""
    retention = max(10, int(settings.desk_sync_event_retention))
    retention_target_seconds = int(settings.desk_sync_retention_target_hours) * 3600
    pruned = _read_pruned_through_cursor(db)
    if not _has_desk_sync_table(db):
        return SyncCursorState(
            latest_cursor=pruned,
            min_available_cursor=None,
            pruned_through_cursor=pruned,
            retention_limit=retention,
            retention_target_seconds=retention_target_seconds,
        )
    stmt = select(
        func.min(DeskSyncEvent.cursor),
        func.max(DeskSyncEvent.cursor),
        func.count(DeskSyncEvent.cursor),
        func.min(DeskSyncEvent.created_at),
        func.max(DeskSyncEvent.created_at),
    )
    pg_safe = _pg_safe_visibility_clause(db)
    if pg_safe is not None:
        stmt = stmt.where(pg_safe)
    row = db.execute(stmt).one()
    min_cur = int(row[0]) if row[0] is not None else None
    max_cur = int(row[1]) if row[1] is not None else pruned
    avail_count = int(row[2] or 0)
    oldest_dt = _normalize_utc(row[3])
    newest_dt = _normalize_utc(row[4])
    latest = max(max_cur, pruned)

    measured_seconds: float | None = None
    measured_epm: float | None = None
    if avail_count >= 2 and oldest_dt is not None and newest_dt is not None:
        delta_s = max(0.0, (newest_dt - oldest_dt).total_seconds())
        measured_seconds = round(delta_s, 3)
        if delta_s > 0.0:
            measured_epm = round((avail_count - 1) / (delta_s / 60.0), 3)
    elif avail_count == 1 and oldest_dt is not None:
        measured_seconds = 0.0

    fill_ratio = round(avail_count / float(retention), 4) if retention > 0 else 0.0
    return SyncCursorState(
        latest_cursor=latest,
        min_available_cursor=min_cur,
        pruned_through_cursor=pruned,
        retention_limit=retention,
        available_event_count=avail_count,
        oldest_available_at=oldest_dt.isoformat() if oldest_dt is not None else None,
        newest_available_at=newest_dt.isoformat() if newest_dt is not None else None,
        measured_retention_seconds=measured_seconds,
        measured_events_per_minute=measured_epm,
        retention_fill_ratio=fill_ratio,
        retention_target_seconds=retention_target_seconds,
    )


def get_latest_sync_cursor(db: Session) -> int:
    """Return the latest durable server-authoritative Desk sync cursor (read-only)."""
    return get_sync_cursor_state(db).latest_cursor


def _prune_beyond_committed_count(db: Session, keep: int) -> int:
    """Delete rows older than the `keep` newest committed rows (correct across cursor holes)."""
    pg_safe = _pg_safe_visibility_clause(db)
    cutoff_stmt = select(DeskSyncEvent.cursor)
    if pg_safe is not None:
        cutoff_stmt = cutoff_stmt.where(pg_safe)
    cutoff_row = db.execute(
        cutoff_stmt.order_by(DeskSyncEvent.cursor.desc()).offset(keep).limit(1)
    ).scalar_one_or_none()
    if cutoff_row is None:
        return 0
    cutoff = int(cutoff_row)
    if cutoff <= 0:
        return 0
    del_stmt = delete(DeskSyncEvent).where(DeskSyncEvent.cursor <= cutoff)
    if pg_safe is not None:
        del_stmt = del_stmt.where(pg_safe)
    res = db.execute(del_stmt)
    deleted = int(getattr(res, "rowcount", 0) or 0)
    if deleted > 0:
        _advance_pruned_through_cursor(db, cutoff)
    return deleted


def prune_desk_sync_events(
    db: Session,
    *,
    keep_last: int | None = None,
    commit: bool = False,
) -> int:
    """Delete old sync events beyond retention and advance `DESK_SYNC_PRUNED_CURSOR`."""
    if not _has_desk_sync_table(db):
        return 0
    keep = max(10, int(keep_last if keep_last is not None else settings.desk_sync_event_retention))
    deleted = _prune_beyond_committed_count(db, keep)
    if commit:
        db.commit()
    return deleted


def record_desk_sync_event(
    db: Session,
    *,
    event_type: str,
    conversation_id: str | None = None,
    account_id: str | None = None,
    entity_id: str | None = None,
    source: str = "",
    payload: dict[str, Any] | None = None,
    commit: bool = False,
    defer_broadcast: bool = True,
) -> dict[str, Any]:
    """Persist a monotonic sync event and optionally schedule post-commit SSE broadcast."""
    ensure_desk_sync_tables(db)
    now = utcnow()
    data = dict(payload or {})
    encoded = json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(encoded) > 16000:
        # Large albums stay in MessageContent. A partial JSON string is not a replayable event.
        summary = {k: v for k, v in data.items()
                   if isinstance(v, (str, int, bool)) and len(str(v)) <= 256}
        encoded = json.dumps({**summary, "refresh_required": True}, ensure_ascii=False)
        if len(encoded) > 16000:
            encoded = '{"refresh_required":true}'
    row = DeskSyncEvent(
        event_type=str(event_type or "thread.updated")[:48],
        conversation_id=(str(conversation_id).strip()[:64] or None) if conversation_id else None,
        account_id=(str(account_id).strip()[:64] or None) if account_id else None,
        entity_id=(str(entity_id).strip()[:128] or None) if entity_id else None,
        source=str(source or "")[:64],
        payload_json=encoded,
        created_at=now,
    )
    db.add(row)
    db.flush()

    retention = max(10, int(settings.desk_sync_event_retention))
    _prune_beyond_committed_count(db, retention)

    serialized = _serialize_event_row(row)
    if defer_broadcast:
        transaction = db.get_nested_transaction() or db.get_transaction()
        db.info.setdefault(_PENDING_BROADCASTS_KEY, {}).setdefault(transaction, []).append(serialized)
    if commit:
        db.commit()
    return serialized


def fetch_desk_sync_events(
    db: Session,
    *,
    after_cursor: int = 0,
    limit: int = 200,
    conversation_id: str = "",
    account_id: str = "",
    event_types: list[str] | None = None,
) -> dict[str, Any]:
    """Read ordered delta sync events after `after_cursor` (strictly read-only)."""
    if after_cursor < 0:
        raise ValueError("after_cursor must be >= 0")
    safe_limit = max(1, min(500, int(limit)))
    state = get_sync_cursor_state(db)
    clean_conv = (conversation_id or "").strip()
    clean_acc = (account_id or "").strip()
    clean_types = [t.strip() for t in (event_types or []) if t and t.strip()]
    is_filtered = bool(clean_conv or clean_acc or clean_types)

    resync_required = False
    resync_reason: str | None = None
    if after_cursor > state.latest_cursor:
        resync_required = True
        resync_reason = "CURSOR_AHEAD_OF_SERVER"
    elif state.pruned_through_cursor > 0 and after_cursor < state.pruned_through_cursor:
        resync_required = True
        resync_reason = "CURSOR_PRUNED_BEHIND_RETENTION"
    elif (
        state.pruned_through_cursor == 0
        and state.min_available_cursor is not None
        and after_cursor > 0
        and after_cursor + 1 < state.min_available_cursor
    ):
        resync_required = True
        resync_reason = "CURSOR_GAP_DETECTED"

    if resync_required or not _has_desk_sync_table(db):
        return {
            "ok": True,
            "after_cursor": after_cursor,
            "next_cursor": state.latest_cursor if resync_required else after_cursor,
            "latest_cursor": state.latest_cursor,
            "min_available_cursor": state.min_available_cursor,
            "pruned_through_cursor": state.pruned_through_cursor,
            "retention_limit": state.retention_limit,
            "retention_coverage": state.retention_coverage_dict(),
            "filtered": is_filtered,
            "has_more": False,
            "resync_required": resync_required,
            "resync_reason": resync_reason,
            "events": [],
        }

    stmt = select(DeskSyncEvent).where(DeskSyncEvent.cursor > after_cursor)
    pg_safe = _pg_safe_visibility_clause(db)
    if pg_safe is not None:
        stmt = stmt.where(pg_safe)
    if clean_conv:
        stmt = stmt.where(DeskSyncEvent.conversation_id == clean_conv)
    if clean_acc:
        stmt = stmt.where(DeskSyncEvent.account_id == clean_acc)
    if clean_types:
        stmt = stmt.where(DeskSyncEvent.event_type.in_(clean_types))

    rows = list(
        db.scalars(stmt.order_by(DeskSyncEvent.cursor.asc()).limit(safe_limit + 1)).all()
    )
    has_more = len(rows) > safe_limit
    page_rows = rows[:safe_limit]
    events = [_serialize_event_row(r) for r in page_rows]
    next_cursor = events[-1]["cursor"] if events else after_cursor
    return {
        "ok": True,
        "after_cursor": after_cursor,
        "next_cursor": next_cursor,
        "latest_cursor": state.latest_cursor,
        "min_available_cursor": state.min_available_cursor,
        "pruned_through_cursor": state.pruned_through_cursor,
        "retention_limit": state.retention_limit,
        "retention_coverage": state.retention_coverage_dict(),
        "filtered": is_filtered,
        "has_more": has_more,
        "resync_required": False,
        "resync_reason": None,
        "events": events,
    }


def _is_valid_receipt_id(raw: str | None) -> str:
    clean = str(raw or "").strip()
    if not clean or clean.lower() in _INVALID_RECEIPT_TOKENS or any(ch.isspace() for ch in clean):
        return ""
    return clean[:128]


def _task_status_for_delivery(delivery_status: str) -> str | None:
    return {
        "queued": TaskStatus.PENDING.value,
        "sending": TaskStatus.SENDING.value,
        "uncertain": TaskStatus.UNCERTAIN.value,
        "failed": TaskStatus.FAILED.value,
        "blocked": TaskStatus.BLOCKED_CATALOG_CHANGED.value,
        "cancelled": TaskStatus.CANCELLED_STALE.value,
        "sent": TaskStatus.SUCCEEDED.value,
    }.get(delivery_status)


def apply_late_delivery_update(
    db: Session,
    *,
    task_id: str | None = None,
    dispatch_id: str | None = None,
    delivery_status: str,
    external_msg_id: str | None = None,
    error_message: str | None = None,
    source: str = "late_delivery_update",
    commit: bool = False,
) -> dict[str, Any]:
    """Converge out-of-order delivery status updates monotonically without regressions."""
    new_status = str(delivery_status or "").strip().lower()
    if new_status not in _DELIVERY_STATUS_RANK:
        return {"ok": False, "updated": False, "reason": "INVALID_DELIVERY_STATUS"}

    disp: OutboundDispatch | None = None
    task: Task | None = None
    if dispatch_id:
        disp = db.get(OutboundDispatch, dispatch_id, populate_existing=True)
        if disp is not None:
            task = db.get(Task, disp.task_id, populate_existing=True)
    elif task_id:
        task = db.get(Task, task_id, populate_existing=True)
        if task is not None:
            disp = db.execute(
                select(OutboundDispatch)
                .where(OutboundDispatch.task_id == task.id)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()

    if disp is None and task is None:
        return {"ok": False, "updated": False, "reason": "NOT_FOUND"}

    cur_status = str((disp.delivery_status if disp is not None else "") or "").strip().lower()
    if not cur_status and task is not None:
        cur_status = {
            TaskStatus.PENDING.value: "queued",
            TaskStatus.LEASED.value: "queued",
            TaskStatus.SENDING.value: "sending",
            TaskStatus.UNCERTAIN.value: "uncertain",
            TaskStatus.FAILED.value: "failed",
            TaskStatus.CANCELLED_STALE.value: "cancelled",
            TaskStatus.SUCCEEDED.value: "sent",
        }.get(task.status, "queued")

    cur_rank = _DELIVERY_STATUS_RANK.get(cur_status, 0)
    new_rank = _DELIVERY_STATUS_RANK[new_status]
    existing_receipt = _is_valid_receipt_id(disp.external_msg_id if disp is not None else None)
    clean_receipt = _is_valid_receipt_id(external_msg_id)

    if new_status == "sent":
        effective_receipt = existing_receipt or clean_receipt
        if not effective_receipt:
            return {"ok": False, "updated": False, "reason": "RECEIPT_REQUIRED_FOR_SENT"}
        if existing_receipt and clean_receipt and existing_receipt != clean_receipt:
            return {"ok": False, "updated": False, "reason": "RECEIPT_CONFLICT"}
    elif new_status in ("failed", "cancelled", "blocked") and existing_receipt:
        return {"ok": True, "updated": False, "reason": "ALREADY_HAS_RECEIPT", "delivery_status": cur_status}

    # Exact idempotent duplicate
    if new_status == cur_status:
        if disp is None or existing_receipt or not clean_receipt:
            return {
                "ok": True,
                "updated": False,
                "reason": "NO_OP_CONVERGED",
                "delivery_status": cur_status,
                "external_msg_id": existing_receipt or None,
            }
        disp.external_msg_id = clean_receipt
        existing_receipt = clean_receipt
    elif new_rank < cur_rank:
        return {
            "ok": True,
            "updated": False,
            "reason": "IGNORED_STALE_REGRESSION",
            "delivery_status": cur_status,
            "external_msg_id": existing_receipt or None,
        }
    elif cur_rank == new_rank and cur_status != new_status:
        return {
            "ok": True,
            "updated": False,
            "reason": "IGNORED_TERMINAL_CONFLICT",
            "delivery_status": cur_status,
            "external_msg_id": existing_receipt or None,
        }
    else:
        if disp is not None:
            disp.delivery_status = new_status
            if new_status == "sent" and clean_receipt and not existing_receipt:
                disp.external_msg_id = clean_receipt
                existing_receipt = clean_receipt
            elif clean_receipt and not existing_receipt:
                disp.external_msg_id = clean_receipt
                existing_receipt = clean_receipt
        if task is not None:
            mapped_task_status = _task_status_for_delivery(new_status)
            if mapped_task_status is not None:
                task.status = mapped_task_status
            if new_status in ("sent", "failed", "cancelled", "blocked") and task.completed_at is None:
                task.completed_at = utcnow()
            if new_status == "sent":
                task.error_message = None
            elif error_message:
                task.error_message = str(error_message).strip()[:240]

    db.flush()
    local_mid = ""
    if task is not None:
        try:
            body = json.loads(task.payload_json or "{}")
            if isinstance(body, dict):
                local_mid = str(body.get("local_message_id") or "")
        except (TypeError, ValueError):
            local_mid = ""

    ev = record_desk_sync_event(
        db,
        event_type="delivery.updated",
        conversation_id=task.conversation_id if task is not None else None,
        account_id=(task.account_id if task is not None else (disp.account_id if disp is not None else None)),
        entity_id=(task.id if task is not None else (disp.dispatch_id if disp is not None else None)),
        source=source,
        payload={
            "task_id": task.id if task is not None else None,
            "dispatch_id": disp.dispatch_id if disp is not None else None,
            "message_id": local_mid or None,
            "delivery_status": new_status,
            "external_msg_id": existing_receipt or None,
            "delivery_error": (str(error_message).strip()[:180] if error_message and new_status != "sent" else None),
        },
        commit=commit,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "updated": True,
        "delivery_status": new_status,
        "external_msg_id": existing_receipt or None,
        "sync_cursor": ev["cursor"],
    }


def _sanitize_desk_attachment_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str):
        return None
    clean = raw_url.strip()
    if not clean:
        return None
    import re as _re

    if _re.fullmatch(r"/api/media/files/[A-Za-z0-9_-]{1,64}", clean):
        return clean
    if _re.fullmatch(r"/api/desk/v1/media/[A-Za-z0-9_-]{1,64}/bytes(?:\?variant=(?:thumb|original))?", clean):
        return clean
    if _re.fullmatch(r"/api/desk/v1/media/inbound/inb_[0-9a-f]{16}\.(?:jpg|png|gif|webp)", clean):
        return clean
    return sanitize_message_media_url(clean)


def _attachment_merge_key(att: dict[str, Any]) -> str:
    for k in ("asset_id", "id", "remote_id", "url", "desk_url"):
        val = str(att.get(k) or "").strip()
        if val:
            return f"{k}:{val}"
    return ""


def _sanitize_attachment_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    url = _sanitize_desk_attachment_url(raw.get("url"))
    desk_url = _sanitize_desk_attachment_url(raw.get("desk_url"))
    thumb_url = _sanitize_desk_attachment_url(raw.get("thumb_url"))
    if raw.get("url") and not url and not desk_url:
        return None
    if url:
        out["url"] = url
    if desk_url:
        out["desk_url"] = desk_url
    if thumb_url:
        out["thumb_url"] = thumb_url
    for k in ("asset_id", "id", "remote_id", "kind", "mime_type", "file_name", "title", "sha256"):
        val = raw.get(k)
        if isinstance(val, str) and val.strip():
            out[k] = val.strip()[:256]
    for k in ("size_bytes", "width", "height"):
        val = raw.get(k)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[k] = val
    for ak in ("album_index", "order", "index"):
        aval = raw.get(ak)
        if isinstance(aval, int) and not isinstance(aval, bool) and aval >= 0:
            out["album_index"] = aval
            break
    if not out:
        return None
    return out


def _merge_call_metadata(existing: dict[str, Any] | None, incoming: dict[str, Any] | None) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(incoming, dict) or not incoming:
        return existing, False
    base = dict(existing) if isinstance(existing, dict) else {}
    changed = False

    in_status = str(incoming.get("status") or "").strip().lower()
    cur_status = str(base.get("status") or "").strip().lower()
    if in_status:
        if _CALL_STATUS_RANK.get(in_status, 0) >= _CALL_STATUS_RANK.get(cur_status, 0) and in_status != cur_status:
            base["status"] = in_status
            changed = True

    in_dur = incoming.get("duration_seconds")
    if isinstance(in_dur, (int, float)) and not isinstance(in_dur, bool) and in_dur >= 0:
        cur_dur = base.get("duration_seconds")
        cur_dur_num = int(cur_dur) if isinstance(cur_dur, (int, float)) and not isinstance(cur_dur, bool) else -1
        new_dur = int(in_dur)
        if new_dur > cur_dur_num:
            base["duration_seconds"] = new_dur
            changed = True

    for key in ("direction", "call_type", "call_id"):
        in_val = str(incoming.get(key) or "").strip()[:64]
        if in_val and not str(base.get(key) or "").strip():
            base[key] = in_val
            changed = True

    for ts_key in ("started_at_ms", "ended_at_ms"):
        val = incoming.get(ts_key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            cur = base.get(ts_key)
            if not isinstance(cur, int) or val > cur:
                base[ts_key] = val
                changed = True

    return (base if base else None), changed


def merge_late_message_metadata(
    db: Session,
    *,
    message: Message,
    content_kind: str | None = None,
    media_urls: list[str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    call_metadata: dict[str, Any] | None = None,
    caption_text: str | None = None,
    sender_id: str | None = None,
    sender_name: str | None = None,
    reply_to_id: str | None = None,
    cli_msg_id: str | None = None,
    p1_metadata: dict[str, Any] | None = None,
    edited_text: str | None = None,
    original_text: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
    source: str = "late_metadata_enrichment",
    commit: bool = False,
) -> dict[str, Any]:
    """Deterministically enrich existing MessageContent without duplicating messages or regressing state."""
    from app.core.message_parity import (
        build_message_sync_payload,
        extract_reply_preview_from_info,
        merge_cli_msg_ids,
        merge_p1_metadata,
    )

    mc = db.get(MessageContent, message.id, populate_existing=True)
    created_mc = False
    if mc is None:
        mc = MessageContent(
            message_id=message.id,
            content_kind="TEXT" if (message.content_text or "").strip() else "UNKNOWN",
            media_urls_json="[]",
            caption_text=message.content_text or "",
            metadata_json="{}",
        )
        db.add(mc)
        created_mc = True

    try:
        cur_urls_raw = json.loads(mc.media_urls_json or "[]")
    except (TypeError, ValueError):
        cur_urls_raw = []
    cur_urls: list[str] = [u for u in (cur_urls_raw if isinstance(cur_urls_raw, list) else []) if isinstance(u, str)]

    try:
        cur_meta_raw = json.loads(mc.metadata_json or "{}")
    except (TypeError, ValueError):
        cur_meta_raw = {}
    cur_meta: dict[str, Any] = dict(cur_meta_raw) if isinstance(cur_meta_raw, dict) else {}

    changed = False

    # A late original must not reclassify a tombstone or publish a no-op media update.
    if cur_meta.get("is_recalled") is True:
        media_urls = None
        attachments = None
        call_metadata = None
        caption_text = None
        if p1_metadata:
            p1_metadata = {k: v for k, v in p1_metadata.items() if k not in ("media_metadata", "mentions")}

    # 1. Merge media_urls (preserve order, deduplicate, reject unsafe URLs)
    for raw_u in media_urls or []:
        safe_u = _sanitize_desk_attachment_url(raw_u)
        if safe_u and safe_u not in cur_urls and len(cur_urls) < 50:
            cur_urls.append(safe_u)
            changed = True

    # 2. Merge structured attachments without erasing non-empty existing fields
    raw_existing_atts = cur_meta.get("attachments")
    merged_atts: list[dict[str, Any]] = [
        dict(item) for item in (raw_existing_atts if isinstance(raw_existing_atts, list) else []) if isinstance(item, dict)
    ]
    index_by_key: dict[str, int] = {}
    for idx, entry in enumerate(merged_atts):
        mk = _attachment_merge_key(entry)
        if mk:
            index_by_key[mk] = idx

    for raw_att in attachments or []:
        if not isinstance(raw_att, dict):
            continue
        sanitized = _sanitize_attachment_entry(raw_att)
        if not sanitized:
            continue
        att_url = sanitized.get("url")
        if isinstance(att_url, str) and att_url not in cur_urls and len(cur_urls) < 50:
            cur_urls.append(att_url)
            changed = True
        mk = _attachment_merge_key(sanitized)
        if mk and mk in index_by_key:
            target = merged_atts[index_by_key[mk]]
            for k, v in sanitized.items():
                if v not in (None, "", 0) and target.get(k) in (None, "", 0):
                    target[k] = v
                    changed = True
        elif len(merged_atts) < 50 and (mk or sanitized not in merged_atts):
            merged_atts.append(sanitized)
            if mk:
                index_by_key[mk] = len(merged_atts) - 1
            changed = True

    if attachments:
        if any(isinstance(a.get("album_index"), int) for a in merged_atts):
            sorted_atts = [
                a for _, a in sorted(
                    enumerate(merged_atts),
                    key=lambda pair: (
                        0 if isinstance(pair[1].get("album_index"), int) else 1,
                        pair[1].get("album_index", 0) if isinstance(pair[1].get("album_index"), int) else pair[0],
                        pair[0],
                    ),
                )
            ]
            if sorted_atts != merged_atts:
                merged_atts = sorted_atts
                changed = True
            ordered_urls = [
                u for u in (a.get("url") for a in merged_atts)
                if isinstance(u, str) and u in cur_urls
            ]
            remaining_urls = [u for u in cur_urls if u not in ordered_urls]
            reordered_urls = ordered_urls + remaining_urls
            if reordered_urls != cur_urls:
                cur_urls = reordered_urls
                changed = True
        cur_meta["attachments"] = merged_atts[:50]

    # 3. Merge call metadata monotonically
    merged_call, call_changed = _merge_call_metadata(
        cur_meta.get("call") if isinstance(cur_meta.get("call"), dict) else None,
        call_metadata,
    )
    if call_changed and merged_call is not None:
        cur_meta["call"] = merged_call
        changed = True

    # 4. Fill empty scalar fields without overwriting non-empty values
    clean_caption = str(caption_text or "").strip()[:8000]
    if clean_caption and not (mc.caption_text or "").strip():
        mc.caption_text = clean_caption
        changed = True
    clean_sid = str(sender_id or "").strip()[:128]
    if clean_sid and not (mc.sender_id or "").strip():
        mc.sender_id = clean_sid
        changed = True
    _placeholder_senders = frozenset({
        "",
        "thanh vien nhom",
        "thành viên nhóm",
        "chưa xác định người gửi",
        "chua xac dinh nguoi gui",
        "khách",
        "khach",
    })
    clean_sname = str(sender_name or "").strip()[:256]
    cur_sname = (mc.sender_name or "").strip()
    if (
        clean_sname
        and clean_sname.lower() not in _placeholder_senders
        and (not cur_sname or cur_sname.lower() in _placeholder_senders)
    ):
        mc.sender_name = clean_sname
        changed = True
    clean_reply = str(reply_to_id or "").strip()[:128]
    if clean_reply and not str(cur_meta.get("reply_to_id") or "").strip():
        cur_meta["reply_to_id"] = clean_reply
        changed = True

    # 4b. Persist native cli_msg_id aliases without losing existing ones
    if cli_msg_id and merge_cli_msg_ids(cur_meta, cli_msg_id):
        changed = True

    # 4c. Merge explicit P1 metadata (reactions, edit, recall, pin, media_metadata)
    prev_is_edited = cur_meta.get("is_edited") is True
    prev_edited_at = cur_meta.get("edited_at")
    if p1_metadata and merge_p1_metadata(cur_meta, p1_metadata):
        changed = True
    if cur_meta.get("is_recalled") is True:
        if message.content_text != "[Tin nhắn đã thu hồi]":
            message.content_text = "[Tin nhắn đã thu hồi]"
            changed = True
        if mc.caption_text:
            mc.caption_text = ""
            changed = True
        if cur_urls:
            cur_urls.clear()
            changed = True
        for scrub_key in ("sender_avatar_url", "attachments", "thumbnail_url", "media_metadata", "reply_to_preview", "mentions", "call"):
            if scrub_key in cur_meta:
                cur_meta.pop(scrub_key, None)
                changed = True
    elif (
        isinstance(p1_metadata, dict)
        and p1_metadata.get("is_edited") is True
        and isinstance(edited_text, str)
        and edited_text.strip()
        and edited_text.strip()[:16000] != (message.content_text or "")
    ):
        in_edited_at = p1_metadata.get("edited_at")
        can_apply_edit = (
            not prev_is_edited
            or prev_edited_at is None
            or (isinstance(in_edited_at, int) and isinstance(prev_edited_at, int) and in_edited_at > prev_edited_at)
        )
        if can_apply_edit:
            message.content_text = edited_text.strip()[:16000]
            changed = True
    elif (
        isinstance(original_text, str)
        and original_text.strip()
        and not (message.content_text or "").strip()
        and not prev_is_edited
        and cur_meta.get("is_recalled") is not True
    ):
        message.content_text = original_text.strip()[:16000]
        changed = True

    # 5. Merge optional extra non-empty metadata fields
    is_recalled_now = cur_meta.get("is_recalled") is True
    for k, v in (extra_metadata or {}).items():
        if k in ("attachments", "call", "cli_msg_id", "cli_msg_ids") or not isinstance(k, str):
            continue
        if is_recalled_now and k in ("reply_to_preview", "thumbnail_url", "media_metadata", "media_urls", "mentions"):
            continue
        if k == "sender_avatar_url" and (is_recalled_now or not clean_sid or clean_sid != mc.sender_id):
            continue
        if k == "reply_to_preview":
            if cur_meta.get("reply_to_preview") in (None, "", [], {}):
                clean_prev = extract_reply_preview_from_info({"reply_to_preview": v})
                if clean_prev:
                    cur_meta["reply_to_preview"] = clean_prev
                    changed = True
            continue
        if v not in (None, "", [], {}) and cur_meta.get(k) in (None, "", [], {}):
            cur_meta[k] = v
            changed = True

    # 6. Upgrade content_kind without regressing rich kinds
    target_kind = str(content_kind or "").strip().upper()[:32]
    if not target_kind and merged_call is not None:
        target_kind = "CALL"
    if not target_kind and cur_urls:
        target_kind = "IMAGE_LIST" if len(cur_urls) > 1 else "IMAGE"
    cur_kind = str(mc.content_kind or "UNKNOWN").upper()
    if not is_recalled_now and target_kind and _CONTENT_KIND_RANK.get(target_kind, 0) > _CONTENT_KIND_RANK.get(cur_kind, 0):
        mc.content_kind = target_kind
        changed = True

    if not changed:
        if created_mc:
            db.expunge(mc)
        return {"ok": True, "updated": False, "message_id": message.id}

    mc.media_urls_json = json.dumps(cur_urls[:50], ensure_ascii=False)
    mc.metadata_json = json.dumps(cur_meta, ensure_ascii=False, separators=(",", ":"))

    conv = db.get(Conversation, message.conversation_id, populate_existing=True)
    if conv is not None:
        conv.context_version = (conv.context_version or 0) + 1
    db.flush()

    from app.core.models import Account, ConversationContext

    ctx = db.get(ConversationContext, message.conversation_id)
    acc = db.get(Account, message.account_id)
    ev_payload = build_message_sync_payload(
        db,
        msg=message,
        meta=mc,
        conv=conv,
        context=ctx,
        account_name=(acc.name if acc and acc.name else ""),
        is_historical=bool(cur_meta.get("is_historical")),
    )
    ev = record_desk_sync_event(
        db,
        event_type="message.updated",
        conversation_id=message.conversation_id,
        account_id=message.account_id,
        entity_id=message.id,
        source=source,
        payload=ev_payload,
        commit=commit,
        defer_broadcast=True,
    )
    return {"ok": True, "updated": True, "message_id": message.id, "sync_cursor": ev["cursor"]}


def apply_late_read_watermark(
    db: Session,
    *,
    conversation_id: str,
    read_at: datetime | None = None,
    last_seen_message_id: str | None = None,
    source: str = "late_read_watermark",
    commit: bool = False,
) -> dict[str, Any]:
    """Converge a late read watermark without clearing newer unread messages or manual unread."""
    conv = db.get(Conversation, conversation_id, populate_existing=True, with_for_update=True)
    if conv is None:
        return {"ok": False, "updated": False, "reason": "CONVERSATION_NOT_FOUND"}

    target_read_at = _normalize_utc(read_at) or utcnow()
    clean_seen = (last_seen_message_id or "").strip()

    if clean_seen:
        latest_msg_id = db.scalar(
            select(Message.id)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        if latest_msg_id != clean_seen:
            return {"ok": True, "updated": False, "reason": "STALE_LAST_SEEN_MESSAGE"}

    row = db.get(ConversationInboxState, conv.id, populate_existing=True, with_for_update=True)
    if row is not None:
        prev_read = _normalize_utc(row.last_read_at)
        prev_cust = _normalize_utc(row.last_customer_message_at)
        prev_upd = _normalize_utc(row.updated_at)
        if prev_read is not None and prev_read >= target_read_at:
            return {"ok": True, "updated": False, "reason": "STALE_READ_TIMESTAMP"}
        if row.marked_unread_manually and (not clean_seen or prev_upd is None or prev_upd >= target_read_at):
            return {"ok": True, "updated": False, "reason": "PRESERVED_MANUAL_UNREAD"}
        if prev_cust is not None and prev_cust > target_read_at:
            return {"ok": True, "updated": False, "reason": "NEWER_CUSTOMER_MESSAGE"}
        if not row.is_unread and not row.marked_unread_manually and prev_read is not None and prev_read >= target_read_at:
            return {"ok": True, "updated": False, "reason": "NO_OP_ALREADY_READ"}
        row.is_unread = False
        row.unread_count = 0
        row.marked_unread_manually = False
        row.last_read_at = target_read_at
        row.updated_at = max(utcnow(), target_read_at)
    else:
        row = ConversationInboxState(
            conversation_id=conv.id,
            is_unread=False,
            unread_count=0,
            marked_unread_manually=False,
            last_read_at=target_read_at,
            updated_at=max(utcnow(), target_read_at),
        )
        db.add(row)

    db.flush()
    unread_version = _format_iso_utc(row.updated_at)
    ev = record_desk_sync_event(
        db,
        event_type="read_watermark.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source=source,
        payload={
            "conversation_id": conv.id,
            "is_unread": False,
            "unread_count": 0,
            "marked_unread_manually": False,
            "last_seen_message_id": clean_seen or None,
            "last_read_at": _format_iso_utc(row.last_read_at),
            "unread_version": unread_version,
        },
        commit=commit,
        defer_broadcast=True,
    )
    return {
        "ok": True,
        "updated": True,
        "conversation_id": conv.id,
        "unread_version": unread_version,
        "sync_cursor": ev["cursor"],
    }


class DeskSyncDbTailer:
    """Polls `desk_sync_events` in `api_only` mode so external worker writes fan out via SSE."""

    def __init__(
        self,
        *,
        session_factory: Any,
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._session_factory = session_factory
        self._poll_interval = max(0.05, float(poll_interval_seconds))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cursor = 0

    def seed_cursor(self) -> int:
        with self._session_factory() as db:
            self._last_cursor = get_latest_sync_cursor(db)
        return self._last_cursor

    def poll_once(self) -> int:
        """Read any newly committed `desk_sync_events` rows after `_last_cursor` and fan out locally."""
        from app.core.realtime_bus import publish_inbox_event

        with self._session_factory() as db:
            if not _has_desk_sync_table(db):
                return 0
            stmt = select(DeskSyncEvent).where(DeskSyncEvent.cursor > self._last_cursor)
            pg_safe = _pg_safe_visibility_clause(db)
            if pg_safe is not None:
                stmt = stmt.where(pg_safe)
            rows = (
                db.execute(stmt.order_by(DeskSyncEvent.cursor.asc()).limit(200))
                .scalars()
                .all()
            )
            emitted = 0
            for row in rows:
                ev = _serialize_event_row(row)
                self._last_cursor = max(self._last_cursor, int(row.cursor))
                publish_inbox_event(
                    conv_id=str(ev.get("conversation_id") or ""),
                    source=str(ev.get("source") or ev.get("event_type") or "desk_tailer"),
                    event_type=str(ev.get("event_type") or "sync_event"),
                    imported=1 if ev.get("event_type") == "message.created" else 0,
                    cursor=int(row.cursor),
                    sync_event=ev,
                )
                emitted += 1
            return emitted

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception:
                logger.debug("DeskSyncDbTailer poll failed", exc_info=True)
            self._stop_event.wait(timeout=self._poll_interval)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        try:
            self.seed_cursor()
        except Exception:
            self._last_cursor = 0
        self._thread = threading.Thread(
            target=self._run_loop,
            name="citilap-desk-sync-tailer",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 0.5) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
