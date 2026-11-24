"""Autonomous Playwright Worker Orchestrator & Background Runner (FairnessScheduler + Multi-Account Loop)."""
from __future__ import annotations

import json
import random
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import inspect, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

import app.db as db_mod
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    FairnessScheduler,
    acquire_account_lock,
    is_stop_all_enabled,
    lease_next_task,
    release_account_lock,
)
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    AutomationJobState,
    ChannelType,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.supervisor import LOGIN_STATE_LOGGED_IN, PlaywrightSupervisor, supervisor
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
)


class AccountWorkerOrchestrator:
    """
    Runs one bounded execution slice (`run_account_tick`) for a single account:
    - Enforces `STOP_ALL`, `Account.stop_flag`, and `Account.status == ACTIVE`.
    - Acquires `AccountLock` cleanly (renews same owner if unexpired, requires fencing proof if expired).
    - Orders candidate task types via `FairnessScheduler`.
    - Dispatches leased tasks (`PAGE_POST` via Meta Graph API; `GROUP_COMMENT`, `GROUP_POST`,
      `MESSENGER_SEND` via Playwright drivers when `page` is supplied, otherwise defers cleanly).
    - When queue is empty and `page` is provided in `SHADOW`/`AI_DRAFT`/`AI_AUTO` mode, performs a
      <=15s Group Radar scan slice on the next assigned `FacebookGroup`.
    """

    def __init__(
        self,
        *,
        catalog_adapter: CatalogAdapter | None = None,
        pw_supervisor: PlaywrightSupervisor | None = None,
        scheduler: FairnessScheduler | None = None,
    ):
        self.catalog_adapter = catalog_adapter or CatalogAdapter()
        self.supervisor = pw_supervisor or supervisor
        self.scheduler = scheduler or FairnessScheduler(window_seconds=600, slice_seconds=15)
        self._group_rr_cursor: dict[str, int] = {}
        self._group_last_scanned_mono: dict[tuple[str, str], float] = {}
        self._messenger_last_polled_mono: dict[str, float] = {}
        self._group_rr_lock = threading.Lock()

    def run_account_tick(
        self,
        session: Session,
        *,
        account_id: str,
        worker_id: str | None = None,
        page: Any | None = None,
        http_client: Any | None = None,
        fence_callback: Any | None = None,
        max_post_age_hours: float | None = None,
    ) -> dict[str, Any]:
        if is_stop_all_enabled(session):
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_STOP_ALL"}

        acc = session.get(Account, account_id)
        if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_ACCOUNT_INACTIVE"}

        from app.autosale.schedule import is_account_in_active_hours

        in_hours, _is_golden, sched_reason = is_account_in_active_hours(session, account_id=account_id)
        if not in_hours:
            return {
                "ok": True,
                "account_id": account_id,
                "action": "SKIPPED_OUTSIDE_SCHEDULE",
                "detail": sched_reason,
            }

        wid = worker_id or f"pw_worker_{account_id}"
        cb = fence_callback if fence_callback is not None else self.supervisor.fence_callback
        lock = acquire_account_lock(
            session,
            account_id=account_id,
            worker_id=wid,
            fence_callback=cb,
        )
        if lock is None:
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_LOCK_BUSY"}

        try:
            return self._execute_locked_account_tick(
                session,
                acc=acc,
                account_id=account_id,
                wid=wid,
                lock=lock,
                page=page,
                http_client=http_client,
                max_post_age_hours=max_post_age_hours,
            )
        finally:
            try:
                if session.in_transaction():
                    session.rollback()
                release_account_lock(
                    session,
                    account_id=account_id,
                    worker_id=wid,
                    lock_generation=lock.lock_generation,
                    fence_callback=lambda a, w, g: (
                        a == account_id
                        and w == wid
                        and g == lock.lock_generation
                        and not self.supervisor.is_fenced(a, w, g)
                    ),
                )
            except Exception:
                pass

    def _execute_locked_account_tick(
        self,
        session: Session,
        *,
        acc: Account,
        account_id: str,
        wid: str,
        lock: Any,
        page: Any | None = None,
        http_client: Any | None = None,
        max_post_age_hours: float | None = None,
    ) -> dict[str, Any]:

        allowed_types = self.scheduler.choose_allowed_task_types(session, account_id)
        leased = lease_next_task(
            session,
            account_id=account_id,
            worker_id=wid,
            allowed_types=allowed_types,
        )
        t0 = time.perf_counter()

        if leased is None:
            if page is not None:
                cur_page_url = str(getattr(page, "url", "") or "").lower()
                is_messenger_page = (
                    "messenger.com" in cur_page_url
                    or callable(getattr(page, "extract_unread_threads", None))
                )
                if is_messenger_page and acc.channel_type == ChannelType.PERSONAL.value:
                    adapter = PersonalMessengerAdapter(
                        tier=PersonalMessengerTier.N2_TWO_WAY_REPLY,
                        pw_supervisor=self.supervisor,
                    )
                    poll_res = adapter.poll_messenger_inbox_slice(
                        session,
                        account_id=account_id,
                        page=page,
                        catalog_adapter=self.catalog_adapter,
                    )
                    self.scheduler.record_slice(
                        account_id,
                        TaskType.MESSENGER_SEND.value,
                        max(0.1, time.perf_counter() - t0),
                    )
                    return {
                        "ok": bool(poll_res.get("ok")),
                        "account_id": account_id,
                        "action": str(poll_res.get("action") or "MESSENGER_POLLED"),
                        "processed_messages": int(poll_res.get("processed_messages") or 0),
                        "ai_actions": poll_res.get("ai_actions") or [],
                    }

                # Run 1 Group scan slice if Group mode allows scanning (Round-Robin across all assigned groups)
                if acc.group_mode in (
                    GroupMode.SHADOW.value,
                    GroupMode.AI_DRAFT.value,
                    GroupMode.AI_AUTO.value,
                ):
                    assigned_groups = (
                        session.query(FacebookGroup)
                        .filter(
                            or_(
                                FacebookGroup.assigned_account_id == account_id,
                                FacebookGroup.assigned_account_id.is_(None),
                            ),
                            FacebookGroup.allow_comment.is_(True),
                        )
                        .order_by(FacebookGroup.id)
                        .all()
                    )
                    if not assigned_groups:
                        assigned_groups = (
                            session.query(FacebookGroup)
                            .filter(
                                or_(
                                    FacebookGroup.assigned_account_id == account_id,
                                    FacebookGroup.assigned_account_id.is_(None),
                                )
                            )
                            .order_by(FacebookGroup.id)
                            .all()
                        )
                    grp = None
                    is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
                    min_scan_gap = float(settings.group_scan_min_interval_seconds) if is_real_pw_page else 0.0
                    now_mono = time.monotonic()
                    if assigned_groups:
                        with self._group_rr_lock:
                            start_cur = self._group_rr_cursor.get(account_id, 0) % len(assigned_groups)
                            for offset in range(len(assigned_groups)):
                                idx_cand = (start_cur + offset) % len(assigned_groups)
                                cand = assigned_groups[idx_cand]
                                last_scan = self._group_last_scanned_mono.get((account_id, cand.id), 0.0)
                                if min_scan_gap <= 0 or (now_mono - last_scan) >= min_scan_gap:
                                    grp = cand
                                    self._group_rr_cursor[account_id] = (idx_cand + 1) % len(assigned_groups)
                                    self._group_last_scanned_mono[(account_id, cand.id)] = now_mono
                                    break
                    if grp is None and assigned_groups and is_real_pw_page:
                        return {
                            "ok": True,
                            "account_id": account_id,
                            "action": "SKIPPED_GROUP_SCAN_COOLDOWN",
                        }
                    if grp is not None:
                        driver = GroupPlaywrightDriver(pw_supervisor=self.supervisor)
                        pipeline = FacebookGroupPipeline(catalog_adapter=self.catalog_adapter)
                        target_url = (
                            f"https://www.facebook.com/groups/{grp.fb_group_id}/"
                            "?sorting_setting=CHRONOLOGICAL"
                        )
                        scan_res = driver.scan_and_process_group_page(
                            session,
                            account_id=account_id,
                            group_id=grp.id,
                            page=page,
                            pipeline=pipeline,
                            target_url=target_url,
                            scroll_steps=4,
                            max_post_age_hours=max_post_age_hours,
                        )
                        self.scheduler.record_slice(
                            account_id,
                            TaskType.GROUP_SCAN.value,
                            max(0.1, time.perf_counter() - t0),
                        )
                        return {
                            "ok": bool(scan_res.get("ok")),
                            "account_id": account_id,
                            "action": "GROUP_SCANNED",
                            "group_id": grp.id,
                            "group_name": grp.name or grp.id,
                            "discovered_count": len(scan_res.get("discovered_posts") or []),
                            "new_posts_count": int(scan_res.get("new_posts_count") or 0),
                            "already_seen_count": int(scan_res.get("already_seen_count") or 0),
                            "created_tasks": len(scan_res.get("created_task_ids") or []),
                        }

            return {"ok": True, "account_id": account_id, "action": "IDLE_NO_TASKS"}

        task = session.get(Task, leased.task_id)
        if task is None:
            return {"ok": False, "account_id": account_id, "action": "TASK_MISSING"}

        if task.type == TaskType.PAGE_POST.value:
            publisher = MetaPagesPublisher()
            ok, detail = publisher.execute_page_post_task(
                session,
                task_id=task.id,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
                catalog_adapter=self.catalog_adapter,
                http_client=http_client,
                pw_supervisor=self.supervisor,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.PAGE_POST.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok,
                "account_id": account_id,
                "action": "EXECUTED_PAGE_POST",
                "task_id": task.id,
                "detail": detail,
            }

        if page is None:
            return {
                "ok": True,
                "account_id": account_id,
                "action": "DEFERRED_NO_BROWSER_PAGE",
                "task_id": task.id,
                "task_type": task.type,
            }

        if task.type == TaskType.GROUP_COMMENT.value:
            driver = GroupPlaywrightDriver(pw_supervisor=self.supervisor)
            ok, detail = driver.execute_group_comment_task(
                session,
                task_id=task.id,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
                page=page,
                catalog_adapter=self.catalog_adapter,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.GROUP_COMMENT.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok,
                "account_id": account_id,
                "action": "EXECUTED_GROUP_COMMENT",
                "task_id": task.id,
                "detail": detail,
            }

        if task.type == TaskType.GROUP_POST.value:
            driver = GroupPlaywrightDriver(pw_supervisor=self.supervisor)
            ok, detail = driver.execute_group_post_task(
                session,
                task_id=task.id,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
                page=page,
                catalog_adapter=self.catalog_adapter,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.GROUP_POST.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok,
                "account_id": account_id,
                "action": "EXECUTED_GROUP_POST",
                "task_id": task.id,
                "detail": detail,
            }

        if task.type == TaskType.MESSENGER_SEND.value:
            adapter = PersonalMessengerAdapter(
                tier=PersonalMessengerTier.N2_TWO_WAY_REPLY,
                pw_supervisor=self.supervisor,
            )
            ok, detail = adapter.execute_outbound_messenger_task(
                session,
                task_id=task.id,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
                page=page,
                catalog_adapter=self.catalog_adapter,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.MESSENGER_SEND.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok,
                "account_id": account_id,
                "action": "EXECUTED_MESSENGER_SEND",
                "task_id": task.id,
                "detail": detail,
            }

        if task.type == TaskType.GROUP_REPLY_CHECK.value:
            driver = GroupPlaywrightDriver(pw_supervisor=self.supervisor)
            ok, detail = driver.execute_group_reply_check_task(
                session,
                task_id=task.id,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
                page=page,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.GROUP_REPLY_CHECK.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok,
                "account_id": account_id,
                "action": "EXECUTED_GROUP_REPLY_CHECK",
                "task_id": task.id,
                "detail": detail,
            }

        return {
            "ok": False,
            "account_id": account_id,
            "action": f"UNSUPPORTED_TASK_TYPE:{task.type}",
            "task_id": task.id,
        }


