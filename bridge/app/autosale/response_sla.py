"""
Package 2 (ChatbotX-inspired): Working-Hours-Aware Response SLA State Machine.

Tracks when a customer is awaiting a human Sale reply (`awaiting_human_since`),
computes working-hours-adjusted `response_due_at` and `breaching_at` deadlines
using `AccountSchedule`, and classifies live conversations as:
- `BREACHED`  (Overdue)
- `BREACHING` (Due soon — last 25% of SLA window)
- `OK`        (Within SLA)
- `CLOSED`    (Answered or not waiting)
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.autosale.schedule import add_working_seconds, working_seconds_between
from app.core.models import ConversationSlaState, utcnow

DEFAULT_SLA_TARGET_SECONDS = 900  # 15 minutes
DEFAULT_BREACHING_THRESHOLD_PCT = 25


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def open_human_reply_sla(
    db: Session,
    *,
    conversation_id: str,
    account_id: str,
    target_seconds: int = DEFAULT_SLA_TARGET_SECONDS,
    breaching_threshold_pct: int = DEFAULT_BREACHING_THRESHOLD_PCT,
    now_utc: datetime | None = None,
    commit: bool = False,
) -> ConversationSlaState | None:
    """
    Open an SLA waiting window when an inbound customer message arrives.
    - Keeps the earliest open `awaiting_human_since` (does not reset deadline on burst messages).
    - Ignores stale out-of-order messages older than `last_human_closed_at`.
    """
    if not inspect(db.connection()).has_table(ConversationSlaState.__tablename__):
        return None

    now = _ensure_utc(now_utc)
    safe_target = max(60, min(86400 * 7, int(target_seconds)))
    safe_pct = max(5, min(90, int(breaching_threshold_pct)))

    row = db.get(ConversationSlaState, conversation_id)
    if row is not None:
        if row.last_human_closed_at is not None and now <= _ensure_utc(row.last_human_closed_at):
            return row
        if row.awaiting_human_since is not None:
            # Already awaiting a reply — keep the earliest window start and deadline
            return row

    due_at = add_working_seconds(db, account_id=account_id, start_utc=now, seconds=safe_target)
    breach_offset = max(30, int(safe_target * (100 - safe_pct) / 100))
    breaching_at = add_working_seconds(
        db, account_id=account_id, start_utc=now, seconds=breach_offset
    )

    if row is None:
        row = ConversationSlaState(
            conversation_id=conversation_id,
            account_id=account_id,
            awaiting_human_since=now,
            last_human_closed_at=None,
            response_due_at=due_at,
            breaching_at=breaching_at,
            target_seconds=safe_target,
            updated_at=now,
        )
        db.add(row)
    else:
        row.account_id = account_id
        row.awaiting_human_since = now
        row.response_due_at = due_at
        row.breaching_at = breaching_at
        row.target_seconds = safe_target
        row.updated_at = now

    if commit:
        db.commit()
    else:
        db.flush()
    return row


def close_human_reply_sla(
    db: Session,
    *,
    conversation_id: str,
    now_utc: datetime | None = None,
    commit: bool = False,
) -> ConversationSlaState | None:
    """Close an open SLA waiting window when a human Sale replies, recording working-hours latency."""
    if not inspect(db.connection()).has_table(ConversationSlaState.__tablename__):
        return None

    now = _ensure_utc(now_utc)
    row = db.get(ConversationSlaState, conversation_id)
    if row is None:
        return None

    if row.awaiting_human_since is not None:
        since = _ensure_utc(row.awaiting_human_since)
        elapsed_working = working_seconds_between(
            db, account_id=row.account_id, start_utc=since, end_utc=now
        )
        row.last_response_seconds = elapsed_working
        row.last_sla_met = elapsed_working <= (row.target_seconds or DEFAULT_SLA_TARGET_SECONDS)

    row.awaiting_human_since = None
    row.response_due_at = None
    row.breaching_at = None
    row.last_human_closed_at = now
    row.updated_at = now

    if commit:
        db.commit()
    else:
        db.flush()
    return row


def _format_duration_vi(total_seconds: int) -> str:
    secs = abs(int(total_seconds))
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}p"
    hours = mins // 60
    rem_mins = mins % 60
    if rem_mins == 0:
        return f"{hours}h"
    return f"{hours}h{rem_mins}p"


def evaluate_conversation_sla(
    row: ConversationSlaState | None,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute display-ready SLA status and badge metadata for a conversation."""
    if row is None or row.awaiting_human_since is None or row.response_due_at is None:
        return {
            "status": "CLOSED",
            "badge": "neutral",
            "label": "Đã phản hồi" if (row and row.last_human_closed_at) else "—",
            "remaining_seconds": None,
            "last_response_seconds": row.last_response_seconds if row else None,
            "last_sla_met": row.last_sla_met if row else None,
            "due_at": None,
        }

    now = _ensure_utc(now_utc)
    due = _ensure_utc(row.response_due_at)
    breaching = _ensure_utc(row.breaching_at) if row.breaching_at else due
    rem = int((due - now).total_seconds())

    if rem < 0:
        return {
            "status": "BREACHED",
            "badge": "danger",
            "label": f"Quá hạn {_format_duration_vi(rem)}",
            "remaining_seconds": rem,
            "last_response_seconds": row.last_response_seconds,
            "last_sla_met": row.last_sla_met,
            "due_at": due.isoformat(),
        }
    if now >= breaching:
        return {
            "status": "BREACHING",
            "badge": "warn",
            "label": f"Sắp quá hạn ({_format_duration_vi(rem)})",
            "remaining_seconds": rem,
            "last_response_seconds": row.last_response_seconds,
            "last_sla_met": row.last_sla_met,
            "due_at": due.isoformat(),
        }
    return {
        "status": "OK",
        "badge": "ok",
        "label": f"Còn {_format_duration_vi(rem)}",
        "remaining_seconds": rem,
        "last_response_seconds": row.last_response_seconds,
        "last_sla_met": row.last_sla_met,
        "due_at": due.isoformat(),
    }


def get_sla_map_for_conversations(
    db: Session,
    conversation_ids: list[str],
    *,
    now_utc: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    if not conversation_ids or not inspect(db.connection()).has_table(ConversationSlaState.__tablename__):
        return {}
    rows = (
        db.query(ConversationSlaState)
        .filter(ConversationSlaState.conversation_id.in_(conversation_ids))
        .all()
    )
    now = _ensure_utc(now_utc)
    return {r.conversation_id: evaluate_conversation_sla(r, now_utc=now) for r in rows}
