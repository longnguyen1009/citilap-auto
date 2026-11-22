"""Autonomous Playwright Worker Orchestrator & Background Runner (FairnessScheduler + Multi-Account Loop)."""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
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
    ChannelType,
    FacebookGroup,
    GroupMode,
    Task,
    TaskType,
    utcnow,
)
import app.db as db_mod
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
                    if assigned_groups:
                        with self._group_rr_lock:
                            cursor = self._group_rr_cursor.get(account_id, 0) % len(assigned_groups)
                            grp = assigned_groups[cursor]
                            self._group_rr_cursor[account_id] = (cursor + 1) % len(assigned_groups)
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

    def run_single_cycle(
        self,
        session_factory: Any | None = None,
        *,
        max_post_age_hours: float | None = None,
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
                accounts = (
                    session.query(Account)
                    .filter(
                        Account.stop_flag.is_(False),
                        Account.status == AccountStatus.ACTIVE.value,
                    )
                    .order_by(Account.id)
                    .all()
                )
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
                                    return self.orchestrator.run_account_tick(
                                        pw_session,
                                        account_id=target_account_id,
                                        page=live_page,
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

                summary = {
                    "ok": True,
                    "action": "CYCLE_COMPLETED",
                    "results": results,
                    "processed": processed,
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
                        wait_s = self._interval_seconds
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
            }


worker_manager = BackgroundWorkerManager()