AUTOMATION_JOB_FOLLOWUPS = "due_followups"
AUTOMATION_JOB_DIRECTOR = "ai_director_cycle"
VALID_AUTOMATION_JOBS: tuple[str, ...] = (AUTOMATION_JOB_FOLLOWUPS, AUTOMATION_JOB_DIRECTOR)


def _clamp_interval(raw: Any, *, min_seconds: int, max_seconds: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return min_seconds
    return max(min_seconds, min(max_seconds, val))


def _automation_job_config(job_name: str) -> tuple[bool, int]:
    if job_name == AUTOMATION_JOB_FOLLOWUPS:
        return (
            bool(settings.auto_followup_scheduler_enabled),
            _clamp_interval(settings.auto_followup_interval_seconds, min_seconds=60, max_seconds=86400),
        )
    if job_name == AUTOMATION_JOB_DIRECTOR:
        return (
            bool(settings.auto_director_scheduler_enabled),
            _clamp_interval(settings.auto_director_interval_seconds, min_seconds=300, max_seconds=86400),
        )
    raise ValueError(f"UNKNOWN_AUTOMATION_JOB:{job_name}")


def _ensure_automation_job_row(session: Session, job_name: str, now_utc: datetime) -> None:
    dialect_name = session.get_bind().dialect.name
    values = {
        "job_name": job_name,
        "status": "IDLE",
        "run_token": None,
        "last_started_at": None,
        "last_finished_at": None,
        "next_due_at": None,
        "last_error": None,
        "updated_at": now_utc,
    }
    stmt: Any
    if dialect_name == "postgresql":
        stmt = pg_insert(AutomationJobState).values(**values).on_conflict_do_nothing(index_elements=["job_name"])
    elif dialect_name == "sqlite":
        stmt = sqlite_insert(AutomationJobState).values(**values).on_conflict_do_nothing(index_elements=["job_name"])
    else:
        raise NotImplementedError(f"Unsupported dialect for automation job bootstrap: {dialect_name}")
    session.execute(stmt)


def get_automation_jobs_status(db: Session) -> list[dict[str, Any]]:
    """Return status snapshot for both opt-in automation jobs (safe on legacy schema too)."""
    has_table = bool(inspect(db.connection()).has_table(AutomationJobState.__tablename__))
    rows_by_name: dict[str, AutomationJobState] = {}
    if has_table:
        for row in db.execute(select(AutomationJobState)).scalars().all():
            rows_by_name[row.job_name] = row

    out: list[dict[str, Any]] = []
    for job_name in VALID_AUTOMATION_JOBS:
        enabled, interval_s = _automation_job_config(job_name)
        state = rows_by_name.get(job_name)
        status_val = state.status if state is not None else "IDLE"
        out.append(
            {
                "job_name": job_name,
                "enabled": enabled,
                "mode_label": "Tự chạy (Opt-in)" if enabled else "Thủ công (Mặc định tắt)",
                "interval_seconds": interval_s,
                "status": status_val,
                "run_token": state.run_token if state is not None else None,
                "last_started_at": state.last_started_at.isoformat() if (state and state.last_started_at) else None,
                "last_finished_at": state.last_finished_at.isoformat() if (state and state.last_finished_at) else None,
                "next_due_at": state.next_due_at.isoformat() if (state and state.next_due_at) else None,
                "last_error": state.last_error if state is not None else None,
                "needs_reconcile": status_val in ("RUNNING", "UNCERTAIN"),
            }
        )
    return out


def _to_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _classify_automation_result(exec_res: Any) -> tuple[str, str | None]:
    """
    Classify executor output into `(final_status, final_error)`.
    Any uncertain flag, malformed output after execution, `UNCERTAIN`/`EXECUTING` decision,
    `PARTIAL_FAILURE` cycle, or partial followup execution error MUST become `UNCERTAIN`
    (never `FAILED` auto-replay and never silently `IDLE`).
    """
    if not isinstance(exec_res, dict):
        return "UNCERTAIN", "INVALID_EXECUTOR_OUTPUT:non_dict"

    if exec_res.get("uncertain") is True:
        err = str(exec_res.get("error") or exec_res.get("audit_result") or "UNCERTAIN_EXECUTOR_RESULT")[:500]
        return "UNCERTAIN", err

    raw_error = str(exec_res.get("error") or "").strip()
    if raw_error.startswith("TOOL_EXECUTION_ERROR:"):
        return "UNCERTAIN", raw_error[:500]

    audit_result = str(exec_res.get("audit_result") or "").strip().upper()
    decisions = exec_res.get("decisions")
    if isinstance(decisions, list):
        dec_statuses = [
            str(d.get("status") or "").strip().upper()
            for d in decisions
            if isinstance(d, dict)
        ]
        if any(st in ("UNCERTAIN", "EXECUTING") for st in dec_statuses):
            return "UNCERTAIN", f"DECISION_UNCERTAIN:{audit_result or 'EXECUTING_OR_UNCERTAIN'}"[:500]
        if audit_result == "PARTIAL_FAILURE":
            return "UNCERTAIN", f"DIRECTOR_PARTIAL_FAILURE:{raw_error or 'partial_side_effects'}"[:500]
        if audit_result == "PLANNER_REJECTED" and any(st in ("EXECUTED", "APPROVED") for st in dec_statuses):
            return "UNCERTAIN", "PLANNER_REJECTED_WITH_EXECUTED_DECISIONS"

    if audit_result == "PARTIAL_FAILURE":
        return "UNCERTAIN", f"PARTIAL_FAILURE:{raw_error or 'ambiguous_side_effects'}"[:500]
    if audit_result == "BLOCKED_STOP_ALL":
        return "FAILED", "STOP_ALL_ACTIVE"

    raw_err_cnt = exec_res.get("error_count")
    raw_proc_cnt = exec_res.get("processed_count")
    try:
        err_cnt = int(raw_err_cnt) if raw_err_cnt is not None else 0
    except (TypeError, ValueError):
        return "UNCERTAIN", "MALFORMED_EXECUTOR_OUTPUT:error_count"
    try:
        proc_cnt = int(raw_proc_cnt) if raw_proc_cnt is not None else 0
    except (TypeError, ValueError):
        return "UNCERTAIN", "MALFORMED_EXECUTOR_OUTPUT:processed_count"

    if err_cnt > 0:
        return (
            "UNCERTAIN",
            f"EXECUTOR_PARTIAL_OR_ITEM_ERROR:errors={err_cnt},processed={proc_cnt}"[:500],
        )

    ok_val = exec_res.get("ok")
    if not isinstance(ok_val, bool):
        return "UNCERTAIN", "MALFORMED_EXECUTOR_OUTPUT:missing_bool_ok"

    if ok_val is True:
        return "IDLE", None

    if proc_cnt > 0:
        return (
            "UNCERTAIN",
            f"FAILED_AFTER_PARTIAL_PROGRESS:processed={proc_cnt}:{raw_error or 'unknown'}"[:500],
        )

    return "FAILED", (raw_error or audit_result or "JOB_FAILED")[:500]


def reconcile_automation_job(
    db: Session,
    *,
    job_name: str,
    expected_run_token: str | None = None,
    owner_acknowledged: bool = False,
    actor: str = "admin",
) -> dict[str, Any]:
    """
    Explicit owner reconciliation for an ambiguous/failed automation job (`RUNNING`, `UNCERTAIN`, `FAILED`).
    Requires:
    - `owner_acknowledged=True` (owner verified process/outcome and understands this only opens a future window).
    - Safety fence: blocked while the job's opt-in scheduler is enabled AND `STOP_ALL` is NOT enabled.
    - Token fence: `expected_run_token` must match the persisted `run_token` whenever one exists (`RUNNING`/`UNCERTAIN`).
    Persists previous status/token/error into `AuditLog` before resetting to `IDLE` with future `next_due_at`.
    """
    if job_name not in VALID_AUTOMATION_JOBS:
        raise ValueError(f"UNKNOWN_AUTOMATION_JOB:{job_name}")
    if not owner_acknowledged:
        return {
            "ok": False,
            "job_name": job_name,
            "error": "OWNER_ACKNOWLEDGEMENT_REQUIRED",
        }

    enabled, interval_s = _automation_job_config(job_name)
    stop_all = is_stop_all_enabled(db)
    row = (
        db.execute(
            select(AutomationJobState)
            .where(AutomationJobState.job_name == job_name)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if row is None or row.status not in ("RUNNING", "UNCERTAIN", "FAILED"):
        cur_status = row.status if row is not None else "IDLE"
        return {
            "ok": False,
            "job_name": job_name,
            "status": cur_status,
            "error": f"CANNOT_RECONCILE_STATUS:{cur_status}",
        }

    if enabled or not stop_all:
        if enabled and not stop_all:
            err_code = "RECONCILE_BLOCKED_JOB_ENABLED_AND_STOP_ALL_OFF"
        elif enabled:
            err_code = "RECONCILE_BLOCKED_JOB_ENABLED"
        else:
            err_code = "RECONCILE_BLOCKED_STOP_ALL_REQUIRED"
        return {
            "ok": False,
            "job_name": job_name,
            "status": row.status,
            "run_token": row.run_token,
            "error": err_code,
        }

    prev_status = row.status
    prev_run_token = row.run_token
    prev_error = row.last_error
    prev_started_at = row.last_started_at.isoformat() if row.last_started_at else None
    prev_finished_at = row.last_finished_at.isoformat() if row.last_finished_at else None

    clean_expected = (expected_run_token or "").strip() or None
    if prev_run_token is not None:
        if clean_expected is None:
            return {
                "ok": False,
                "job_name": job_name,
                "status": prev_status,
                "error": "EXPECTED_RUN_TOKEN_REQUIRED",
            }
        if clean_expected != prev_run_token:
            return {
                "ok": False,
                "job_name": job_name,
                "status": prev_status,
                "error": "RUN_TOKEN_MISMATCH",
            }
    elif clean_expected is not None:
        return {
            "ok": False,
            "job_name": job_name,
            "status": prev_status,
            "error": "RUN_TOKEN_MISMATCH",
        }

    now_utc = utcnow()
    next_due = now_utc + timedelta(seconds=interval_s)

    where_clauses: list[Any] = [
        AutomationJobState.job_name == job_name,
        AutomationJobState.status == prev_status,
    ]
    if prev_run_token is not None:
        where_clauses.append(AutomationJobState.run_token == prev_run_token)
    else:
        where_clauses.append(AutomationJobState.run_token.is_(None))

    upd = cast(
        CursorResult[Any],
        db.execute(
            update(AutomationJobState)
            .where(*where_clauses)
            .values(
                status="IDLE",
                run_token=None,
                next_due_at=next_due,
                last_error=None,
                updated_at=now_utc,
            )
            .execution_options(synchronize_session=False)
        ),
    )
    if (upd.rowcount or 0) != 1:
        latest = (
            db.execute(
                select(AutomationJobState)
                .where(AutomationJobState.job_name == job_name)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        cur_status = latest.status if latest is not None else "IDLE"
        return {
            "ok": False,
            "job_name": job_name,
            "status": cur_status,
            "error": "RUN_TOKEN_MISMATCH_OR_STATE_CHANGED",
        }

    db.add(
        AuditLog(
            actor=actor,
            action="RECONCILE_AUTOMATION_JOB",
            result=job_name,
            details_json=json.dumps(
                {
                    "job_name": job_name,
                    "previous_status": prev_status,
                    "previous_run_token": prev_run_token,
                    "previous_error": prev_error,
                    "previous_last_started_at": prev_started_at,
                    "previous_last_finished_at": prev_finished_at,
                    "owner_acknowledged": True,
                    "stop_all_enabled": stop_all,
                    "job_enabled": enabled,
                    "next_due_at": next_due.isoformat(),
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return {
        "ok": True,
        "job_name": job_name,
        "previous_status": prev_status,
        "previous_run_token": prev_run_token,
        "status": "IDLE",
        "next_due_at": next_due.isoformat(),
    }


class BackgroundWorkerManager:
    """Thread-safe coordinator managing periodic worker cycles across active accounts."""

    def __init__(self, orchestrator: AccountWorkerOrchestrator | None = None):
        self.orchestrator = orchestrator or AccountWorkerOrchestrator()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._interval_seconds = 30.0
        self._max_post_age_hours: float | None = 1.5
        self._started_at: str | None = None
        self._last_tick_at: str | None = None
        self._next_tick_at: float | None = None
        self._ticks_completed = 0
        self._tasks_processed = 0
        self._last_summary: dict[str, Any] = {}
        self._last_error: str | None = None
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=30)

    def run_automation_tick(
        self,
        session_factory: Any | None = None,
        *,
        now: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
        followup_executor: Callable[[Session], dict[str, Any]] | None = None,
        director_executor: Callable[[Session], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Execute opt-in background automation jobs (`due_followups`, `ai_director_cycle`) via
        DB-persisted atomic claims committed BEFORE running any executor (no DB transaction held
        across executor/network/LLM; RUNNING/UNCERTAIN never auto-replay across ticks or restarts).
        `next_due_at` is computed from job completion time (cadence = completion + interval).
        """
        factory = session_factory or db_mod.SessionLocal
        claim_ts = (
            _to_utc(clock())
            if clock is not None
            else (_to_utc(now) if now is not None else utcnow())
        )
        job_results: list[dict[str, Any]] = []

        for job_name in VALID_AUTOMATION_JOBS:
            enabled, interval_s = _automation_job_config(job_name)
            if not enabled:
                job_results.append({"job_name": job_name, "action": "DISABLED_OPT_IN"})
                continue

            # Phase 1: Atomic DB claim committed BEFORE executor runs
            run_token = f"run_{uuid.uuid4().hex[:12]}"
            claimed = False
            skip_action = "NOT_DUE_YET"
            with factory() as claim_session:
                if is_stop_all_enabled(claim_session):
                    job_results.append({"job_name": job_name, "action": "STOP_ALL_ACTIVE"})
                    continue
                if not inspect(claim_session.connection()).has_table(AutomationJobState.__tablename__):
                    job_results.append({"job_name": job_name, "action": "TABLE_MISSING"})
                    continue
                _ensure_automation_job_row(claim_session, job_name, claim_ts)
                claim_upd = cast(
                    CursorResult[Any],
                    claim_session.execute(
                        update(AutomationJobState)
                        .where(
                            AutomationJobState.job_name == job_name,
                            AutomationJobState.status.in_(["IDLE", "FAILED"]),
                            or_(
                                AutomationJobState.next_due_at.is_(None),
                                AutomationJobState.next_due_at <= claim_ts,
                            ),
                        )
                        .values(
                            status="RUNNING",
                            run_token=run_token,
                            last_started_at=claim_ts,
                            next_due_at=None,
                            last_error=None,
                            updated_at=claim_ts,
                        )
                        .execution_options(synchronize_session=False)
                    ),
                )
                claim_session.commit()
                if (claim_upd.rowcount or 0) == 1:
                    claimed = True
                else:
                    cur = (
                        claim_session.execute(
                            select(AutomationJobState)
                            .where(AutomationJobState.job_name == job_name)
                            .execution_options(populate_existing=True)
                        )
                        .scalar_one_or_none()
                    )
                    if cur is not None and cur.status in ("RUNNING", "UNCERTAIN"):
                        skip_action = f"SKIPPED_NEEDS_RECONCILE:{cur.status}"

            if not claimed:
                job_results.append({"job_name": job_name, "action": skip_action})
                continue

            # Phase 2: Check STOP_ALL in its own short-lived Session so exec_session starts with
            # in_transaction() == False and NO read transaction is held into executor/network.
            final_status = "IDLE"
            final_error: str | None = None
            exec_res: Any = {}
            started_mono = time.monotonic()
            try:
                with factory() as pre_check_session:
                    stop_all_now = is_stop_all_enabled(pre_check_session)

                if stop_all_now:
                    final_status = "IDLE"
                    final_error = "ABORTED_STOP_ALL_ACTIVE"
                    exec_res = {"ok": True, "action": "STOP_ALL_ACTIVE"}
                else:
                    with factory() as exec_session:
                        if job_name == AUTOMATION_JOB_FOLLOWUPS:
                            if followup_executor is not None:
                                exec_res = followup_executor(exec_session)
                            else:
                                from app.autosale.followups import process_due_followups

                                exec_res = process_due_followups(
                                    exec_session,
                                    catalog_adapter=self.orchestrator.catalog_adapter,
                                    autonomous_send=(settings.ai_autonomy_level.strip().upper() == "FULL_AUTO"),
                                )
                        else:
                            if director_executor is not None:
                                exec_res = director_executor(exec_session)
                            else:
                                from app.autosale.ai_director import AISalesDirector

                                director = AISalesDirector(catalog_adapter=self.orchestrator.catalog_adapter)
                                exec_res = director.run_autonomous_cycle(
                                    exec_session,
                                    autonomy_level=settings.ai_autonomy_level,
                                )

                    final_status, final_error = _classify_automation_result(exec_res)
            except Exception as exc:
                # Exception/crash after committed claim: mark UNCERTAIN so it NEVER auto-replays
                final_status = "UNCERTAIN"
                final_error = f"{type(exc).__name__}: {exc}"[:500]
                exec_res = {"ok": False, "uncertain": True, "error": final_error}

            # Phase 3: Compute completion timestamp & next_due_at from completion, finalize conditionally
            if clock is not None:
                done_ts = _to_utc(clock())
            elif now is not None:
                elapsed_s = max(0.0, time.monotonic() - started_mono)
                done_ts = claim_ts + timedelta(seconds=elapsed_s)
            else:
                done_ts = utcnow()

            next_due: datetime | None = (
                done_ts + timedelta(seconds=interval_s)
                if final_status in ("IDLE", "FAILED")
                else None
            )

            with factory() as fin_session:
                fin_session.execute(
                    update(AutomationJobState)
                    .where(
                        AutomationJobState.job_name == job_name,
                        AutomationJobState.status == "RUNNING",
                        AutomationJobState.run_token == run_token,
                    )
                    .values(
                        status=final_status,
                        run_token=None if final_status in ("IDLE", "FAILED") else run_token,
                        last_finished_at=done_ts,
                        next_due_at=next_due,
                        last_error=final_error,
                        updated_at=done_ts,
                    )
                    .execution_options(synchronize_session=False)
                )
                fin_session.commit()

            job_results.append(
                {
                    "job_name": job_name,
                    "action": "EXECUTED" if final_status == "IDLE" and final_error is None else final_status,
                    "status": final_status,
                    "error": final_error,
                    "result": exec_res,
                }
            )

        return job_results

    def run_single_cycle(
        self,
        session_factory: Any | None = None,
        *,
        max_post_age_hours: float | None = None,
        now: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
        followup_executor: Callable[[Session], dict[str, Any]] | None = None,
        director_executor: Callable[[Session], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run one safe non-blocking orchestration sweep across all active accounts."""
        factory = session_factory or db_mod.SessionLocal
        results: list[dict[str, Any]] = []
        processed = 0
        with factory() as session:
            if is_stop_all_enabled(session):
                summary = {
                    "ok": True,
                    "action": "STOP_ALL_ACTIVE",
                    "results": [],
                    "processed": 0,
                }
            else:
                if settings.smart_delay_seconds > 0:
                    from app.autosale.smart_delay import flush_due_inbound_batches

                    flush_due_inbound_batches(session, now_utc=now)

                accounts = (
                    session.query(Account)
                    .filter(
                        Account.stop_flag.is_(False),
                        Account.status == AccountStatus.ACTIVE.value,
                    )
                    .order_by(Account.id)
                    .all()
                )

                def _select_or_open_role_page(ctx: Any, fallback_page: Any, *, want_messenger: bool) -> Any:
                    """
                    Maintain separate persistent tabs inside a Sale's BrowserContext:
                    - Tab A (`facebook.com`) for Group comments, posts, and Radar scans
                    - Tab B (`messenger.com`) for Personal Messenger polling & replies
                    Eliminates suspicious back-and-forth full-page reloads every 30s!
                    """
                    pages_attr = getattr(ctx, "pages", None)
                    pages_list = pages_attr() if callable(pages_attr) else pages_attr
                    if not isinstance(pages_list, list) or not pages_list:
                        return fallback_page
                    for p in pages_list:
                        u = str(getattr(p, "url", "") or "").lower()
                        if want_messenger and "messenger.com" in u:
                            return p
                        if not want_messenger and "messenger.com" not in u:
                            return p
                    new_page_fn = getattr(ctx, "new_page", None)
                    if want_messenger and callable(new_page_fn) and len(pages_list) < 3:
                        try:
                            mp = new_page_fn()
                            goto_fn = getattr(mp, "goto", None)
                            if callable(goto_fn):
                                goto_fn("https://www.messenger.com/", wait_until="domcontentloaded", timeout=25000)
                            return mp
                        except Exception:
                            return fallback_page
                    return fallback_page

                def _run_one_account(acc_id: str, acc_channel: str) -> tuple[dict[str, Any], int]:
                    page: Any | None = None
                    handle = self.orchestrator.supervisor.active_contexts.get(acc_id)
                    if handle is not None and not handle.is_closed and handle.browser_context is not None:
                        pages_attr = getattr(handle.browser_context, "pages", None)
                        pages_list = pages_attr() if callable(pages_attr) else pages_attr
                        if isinstance(pages_list, list) and pages_list:
                            page = pages_list[0]

                    # Personal accounts using PlaywrightSupervisor's open browser thread dispatch on that thread
                    if acc_channel == ChannelType.PERSONAL.value and page is None:
                        if self.orchestrator.supervisor.has_live_managed_session(acc_id):
                            def _exec_tick_on_live_browser(
                                _ctx: Any,
                                live_page: Any,
                                *,
                                target_account_id: str = acc_id,
                            ) -> dict[str, Any]:
                                with factory() as pw_session:
                                    acc_obj = pw_session.get(Account, target_account_id)
                                    has_msg_task = (
                                        pw_session.query(Task.id)
                                        .filter(
                                            Task.account_id == target_account_id,
                                            Task.status == TaskStatus.PENDING.value,
                                            Task.type == TaskType.MESSENGER_SEND.value,
                                        )
                                        .first()
                                        is not None
                                    )
                                    has_other_task = (
                                        pw_session.query(Task.id)
                                        .filter(
                                            Task.account_id == target_account_id,
                                            Task.status == TaskStatus.PENDING.value,
                                            Task.type != TaskType.MESSENGER_SEND.value,
                                        )
                                        .first()
                                        is not None
                                    )
                                    now_m = time.monotonic()
                                    last_m = self.orchestrator._messenger_last_polled_mono.get(target_account_id, 0.0)
                                    poll_gap = float(settings.messenger_poll_min_interval_seconds)
                                    due_msg_poll = (
                                        acc_obj is not None
                                        and acc_obj.messenger_mode != MessengerMode.HUMAN_ONLY.value
                                        and not has_other_task
                                        and (now_m - last_m) >= poll_gap
                                    )
                                    want_msg_tab = has_msg_task or due_msg_poll
                                    if due_msg_poll:
                                        self.orchestrator._messenger_last_polled_mono[target_account_id] = now_m
                                    chosen_page = _select_or_open_role_page(
                                        _ctx,
                                        live_page,
                                        want_messenger=want_msg_tab,
                                    )
                                    return self.orchestrator.run_account_tick(
                                        pw_session,
                                        account_id=target_account_id,
                                        page=chosen_page,
                                        max_post_age_hours=max_post_age_hours,
                                    )

                            cmd_ok, cmd_res = self.orchestrator.supervisor.run_on_account_page(
                                acc_id,
                                _exec_tick_on_live_browser,
                                timeout=45.0,
                            )
                            if cmd_ok and isinstance(cmd_res, dict):
                                act_name = str(cmd_res.get("action") or "")
                                inc = (
                                    1
                                    if (
                                        act_name.startswith("EXECUTED_")
                                        or act_name in ("GROUP_SCANNED", "MESSENGER_POLLED")
                                    )
                                    else 0
                                )
                                return cmd_res, inc
                            return (
                                {
                                    "ok": False,
                                    "account_id": acc_id,
                                    "action": "BROWSER_COMMAND_FAILED",
                                    "detail": str(cmd_res),
                                },
                                0,
                            )

                        sess_state = self.orchestrator.supervisor.get_account_session_state(acc_id)
                        if sess_state.get("login_state") != LOGIN_STATE_LOGGED_IN:
                            return (
                                {
                                    "ok": True,
                                    "account_id": acc_id,
                                    "action": "SKIPPED_NOT_LOGGED_IN",
                                },
                                0,
                            )

                    with factory() as acc_session:
                        res = self.orchestrator.run_account_tick(
                            acc_session,
                            account_id=acc_id,
                            page=page,
                            max_post_age_hours=max_post_age_hours,
                        )
                    inc = (
                        1
                        if (
                            str(res.get("action", "")).startswith("EXECUTED_")
                            or res.get("action") in ("GROUP_SCANNED", "MESSENGER_POLLED")
                        )
                        else 0
                    )
                    return res, inc

                # Run all active Sale accounts concurrently in parallel (each with isolated session + lock + Chrome)
                bind_url = str(getattr(session.get_bind(), "url", "") or "")
                can_parallel = len(accounts) > 1 and ":memory:" not in bind_url
                if can_parallel:
                    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
                        futures = [
                            pool.submit(_run_one_account, acc.id, acc.channel_type)
                            for acc in accounts
                        ]
                        for fut in as_completed(futures):
                            item_res, inc = fut.result()
                            results.append(item_res)
                            processed += inc
                else:
                    for acc in accounts:
                        item_res, inc = _run_one_account(acc.id, acc.channel_type)
                        results.append(item_res)
                        processed += inc

                automation_results = self.run_automation_tick(
                    session_factory=factory,
                    now=now,
                    clock=clock,
                    followup_executor=followup_executor,
                    director_executor=director_executor,
                )
                summary = {
                    "ok": True,
                    "action": "CYCLE_COMPLETED",
                    "results": results,
                    "processed": processed,
                    "automation_results": automation_results,
                }

        now_dt = utcnow()
        ts_label = now_dt.strftime("%H:%M:%S")
        with self._lock:
            self._last_tick_at = now_dt.isoformat()
            self._ticks_completed += 1
            self._tasks_processed += processed
            self._last_summary = summary
            self._last_error = None
            if summary.get("action") == "STOP_ALL_ACTIVE":
                self._recent_events.append(
                    {
                        "ts": ts_label,
                        "account_id": "system",
                        "action": "STOP_ALL_ACTIVE",
                        "ok": True,
                        "detail": "Hệ thống đang tạm dừng (STOP_ALL)",
                    }
                )
            else:
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    act = str(item.get("action") or "")
                    if act == "IDLE_NO_TASKS":
                        continue
                    self._recent_events.append(
                        {
                            "ts": ts_label,
                            "account_id": str(item.get("account_id") or ""),
                            "action": act,
                            "group_id": item.get("group_id"),
                            "group_name": item.get("group_name"),
                            "discovered_count": int(item.get("discovered_count") or 0),
                            "new_posts_count": int(item.get("new_posts_count") or 0),
                            "already_seen_count": int(item.get("already_seen_count") or 0),
                            "created_tasks": int(item.get("created_tasks") or 0),
                            "ok": bool(item.get("ok", True)),
                            "detail": str(item.get("detail") or "")[:180],
                        }
                    )
        return summary

    def start(
        self,
        interval_seconds: float = 30.0,
        max_post_age_hours: float | None = 1.5,
    ) -> tuple[bool, str]:
        with self._lock:
            self._interval_seconds = max(3.0, float(interval_seconds))
            self._max_post_age_hours = max_post_age_hours if (max_post_age_hours is None or max_post_age_hours > 0) else None
            if self._running and self._thread is not None and self._thread.is_alive():
                return True, "WORKER_ALREADY_RUNNING"
            self._stop_event.clear()
            self._running = True
            self._started_at = utcnow().isoformat()
            self._next_tick_at = None
            self._last_error = None

            def _loop() -> None:
                while not self._stop_event.is_set():
                    with self._lock:
                        self._next_tick_at = None
                        age_limit = self._max_post_age_hours
                    try:
                        self.run_single_cycle(max_post_age_hours=age_limit)
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"{type(exc).__name__}: {exc}"
                            self._recent_events.append(
                                {
                                    "ts": utcnow().strftime("%H:%M:%S"),
                                    "account_id": "system",
                                    "action": "CYCLE_ERROR",
                                    "ok": False,
                                    "detail": self._last_error[:180],
                                }
                            )
                    with self._lock:
                        base_wait = self._interval_seconds
                        wait_s = max(3.0, base_wait * random.uniform(0.88, 1.18))
                        self._next_tick_at = time.monotonic() + wait_s
                    self._stop_event.wait(wait_s)
                with self._lock:
                    self._running = False
                    self._next_tick_at = None

            t = threading.Thread(target=_loop, name="citilap-bg-worker", daemon=True)
            self._thread = t
            t.start()
        return True, "WORKER_STARTED"

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            if not self._running:
                return False, "WORKER_NOT_RUNNING"
            self._stop_event.set()
            thread = self._thread
            self._running = False
            self._next_tick_at = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        return True, "WORKER_STOPPED"

    def status(self) -> dict[str, Any]:
        with self._lock:
            next_in: int | None = None
            if self._running and self._next_tick_at is not None:
                next_in = max(0, int(round(self._next_tick_at - time.monotonic())))
            return {
                "running": self._running,
                "interval_seconds": self._interval_seconds,
                "max_post_age_hours": self._max_post_age_hours,
                "started_at": self._started_at,
                "last_tick_at": self._last_tick_at,
                "next_tick_in_seconds": next_in,
                "ticks_completed": self._ticks_completed,
                "tasks_processed": self._tasks_processed,
                "last_summary": json.loads(json.dumps(self._last_summary, ensure_ascii=False)),
                "last_error": self._last_error,
                "recent_events": list(reversed(self._recent_events))[:20],
                "automation": {
                    "followup_enabled": bool(settings.auto_followup_scheduler_enabled),
                    "followup_interval_seconds": _clamp_interval(
                        settings.auto_followup_interval_seconds, min_seconds=60, max_seconds=86400
                    ),
                    "director_enabled": bool(settings.auto_director_scheduler_enabled),
                    "director_interval_seconds": _clamp_interval(
                        settings.auto_director_interval_seconds, min_seconds=300, max_seconds=86400
                    ),
                },
            }


worker_manager = BackgroundWorkerManager()
