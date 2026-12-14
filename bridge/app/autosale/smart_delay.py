"""
Package 1 (ChatbotX-inspired):
1. Smart Delay / Inbound Message Batching (coalesces burst customer messages before AI reply).
2. Per-Contact Automation Circuit Breaker (prevents trigger/AI/follow-up spam loops).

All operations are strictly offline, DB-backed (SQLite + PostgreSQL compatible), and honor
CitiLap Auto safety invariants (`HUMAN_ACTIVE` lock, `STOP_ALL`, idempotent task keys).
"""
from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import inspect, select, true
from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    AutomationCircuitWindow,
    Conversation,
    HandoffState,
    InboundMessageBatch,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)

# High-intent Vietnamese keywords that bypass Smart Delay for immediate response
DEFAULT_IMMEDIATE_KEYWORDS: tuple[str, ...] = (
    "dat coc",
    "chot don",
    "chot luon",
    "chuyen khoan",
    "stk",
    "dia chi shop",
    "qua shop",
    "ship luon",
    "mua luon",
    "goi lai",
)

DEFAULT_SMART_DELAY_SECONDS = 8
DEFAULT_CIRCUIT_LIMIT = 5
DEFAULT_CIRCUIT_WINDOW_SECONDS = 60


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_vi_match(text: str) -> str:
    """Lowercase and strip Vietnamese diacritics for deterministic keyword matching."""
    raw = (text or "").strip().lower().replace("đ", "d")
    decomposed = unicodedata.normalize("NFD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip()


def matches_immediate_keyword(
    text: str,
    keywords: tuple[str, ...] = DEFAULT_IMMEDIATE_KEYWORDS,
) -> bool:
    norm = _normalize_vi_match(text)
    if not norm:
        return False
    return any(kw in norm for kw in keywords)


def is_media_only_message(text: str | None, has_attachments: bool = False) -> bool:
    """
    Mirror ChatbotX's `enqueue-message.ts` rule: bare photo/sticker/voice without text
    should not immediately trigger an AI reply unless explicitly matched.
    """
    return not (text or "").strip() and bool(has_attachments)


@dataclass
class BatchEnqueueResult:
    action: str  # BUFFERED | IMMEDIATE | SKIPPED_MEDIA_ONLY | SKIPPED_EMPTY
    conversation_id: str
    message_count: int
    combined_text: str
    due_at: datetime | None


def enqueue_inbound_message_batch(
    db: Session,
    *,
    conversation_id: str,
    account_id: str,
    message_id: str,
    content_text: str,
    has_attachments: bool = False,
    delay_seconds: int = DEFAULT_SMART_DELAY_SECONDS,
    now_utc: datetime | None = None,
    commit: bool = False,
) -> BatchEnqueueResult:
    """
    Buffer an inbound customer message into a sliding-window batch (`extend=True, replace=True`).
    - Bare media-only messages (no text) are skipped from triggering AI.
    - Live models receive a uniform delay regardless of message content.
    - Otherwise, messages are coalesced and `due_at` is extended by `delay_seconds`.
    """
    clean_text = (content_text or "").strip()
    if is_media_only_message(clean_text, has_attachments=has_attachments):
        return BatchEnqueueResult(
            action="SKIPPED_MEDIA_ONLY",
            conversation_id=conversation_id,
            message_count=0,
            combined_text="",
            due_at=None,
        )
    if not clean_text:
        return BatchEnqueueResult(
            action="SKIPPED_EMPTY",
            conversation_id=conversation_id,
            message_count=0,
            combined_text="",
            due_at=None,
        )

    now = _ensure_utc(now_utc)
    safe_delay = max(0, min(60, int(delay_seconds)))
    immediate = safe_delay == 0 or (
        settings.ai_provider_mode not in ("direct_9router", "cloud_ai") and matches_immediate_keyword(clean_text)
    )

    if not inspect(db.connection()).has_table(InboundMessageBatch.__tablename__):
        return BatchEnqueueResult(
            action="IMMEDIATE" if immediate else "BUFFERED",
            conversation_id=conversation_id,
            message_count=1,
            combined_text=clean_text,
            due_at=now if immediate else now + timedelta(seconds=safe_delay),
        )

    batch = db.get(InboundMessageBatch, conversation_id, with_for_update=True, populate_existing=True)
    if batch is None or batch.status != "BUFFERING":
        msg_ids = [message_id]
        combined = clean_text
        due_at = now if immediate else now + timedelta(seconds=safe_delay)
        if batch is None:
            batch = InboundMessageBatch(
                conversation_id=conversation_id,
                account_id=account_id,
                message_ids_json=json.dumps(msg_ids),
                combined_text=combined,
                message_count=1,
                due_at=due_at,
                status="FLUSHED" if immediate else "BUFFERING",
                updated_at=now,
            )
            db.add(batch)
        else:
            batch.account_id = account_id
            batch.message_ids_json = json.dumps(msg_ids)
            batch.combined_text = combined
            batch.message_count = 1
            batch.due_at = due_at
            batch.status = "FLUSHED" if immediate else "BUFFERING"
            batch.updated_at = now
    else:
        try:
            msg_ids = json.loads(batch.message_ids_json or "[]")
            if not isinstance(msg_ids, list):
                msg_ids = []
        except Exception:
            msg_ids = []
        if message_id not in msg_ids:
            msg_ids.append(message_id)
            combined = f"{batch.combined_text}\n{clean_text}".strip() if batch.combined_text else clean_text
        else:
            combined = batch.combined_text or clean_text
        due_at = now if immediate else now + timedelta(seconds=safe_delay)
        batch.account_id = account_id
        batch.message_ids_json = json.dumps(msg_ids)
        batch.combined_text = combined
        batch.message_count = len(msg_ids)
        batch.due_at = due_at
        batch.status = "FLUSHED" if immediate else "BUFFERING"
        batch.updated_at = now

    if commit:
        db.commit()
    else:
        db.flush()

    return BatchEnqueueResult(
        action="IMMEDIATE" if immediate else "BUFFERED",
        conversation_id=conversation_id,
        message_count=batch.message_count,
        combined_text=batch.combined_text,
        due_at=due_at,
    )


def cancel_inbound_message_batch(
    db: Session,
    *,
    conversation_id: str,
    commit: bool = False,
) -> bool:
    """Cancel any buffered inbound messages (e.g. when a human Sale takes over)."""
    if not inspect(db.connection()).has_table(InboundMessageBatch.__tablename__):
        return False
    batch = db.get(InboundMessageBatch, conversation_id, with_for_update=True, populate_existing=True)
    if batch is None or batch.status != "BUFFERING":
        return False
    batch.status = "CANCELLED"
    batch.updated_at = utcnow()
    if commit:
        db.commit()
    else:
        db.flush()
    return True


def coalesce_pending_ai_conversation_tasks(
    db: Session,
    *,
    conversation_id: str,
    latest_text: str,
) -> str:
    """Combine unanswered inbound turns verbatim. Never cancel human, trial or scheduled sends."""
    parts = []
    rows = db.query(Task).filter_by(
        conversation_id=conversation_id, origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.PENDING.value,
    ).order_by(Task.created_at, Task.id).with_for_update().populate_existing()
    for task in rows:
        try:
            payload = json.loads(task.payload_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or "_trial_mid" in payload or not payload.get("customer_text"):
            continue
        if not task.idempotency_key.startswith(("msg:", "msg_batch:")):
            continue
        parts.append(str(payload["customer_text"]))
        task.status = TaskStatus.CANCELLED_STALE.value
        task.error_message = "COALESCED_INTO_NEWER_TURN"
    if latest_text:
        parts.append(latest_text)
    return "\n".join(parts)


def flush_due_inbound_batches(
    db: Session,
    *,
    now_utc: datetime | None = None,
    limit: int = 20,
    create_ai_tasks: bool = True,
    account_id: str | None = None,
) -> dict[str, Any]:
    """
    Flush all `BUFFERING` batches whose `due_at <= now_utc` into a single coalesced
    AI `MESSENGER_SEND` task per conversation (honoring `STOP_ALL`, `Account.status == ACTIVE`,
    `Account.stop_flag == False`, `HUMAN_ACTIVE`, `AI_AUTO`, `SyncState.READY`, and the
    fail-closed per-contact circuit breaker).
    """
    from app.autosale.inbox_pro import is_conversation_human_yielding

    now = _ensure_utc(now_utc)
    if not inspect(db.connection()).has_table(InboundMessageBatch.__tablename__):
        return {"ok": True, "flushed_count": 0, "tasks_created": 0, "items": []}

    # Check STOP_ALL only when system_flags row exists; if explicitly TRUE, hold/skip task creation!
    from app.core.models import SystemFlag

    stop_flag_row = db.get(SystemFlag, "STOP_ALL")
    stop_all_explicit = bool(
        stop_flag_row is not None
        and isinstance(stop_flag_row.value, str)
        and stop_flag_row.value.strip().upper() != "FALSE"
    )
    if stop_all_explicit and create_ai_tasks:
        return {
            "ok": True,
            "action": "SKIPPED_STOP_ALL",
            "flushed_count": 0,
            "tasks_created": 0,
            "items": [],
        }

    rows = (
        db.execute(
            select(InboundMessageBatch)
            .where(
                InboundMessageBatch.status == "BUFFERING",
                InboundMessageBatch.due_at <= now,
                InboundMessageBatch.account_id == account_id if account_id else true(),
            )
            .order_by(InboundMessageBatch.due_at.asc())
            .limit(max(1, min(100, int(limit))))
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )

    items: list[dict[str, Any]] = []
    tasks_created = 0
    for batch in rows:
        conv = db.get(Conversation, batch.conversation_id)
        acc = db.get(Account, batch.account_id)
        batch.status = "FLUSHED"
        batch.updated_at = now
        try:
            ids = json.loads(batch.message_ids_json or "[]")
        except ValueError:
            ids = []
        latest = db.query(Message.id, Message.sender_origin).filter_by(
            conversation_id=batch.conversation_id, account_id=batch.account_id,
        ).order_by(Message.created_at.desc(), Message.id.desc()).first()

        task_id: str | None = None
        skipped_reason: str | None = None
        if not isinstance(ids, list) or not ids or (latest and (
            latest.sender_origin != SenderOrigin.CUSTOMER.value or latest.id != ids[-1]
        )):
            skipped_reason = "STALE_INBOUND_BATCH"
        elif is_conversation_human_yielding(db, batch.conversation_id, now_utc=now):
            skipped_reason = "HUMAN_YIELD_COOLDOWN"
        elif (
            create_ai_tasks
            and conv is not None
            and acc is not None
            and conv.account_id == batch.account_id
            and not acc.stop_flag
            and acc.status == AccountStatus.ACTIVE.value
            and acc.messenger_mode == MessengerMode.AI_AUTO.value
            and conv.handoff_state == HandoffState.AI_AUTO.value
            and conv.sync_state == SyncState.READY.value
        ):
            cb = try_acquire_contact_circuit(
                db,
                rule_key="ai_messenger_reply",
                contact_key=conv.id,
                limit=DEFAULT_CIRCUIT_LIMIT,
                window_seconds=DEFAULT_CIRCUIT_WINDOW_SECONDS,
                now_utc=now,
                commit=False,
            )
            if not cb.allowed:
                skipped_reason = "CIRCUIT_BREAKER_TRIPPED"
            else:
                idem_key = f"msg:{conv.id}:{conv.context_version}"
                existing = (
                    db.query(Task.id).filter(Task.idempotency_key.in_(
                        (idem_key, f"msg_batch:{conv.id}:{conv.context_version}")
                    )).first()
                )
                if existing is None:
                    merged_txt = coalesce_pending_ai_conversation_tasks(
                        db,
                        conversation_id=conv.id,
                        latest_text=batch.combined_text,
                    )
                    task_id = f"tsk_ai_{uuid.uuid4().hex[:10]}"
                    ai_task = Task(
                        id=task_id,
                        account_id=batch.account_id,
                        conversation_id=conv.id,
                        origin=TaskOrigin.AI.value,
                        type=TaskType.MESSENGER_SEND.value,
                        priority=5,
                        idempotency_key=idem_key,
                        status=TaskStatus.PENDING.value,
                        expected_handoff_v=conv.handoff_version,
                        expected_context_v=conv.context_version,
                        expected_policy_v=settings.current_policy_version,
                        payload_json=json.dumps(
                            {
                                "customer_text": merged_txt,
                                "external_thread_id": conv.external_thread_id,
                                "batched_message_count": batch.message_count,
                                "batched_message_ids": ids,
                                "last_customer_message_id": ids[-1],
                            },
                            ensure_ascii=False,
                        ),
                        created_at=now,
                    )
                    db.add(ai_task)
                    tasks_created += 1
        elif conv is None:
            skipped_reason = "CONVERSATION_NOT_FOUND"
        elif acc is None or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
            skipped_reason = "ACCOUNT_STOPPED_OR_INACTIVE"
        else:
            skipped_reason = f"NOT_AI_AUTO({conv.handoff_state})"

        items.append(
            {
                "conversation_id": batch.conversation_id,
                "message_count": batch.message_count,
                "combined_text": batch.combined_text,
                "task_id": task_id,
                "skipped_reason": skipped_reason,
            }
        )

    db.commit()
    if tasks_created > 0:
        try:
            from app.core.realtime_bus import wake_connector_outbound

            wake_connector_outbound()
        except Exception:
            pass
    return {
        "ok": True,
        "flushed_count": len(items),
        "tasks_created": tasks_created,
        "items": items,
    }


# ==================== Per-Contact Automation Circuit Breaker ====================


@dataclass
class CircuitAcquireResult:
    allowed: bool
    rule_key: str
    contact_key: str
    run_count: int
    limit: int
    window_seconds: int
    tripped_count: int


def try_acquire_contact_circuit(
    db: Session,
    *,
    rule_key: str,
    contact_key: str,
    limit: int = DEFAULT_CIRCUIT_LIMIT,
    window_seconds: int = DEFAULT_CIRCUIT_WINDOW_SECONDS,
    now_utc: datetime | None = None,
    commit: bool = False,
) -> CircuitAcquireResult:
    """
    Fixed-window per-(rule, contact) Circuit Breaker inspired by ChatbotX `docs/trigger-actions.md`.
    Prevents tight automation/webhook/AI/follow-up loops from spamming a single customer.
    """
    clean_rule = (rule_key or "default").strip()[:64]
    clean_contact = (contact_key or "unknown").strip()[:128]
    safe_limit = max(1, min(1000, int(limit)))
    safe_window = max(5, min(86400, int(window_seconds)))
    now = _ensure_utc(now_utc)
    w_key = f"{clean_rule}:{clean_contact}"[:192]

    if not inspect(db.connection()).has_table(AutomationCircuitWindow.__tablename__):
        # Fail-closed when circuit breaker table is missing so dropped/unmigrated table never spams outbound!
        return CircuitAcquireResult(
            allowed=False,
            rule_key=clean_rule,
            contact_key=clean_contact,
            run_count=0,
            limit=safe_limit,
            window_seconds=safe_window,
            tripped_count=1,
        )

    row = db.get(AutomationCircuitWindow, w_key)
    if row is None:
        row = AutomationCircuitWindow(
            window_key=w_key,
            rule_key=clean_rule,
            contact_key=clean_contact,
            run_count=1,
            window_started_at=now,
            window_seconds=safe_window,
            limit_value=safe_limit,
            tripped_count=0,
            last_tripped_at=None,
            updated_at=now,
        )
        db.add(row)
        allowed = True
    else:
        started = _ensure_utc(row.window_started_at)
        elapsed = (now - started).total_seconds()
        if elapsed >= safe_window:
            row.window_started_at = now
            row.run_count = 1
            row.window_seconds = safe_window
            row.limit_value = safe_limit
            row.updated_at = now
            allowed = True
        elif row.run_count < safe_limit:
            row.run_count += 1
            row.window_seconds = safe_window
            row.limit_value = safe_limit
            row.updated_at = now
            allowed = True
        else:
            row.tripped_count = (row.tripped_count or 0) + 1
            row.last_tripped_at = now
            row.updated_at = now
            allowed = False

    if commit:
        db.commit()
    else:
        db.flush()

    return CircuitAcquireResult(
        allowed=allowed,
        rule_key=clean_rule,
        contact_key=clean_contact,
        run_count=row.run_count,
        limit=safe_limit,
        window_seconds=safe_window,
        tripped_count=row.tripped_count or 0,
    )


def list_circuit_breaker_status(db: Session, *, limit: int = 50) -> list[dict[str, Any]]:
    if not inspect(db.connection()).has_table(AutomationCircuitWindow.__tablename__):
        return []
    rows = (
        db.query(AutomationCircuitWindow)
        .order_by(AutomationCircuitWindow.updated_at.desc())
        .limit(max(1, min(200, int(limit))))
        .all()
    )
    return [
        {
            "window_key": r.window_key,
            "rule_key": r.rule_key,
            "contact_key": r.contact_key,
            "run_count": r.run_count,
            "limit": r.limit_value,
            "window_seconds": r.window_seconds,
            "tripped_count": r.tripped_count,
            "last_tripped_at": r.last_tripped_at.isoformat() if r.last_tripped_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]


def reset_circuit_breaker_window(db: Session, *, window_key: str) -> bool:
    if not inspect(db.connection()).has_table(AutomationCircuitWindow.__tablename__):
        return False
    row = db.get(AutomationCircuitWindow, window_key)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True
