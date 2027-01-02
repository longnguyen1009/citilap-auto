"""Task Engine, Account Lock, Lease, Fencing, Authorize Dispatch & Post-Restore Quarantine."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, Unpack

from sqlalchemy import and_, func, inspect, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, CursorResult, Result
from sqlalchemy.orm import Session

from app.catalog.adapter import task_requires_catalog_validation
from app.config import settings
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    AuditLog,
    AuthorLead,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    GroupMode,
    HandoffState,
    MessengerMode,
    OutboundDispatch,
    PublishPlan,
    SyncState,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskSchedule,
    TaskStatus,
    TaskType,
    utcnow,
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _cursor_rowcount(result: Result[Unpack[tuple[Any, ...]]]) -> int:
    """Extract affected row count from a SQLAlchemy DML CursorResult (IMP-08)."""
    if isinstance(result, CursorResult):
        return int(result.rowcount or 0)
    return 0


QUOTA_GOVERNED_TASK_TYPES: tuple[str, ...] = (
    TaskType.GROUP_COMMENT.value,
    TaskType.GROUP_POST.value,
    TaskType.PAGE_POST.value,
)

# Conservative accounting: SENDING, UNCERTAIN (unknown platform delivery), and SUCCEEDED
# all consume hourly/daily quotas and min-action-gap windows.
QUOTA_COUNTED_STATUSES: tuple[str, ...] = (
    TaskStatus.SENDING.value,
    TaskStatus.UNCERTAIN.value,
    TaskStatus.SUCCEEDED.value,
)


def normalize_stable_author_id(author_id: str | None) -> str | None:
    """Return a trimmed stable Facebook author ID, or None if missing/placeholder."""
    if not author_id:
        return None
    cleaned = author_id.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered.startswith("temp_") or lowered in {"unknown", "anonymous", "none", "null"}:
        return None
    return cleaned


def _resolve_task_group_context(
    session: Session,
    task: Task,
    *,
    lock_for_share: bool = False,
) -> tuple[str | None, DiscoveredPost | None, str | None, str | None, str | None]:
    """
    Resolve fresh (group_id, discovered_post, fb_post_id, author_id, author_name) for a Group task.
    Uses `populate_existing=True` so cross-session updates are always observed.
    When `lock_for_share=True`, locks linked DiscoveredPost / PublishPlan rows FOR SHARE.
    """
    group_id: str | None = None
    disc_post: DiscoveredPost | None = None
    fb_post_id: str | None = None
    author_id: str | None = None
    author_name: str | None = None

    if task.discovered_post_id:
        dp_stmt = (
            select(DiscoveredPost)
            .where(DiscoveredPost.id == task.discovered_post_id)
            .execution_options(populate_existing=True)
        )
        if lock_for_share:
            dp_stmt = dp_stmt.with_for_update(read=True)
        disc_post = session.execute(dp_stmt).scalar_one_or_none()
        if disc_post is not None:
            group_id = disc_post.group_id
            fb_post_id = disc_post.fb_post_id
            author_id = disc_post.author_id
            author_name = disc_post.author_name

    if not group_id and task.publish_plan_id:
        pp_stmt = (
            select(PublishPlan)
            .where(PublishPlan.id == task.publish_plan_id)
            .execution_options(populate_existing=True)
        )
        if lock_for_share:
            pp_stmt = pp_stmt.with_for_update(read=True)
        pub_plan = session.execute(pp_stmt).scalar_one_or_none()
        if pub_plan and pub_plan.target_type == "GROUP":
            group_id = pub_plan.target_id

    payload_obj: dict[str, Any] = {}
    try:
        parsed = json.loads(task.payload_json or "{}")
        if isinstance(parsed, dict):
            payload_obj = parsed
    except Exception:
        payload_obj = {}

    if not group_id:
        raw_gid = payload_obj.get("group_id") or (
            payload_obj.get("target_id") if payload_obj.get("target_type") == "GROUP" else None
        )
        if isinstance(raw_gid, str) and raw_gid.strip():
            group_id = raw_gid.strip()

    if not fb_post_id:
        raw_pid = payload_obj.get("fb_post_id")
        if isinstance(raw_pid, str) and raw_pid.strip():
            fb_post_id = raw_pid.strip()

    # Only fall back to payload_json for author metadata when no DiscoveredPost row is linked.
    if disc_post is None:
        raw_aid = payload_obj.get("author_id")
        if isinstance(raw_aid, str) and raw_aid.strip():
            author_id = raw_aid.strip()
        raw_aname = payload_obj.get("author_name")
        if isinstance(raw_aname, str) and raw_aname.strip():
            author_name = raw_aname.strip()

    return group_id, disc_post, fb_post_id, author_id, author_name


def _verify_worker_lease_and_lock(
    task: Task,
    acc_lock: AccountLock | None,
    *,
    worker_id: str,
    task_lease_generation: int,
    account_lock_generation: int,
    now_utc: datetime,
) -> tuple[bool, str]:
    lease_until_utc = _as_utc(task.lease_until)
    if (
        task.status != TaskStatus.LEASED.value
        or task.lease_owner != worker_id
        or task.lease_generation != task_lease_generation
        or not lease_until_utc
        or lease_until_utc <= now_utc
    ):
        return False, "TASK_LEASE_INVALID_OR_EXPIRED"

    acc_lock_until_utc = _as_utc(acc_lock.lock_until) if acc_lock else None
    if (
        not acc_lock
        or acc_lock.lock_owner != worker_id
        or acc_lock.lock_generation != account_lock_generation
        or not acc_lock_until_utc
        or acc_lock_until_utc <= now_utc
    ):
        return False, "ACCOUNT_LOCK_INVALID_OR_EXPIRED"

    return True, "OK"


def _ensure_author_lead_row_exists(
    session: Session,
    *,
    author_id: str,
    author_name: str | None,
    group_id: str | None,
    now_utc: datetime,
) -> None:
    """
    Atomically create a lockable AuthorLead row with last_commented_at=NULL using native DB
    INSERT ... ON CONFLICT DO NOTHING (PostgreSQL & SQLite) so the immediately following
    SELECT ... FOR UPDATE strictly serializes concurrent accounts competing for the same author.
    """
    bind = session.get_bind()
    dialect_name = bind.dialect.name
    if dialect_name == "postgresql":
        pg_stmt = (
            pg_insert(AuthorLead)
            .values(
                author_id=author_id,
                author_name=author_name,
                first_seen_group_id=group_id,
                last_commented_at=None,
                last_commented_by_account_id=None,
                last_commented_post_id=None,
                total_interactions=0,
                lead_status="NEW",
                created_at=now_utc,
            )
            .on_conflict_do_nothing(index_elements=["author_id"])
        )
        session.execute(pg_stmt)
    elif dialect_name == "sqlite":
        sqlite_stmt = (
            sqlite_insert(AuthorLead)
            .values(
                author_id=author_id,
                author_name=author_name,
                first_seen_group_id=group_id,
                last_commented_at=None,
                last_commented_by_account_id=None,
                last_commented_post_id=None,
                total_interactions=0,
                lead_status="NEW",
                created_at=now_utc,
            )
            .on_conflict_do_nothing(index_elements=["author_id"])
        )
        session.execute(sqlite_stmt)
    else:
        existing = session.execute(
            select(AuthorLead)
            .where(AuthorLead.author_id == author_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                AuthorLead(
                    author_id=author_id,
                    author_name=author_name,
                    first_seen_group_id=group_id,
                    last_commented_at=None,
                    last_commented_by_account_id=None,
                    last_commented_post_id=None,
                    total_interactions=0,
                    lead_status="NEW",
                    created_at=now_utc,
                )
            )
            session.flush()


class QuotaUsage(NamedTuple):
    comments_last_hour: int = 0
    comments_sent_today: int = 0
    posts_sent_today: int = 0


def quota_by_account(db: Session, now: datetime | None = None) -> dict[str, QuotaUsage]:
    """Batch UI projection of dispatch accounting. Never reset or reserve quota here."""
    now = now or utcnow()
    hour = now - timedelta(hours=1)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sent = func.coalesce(Task.sending_started_at, Task.completed_at, Task.created_at)
    comment = Task.type == TaskType.GROUP_COMMENT.value
    rows = db.query(
        Task.account_id,
        func.count().filter(comment, sent >= hour),
        func.count().filter(comment, sent >= day),
        func.count().filter(~comment, sent >= day),
    ).filter(
        Task.type.in_(QUOTA_GOVERNED_TASK_TYPES),
        Task.status.in_(QUOTA_COUNTED_STATUSES),
        sent >= min(hour, day),
    ).group_by(Task.account_id)
    return {aid: QuotaUsage(hourly, daily, posts) for aid, hourly, daily, posts in rows}


def _query_account_quota_usage(
    session: Session,
    acc: Account,
    now_utc: datetime,
) -> tuple[int, int, int, datetime | None]:
    """
    Compute fresh (hourly_comments, daily_comments, daily_posts, latest_action_ts) directly from
    tasks in SENDING / UNCERTAIN / SUCCEEDED (plus acc.last_action_at for min-gap safety).
    Never commits and never relies on stale ORM cache.
    """
    day_start_utc = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    one_hour_ago = now_utc - timedelta(hours=1)
    gap_seconds = max(0, int(acc.min_action_gap_seconds or 0))
    gap_cutoff = now_utc - timedelta(seconds=gap_seconds)
    sql_window_start = min(day_start_utc, one_hour_ago, gap_cutoff) - timedelta(minutes=5)

    rows = session.execute(
        select(
            Task.type,
            Task.sending_started_at,
            Task.completed_at,
            Task.created_at,
        ).where(
            Task.account_id == acc.id,
            Task.type.in_(QUOTA_GOVERNED_TASK_TYPES),
            Task.status.in_(QUOTA_COUNTED_STATUSES),
            or_(
                Task.sending_started_at >= sql_window_start,
                Task.completed_at >= sql_window_start,
                Task.created_at >= sql_window_start,
            ),
        )
    ).all()

    hourly_comments = 0
    daily_comments = 0
    daily_posts = 0
    latest_action_ts = _as_utc(acc.last_action_at)

    for t_type, sending_ts, completed_ts, created_ts in rows:
        s_utc = _as_utc(sending_ts)
        c_utc = _as_utc(completed_ts)
        cr_utc = _as_utc(created_ts)
        count_ts = s_utc or c_utc or cr_utc
        gap_candidates = [ts for ts in (s_utc, c_utc) if ts is not None]
        gap_ts = max(gap_candidates) if gap_candidates else cr_utc

        if count_ts is not None:
            if t_type == TaskType.GROUP_COMMENT.value:
                if count_ts >= one_hour_ago:
                    hourly_comments += 1
                if count_ts >= day_start_utc:
                    daily_comments += 1
            elif t_type in (TaskType.GROUP_POST.value, TaskType.PAGE_POST.value):
                if count_ts >= day_start_utc:
                    daily_posts += 1

        if gap_ts is not None and (latest_action_ts is None or gap_ts > latest_action_ts):
            latest_action_ts = gap_ts

    return hourly_comments, daily_comments, daily_posts, latest_action_ts


def _evaluate_account_quota(
    session: Session,
    acc: Account,
    *,
    task_type: str,
    now_utc: datetime,
) -> tuple[bool, str, int, int]:
    """
    Evaluate F1 per-account limits from authoritative task rows (SENDING/UNCERTAIN/SUCCEEDED).
    Only MESSENGER_SEND / non-quota task types are exempt so comment/post pacing never delays
    inbox replies; HUMAN GROUP_COMMENT/GROUP_POST/PAGE_POST tasks still obey F1 quotas.
    """
    if task_type == TaskType.MESSENGER_SEND.value or task_type not in QUOTA_GOVERNED_TASK_TYPES:
        return True, "QUOTA_EXEMPT_MESSENGER", 0, 0

    hourly_comments, daily_comments, daily_posts, latest_action_ts = _query_account_quota_usage(
        session, acc, now_utc
    )

    gap_seconds = max(0, int(acc.min_action_gap_seconds or 0))
    if latest_action_ts is not None and gap_seconds > 0:
        elapsed = (now_utc - latest_action_ts).total_seconds()
        if elapsed < gap_seconds:
            return (
                False,
                f"MIN_GAP_NOT_MET:{int(max(0.0, elapsed))}s<{gap_seconds}s",
                daily_comments,
                daily_posts,
            )

    if task_type == TaskType.GROUP_COMMENT.value:
        if daily_comments >= acc.max_comments_per_day:
            return (
                False,
                f"DAILY_COMMENT_LIMIT_REACHED:{daily_comments}",
                daily_comments,
                daily_posts,
            )
        if hourly_comments >= acc.max_comments_per_hour:
            return (
                False,
                f"HOURLY_COMMENT_LIMIT_REACHED:{hourly_comments}",
                daily_comments,
                daily_posts,
            )
    elif task_type in (TaskType.GROUP_POST.value, TaskType.PAGE_POST.value):
        if daily_posts >= acc.max_posts_per_day:
            return (
                False,
                f"DAILY_POST_LIMIT_REACHED:{daily_posts}",
                daily_comments,
                daily_posts,
            )

    return True, "OK", daily_comments, daily_posts


@dataclass
class AcquiredAccountLock:
    account_id: str
    lock_owner: str
    lock_generation: int
    lock_until: datetime
    fenced_previous_owner: str | None = None
    fenced_previous_generation: int | None = None


@dataclass
class LeasedTask:
    task_id: str
    account_id: str
    lease_owner: str
    lease_generation: int
    lease_until: datetime


def ensure_stop_all_flag_bootstrapped(
    session_or_conn: Session | Connection,
    *,
    default_value: str = "TRUE",
) -> None:
    """
    Idempotently bootstrap the `STOP_ALL` row (defaulting to fail-closed 'TRUE') via native
    INSERT ... ON CONFLICT DO NOTHING (PostgreSQL & SQLite) so concurrent init/seed/operator
    writes never race on duplicate insert and existing values are never overwritten.
    """
    now = utcnow()
    dialect_name = (
        session_or_conn.get_bind().dialect.name
        if isinstance(session_or_conn, Session)
        else session_or_conn.dialect.name
    )
    if dialect_name == "postgresql":
        pg_stmt = (
            pg_insert(SystemFlag)
            .values(key="STOP_ALL", value=default_value, updated_at=now)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        session_or_conn.execute(pg_stmt)
    elif dialect_name == "sqlite":
        sqlite_stmt = (
            sqlite_insert(SystemFlag)
            .values(key="STOP_ALL", value=default_value, updated_at=now)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        session_or_conn.execute(sqlite_stmt)
    else:
        raise NotImplementedError(
            f"Unsupported database dialect for atomic STOP_ALL bootstrap: {dialect_name}"
        )


def is_stop_all_enabled(session: Session, *, for_share: bool = False) -> bool:
    return stop_all_state(session, for_share=for_share)[0]


def stop_all_state(session: Session, *, for_share: bool = False) -> tuple[bool, str]:
    """
    Fail-closed global STOP_ALL check: missing row or any value other than 'FALSE' denies work.
    """
    stmt = (
        select(SystemFlag)
        .where(SystemFlag.key == "STOP_ALL")
        .execution_options(populate_existing=True)
    )
    if for_share:
        stmt = stmt.with_for_update(read=True)
    flag = session.execute(stmt).scalar_one_or_none()
    stopped = not (
        flag is not None
        and isinstance(flag.value, str)
        and flag.value.upper() == "FALSE"
    )
    return stopped, flag.updated_at.isoformat() if flag else ""


def set_stop_all(session: Session, enabled: bool, actor: str = "admin", *, expected_version: str | None = None) -> None:
    # Canonical lock order Level 1: idempotently ensure row exists, then SystemFlag("STOP_ALL") FOR UPDATE
    val = "TRUE" if enabled else "FALSE"
    now = utcnow()
    ensure_stop_all_flag_bootstrapped(session, default_value="TRUE")
    flag = session.execute(
        select(SystemFlag)
        .where(SystemFlag.key == "STOP_ALL")
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if expected_version is not None and (not expected_version or flag.updated_at.isoformat() != expected_version):
        raise ValueError("STOP_ALL_CHANGED")
    flag.value = val
    flag.updated_at = now
    session.add(
        AuditLog(
            actor=actor,
            action="SET_STOP_ALL",
            result=val,
            created_at=now,
        )
    )
    from app.core.desk_sync import record_desk_sync_event

    record_desk_sync_event(
        session,
        event_type="system.updated",
        entity_id="STOP_ALL",
        source="stop_all",
        payload={"stop_all": bool(enabled), "actor": actor},
        commit=False,
        defer_broadcast=True,
    )
    session.commit()


def set_account_stop_flag(
    session: Session, account_id: str, stop_flag: bool, actor: str = "admin"
) -> Account:
    # Canonical lock order Level 2 (Account FOR NO KEY UPDATE) -> Level 6 (Task)
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc:
        raise ValueError(f"Account {account_id} not found")
    acc.stop_flag = stop_flag
    if not stop_flag and acc.status == AccountStatus.NEEDS_HUMAN_AUTH.value:
        acc.status = AccountStatus.ACTIVE.value
    if stop_flag:
        # Cancel any PENDING or LEASED AI tasks for this account
        session.execute(
            update(Task)
            .where(
                Task.account_id == account_id,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .values(status=TaskStatus.CANCELLED_STALE.value)
        )
    session.add(
        AuditLog(
            actor=actor,
            action="SET_ACCOUNT_STOP",
            account_id=account_id,
            result=f"stop_flag={stop_flag}",
            created_at=utcnow(),
        )
    )
    session.commit()
    return acc


def mark_account_checkpoint(
    session: Session, account_id: str, reason: str = "CHECKPOINT_OR_2FA"
) -> Account:
    """FR-01: Immediately pause account on Checkpoint/CAPTCHA/2FA/E2EE PIN."""
    # Canonical lock order Level 2 (Account FOR NO KEY UPDATE) -> Level 6 (Task)
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc:
        raise ValueError(f"Account {account_id} not found")
    acc.status = AccountStatus.NEEDS_HUMAN_AUTH.value
    acc.stop_flag = True
    session.execute(
        update(Task)
        .where(
            Task.account_id == account_id,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .values(status=TaskStatus.CANCELLED_STALE.value, error_message=reason)
    )
    session.add(
        AuditLog(
            actor="supervisor",
            action="CHECKPOINT_DETECTED",
            account_id=account_id,
            result=AccountStatus.NEEDS_HUMAN_AUTH.value,
            details_json=json.dumps({"reason": reason}),
            created_at=utcnow(),
        )
    )
    session.commit()
    return acc


def mark_account_restricted(
    session: Session, account_id: str, reason: str = "FB_ACTION_RESTRICTED"
) -> Account:
    """
    Immediately pause an account (`status=RESTRICTED`, `stop_flag=True`) and cancel pending/leased
    tasks when Facebook displays a temporary action block / rate-limit / Community Standards warning,
    preventing automated retries from escalating a temporary warning into a permanent ban.
    """
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc:
        raise ValueError(f"Account {account_id} not found")
    acc.status = AccountStatus.RESTRICTED.value
    acc.stop_flag = True
    session.execute(
        update(Task)
        .where(
            Task.account_id == account_id,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .values(status=TaskStatus.CANCELLED_STALE.value, error_message=reason)
    )
    session.add(
        AuditLog(
            actor="supervisor",
            action="FB_RESTRICTION_DETECTED",
            account_id=account_id,
            result=AccountStatus.RESTRICTED.value,
            details_json=json.dumps({"reason": reason}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    session.commit()
    return acc


def acquire_account_lock(
    session: Session,
    account_id: str,
    worker_id: str,
    ttl_seconds: int = 30,
    fence_callback: Callable[[str, str, int], Any] | None = None,
) -> AcquiredAccountLock | None:
    """
    05-data-and-contracts.md §4.1 & §4.2:
    Separate AccountLock from Task lease.
    - Same-owner renewal while unexpired extends TTL and preserves lock_generation so the live
      registered context is not invalidated without closing it.
    - Reclaiming ANY expired lock with a previous owner (including same worker_id with stale
      generation) requires fence_callback(account_id, old_owner, old_gen) returning strictly True
      before bumping generation or reassigning ownership.
    Canonical lock order: Level 1 (SystemFlag FOR SHARE) -> Level 2 (Account FOR NO KEY UPDATE,
    serializing absent AccountLock creation while staying compatible with FK KEY SHARE)
    -> Level 5 (AccountLock FOR UPDATE).
    """
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("Non-blank worker_id is required to acquire account lock")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
        raise ValueError("Positive integer ttl_seconds is required to acquire account lock")

    if is_stop_all_enabled(session, for_share=True):
        session.rollback()
        return None
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        session.rollback()
        return None

    stmt = (
        select(AccountLock)
        .where(AccountLock.account_id == account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    lock = session.execute(stmt).scalar_one_or_none()

    # Capture timestamp AFTER acquiring Account + AccountLock row locks
    now = utcnow()

    if lock is None:
        until = now + timedelta(seconds=ttl_seconds)
        lock = AccountLock(
            account_id=account_id,
            lock_owner=worker_id,
            lock_generation=1,
            lock_until=until,
            updated_at=now,
        )
        session.add(lock)
        session.commit()
        return AcquiredAccountLock(
            account_id=account_id,
            lock_owner=worker_id,
            lock_generation=1,
            lock_until=until,
        )

    lock_until_utc = _as_utc(lock.lock_until)
    is_unexpired = bool(lock_until_utc and lock_until_utc > now)

    if lock.lock_owner is not None and is_unexpired and lock.lock_owner != worker_id:
        # Currently held by another active worker
        session.rollback()
        return None

    if lock.lock_owner == worker_id and is_unexpired:
        # Unexpired same-owner renewal: extend TTL and preserve current generation
        until = now + timedelta(seconds=ttl_seconds)
        lock.lock_until = until
        lock.updated_at = now
        session.commit()
        return AcquiredAccountLock(
            account_id=account_id,
            lock_owner=worker_id,
            lock_generation=lock.lock_generation,
            lock_until=until,
        )

    fenced_owner: str | None = None
    fenced_gen: int | None = None
    if lock.lock_owner is not None:
        # Expired lock with a previous owner (including same worker_id with stale generation):
        # MUST prove fencing via fence_callback returning strictly True before reclaiming.
        fenced_owner = lock.lock_owner
        fenced_gen = lock.lock_generation
        if fence_callback is None:
            session.rollback()
            return None
        try:
            fenced_ok = fence_callback(account_id, fenced_owner, fenced_gen)
        except Exception:
            session.rollback()
            return None
        if fenced_ok is not True:
            session.rollback()
            return None

    # Recompute TTL timestamp AFTER fencing completes
    now_grant = utcnow()
    until = now_grant + timedelta(seconds=ttl_seconds)
    new_gen = (lock.lock_generation or 0) + 1
    lock.lock_owner = worker_id
    lock.lock_generation = new_gen
    lock.lock_until = until
    lock.updated_at = now_grant
    session.commit()

    return AcquiredAccountLock(
        account_id=account_id,
        lock_owner=worker_id,
        lock_generation=new_gen,
        lock_until=until,
        fenced_previous_owner=fenced_owner,
        fenced_previous_generation=fenced_gen,
    )


def release_account_lock(
    session: Session,
    account_id: str,
    worker_id: str,
    lock_generation: int,
    fence_callback: Callable[[str, str, int], Any] | None = None,
) -> bool:
    """
    Release an AccountLock ONLY after verifying non-blank worker_id, exact owner + generation,
    and verified context closure via `fence_callback(account_id, worker_id, lock_generation) is True`.
    Canonical lock order: Level 2 (Account FOR NO KEY UPDATE) -> Level 5 (AccountLock FOR UPDATE).
    """
    if (
        not isinstance(worker_id, str)
        or not worker_id.strip()
        or isinstance(lock_generation, bool)
        or not isinstance(lock_generation, int)
        or lock_generation <= 0
        or fence_callback is None
    ):
        session.rollback()
        return False

    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if acc is None:
        session.rollback()
        return False

    lock = session.execute(
        select(AccountLock)
        .where(AccountLock.account_id == account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not (lock and lock.lock_owner == worker_id and lock.lock_generation == lock_generation):
        session.rollback()
        return False

    try:
        fenced_ok = fence_callback(account_id, worker_id, lock_generation)
    except Exception:
        session.rollback()
        return False
    if fenced_ok is not True:
        session.rollback()
        return False

    now = utcnow()
    lock.lock_owner = None
    lock.lock_until = now - timedelta(seconds=1)
    lock.updated_at = now
    session.commit()
    return True


def clear_stale_idle_account_locks(session: Session, *, actor: str = "startup") -> int:
    """
    On startup (or explicit idle recovery), clear EXPIRED AccountLock rows ONLY when that
    account has 0 tasks currently in `SENDING` or `LEASED` status. Never touches unexpired
    locks or locks protecting an active/uncertain send.
    """
    now = utcnow()
    cleared = 0
    locks = session.execute(select(AccountLock).with_for_update()).scalars().all()
    for lk in locks:
        if lk.lock_owner is None:
            continue
        until_utc = _as_utc(lk.lock_until)
        if until_utc is not None and until_utc > now:
            continue
        in_flight = (
            session.query(Task)
            .filter(
                Task.account_id == lk.account_id,
                Task.status.in_([TaskStatus.SENDING.value, TaskStatus.LEASED.value]),
            )
            .count()
        )
        if in_flight > 0:
            continue
        prev_owner = lk.lock_owner
        lk.lock_owner = None
        lk.lock_until = now - timedelta(seconds=1)
        lk.updated_at = now
        session.add(
            AuditLog(
                actor=actor,
                action="STALE_IDLE_LOCK_CLEARED",
                account_id=lk.account_id,
                result="CLEARED",
                details_json=json.dumps({"previous_owner": prev_owner, "lock_generation": lk.lock_generation}),
                created_at=now,
            )
        )
        cleared += 1
    if cleared > 0:
        session.commit()
    return cleared


def expire_overdue_tasks(session: Session) -> int:
    """04-architecture.md §4 & 05-data-and-contracts.md §1.3: Expire tasks past deadline_at."""
    now = utcnow()
    res = session.execute(
        update(Task)
        .where(
            Task.status == TaskStatus.PENDING.value,
            Task.deadline_at.is_not(None),
            Task.deadline_at <= now,
        )
        .values(status=TaskStatus.EXPIRED.value)
        .execution_options(synchronize_session="fetch")
    )
    session.commit()
    return _cursor_rowcount(res)


def reclaim_expired_task_leases(session: Session) -> int:
    """
    05-data-and-contracts.md §1.3:
    LEASED tasks whose lease_until < NOW() (and never entered SENDING) return to PENDING.
    (lease_generation increments atomically when leased in lease_next_task).
    Tasks in SENDING are NEVER auto-retried; if crashed/orphaned, they become UNCERTAIN.
    """
    now = utcnow()
    res = session.execute(
        update(Task)
        .where(
            Task.status == TaskStatus.LEASED.value,
            Task.lease_until.is_not(None),
            Task.lease_until <= now,
        )
        .values(
            status=TaskStatus.PENDING.value,
            lease_owner=None,
        )
        .execution_options(synchronize_session="fetch")
    )
    session.commit()
    return _cursor_rowcount(res)


def mark_crashed_sending_tasks_uncertain(session: Session) -> int:
    """
    05-data-and-contracts.md §1.3 & T-03:
    When Bridge restarts or recovers after a crash, any task stuck in SENDING must transition
    to UNCERTAIN and never auto-retry.
    """
    crashed_rows = list(
        session.execute(
            select(Task.id, Task.conversation_id, Task.account_id, Task.type, Task.payload_json).where(
                Task.status == TaskStatus.SENDING.value
            )
        ).all()
    )
    res = session.execute(
        update(Task)
        .where(Task.status == TaskStatus.SENDING.value)
        .values(
            status=TaskStatus.UNCERTAIN.value,
            error_message="Worker crashed or restarted while task was in SENDING state",
        )
    )
    # Also update corresponding OutboundDispatch if any
    session.execute(
        update(OutboundDispatch)
        .where(
            OutboundDispatch.task_id.in_(select(Task.id).where(Task.status == TaskStatus.UNCERTAIN.value)),
            OutboundDispatch.delivery_status.in_(["queued", "sending"]),
        )
        .values(delivery_status="uncertain")
    )
    if crashed_rows:
        from app.core.desk_sync import record_desk_sync_event

        for cid_t, conv_id_t, acc_id_t, t_type_t, payload_raw in crashed_rows:
            if t_type_t != TaskType.MESSENGER_SEND.value:
                continue
            local_mid = None
            try:
                tp = json.loads(payload_raw or "{}")
                if isinstance(tp, dict):
                    local_mid = tp.get("local_message_id")
            except Exception:
                local_mid = None
            record_desk_sync_event(
                session,
                event_type="delivery.updated",
                conversation_id=conv_id_t,
                account_id=acc_id_t,
                entity_id=cid_t,
                source="crash_recovery",
                payload={
                    "task_id": cid_t,
                    "message_id": local_mid,
                    "delivery_status": "uncertain",
                    "delivery_error": "Worker crashed or restarted while task was in SENDING state",
                },
                commit=False,
                defer_broadcast=True,
            )
    session.commit()
    return _cursor_rowcount(res)


def post_restore_quarantine(
    session: Session,
    restore_timestamp: datetime | None = None,
    enforce_stop_all: bool = True,
) -> int:
    """
    05-data-and-contracts.md §4.3:
    Mandatory rule on startup after PostgreSQL restore:
    1. Set STOP_ALL = TRUE.
    2. Transition all outbound tasks in PENDING, LEASED, SENDING with created_at <= restore_timestamp
       to QUARANTINED_RESTORE.
    3. Set discovery_after = NOW() on all FacebookGroups to cover the RPO gap.
    """
    now = utcnow()
    cutoff = _as_utc(restore_timestamp) or now
    if enforce_stop_all:
        set_stop_all(session, True, actor="post-restore-quarantine")

    quarantine_rows = list(
        session.execute(
            select(Task.id, Task.conversation_id, Task.account_id, Task.type, Task.payload_json).where(
                Task.status.in_(
                    [
                        TaskStatus.PENDING.value,
                        TaskStatus.LEASED.value,
                        TaskStatus.SENDING.value,
                    ]
                ),
                Task.created_at <= cutoff,
            )
        ).all()
    )
    res = session.execute(
        update(Task)
        .where(
            Task.status.in_(
                [
                    TaskStatus.PENDING.value,
                    TaskStatus.LEASED.value,
                    TaskStatus.SENDING.value,
                ]
            ),
            Task.created_at <= cutoff,
        )
        .values(
            status=TaskStatus.QUARANTINED_RESTORE.value,
            error_message=f"Quarantined after DB restore at {now.isoformat()}",
        )
        .execution_options(synchronize_session="fetch")
    )
    quarantined_count = _cursor_rowcount(res)
    # Persist restore-quarantine marker and invalidate Zalo reboot/managed opt-ins even with zero tasks.
    from app.connectors.ctdozlite_supervisor import (
        POST_RESTORE_QUARANTINE_FLAG,
        invalidate_zalo_recovery_on_restore,
    )

    q_flag = session.get(SystemFlag, POST_RESTORE_QUARANTINE_FLAG)
    q_epoch_str = str(int(now.timestamp()))
    if q_flag is None:
        session.add(SystemFlag(key=POST_RESTORE_QUARANTINE_FLAG, value=q_epoch_str, updated_at=now))
    else:
        q_flag.value = q_epoch_str
        q_flag.updated_at = now
    invalidated_zalo = invalidate_zalo_recovery_on_restore(session, now_epoch=int(now.timestamp()))
    # Cover RPO gap on groups (07-operations-and-budget.md §4.1)
    session.execute(update(FacebookGroup).values(discovery_after=now))
    session.add(
        AuditLog(
            actor="cli",
            action="POST_RESTORE_QUARANTINE",
            result=f"quarantined={quarantined_count};zalo_invalidated={invalidated_zalo}",
            created_at=now,
        )
    )
    from app.core.desk_sync import record_desk_sync_event

    for tid_q, conv_id_q, acc_id_q, t_type_q, payload_raw in quarantine_rows:
        if t_type_q != TaskType.MESSENGER_SEND.value:
            continue
        local_mid = None
        try:
            tp = json.loads(payload_raw or "{}")
            if isinstance(tp, dict):
                local_mid = tp.get("local_message_id")
        except Exception:
            local_mid = None
        record_desk_sync_event(
            session,
            event_type="delivery.updated",
            conversation_id=conv_id_q,
            account_id=acc_id_q,
            entity_id=tid_q,
            source="post_restore_quarantine",
            payload={
                "task_id": tid_q,
                "message_id": local_mid,
                "delivery_status": "blocked",
                "delivery_error": "QUARANTINED_RESTORE",
            },
            commit=False,
            defer_broadcast=True,
        )
    record_desk_sync_event(
        session,
        event_type="system.updated",
        entity_id="POST_RESTORE_QUARANTINE",
        source="post_restore_quarantine",
        payload={"quarantined": quarantined_count},
        commit=False,
        defer_broadcast=True,
    )
    session.commit()
    return quarantined_count


def _has_task_schedules_table(session: Session) -> bool:
    """
    Check whether auxiliary `task_schedules` table exists using the session's active connection
    (never opens a second pooled connection while holding row locks, and NEVER swallows
    introspection errors to fail-open).
    """
    conn = session.connection()
    return bool(inspect(conn).has_table(TaskSchedule.__tablename__))


def _task_declares_delayed_schedule(task: Task) -> bool:
    """Return True if task.payload_json declares a non-zero stagger_seconds or explicit due_at."""
    raw = task.payload_json
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        payload = json.loads(raw)
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    raw_stagger = payload.get("stagger_seconds")
    if isinstance(raw_stagger, (int, float)) and not isinstance(raw_stagger, bool) and raw_stagger > 0:
        return True
    raw_due = payload.get("due_at")
    return isinstance(raw_due, str) and bool(raw_due.strip())


def lease_next_task(
    session: Session,
    account_id: str,
    worker_id: str,
    lease_seconds: int = 30,
    allowed_types: list[str] | None = None,
    now: datetime | None = None,
    *,
    only_task_id: str | None = None,
    can_lease: Callable[[Task], bool] | None = None,
    candidate_limit: int = 1,
) -> LeasedTask | None:
    """
    Atomically claim the highest-priority PENDING task for account_id using SKIP LOCKED.
    First expires overdue tasks and reclaims expired LEASED tasks.
    Skips delayed tasks whose `TaskSchedule.due_at > now`, and fails closed if a task
    declares stagger/due_at metadata without a matching `TaskSchedule` row.
    """
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("Non-blank worker_id is required to lease task")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds <= 0:
        raise ValueError("Positive integer lease_seconds is required to lease task")

    if only_task_id is None:
        expire_overdue_tasks(session)
        reclaim_expired_task_leases(session)

    if is_stop_all_enabled(session, for_share=True):
        return None
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        return None

    now_utc = _as_utc(now) if now is not None else utcnow()
    assert now_utc is not None
    has_sched_table = _has_task_schedules_table(session)
    conditions = [
        Task.account_id == account_id,
        Task.status == TaskStatus.PENDING.value,
        or_(Task.deadline_at.is_(None), Task.deadline_at > now_utc),
    ]
    if has_sched_table:
        not_due_subq = select(TaskSchedule.task_id).where(TaskSchedule.due_at > now_utc)
        conditions.append(~Task.id.in_(not_due_subq))
    if not allowed_types or TaskType.ZALO_REACTION.value not in allowed_types:
        conditions.append(Task.type != TaskType.ZALO_REACTION.value)
    if allowed_types:
        conditions.append(Task.type.in_(allowed_types))
    if only_task_id is not None:
        conditions.append(Task.id == only_task_id)

    stmt = (
        select(Task)
        .where(and_(*conditions))
        .order_by(Task.priority.asc(), Task.created_at.asc())
        .limit(max(1, min(candidate_limit, 32)) if can_lease else 1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    # Relay may skip incompatible peers. Other workers still lock only the queue head.
    task = next((row for row in session.scalars(stmt) if can_lease is None or can_lease(row)), None)
    if task is None:
        return None

    # Fail closed if task payload declares delayed schedule but schedule table/row is missing:
    # transition to CANCELLED_STALE so a broken task never head-of-line blocks healthy tasks.
    if _task_declares_delayed_schedule(task):
        sched_missing = not has_sched_table
        if not sched_missing:
            sched_row = (
                session.execute(
                    select(TaskSchedule)
                    .where(TaskSchedule.task_id == task.id)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            sched_missing = sched_row is None
        if sched_missing:
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = "TASK_SCHEDULE_MISSING"
            session.commit()
            return None

    until = now_utc + timedelta(seconds=lease_seconds)
    task.status = TaskStatus.LEASED.value
    task.lease_owner = worker_id
    task.lease_generation = (task.lease_generation or 0) + 1
    task.lease_until = until
    session.commit()

    return LeasedTask(
        task_id=task.id,
        account_id=task.account_id,
        lease_owner=worker_id,
        lease_generation=task.lease_generation,
        lease_until=until,
    )


def commit_takeover(
    session: Session,
    conversation_id: str,
    actor: str = "sale_human",
) -> datetime:
    """
    05-data-and-contracts.md §2.3 TRANSACTION A: commit_takeover
    Contends on the exact same row lock (`SELECT ... FROM conversations WHERE id = :conv_id FOR UPDATE`)
    as authorize_dispatch. Cancels all AI tasks in PENDING or LEASED for this conversation.
    Returns takeover_acked_at ONLY AFTER COMMIT succeeds.
    """
    stmt = (
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    conv = session.execute(stmt).scalar_one_or_none()
    if not conv:
        raise ValueError(f"Conversation {conversation_id} not found")

    now = utcnow()
    conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
    conv.handoff_version = (conv.handoff_version or 0) + 1
    conv.takeover_acked_at = now
    from app.autosale.smart_delay import cancel_inbound_message_batch

    cancel_inbound_message_batch(session, conversation_id=conversation_id)
    cancelled_ids = session.scalars(
        update(Task)
        .where(
            Task.conversation_id == conversation_id,
            Task.origin == TaskOrigin.AI.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .values(
            status=TaskStatus.CANCELLED_STALE.value,
            error_message=f"Cancelled by commit_takeover at handoff_v={conv.handoff_version}",
        )
        .returning(Task.id)
    ).all()
    if cancelled_ids:
        session.execute(
            update(OutboundDispatch)
            .where(OutboundDispatch.task_id.in_(cancelled_ids), OutboundDispatch.delivery_status == "queued")
            .values(delivery_status="cancelled")
        )
    session.add(
        AuditLog(
            actor=actor,
            action="COMMIT_TAKEOVER",
            account_id=conv.account_id,
            result=f"handoff_v={conv.handoff_version}",
            details_json=json.dumps({"conversation_id": conversation_id}),
            created_at=now,
        )
    )
    session.commit()
    return now


def authorize_dispatch(
    session: Session,
    task_id: str,
    worker_id: str,
    task_lease_generation: int,
    account_lock_generation: int,
    current_policy_version: str | None = None,
    pre_send_catalog_validator: Callable[[Task], tuple[bool, str | None]] | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """
    05-data-and-contracts.md §2.3 & §4.2 TRANSACTION B: authorize_dispatch (IMP-02 + IMP-03 + IMP-07a)
    Canonical deadlock-free row lock order across all engine & operator transactions:
      Level 1: SystemFlag("STOP_ALL")  (FOR SHARE here; FOR UPDATE in set_stop_all)
      Level 2: Account(account_id)     (FOR NO KEY UPDATE — serializes quotas/mode/stop/checkpoint while compatible with FK KEY SHARE)
      Level 3: FacebookGroup(group_id) (FOR SHARE here; FOR UPDATE in feedback/operator mutations)
      Level 4: Conversation(conv_id)   (FOR UPDATE — matches commit_takeover & sync.py)
      Level 5: AccountLock(account_id) (FOR UPDATE — matches acquire/release_account_lock & completion)
      Level 6: Task(task_id)           (FOR UPDATE — matches task updates in stop/takeover/complete)
      Level 6b: DiscoveredPost / PublishPlan (FOR SHARE — prevents group/author context drift)
      Level 7: AuthorLead(author_id)   (INSERT ON CONFLICT DO NOTHING + FOR UPDATE for GROUP_COMMENT)
    Note: PostgreSQL real multi-connection contention remains Needs-validation until the
    opt-in PostgreSQL concurrency suite runs against a live `citilap_test_*` database.
    """
    policy_v = current_policy_version or settings.current_policy_version

    # Initial unlocked probe: snapshot immutable scalar routing fields BEFORE acquiring locks
    task_probe = session.execute(
        select(Task)
        .where(Task.id == task_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not task_probe:
        return False, "TASK_NOT_FOUND"

    probe_account_id: str = task_probe.account_id
    probe_conversation_id: str | None = task_probe.conversation_id
    probe_task_type: str = task_probe.type
    probe_discovered_post_id: str | None = task_probe.discovered_post_id
    probe_publish_plan_id: str | None = task_probe.publish_plan_id

    probe_group_id: str | None = None
    probe_fb_post_id: str | None = None
    probe_raw_author_id: str | None = None
    if probe_task_type in (TaskType.GROUP_COMMENT.value, TaskType.GROUP_POST.value):
        probe_group_id, _, probe_fb_post_id, probe_raw_author_id, _ = _resolve_task_group_context(
            session, task_probe
        )

    # 1. Acquire row locks in strict canonical order (Level 1 -> Level 6)
    stop_all_active = is_stop_all_enabled(session, for_share=True)

    acc = session.execute(
        select(Account)
        .where(Account.id == probe_account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    grp: FacebookGroup | None = None
    if probe_group_id:
        grp = session.execute(
            select(FacebookGroup)
            .where(FacebookGroup.id == probe_group_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    conv: Conversation | None = None
    if probe_conversation_id:
        conv = session.execute(
            select(Conversation)
            .where(Conversation.id == probe_conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    acc_lock = session.execute(
        select(AccountLock)
        .where(AccountLock.account_id == probe_account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    task = session.execute(
        select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not task:
        session.rollback()
        return False, "TASK_NOT_FOUND"

    # Verify locked Task scalars still match the pre-lock probe before any validation or mutation
    if (
        task.account_id != probe_account_id
        or task.conversation_id != probe_conversation_id
        or task.type != probe_task_type
        or task.discovered_post_id != probe_discovered_post_id
        or task.publish_plan_id != probe_publish_plan_id
    ):
        session.rollback()
        return False, "TASK_PROBE_MISMATCH"

    # Level 6b: Lock & verify group context (DiscoveredPost / PublishPlan FOR SHARE) matches probe
    group_id: str | None = None
    fb_post_id: str | None = None
    raw_author_id: str | None = None
    author_name: str | None = None
    if task.type in (TaskType.GROUP_COMMENT.value, TaskType.GROUP_POST.value):
        group_id, _disc_post, fb_post_id, raw_author_id, author_name = _resolve_task_group_context(
            session, task, lock_for_share=True
        )
        if (
            group_id != probe_group_id
            or fb_post_id != probe_fb_post_id
            or raw_author_id != probe_raw_author_id
        ):
            session.rollback()
            return False, "TASK_PROBE_MISMATCH"

    # 2. Capture timestamp AFTER acquiring locks, then validate lease & account lock BEFORE any mutation
    now_locked = _as_utc(now) if now is not None else utcnow()
    assert now_locked is not None
    lease_ok, lease_reason = _verify_worker_lease_and_lock(
        task,
        acc_lock,
        worker_id=worker_id,
        task_lease_generation=task_lease_generation,
        account_lock_generation=account_lock_generation,
        now_utc=now_locked,
    )
    if not lease_ok:
        session.rollback()
        return False, lease_reason

    # 3. Check locked global STOP_ALL and Account state
    ai_message = task.type == TaskType.MESSENGER_SEND.value and task.origin == TaskOrigin.AI.value
    dispatch_account_id = task.account_id

    def audit_ai_block(reason: str) -> None:
        session.add(AuditLog(
            actor=worker_id[:64], action="AI_DISPATCH_BLOCKED", account_id=dispatch_account_id,
            task_id=task_id, result=reason[:64], created_at=now_locked,
        ))

    if stop_all_active or not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        reason = "STOP_ALL_ACTIVE" if stop_all_active else "ACCOUNT_STOPPED_OR_INACTIVE"
        session.rollback()
        if ai_message:
            audit_ai_block(reason)
            session.commit()
        return False, reason

    # 3b. Enforce persistent TaskSchedule due_at (fail closed on missing schedule metadata or introspection error)
    has_sched_table = _has_task_schedules_table(session)
    if has_sched_table:
        task_sched = (
            session.execute(
                select(TaskSchedule)
                .where(TaskSchedule.task_id == task.id)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        if task_sched is not None:
            due_utc = _as_utc(task_sched.due_at)
            if due_utc is not None and due_utc > now_locked:
                session.rollback()
                return False, "TASK_NOT_DUE_YET"
        elif _task_declares_delayed_schedule(task):
            session.rollback()
            return False, "TASK_SCHEDULE_MISSING"
    elif _task_declares_delayed_schedule(task):
        session.rollback()
        return False, "TASK_SCHEDULE_MISSING"

    if task.type == TaskType.GROUP_REPLY_CHECK.value:
        from app.hunting.care import visit_allowed

        if not visit_allowed(session, task):
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = "HUNT_VISIT_OBSOLETE"
            session.commit()
            return False, "HUNT_VISIT_OBSOLETE"

    def cancel_stale(reason: str, detail: str | None = None) -> tuple[bool, str]:
        assert task is not None
        if ai_message and reason.startswith("HANDOFF_STATE_"):
            audit_ai_block(reason)
        task.status = TaskStatus.CANCELLED_STALE.value
        task.error_message = detail or reason
        session.execute(
            update(OutboundDispatch)
            .where(OutboundDispatch.task_id == task.id, OutboundDispatch.delivery_status == "queued")
            .values(delivery_status="cancelled")
        )
        session.commit()
        return False, reason

    if task.type == TaskType.ZALO_REACTION.value:
        from app.core.zalo_reactions import is_managed_reaction, reaction_still_authorized

        managed = is_managed_reaction(task)
        if (not worker_id.startswith("managed_reaction:" if managed else "desk_relay:")
                or not conv or not reaction_still_authorized(session, conv, task)):
            return cancel_stale("REACTION_TARGET_OR_ACCESS_CHANGED")

    # 4. Conversation-scoped AI gate (R3-01, R4-03)
    if task.conversation_id:
        if not conv:
            return cancel_stale("CONVERSATION_NOT_FOUND")

        if task.origin == TaskOrigin.AI.value:
            if acc.messenger_mode != MessengerMode.AI_AUTO.value:
                return cancel_stale("MESSENGER_MODE_NOT_AI_AUTO")

            if conv.sync_state != SyncState.READY.value:
                return cancel_stale(f"SYNC_STATE_{conv.sync_state}")

            if conv.handoff_state != HandoffState.AI_AUTO.value:
                return cancel_stale(f"HANDOFF_STATE_{conv.handoff_state}")

            if (
                task.expected_handoff_v is not None
                and conv.handoff_version != task.expected_handoff_v
            ):
                return cancel_stale(
                    "HANDOFF_VERSION_MISMATCH", f"HANDOFF_VERSION_MISMATCH:{conv.handoff_version}!={task.expected_handoff_v}",
                )

            if (
                task.expected_context_v is not None
                and conv.context_version != task.expected_context_v
            ):
                return cancel_stale(
                    "CONTEXT_VERSION_MISMATCH", f"CONTEXT_VERSION_MISMATCH:{conv.context_version}!={task.expected_context_v}",
                )

            if task.expected_policy_v is not None and task.expected_policy_v != policy_v:
                return cancel_stale(
                    "POLICY_VERSION_MISMATCH", f"POLICY_VERSION_MISMATCH:{policy_v}!={task.expected_policy_v}",
                )

    if task.type == TaskType.MESSENGER_SEND.value and task.origin == TaskOrigin.AI.value:
        from app.autosale.inbox_control import dispatch_block

        block = dispatch_block(session, task, conv if task.conversation_id else None)
        if block:
            return cancel_stale(block)

    # 4b. Queued Desk HUMAN send re-authorization before dispatch/relay (Phase 11 B2)
    if task.type == TaskType.MESSENGER_SEND.value and task.origin == TaskOrigin.HUMAN.value:
        try:
            _human_payload = json.loads(task.payload_json or "{}")
        except (TypeError, ValueError):
            _human_payload = {}
        if isinstance(_human_payload, dict) and ("zalo_reply_to" in _human_payload or "desk_reply_id" in _human_payload):
            from app.core.message_parity import queued_quote_valid

            if worker_id.startswith("desk_relay:"):
                return cancel_stale("QUOTE_UNSUPPORTED_BY_RELAY")
            if not queued_quote_valid(session, conv if task.conversation_id else None, task.account_id, _human_payload):
                return cancel_stale("QUOTE_TARGET_CHANGED")
        if isinstance(_human_payload, dict) and str(_human_payload.get("submitted_by_user_id") or "").strip():
            from app.core.desk_collab import (
                ConversationAssignment,
                DeskSession,
                DeskUser,
                DeskUserPolicy,
                build_principal_from_user,
            )
            from app.core.desk_sync import ensure_desk_sync_tables

            ensure_desk_sync_tables(session)
            sub_uid = str(_human_payload.get("submitted_by_user_id") or "").strip()
            sub_sid = str(_human_payload.get("submitted_by_session_id") or "").strip()
            user_row = session.get(DeskUser, sub_uid, populate_existing=True)
            if user_row is None or not user_row.is_active:
                return cancel_stale("DESK_SENDER_INACTIVE", "Người gửi đã bị khóa hoặc không còn tồn tại.")
            if sub_sid:
                sess_row = session.get(DeskSession, sub_sid, populate_existing=True)
                if sess_row is None or sess_row.user_id != user_row.id or sess_row.revoked_at is not None:
                    return cancel_stale("DESK_SESSION_REVOKED", "Phiên đăng nhập của người gửi đã bị thu hồi.")
            policy_row = session.get(DeskUserPolicy, user_row.id, populate_existing=True)
            live_principal = build_principal_from_user(
                user_row,
                policy_row,
                auth_kind="desk_queued_recheck",
                session_id=sub_sid or None,
            )
            if not live_principal.has_permission("send") or not live_principal.can_access_account(task.account_id):
                return cancel_stale("DESK_SENDER_FORBIDDEN", "Người gửi không còn quyền gửi tin trên kênh này.")
            raw_media = _human_payload.get("desk_media_ids")
            if isinstance(raw_media, list) and any(str(x).strip() for x in raw_media):
                if not live_principal.has_permission("read_attachments"):
                    return cancel_stale("DESK_SENDER_MEDIA_FORBIDDEN", "Người gửi không còn quyền đính kèm tệp.")
            if conv is not None:
                raw_sub_hv = _human_payload.get("submitted_handoff_version")
                if raw_sub_hv is not None:
                    try:
                        expected_sub_hv = int(raw_sub_hv)
                    except (TypeError, ValueError):
                        return cancel_stale(
                            "DESK_HANDOFF_VERSION_MISMATCH",
                            "Phiên bản quyền tiếp quản không hợp lệ.",
                        )
                    if int(conv.handoff_version or 0) != expected_sub_hv:
                        return cancel_stale(
                            "DESK_HANDOFF_VERSION_MISMATCH",
                            "Trạng thái tiếp quản hội thoại đã thay đổi trước khi gửi.",
                        )
                raw_sub_state = str(_human_payload.get("submitted_handoff_state") or "").strip()
                if raw_sub_state and conv.handoff_state != raw_sub_state:
                    return cancel_stale(
                        "DESK_HANDOFF_VERSION_MISMATCH",
                        "Chế độ tiếp quản hội thoại đã thay đổi trước khi gửi.",
                    )
                if live_principal.role == "SALE":
                    from app.autosale.inbox_pro import is_conversation_human_yielding

                    asgn = session.get(ConversationAssignment, conv.id, populate_existing=True)
                    in_timed_yield = (
                        raw_sub_state in (HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value)
                        and conv.handoff_state == raw_sub_state
                        and is_conversation_human_yielding(session, conv.id)
                    )
                    state_valid = conv.handoff_state == HandoffState.HUMAN_ACTIVE.value or in_timed_yield
                    if not state_valid or asgn is None or asgn.assigned_user_id != user_row.id:
                        return cancel_stale(
                            "DESK_SENDER_NO_LONGER_OWNER",
                            "Hội thoại không còn thuộc quyền tiếp quản của người gửi.",
                        )

    # 5. Group AI gate (IMP-02 + IMP-03): allowlist AI_AUTO, fresh locked Group permissions,
    #    account assignment, and stable author ID requirement for GROUP_COMMENT
    stable_author_id: str | None = None

    if task.type in (TaskType.GROUP_COMMENT.value, TaskType.GROUP_POST.value):
        if task.origin == TaskOrigin.AI.value and acc.group_mode != GroupMode.AI_AUTO.value:
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = f"GROUP_MODE_NOT_AI_AUTO:{acc.group_mode}"
            session.commit()
            return False, "GROUP_MODE_NOT_AI_AUTO"

        if not grp:
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = f"GROUP_NOT_FOUND:{group_id or 'MISSING'}"
            session.commit()
            return False, "GROUP_NOT_FOUND"

        if task.type == TaskType.GROUP_COMMENT.value and not grp.allow_comment:
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = f"GROUP_COMMENT_DISABLED:{grp.id}"
            session.commit()
            return False, "GROUP_COMMENT_DISABLED"

        if task.type == TaskType.GROUP_POST.value and not grp.allow_post:
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = f"GROUP_POST_DISABLED:{grp.id}"
            session.commit()
            return False, "GROUP_POST_DISABLED"

        is_shared_group = grp.assigned_account_id is None
        if (
            not is_shared_group
            and grp.assigned_account_id != task.account_id
            and not (bool(settings.multi_sale_comment_mode) and task.type == TaskType.GROUP_COMMENT.value)
        ):
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = (
                f"ACCOUNT_NOT_ASSIGNED_TO_GROUP:{task.account_id}!={grp.assigned_account_id}"
            )
            session.commit()
            return False, "ACCOUNT_NOT_ASSIGNED_TO_GROUP"

        if task.type == TaskType.GROUP_COMMENT.value:
            if task.origin == TaskOrigin.AI.value and fb_post_id:
                from app.core.models import HuntContext

                hold = session.query(HuntContext.review).filter_by(
                    group_id=grp.id, fb_post_id=fb_post_id
                ).scalar()
                if hold:
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = "HUNT_CONTEXT_REQUIRES_REVIEW"
                    session.commit()
                    return False, task.error_message
            stable_author_id = normalize_stable_author_id(raw_author_id)
            if stable_author_id is None:
                task.status = TaskStatus.CANCELLED_STALE.value
                task.error_message = "MISSING_STABLE_AUTHOR_ID"
                session.commit()
                return False, "MISSING_STABLE_AUTHOR_ID"

    # 6. Check policy_version for Group/Page AI tasks too
    if (
        task.origin == TaskOrigin.AI.value
        and task.expected_policy_v is not None
        and task.expected_policy_v != policy_v
    ):
        task.status = TaskStatus.CANCELLED_STALE.value
        task.error_message = f"POLICY_VERSION_MISMATCH:{policy_v}!={task.expected_policy_v}"
        session.commit()
        return False, "POLICY_VERSION_MISMATCH"

    # 7. Pre-send Catalog Check (05-data-and-contracts.md §1.1 & §2.3, IMP-11)
    #    Mandatory for AI GROUP_COMMENT/GROUP_POST/PAGE_POST and any task carrying catalog metadata.
    #    Built-in validators prepare snapshots before row locks; defensive lease/lock re-check still
    #    runs after validator invocation (including on validator exception) before any status mutation.
    requires_catalog_check = task_requires_catalog_validation(task)
    if requires_catalog_check and pre_send_catalog_validator is None:
        session.rollback()
        return False, "PRE_SEND_CATALOG_VALIDATOR_REQUIRED"

    if pre_send_catalog_validator is not None:
        cat_ok = False
        cat_reason: str | None = None
        try:
            val_res: Any = pre_send_catalog_validator(task)
            if (
                not isinstance(val_res, tuple)
                or len(val_res) != 2
                or not isinstance(val_res[0], bool)
            ):
                cat_ok = False
                cat_reason = "BLOCKED_CATALOG_VALIDATOR_ERROR:invalid_return_value"
            else:
                cat_ok = val_res[0]
                cat_reason = str(val_res[1]) if val_res[1] is not None else None
        except Exception as exc:
            cat_ok = False
            cat_reason = f"BLOCKED_CATALOG_VALIDATOR_ERROR:{type(exc).__name__}:{exc}"

        acc_lock = session.execute(
            select(AccountLock)
            .where(AccountLock.account_id == task.account_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        refreshed_task = session.execute(
            select(Task)
            .where(Task.id == task_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if not refreshed_task:
            session.rollback()
            return False, "TASK_NOT_FOUND"
        task = refreshed_task

        now_after_io = utcnow()
        post_io_ok, post_io_reason = _verify_worker_lease_and_lock(
            task,
            acc_lock,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            now_utc=now_after_io,
        )
        if not post_io_ok:
            session.rollback()
            return False, post_io_reason

        if not cat_ok:
            blocked_reason = cat_reason or "BLOCKED_CATALOG_CHANGED"
            if not blocked_reason.startswith("BLOCKED_CATALOG_"):
                blocked_reason = f"BLOCKED_CATALOG_CHANGED:{blocked_reason}"
            task.status = TaskStatus.BLOCKED_CATALOG_CHANGED.value
            task.error_message = blocked_reason
            session.commit()
            return False, blocked_reason

    # 8. Final authoritative F1 quota & min-action-gap gate (serialized under Account FOR UPDATE).
    #    Transient throttle rolls back without mutating task or reserving AuthorLead.
    now_final = utcnow()
    pre_quota_ok, pre_quota_reason = _verify_worker_lease_and_lock(
        task,
        acc_lock,
        worker_id=worker_id,
        task_lease_generation=task_lease_generation,
        account_lock_generation=account_lock_generation,
        now_utc=now_final,
    )
    if not pre_quota_ok:
        session.rollback()
        return False, pre_quota_reason

    quota_ok, quota_reason, daily_comments, daily_posts = _evaluate_account_quota(
        session,
        acc,
        task_type=task.type,
        now_utc=now_final,
    )
    if not quota_ok:
        session.rollback()
        return False, quota_reason

    # 9. Level 7: Atomic F2 AuthorLead reservation inside the SAME LEASED -> SENDING transaction.
    #    ponytail: AuthorLead reservation is retained conservatively for SENDING, SUCCEEDED,
    #    UNCERTAIN, and FAILED (never auto-released on FAILED without proof of pre-network failure).
    #    Upgrade path: add an explicit pre-dispatch non-delivery proof or operator-verified release
    #    bound to (author_id, last_commented_by_account_id, last_commented_post_id).
    if task.type == TaskType.GROUP_COMMENT.value:
        if stable_author_id is None:
            session.rollback()
            return False, "MISSING_STABLE_AUTHOR_ID"
        from app.hunting.care import stopped

        if stopped(session, stable_author_id):
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = "HUNT_DO_NOT_CONTACT"
            session.commit()
            return False, "HUNT_DO_NOT_CONTACT"
        _ensure_author_lead_row_exists(
            session,
            author_id=stable_author_id,
            author_name=author_name,
            group_id=group_id,
            now_utc=now_final,
        )
        lead = session.execute(
            select(AuthorLead)
            .where(AuthorLead.author_id == stable_author_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        cooldown = timedelta(days=settings.author_cooldown_days)
        last_commented = _as_utc(lead.last_commented_at)
        current_post_ref = fb_post_id or task.discovered_post_id or task.id
        allow_multi_sale_same_post = (
            bool(settings.multi_sale_comment_mode)
            and lead.last_commented_by_account_id is not None
            and lead.last_commented_by_account_id != acc.id
            and lead.last_commented_post_id == current_post_ref
        )
        if last_commented is not None and (now_final - last_commented) < cooldown and not allow_multi_sale_same_post:
            dup_reason = (
                f"AUTHOR_RECENTLY_CONTACTED_BY_{lead.last_commented_by_account_id}"
                f"_ON_{lead.last_commented_post_id}"
            )
            recheck_ok, recheck_reason = _verify_worker_lease_and_lock(
                task,
                acc_lock,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                now_utc=utcnow(),
            )
            if not recheck_ok:
                session.rollback()
                return False, recheck_reason
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = dup_reason
            session.commit()
            return False, dup_reason

        if fb_post_id:
            from app.hunting.cases import owner_block
            reason = owner_block(session, _disc_post, fb_post_id, stable_author_id, acc.id)
            if reason:
                task.status = TaskStatus.CANCELLED_STALE.value
                task.error_message = reason
                session.commit()
                return False, reason

        lead.last_commented_at = now_final
        lead.last_commented_by_account_id = acc.id
        lead.last_commented_post_id = fb_post_id or task.discovered_post_id or task.id
        if author_name and not lead.author_name:
            lead.author_name = author_name
        if group_id and not lead.first_seen_group_id:
            lead.first_seen_group_id = group_id
        lead.total_interactions = (lead.total_interactions or 0) + 1

    # 10. Final lease/lock TTL re-check with fresh timestamp immediately before conditional UPDATE
    now_commit = utcnow()
    commit_lease_ok, commit_lease_reason = _verify_worker_lease_and_lock(
        task,
        acc_lock,
        worker_id=worker_id,
        task_lease_generation=task_lease_generation,
        account_lock_generation=account_lock_generation,
        now_utc=now_commit,
    )
    if not commit_lease_ok:
        session.rollback()
        return False, commit_lease_reason

    upd = (
        update(Task)
        .where(
            Task.id == task_id,
            Task.status == TaskStatus.LEASED.value,
            Task.lease_owner == worker_id,
            Task.lease_generation == task_lease_generation,
            Task.lease_until > now_commit,
        )
        .values(status=TaskStatus.SENDING.value, sending_started_at=now_commit)
        .execution_options(synchronize_session="fetch")
    )
    res = session.execute(upd)
    if _cursor_rowcount(res) != 1:
        session.rollback()
        return False, "UPDATE_CONFLICT"

    # Keep Account summary counters aligned atomically with SENDING reservation (quota-governed types only)
    if task.type in QUOTA_GOVERNED_TASK_TYPES:
        acc.quota_reset_date = now_commit.strftime("%Y-%m-%d")
        acc.last_action_at = now_commit
        acc.comments_sent_today = daily_comments + (
            1 if task.type == TaskType.GROUP_COMMENT.value else 0
        )
        acc.posts_sent_today = daily_posts + (
            1 if task.type in (TaskType.GROUP_POST.value, TaskType.PAGE_POST.value) else 0
        )

    # Update OutboundDispatch if one exists
    session.execute(
        update(OutboundDispatch)
        .where(OutboundDispatch.task_id == task_id)
        .values(delivery_status="sending")
    )
    if task.type == TaskType.MESSENGER_SEND.value:
        from app.core.desk_sync import record_desk_sync_event

        local_mid = None
        try:
            tp = json.loads(task.payload_json or "{}")
            if isinstance(tp, dict):
                local_mid = tp.get("local_message_id")
        except Exception:
            local_mid = None
        record_desk_sync_event(
            session,
            event_type="delivery.updated",
            conversation_id=task.conversation_id,
            account_id=task.account_id,
            entity_id=task.id,
            source="authorize_dispatch",
            payload={
                "task_id": task.id,
                "message_id": local_mid,
                "delivery_status": "sending",
            },
            commit=False,
            defer_broadcast=True,
        )
    session.commit()
    return True, "AUTHORIZED_SENDING"


def complete_task_dispatch(
    session: Session,
    task_id: str,
    outcome: TaskStatus,
    external_msg_id: str | None = None,
    error_message: str | None = None,
    *,
    worker_id: str | None = None,
    task_lease_generation: int | None = None,
    account_lock_generation: int | None = None,
    comment_sender_uid: str | None = None,
) -> Task:
    """
    Finalize a SENDING task to SUCCEEDED, FAILED, or UNCERTAIN after verifying worker_id,
    task lease_generation, and current account lock_generation authority.
    Records external_msg_id on OutboundDispatch for echo reconciliation.
    Follows canonical lock order Level 2 (Account FOR NO KEY UPDATE) -> Level 5 (AccountLock FOR UPDATE)
    -> Level 6 (Task FOR UPDATE) and syncs account quota counters from authoritative task rows
    without double-counting.

    ponytail: On `TaskStatus.FAILED`, any `AuthorLead` reservation acquired during
    `authorize_dispatch` is intentionally kept (conservative ceiling) because this layer
    does not yet carry verified pre-network non-delivery proof. Upgrade path: pass an
    explicit verified pre-send failure proof or add an operator-verified release flow
    scoped to the exact reserving task/post.
    """
    if outcome not in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.UNCERTAIN):
        raise ValueError(f"Invalid completion outcome: {outcome}")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id is required to complete task dispatch")
    if (
        isinstance(task_lease_generation, bool)
        or not isinstance(task_lease_generation, int)
        or task_lease_generation <= 0
    ):
        raise ValueError("Positive integer task_lease_generation is required")
    if (
        isinstance(account_lock_generation, bool)
        or not isinstance(account_lock_generation, int)
        or account_lock_generation <= 0
    ):
        raise ValueError("Positive integer account_lock_generation is required")

    task_probe = session.execute(
        select(Task)
        .where(Task.id == task_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not task_probe:
        raise ValueError(f"Task {task_id} not found")
    probe_account_id: str = task_probe.account_id

    # Canonical lock order: Level 2 (Account FOR NO KEY UPDATE) -> Level 5 (AccountLock) -> Level 6 (Task)
    acc = session.execute(
        select(Account)
        .where(Account.id == probe_account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    acc_lock = session.execute(
        select(AccountLock)
        .where(AccountLock.account_id == probe_account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    task = session.execute(
        select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not task:
        session.rollback()
        raise ValueError(f"Task {task_id} not found")
    if task.account_id != probe_account_id:
        session.rollback()
        raise ValueError(f"Task {task_id} account_id changed during completion lock acquisition")

    if task.status != TaskStatus.SENDING.value:
        session.rollback()
        raise ValueError(
            f"Task {task_id} cannot complete from status {task.status}; expected SENDING"
        )

    if task.lease_owner != worker_id or task.lease_generation != task_lease_generation:
        session.rollback()
        raise ValueError(
            f"Task {task_id} completion denied: stale or mismatched task lease "
            f"(owner={task.lease_owner}, gen={task.lease_generation})"
        )

    if (
        acc_lock is None
        or acc_lock.lock_owner != worker_id
        or acc_lock.lock_generation != account_lock_generation
    ):
        session.rollback()
        raise ValueError(
            f"Task {task_id} completion denied: stale or mismatched account lock "
            f"(owner={acc_lock.lock_owner if acc_lock else None}, "
            f"gen={acc_lock.lock_generation if acc_lock else None})"
        )

    now = utcnow()
    task.status = outcome.value
    task.completed_at = now
    if (outcome == TaskStatus.SUCCEEDED and external_msg_id and task.origin == TaskOrigin.AI.value
            and '"_decision_at"' in (task.payload_json or "")):
        try:
            payload = json.loads(task.payload_json)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and "_decision_at" in payload:
            payload["_receipt_at"] = now.isoformat()
            task.payload_json = json.dumps(payload, ensure_ascii=False)
    if error_message:
        task.error_message = error_message

    delivery_map = {
        TaskStatus.SUCCEEDED: "sent",
        TaskStatus.FAILED: "failed",
        TaskStatus.UNCERTAIN: "uncertain",
    }
    disp_stmt = (
        select(OutboundDispatch)
        .where(OutboundDispatch.task_id == task_id)
        .execution_options(populate_existing=True)
    )
    disp = session.execute(disp_stmt).scalar_one_or_none()
    if disp:
        disp.delivery_status = delivery_map[outcome]
        if external_msg_id:
            disp.external_msg_id = external_msg_id

    if task.type == TaskType.GROUP_COMMENT.value and task.discovered_post_id:
        post = session.get(DiscoveredPost, task.discovered_post_id)
        if post and outcome == TaskStatus.UNCERTAIN:
            if comment_sender_uid:
                payload = json.loads(task.payload_json)
                payload["sale_fb_uid"] = comment_sender_uid
                task.payload_json = json.dumps(payload, ensure_ascii=False)
            post.status = "UNCERTAIN"
        elif post and outcome == TaskStatus.SUCCEEDED and external_msg_id and external_msg_id.isdecimal():
            post.status = "COMMENTED"
            post.external_comment_id = external_msg_id
            from app.hunting.care import schedule

            schedule(session, post, task.account_id, now)
    session.flush()

    if acc and task.type in QUOTA_GOVERNED_TASK_TYPES:
        _hourly_c, daily_c, daily_p, _latest_ts = _query_account_quota_usage(session, acc, now)
        acc.quota_reset_date = now.strftime("%Y-%m-%d")
        acc.comments_sent_today = daily_c
        acc.posts_sent_today = daily_p
        if outcome == TaskStatus.SUCCEEDED:
            acc.last_action_at = now

    if task.type == TaskType.MESSENGER_SEND.value:
        from app.core.desk_sync import record_desk_sync_event

        local_mid = None
        try:
            tp = json.loads(task.payload_json or "{}")
            if isinstance(tp, dict):
                local_mid = tp.get("local_message_id")
        except Exception:
            local_mid = None
        safe_err = None
        if error_message and outcome != TaskStatus.SUCCEEDED:
            safe_err = str(error_message).strip()[:180]
        record_desk_sync_event(
            session,
            event_type="delivery.updated",
            conversation_id=task.conversation_id,
            account_id=task.account_id,
            entity_id=task.id,
            source="complete_task_dispatch",
            payload={
                "task_id": task.id,
                "dispatch_id": disp.dispatch_id if disp is not None else None,
                "message_id": local_mid,
                "delivery_status": delivery_map[outcome],
                "external_msg_id": external_msg_id,
                "delivery_error": safe_err,
            },
            commit=False,
            defer_broadcast=True,
        )

    session.commit()
    if outcome == TaskStatus.SUCCEEDED and external_msg_id and disp and task.origin == TaskOrigin.HUMAN.value:
        try:
            from app.autosale.inbox_pro import learn_confirmed_reply_from_inbox
            from app.core.models import Message, SenderOrigin

            data = json.loads(task.payload_json)
            if data.get("learn_customer_id"):
                reply = session.get(Message, data["local_message_id"])
                if (reply and reply.conversation_id == task.conversation_id and reply.account_id == task.account_id
                        and reply.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value
                        and reply.content_text == data["text"] and data["dispatch_id"] == disp.dispatch_id):
                    session.info["learned_task_id"] = None
                    learned = learn_confirmed_reply_from_inbox(
                        session, conversation_id=reply.conversation_id, customer_message_id=data["learn_customer_id"],
                        sent_text=reply.content_text, owner_edited=True, edit_reason=data.get("edit_reason", ""),
                    )
                    if learned.get("learned"):
                        session.info["learned_task_id"] = task_id
        except Exception:
            session.rollback()  # Delivery already committed. Never replay it for learning.
    return task


def check_account_rate_limit(
    session: Session,
    account_id: str,
    task_type: str,
    now: datetime | None = None,
    origin: str = TaskOrigin.AI.value,
) -> tuple[bool, str]:
    """
    F1 (D-10): Side-effect-free rate limit check using authoritative task rows
    (SENDING / UNCERTAIN / SUCCEEDED). Authoritative serialized enforcement happens
    inside `authorize_dispatch`.
    """
    _ = origin  # F1 applies regardless of origin; only MESSENGER_SEND / non-quota types are exempt.
    now_utc = _as_utc(now) or utcnow()
    acc = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc:
        return False, "ACCOUNT_NOT_FOUND"

    ok, reason, _daily_c, _daily_p = _evaluate_account_quota(
        session,
        acc,
        task_type=task_type,
        now_utc=now_utc,
    )
    return ok, reason


def check_author_dedup(
    session: Session,
    author_id: str | None,
    cooldown_days: int | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """
    F2: Author-level cross-group deduplication (read-only fast check; atomic reservation
    happens inside `authorize_dispatch`). Fail-closed when stable author_id is missing.
    """
    stable_id = normalize_stable_author_id(author_id)
    if stable_id is None:
        return False, "MISSING_STABLE_AUTHOR_ID"
    from app.hunting.care import stopped

    if stopped(session, stable_id):
        return False, "HUNT_DO_NOT_CONTACT"
    days = cooldown_days if cooldown_days is not None else settings.author_cooldown_days
    now_utc = _as_utc(now) or utcnow()
    lead = session.execute(
        select(AuthorLead)
        .where(AuthorLead.author_id == stable_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not lead or not lead.last_commented_at:
        return True, "NEW_AUTHOR"

    last_commented = _as_utc(lead.last_commented_at)
    if last_commented and (now_utc - last_commented) < timedelta(days=days):
        return (
            False,
            f"AUTHOR_RECENTLY_CONTACTED_BY_{lead.last_commented_by_account_id}_ON_{lead.last_commented_post_id}",
        )
    return True, "COOLDOWN_PASSED"


def record_author_contact(
    session: Session,
    author_id: str,
    account_id: str,
    fb_post_id: str,
    group_id: str,
    author_name: str | None = None,
) -> AuthorLead:
    stable_id = normalize_stable_author_id(author_id)
    if stable_id is None:
        raise ValueError("Cannot record author contact without a stable author_id")
    now = utcnow()
    _ensure_author_lead_row_exists(
        session,
        author_id=stable_id,
        author_name=author_name,
        group_id=group_id,
        now_utc=now,
    )
    lead = session.execute(
        select(AuthorLead)
        .where(AuthorLead.author_id == stable_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    lead.last_commented_at = now
    lead.last_commented_by_account_id = account_id
    lead.last_commented_post_id = fb_post_id
    if author_name and not lead.author_name:
        lead.author_name = author_name
    if group_id and not lead.first_seen_group_id:
        lead.first_seen_group_id = group_id
    lead.total_interactions = (lead.total_interactions or 0) + 1
    session.commit()
    return lead


def record_group_negative_feedback(
    session: Session,
    group_id: str,
    reason: str,
    auto_disable_threshold: int = 2,
) -> FacebookGroup:
    """
    F4: Group Feedback Loop. When a comment/post is deleted, rejected, or restricted,
    increment counter and automatically disable commenting/posting in that Group.
    Canonical lock order Level 3: FacebookGroup FOR UPDATE.
    """
    grp = session.execute(
        select(FacebookGroup)
        .where(FacebookGroup.id == group_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not grp:
        raise ValueError(f"Group {group_id} not found")
    grp.negative_feedback_count = (grp.negative_feedback_count or 0) + 1
    grp.last_feedback_reason = reason
    if grp.negative_feedback_count >= auto_disable_threshold:
        grp.allow_comment = False
        grp.allow_post = False
    session.add(
        AuditLog(
            actor="feedback_loop",
            action="GROUP_NEGATIVE_FEEDBACK",
            account_id=grp.assigned_account_id,
            result=f"count={grp.negative_feedback_count},allow_comment={grp.allow_comment}",
            details_json=json.dumps({"group_id": group_id, "reason": reason}),
            created_at=utcnow(),
        )
    )
    session.commit()
    return grp


class FairnessScheduler:
    """
    04-architecture.md §4 (FR-10):
    Weighted Round-Robin in a 600s sliding window, slice <= 15s.
    - Phase 1 (Messenger HUMAN_ONLY):
      Human tasks (origin=HUMAN, priority=0) preempt immediately after current 15s slice.
      Remaining Group time: 40% GROUP_SCAN, 30% GROUP_COMMENT, 20% GROUP_POST, 10% GROUP_REPLY_CHECK.
    - Phase 2 (Messenger AI_AUTO):
      Max 80% (480s) Messenger, min 20% (120s = 8 slices of 15s) reserved for Group.
    """

    PHASE1_GROUP_WEIGHTS = {
        TaskType.GROUP_SCAN.value: 0.40,
        TaskType.GROUP_COMMENT.value: 0.30,
        TaskType.GROUP_POST.value: 0.20,
        TaskType.GROUP_REPLY_CHECK.value: 0.10,
    }

    def __init__(self, window_seconds: int = 600, slice_seconds: int = 15):
        self.window_seconds = window_seconds
        self.slice_seconds = slice_seconds
        self._usage_seconds: dict[str, list[tuple[datetime, str, float]]] = {}

    def record_slice(
        self, account_id: str, category: str, duration_seconds: float, now: datetime | None = None
    ) -> None:
        ts = _as_utc(now) or utcnow()
        cutoff = ts - timedelta(seconds=self.window_seconds)
        history = [
            (t, cat, dur)
            for (t, cat, dur) in self._usage_seconds.get(account_id, [])
            if t > cutoff
        ]
        history.append((ts, category, min(duration_seconds, float(self.slice_seconds))))
        self._usage_seconds[account_id] = history

    def get_window_usage(
        self, account_id: str, now: datetime | None = None
    ) -> dict[str, float]:
        ts = _as_utc(now) or utcnow()
        cutoff = ts - timedelta(seconds=self.window_seconds)
        totals: dict[str, float] = {}
        for t, cat, dur in self._usage_seconds.get(account_id, []):
            if t > cutoff:
                totals[cat] = totals.get(cat, 0.0) + dur
        return totals

    def choose_allowed_task_types(
        self, session: Session, account_id: str, now: datetime | None = None
    ) -> list[str]:
        """Determine priority order of task types for the next slice."""
        acc = session.get(Account, account_id)
        if not acc:
            return []

        usage = self.get_window_usage(account_id, now=now)
        messenger_sec = usage.get(TaskType.MESSENGER_SEND.value, 0.0)

        # Phase 2 reserve check: if Messenger used >= 80% of 600s (480s), force Group tasks first
        if (
            acc.messenger_mode == MessengerMode.AI_AUTO.value
            and messenger_sec >= 0.80 * self.window_seconds
        ):
            return [
                TaskType.GROUP_COMMENT.value,
                TaskType.GROUP_SCAN.value,
                TaskType.GROUP_POST.value,
                TaskType.GROUP_REPLY_CHECK.value,
            ]

        # Rank group task types by how far below their 40/30/20/10 target ratio they are
        group_total = sum(
            usage.get(k, 0.0) for k in self.PHASE1_GROUP_WEIGHTS
        ) or 1.0
        deficits = sorted(
            self.PHASE1_GROUP_WEIGHTS.keys(),
            key=lambda k: (usage.get(k, 0.0) / group_total) - self.PHASE1_GROUP_WEIGHTS[k],
        )
        return [TaskType.MESSENGER_SEND.value, *deficits, TaskType.PAGE_POST.value]
