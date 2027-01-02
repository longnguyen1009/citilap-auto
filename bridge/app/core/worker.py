"""Autonomous Playwright Worker Orchestrator & Background Runner (FairnessScheduler + Multi-Account Loop)."""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from sqlalchemy import inspect, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, load_only

import app.db as db_mod
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import (
    FairnessScheduler,
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    is_stop_all_enabled,
    lease_next_task,
    mark_account_checkpoint,
    release_account_lock,
)
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    AutomationJobState,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    HuntProgress,
    MessengerMode,
    PublishPlan,
    PublishPlanStatus,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskSchedule,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.hunting import shift
from app.supervisor import LOGIN_STATE_LOGGED_IN, PlaywrightSupervisor, supervisor
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
)


def _task_payload(task: Task) -> dict[str, Any]:
    try:
        payload = json.loads(task.payload_json or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _extract_task_external_thread_id(session: Session, task: Task) -> str:
    payload = _task_payload(task)
    if isinstance(payload, dict):
        ext = str(payload.get("external_thread_id") or "").strip()
        if ext:
            return ext
    if task.conversation_id:
        conv = session.get(Conversation, task.conversation_id)
        if conv is not None and conv.external_thread_id:
            return str(conv.external_thread_id).strip()
    return ""


def is_connector_outbound_target(
    *,
    channel_type: str | None,
    account_id: str | None,
    external_thread_id: str | None = None,
) -> bool:
    """Return True when an outbound MESSENGER_SEND target routes to an API connector."""
    if channel_type == ChannelType.ZALO.value:
        return True
    ext_tid = str(external_thread_id or "").strip()
    if ext_tid.startswith(("meta_msg:", "meta_cmt:", "meta:", "pancake:")):
        return True
    acc_id = str(account_id or "")
    return acc_id.startswith(("acc_meta_", "acc_pancake_"))


_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class PancakeOutboundRoute:
    """Resolved outbound routing contract for a `pancake:<page>:<peer>` thread."""

    provider: str  # "pancake_chat" | "meta_page" | "blocked"
    connection: ExternalConnection | None = None
    page_ref: str = ""
    peer_id: str = ""
    meta_psid: str | None = None
    reason: str = ""


def parse_pancake_thread_target(external_thread_id: str) -> tuple[str, str] | None:
    """Parse canonical `pancake:<page_ref>:<peer_id>` without trimming whitespace."""
    if not external_thread_id.startswith("pancake:"):
        return None
    parts = external_thread_id.split(":", 2)
    if len(parts) != 3:
        return None
    ref, peer = parts[1], parts[2]
    if not ref or not peer or ref != ref.strip() or peer != peer.strip():
        return None
    if any(ch.isspace() for ch in ref):
        return None
    return ref, peer


def extract_pancake_meta_psid(page_ref: str, peer: str) -> str | None:
    """Extract an exact ASCII-digit PSID from `<page_ref>_<psid>`."""
    if not page_ref or not peer.startswith(f"{page_ref}_"):
        return None
    psid = peer[len(page_ref) + 1 :]
    return psid if _ASCII_DIGITS_RE.fullmatch(psid) else None


def resolve_pancake_outbound_route(
    *,
    account_id: str,
    account_channel_type: str | None,
    conversation_channel_type: str | None,
    external_thread_id: str,
    connections: list[ExternalConnection],
    allow_meta_fallback: bool = True,
) -> PancakeOutboundRoute:
    """Resolve outbound route for a Pancake thread fail-closed across accounts and channels."""
    parsed = parse_pancake_thread_target(external_thread_id)
    if parsed is None:
        return PancakeOutboundRoute(provider="blocked", reason="UNSUPPORTED_CONNECTOR_TARGET")
    ref, peer = parsed
    if (
        account_channel_type != ChannelType.FANPAGE.value
        or conversation_channel_type != ChannelType.FANPAGE.value
    ):
        return PancakeOutboundRoute(
            provider="blocked", page_ref=ref, peer_id=peer, reason="PANCAKE_CHANNEL_MISMATCH"
        )
    enabled_pk = [
        c for c in connections
        if c.connector_type == "pancake_chat" and c.enabled and (c.id == ref or c.external_id == ref)
    ]
    enabled_meta = [
        c for c in connections
        if c.connector_type == "meta_page" and c.enabled and (c.id == ref or c.external_id == ref)
    ]

    if len(enabled_pk) > 1:
        return PancakeOutboundRoute(
            provider="blocked", page_ref=ref, peer_id=peer, reason="PANCAKE_CONNECTION_AMBIGUOUS"
        )
    if len(enabled_pk) == 1:
        pk_conn = enabled_pk[0]
        if pk_conn.account_id != account_id:
            return PancakeOutboundRoute(
                provider="blocked", page_ref=ref, peer_id=peer, reason="PANCAKE_CONNECTION_ACCOUNT_MISMATCH"
            )
        if pk_conn.status != "CONNECTED":
            return PancakeOutboundRoute(
                provider="blocked",
                connection=pk_conn,
                page_ref=ref,
                peer_id=peer,
                reason="PANCAKE_CONNECTION_NOT_CONNECTED",
            )
        return PancakeOutboundRoute(
            provider="pancake_chat", connection=pk_conn, page_ref=ref, peer_id=peer
        )

    if allow_meta_fallback:
        psid = extract_pancake_meta_psid(ref, peer)
        if psid is not None:
            if len(enabled_meta) > 1:
                return PancakeOutboundRoute(
                    provider="blocked", page_ref=ref, peer_id=peer, reason="META_FALLBACK_AMBIGUOUS"
                )
            if len(enabled_meta) == 1:
                meta_conn = enabled_meta[0]
                if meta_conn.account_id != account_id:
                    return PancakeOutboundRoute(
                        provider="blocked", page_ref=ref, peer_id=peer, reason="CROSS_ACCOUNT_FALLBACK_BLOCKED"
                    )
                if meta_conn.external_id != ref:
                    return PancakeOutboundRoute(
                        provider="blocked", page_ref=ref, peer_id=peer, reason="META_FALLBACK_PAGE_MISMATCH"
                    )
                if meta_conn.status != "CONNECTED":
                    return PancakeOutboundRoute(
                        provider="blocked", page_ref=ref, peer_id=peer, reason="META_FALLBACK_NOT_CONNECTED"
                    )
                return PancakeOutboundRoute(
                    provider="meta_page",
                    connection=meta_conn,
                    page_ref=ref,
                    peer_id=peer,
                    meta_psid=psid,
                )

    reason = (
        "CROSS_ACCOUNT_FALLBACK_BLOCKED"
        if allow_meta_fallback and enabled_meta and any(c.account_id != account_id for c in enabled_meta)
        else "PANCAKE_CONNECTION_UNAVAILABLE"
    )
    return PancakeOutboundRoute(provider="blocked", page_ref=ref, peer_id=peer, reason=reason)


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
        self._opened_shift: dict[str, str] = {}
        self._auto_open_last_mono: dict[str, float] = {}
        self._group_last_scanned_mono: dict[tuple[str, str], float] = {}
        self._group_turn: set[str] = set()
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
        page_selector: Callable[[bool], Any] | None = None,
        start_browser: bool = False,
        only_task_id: str | None = None,
    ) -> dict[str, Any]:
        if settings.bridge_process_role == "api_only":
            return {"ok": False, "account_id": account_id, "action": "API_ONLY"}
        if is_stop_all_enabled(session):
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_STOP_ALL"}

        acc = session.get(Account, account_id)
        if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_ACCOUNT_INACTIVE"}

        from app.autosale.schedule import is_account_in_active_hours

        if acc.channel_type == ChannelType.ZALO.value:
            from app.connectors.ctdozlite import is_zalo_relay_mode_account

            if is_zalo_relay_mode_account(session, account_id):
                return {"ok": True, "account_id": account_id, "action": "SKIPPED_HOST_RELAY"}
        target_for_schedule = session.get(Task, only_task_id) if only_task_id else None
        human_send = bool(target_for_schedule and target_for_schedule.origin == TaskOrigin.HUMAN.value
                         and target_for_schedule.type == TaskType.MESSENGER_SEND.value)
        in_hours, _is_golden, sched_reason = is_account_in_active_hours(session, account_id=account_id)
        if not in_hours and not human_send:
            return {
                "ok": True,
                "account_id": account_id,
                "action": "SKIPPED_OUTSIDE_SCHEDULE",
                "detail": sched_reason,
            }

        wid = worker_id or f"pw_worker_{account_id}_{uuid.uuid4().hex[:12]}"
        cb = fence_callback if fence_callback is not None else self.supervisor.fence_callback
        ttl = 30
        if acc.channel_type in ("FANPAGE", "ZALO", "PANCAKE") or human_send:
            ttl = max(ttl, 90)
        if (acc.channel_type in ("FANPAGE", "ZALO") and acc.messenger_mode == "AI_AUTO"
                and settings.ai_provider_mode in ("direct_9router", "cloud_ai")):
            target = session.get(Task, only_task_id) if only_task_id else None
            if not target or not _task_payload(target).get("text"):
                ttl = int(4 * settings.ai_chat_timeout_seconds) + 45
        lock = acquire_account_lock(
            session,
            ttl_seconds=ttl,
            account_id=account_id,
            worker_id=wid,
            fence_callback=cb,
        )
        if lock is None:
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_LOCK_BUSY"}

        try:
            if start_browser and page is None and acc.channel_type == ChannelType.PERSONAL.value:
                state = self.supervisor.get_account_session_state(account_id)
                enabled = shift.is_auto_open_enabled(account_id)
                day = (utcnow() + timedelta(hours=7)).date().isoformat()
                now_mono = time.monotonic()
                last_open_mono = self._auto_open_last_mono.get(account_id)
                cooldown_ok = last_open_mono is None or (now_mono - last_open_mono) >= 120.0
                if (enabled and acc.group_mode in shift.SCAN_MODES and
                        cooldown_ok and not state.get("browser_running")
                        and state.get("login_state") == LOGIN_STATE_LOGGED_IN):
                    self._auto_open_last_mono[account_id] = now_mono
                    self._opened_shift[account_id] = day

                    def checkpoint(aid: str, _url: str) -> None:
                        with db_mod.SessionLocal() as db:
                            mark_account_checkpoint(db, account_id=aid, reason="HUNTING_LOGIN_CHECKPOINT")

                    ok, _ = self.supervisor.open_account_login_browser(
                        account_id=account_id, account_name=acc.name or account_id,
                        persona_id=acc.persona_id, group_mode=acc.group_mode,
                        messenger_mode=acc.messenger_mode, on_checkpoint_detected=checkpoint,
                    )
                    return {"account_id": account_id, "ok": ok,
                            "action": "BROWSER_STARTING" if ok else "BROWSER_START_FAILED"}
                return {"account_id": account_id, "ok": True, "action": "SKIPPED_NOT_LOGGED_IN"}
            result = self._execute_locked_account_tick(
                session,
                acc=acc,
                account_id=account_id,
                wid=wid,
                lock=lock,
                only_task_id=only_task_id,
                ttl=ttl,
                page_selector=page_selector,
                page=page,
                http_client=http_client,
                max_post_age_hours=max_post_age_hours,
            )
            if result.get("action") in ("EXECUTED_CONNECTOR_REPLY", "EXECUTED_MESSENGER_SEND"):
                from app.core.realtime_bus import publish_inbox_event

                completed = session.get(Task, result["task_id"])
                if completed and completed.origin == TaskOrigin.HUMAN.value and completed.conversation_id:
                    publish_inbox_event(conv_id=completed.conversation_id, source="human_delivery", imported=0)
            return result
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
        only_task_id: str | None = None,
        ttl: int = 30,
        page_selector: Callable[[bool], Any] | None = None,
        page: Any | None = None,
        http_client: Any | None = None,
        max_post_age_hours: float | None = None,
    ) -> dict[str, Any]:

        allowed_types = ([TaskType.MESSENGER_SEND.value] if only_task_id is not None
                         else self.scheduler.choose_allowed_task_types(session, account_id))
        leased = lease_next_task(
            session,
            account_id=account_id,
            worker_id=wid,
            allowed_types=allowed_types,
            only_task_id=only_task_id,
            lease_seconds=ttl,
        )
        t0 = time.perf_counter()

        if leased is None:
            if only_task_id is not None:
                return {"ok": False, "account_id": account_id, "action": "TASK_NOT_LEASED"}
            if page_selector:
                # Pending but not-yet-due tasks must not suppress either lane.
                # Reserve a group turn even when the worker interval exceeds the inbox poll interval.
                now = time.monotonic()
                last = self._messenger_last_polled_mono.get(account_id)
                due = last is None or now - last >= settings.messenger_poll_min_interval_seconds
                poll = (acc.messenger_mode != MessengerMode.HUMAN_ONLY.value and due
                        and account_id not in self._group_turn)
                session.rollback()  # release lease_next_task's read locks before any navigation
                page = page_selector(poll)
                if page is None:
                    return {"account_id": account_id, "ok": False, "action": "BROWSER_TAB_UNAVAILABLE"}
                if poll:
                    self._messenger_last_polled_mono[account_id] = now
                    if acc.group_mode in shift.SCAN_MODES:
                        self._group_turn.add(account_id)
                else:
                    self._group_turn.discard(account_id)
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

                # Run 1 Group scan slice if Group mode allows scanning OR if there is an unverified Group PublishPlan
                unverified_plan_group_ids = {
                    row[0]
                    for row in session.query(PublishPlan.target_id)
                    .filter(
                        PublishPlan.account_id == account_id,
                        PublishPlan.target_type == "GROUP",
                        PublishPlan.status.in_(
                            [
                                PublishPlanStatus.SUBMITTED.value,
                                PublishPlanStatus.PENDING_APPROVAL.value,
                            ]
                        ),
                    )
                    .all()
                    if row[0]
                }
                if (
                    acc.group_mode
                    in (
                        GroupMode.SHADOW.value,
                        GroupMode.AI_DRAFT.value,
                        GroupMode.AI_AUTO.value,
                    )
                    or unverified_plan_group_ids
                ):
                    is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
                    assigned_groups = (
                        session.query(FacebookGroup)
                        .filter(or_(FacebookGroup.assigned_account_id == account_id,
                                    FacebookGroup.assigned_account_id.is_(None)))
                        .order_by(FacebookGroup.id).all()
                    )
                    if is_real_pw_page and not settings.offline_test_mode:
                        assigned_groups = [
                            g for g in assigned_groups
                            if not str(g.fb_group_id or "").strip().startswith("fb_grp_")
                        ]
                    if acc.group_mode not in shift.SCAN_MODES:
                        assigned_groups = [g for g in assigned_groups if g.id in unverified_plan_group_ids]
                    # Prioritize pending publications without starving other groups.
                    progress = {p.group_id: p for p in session.query(HuntProgress).filter_by(
                        account_id=account_id).all()}
                    assigned_groups.sort(key=lambda g: (
                        g.id not in unverified_plan_group_ids or (g.id in progress and
                            progress[g.id].updated_at.replace(tzinfo=UTC) > utcnow() - timedelta(minutes=3)),
                        progress[g.id].updated_at.isoformat() if g.id in progress else "",
                        g.id,
                    ))
                    grp = None
                    min_scan_gap = float(settings.group_scan_min_interval_seconds) if is_real_pw_page else 0.0
                    now_mono = time.monotonic()
                    if assigned_groups:
                        with self._group_rr_lock:
                            for cand in assigned_groups:
                                last_scan = self._group_last_scanned_mono.get((account_id, cand.id))
                                eff_gap = 15.0 if (cand.id in unverified_plan_group_ids and is_real_pw_page) else min_scan_gap
                                if last_scan is None and cand.id in progress:
                                    previous = progress[cand.id].updated_at.replace(tzinfo=UTC)
                                    last_scan = now_mono - max(0.0, (utcnow() - previous).total_seconds())
                                if last_scan is None or eff_gap <= 0 or (now_mono - last_scan) >= eff_gap:
                                    grp = cand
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
                        def allowed() -> bool:
                            return (not self.supervisor.is_fenced(account_id, wid, lock.lock_generation)
                                    and shift.valid_reader(session, account_id, wid, lock.lock_generation))

                        progress_row = shift.begin(session, account_id, grp.id)
                        try:
                            scan_res = driver.scan_and_process_group_page(
                                session, account_id=account_id, group_id=grp.id, page=page,
                                pipeline=pipeline, target_url=target_url, scroll_steps=4,
                                max_post_age_hours=max_post_age_hours, allowed=allowed,
                                resume_anchor=progress_row.anchor, resume_depth=progress_row.depth,
                            )
                        except Exception:
                            session.rollback()
                            if allowed():
                                shift.finish(session, progress_row, {"slice_status": "READ_ERROR"})
                            return {"account_id": account_id, "ok": False, "action": "GROUP_READ_ERROR",
                                    "group_id": grp.id, "group_name": grp.name}
                        if allowed():
                            shift.finish(session, progress_row, scan_res)
                        self.scheduler.record_slice(
                            account_id,
                            TaskType.GROUP_SCAN.value,
                            max(0.1, time.perf_counter() - t0),
                        )
                        return {
                            "ok": bool(scan_res.get("ok")),
                            "account_id": account_id,
                            "action": "GROUP_SCANNED" if scan_res["ok"] else "GROUP_SCAN_HALTED",
                            "slice_status": scan_res.get("slice_status"),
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

        if task.type == TaskType.MESSENGER_SEND.value and is_connector_outbound_target(
            channel_type=acc.channel_type,
            account_id=acc.id,
            external_thread_id=_extract_task_external_thread_id(session, task),
        ):
            if (session.info.get("defer_connector_ai") and task.origin == TaskOrigin.AI.value
                    and not _task_payload(task).get("text")):
                task.status, task.lease_owner, task.lease_until = TaskStatus.PENDING.value, None, None
                session.commit()
                return {"ok": True, "action": "DEFERRED_CONNECTOR_AI", "account_id": account_id}
            ok, detail = self._execute_connector_outbound_task(
                session,
                acc=acc,
                task=task,
                worker_id=wid,
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock.lock_generation,
            )
            self.scheduler.record_slice(
                account_id,
                TaskType.MESSENGER_SEND.value,
                max(0.1, time.perf_counter() - t0),
            )
            return {
                "ok": ok or detail == "AI_WAIT",
                "account_id": account_id,
                "action": "AI_WAIT" if detail == "AI_WAIT" else "EXECUTED_CONNECTOR_REPLY",
                "task_id": task.id,
                "detail": detail,
            }

        if page_selector:
            # Use the task that actually won the lease, not a guess based on the pending queue.
            page = page_selector(task.type == TaskType.MESSENGER_SEND.value)
        if page is None:
            if task.status == TaskStatus.LEASED.value and task.lease_owner == wid:
                task.status = TaskStatus.PENDING.value
                task.lease_owner = None
                task.lease_until = None
                session.commit()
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
                "ok": ok or detail == "AI_WAIT",
                "account_id": account_id,
                "action": "AI_WAIT" if detail == "AI_WAIT" else "EXECUTED_MESSENGER_SEND",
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

    def _connector_queue(
        self, session_factory: Any, account_id: str | None = None, now_utc: datetime | None = None,
        *, prepare_limit: int | None = None,
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], int]:
        """Return ready sends and at most one pending AI turn per conversation, in priority order."""
        from app.autosale.schedule import is_account_in_active_hours
        from app.autosale.smart_delay import flush_due_inbound_batches
        from app.core.engine import reclaim_expired_task_leases

        ready: list[tuple[str, str]] = []
        pending: list[tuple[str, str, str]] = []
        with session_factory() as db:
            if is_stop_all_enabled(db):
                return ready, pending, 0
            if not account_id and db.query(Task.id).filter(
                Task.status == TaskStatus.LEASED.value, Task.lease_until <= utcnow(),
            ).first():
                reclaim_expired_task_leases(db)
            batches = flush_due_inbound_batches(db, now_utc=now_utc, limit=100, account_id=account_id)
            rows = (
                db.query(Task, Account.channel_type, Conversation.external_thread_id)
                .options(load_only(Task.account_id, Task.origin, Task.conversation_id, Task.payload_json))
                .join(Account, Task.account_id == Account.id)
                .outerjoin(Conversation, Task.conversation_id == Conversation.id)
                .filter(Account.status == AccountStatus.ACTIVE.value, Account.stop_flag.is_(False),
                        Task.type == TaskType.MESSENGER_SEND.value, Task.status == TaskStatus.PENDING.value)
            )
            if account_id:
                rows = rows.filter(Task.account_id == account_id)
            if inspect(db.connection()).has_table(TaskSchedule.__tablename__):
                rows = rows.filter(~Task.id.in_(select(TaskSchedule.task_id).where(TaskSchedule.due_at > utcnow())))
            scheduled: dict[str, bool] = {}
            selected: set[str] = set()
            for task, channel, thread in rows.order_by(Task.priority, Task.created_at, Task.id).yield_per(128):
                aid = task.account_id
                payload = _task_payload(task)
                if "_trial_mid" in payload or not is_connector_outbound_target(
                    channel_type=channel, account_id=aid, external_thread_id=payload.get("external_thread_id") or thread,
                ):
                    continue
                if aid not in scheduled:
                    scheduled[aid] = is_account_in_active_hours(db, account_id=aid)[0]
                if not scheduled[aid] and task.origin != TaskOrigin.HUMAN.value:
                    continue
                if task.origin == TaskOrigin.AI.value and not str(payload.get("text") or "").strip():
                    cid = task.conversation_id
                    if cid and cid not in selected and str(payload.get("customer_text") or "").strip():
                        selected.add(cid)
                        pending.append((aid, task.id, cid))
                        # Apply the cap after routing, active hours and conversation deduplication.
                        if prepare_limit is not None and len(pending) >= prepare_limit:
                            break
                elif prepare_limit is None:
                    from app.connectors import ctdozlite

                    if not ctdozlite.is_zalo_relay_mode_account(db, aid):
                        ready.append((aid, task.id))
            return ready, pending, int(batches["tasks_created"])

    def _prepare_connector_reply(self, session_factory: Any, aid: str, tid: str, cid: str) -> bool:
        """Lease only this task. Release database connections before waiting for AI."""
        from app.core.realtime_bus import wake_connector_outbound

        wid = f"ai_think_{uuid.uuid4().hex}"
        with session_factory() as db:
            try:
                # SQLite ignores FOR UPDATE. Obtain its write lock before checking the conversation.
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    # Keep the same lock order as authorize_dispatch and lease_next_task.
                    if is_stop_all_enabled(db, for_share=True) or not db.get(Account, aid, with_for_update={"read": True}):
                        return False
                conv = db.scalar(select(Conversation).where(
                    Conversation.id == cid, Conversation.account_id == aid,
                ).with_for_update(skip_locked=True))
                if not conv or db.query(Task.id).filter(
                    Task.conversation_id == cid, Task.type == TaskType.MESSENGER_SEND.value,
                    Task.status.in_([TaskStatus.LEASED.value, TaskStatus.SENDING.value]),
                ).first():
                    return False
                task = db.get(Task, tid)
                if (not task or task.conversation_id != cid or task.origin != TaskOrigin.AI.value
                        or task.status != TaskStatus.PENDING.value or _task_payload(task).get("text")):
                    return False
                leased = lease_next_task(
                    db, aid, wid, only_task_id=tid, allowed_types=[TaskType.MESSENGER_SEND.value],
                    lease_seconds=int(4 * settings.ai_chat_timeout_seconds) + 45,
                )
                if leased is None:
                    return False
                acc = db.get(Account, aid)
                if not acc:
                    return False
                db.info["ai_read_only"] = True
                ok, reason = self._execute_connector_outbound_task(
                    db, acc=acc, task=task, worker_id=wid,
                    task_lease_generation=leased.lease_generation, account_lock_generation=None,
                )
                return ok and reason == "AI_REPLY_PREPARED"
            except Exception as exc:
                db.rollback()
                db.query(Task).filter_by(id=tid, status=TaskStatus.LEASED.value, lease_owner=wid).update(
                    {"status": TaskStatus.CANCELLED_STALE.value, "error_message": f"AI_PREPARE_ERROR:{type(exc).__name__}"}
                )
                db.commit()
                return False
            finally:
                wake_connector_outbound()

    def _send_ready(self, session_factory: Any, aid: str, tid: str) -> bool:
        with session_factory() as db:
            result = self.run_account_tick(db, account_id=aid, only_task_id=tid)
            return result.get("action") == "EXECUTED_CONNECTOR_REPLY" and bool(result.get("ok"))

    def process_connector_conversations_parallel(
        self, session_factory: Any, *, account_id: str | None = None, max_workers: int | None = None,
        now_utc: datetime | None = None, prepare_only: bool = False,
    ) -> dict[str, Any]:
        """One bounded sweep for a standalone worker. Dispatch each completed answer immediately."""
        cap = max(1, min(128, max_workers or settings.ai_parallel_conversations_max))
        ready, pending, flushed = self._connector_queue(
            session_factory, account_id, now_utc, prepare_limit=cap if prepare_only else None,
        )
        prepared = dispatched = 0
        for aid, tid in ready:
            dispatched += self._send_ready(session_factory, aid, tid)
        with session_factory() as db:
            memory_db = ":memory:" in str(getattr(db.get_bind(), "url", ""))
        if memory_db or len(pending) <= 1:
            for aid, tid, cid in pending:
                if self._prepare_connector_reply(session_factory, aid, tid, cid):
                    prepared += 1
                    if not prepare_only:
                        dispatched += self._send_ready(session_factory, aid, tid)
        else:
            with ThreadPoolExecutor(max_workers=cap) as pool:
                jobs = {pool.submit(self._prepare_connector_reply, session_factory, *row): row for row in pending}
                for job in as_completed(jobs):
                    if job.result():
                        prepared += 1
                        if not prepare_only:
                            aid, tid, _ = jobs[job]
                            dispatched += self._send_ready(session_factory, aid, tid)
        return {"ok": True, "flushed": flushed, "prepared": prepared, "dispatched": dispatched}

    @staticmethod
    def _valid_ai_turn(
        db: Session, aid: str, tid: str, cid: str, wid: str, generation: int,
        versions: tuple[int, int],
        *,
        expected_cancel_token: int | None = None,
    ) -> bool:
        """Lock in dispatch order and never transfer an old answer to a new context or owner."""
        from app.autosale.inbox_control import (
            effective_ai_policy,
            evaluate_verified_customer_ai_ownership,
            is_anyone_typing_on_conversation,
        )
        from app.autosale.inbox_pro import customer_opted_out, is_conversation_human_yielding
        from app.core.desk_collab import get_ai_cancel_token
        from app.core.models import HandoffState, SyncState

        stopped = is_stop_all_enabled(db, for_share=True)
        account = db.get(Account, aid, populate_existing=True, with_for_update={"read": True})
        conversation = db.get(Conversation, cid, populate_existing=True, with_for_update=True)
        task = db.get(Task, tid, populate_existing=True, with_for_update=True)
        if (not task or task.status != TaskStatus.LEASED.value or task.lease_owner != wid
                or task.lease_generation != generation or not task.lease_until or _to_utc(task.lease_until) <= utcnow()):
            return False
        policy = effective_ai_policy(db, aid)
        policy_stale = bool(
            policy.updated_at is not None
            and (not task.created_at or _to_utc(task.created_at) <= policy.updated_at)
        )
        peer_block = (
            evaluate_verified_customer_ai_ownership(db, conversation, exclude_task_id=tid)[0]
            if conversation is not None
            else None
        )
        cancel_changed = (
            expected_cancel_token is not None
            and get_ai_cancel_token(cid) != expected_cancel_token
        )
        if (stopped or not account or account.stop_flag or account.status != AccountStatus.ACTIVE.value
                or account.messenger_mode != MessengerMode.AI_AUTO.value
                or not policy.allow_auto_send or policy_stale
                or not conversation or conversation.account_id != aid or task.conversation_id != cid
                or conversation.handoff_state != HandoffState.AI_AUTO.value
                or conversation.sync_state != SyncState.READY.value
                or (conversation.context_version, conversation.handoff_version) != versions
                or task.expected_context_v not in (None, versions[0])
                or task.expected_handoff_v not in (None, versions[1])
                or task.expected_policy_v not in (None, settings.current_policy_version)
                or (task.deadline_at and _to_utc(task.deadline_at) <= utcnow())
                or cancel_changed
                or is_anyone_typing_on_conversation(cid)
                or is_conversation_human_yielding(db, cid)
                or customer_opted_out(db, cid)
                or peer_block is not None):
            task.status = TaskStatus.CANCELLED_STALE.value
            task.error_message = "STALE_AI_TURN"
            db.commit()
            return False
        return True

    def _execute_connector_outbound_task(
        self,
        session: Session,
        *,
        acc: Account,
        task: Task,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int | None,
    ) -> tuple[bool, str]:
        is_ai_task = bool(task.origin == TaskOrigin.AI.value and task.conversation_id)
        conv_id_for_ai = str(task.conversation_id or "")
        if is_ai_task and conv_id_for_ai:
            from app.core.realtime_bus import set_conversation_ai_activity

            set_conversation_ai_activity(
                conv_id_for_ai,
                phase="thinking",
                label="AI đang suy nghĩ & kiểm tra kho sẵn + hàng sắp về...",
            )
        try:
            ok, detail = self._execute_connector_outbound_task_impl(
                session,
                acc=acc,
                task=task,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
            )
        except Exception as exc:
            if account_lock_generation is None:
                raise
            if is_ai_task and conv_id_for_ai:
                from app.autosale.inbox_pro import humanize_ai_failure_reason
                from app.brain.customer_profiles import record_ai_consultation_thought
                from app.core.realtime_bus import set_conversation_ai_activity

                err_d = f"WORKER_EXCEPTION:{type(exc).__name__}"
                human_err = humanize_ai_failure_reason(err_d)
                set_conversation_ai_activity(
                    conv_id_for_ai,
                    phase="blocked",
                    level="error",
                    label=human_err,
                    detail=err_d,
                )
                try:
                    record_ai_consultation_thought(
                        session,
                        conversation_id=conv_id_for_ai,
                        paused_reason=human_err,
                    )
                except Exception:
                    pass
            raise

        if is_ai_task and conv_id_for_ai:
            from app.autosale.inbox_pro import humanize_ai_failure_reason
            from app.brain.customer_profiles import record_ai_consultation_thought
            from app.core.realtime_bus import (
                clear_conversation_ai_activity,
                set_conversation_ai_activity,
            )

            try:
                payload_after = json.loads(task.payload_json or "{}")
                if not isinstance(payload_after, dict):
                    payload_after = {}
            except Exception:
                payload_after = {}
            thought_after = str(payload_after.get("_ai_thought_summary") or "").strip()
            updated_ctx_after = str(payload_after.get("_ai_updated_context") or "").strip()
            paused_after = str(payload_after.get("_ai_paused_reason") or "").strip()
            reply_prev = str(payload_after.get("text") or "").strip()[:160]
            try:
                skus_after = payload_after.get("_ai_thought_skus")
                if not isinstance(skus_after, list):
                    skus_after = json.loads(task.referenced_skus_json or "[]")
            except Exception:
                skus_after = []

            upper_d = str(detail or "").upper()
            if detail in ("AI_REPLY_PREPARED", "AI_RETRY_SCHEDULED"):
                return ok, detail
            if ok:
                clear_conversation_ai_activity(conv_id_for_ai, emit_event=True)
                try:
                    record_ai_consultation_thought(
                        session,
                        conversation_id=conv_id_for_ai,
                        thought_summary=thought_after,
                        updated_context=updated_ctx_after,
                        expected_context_version=task.expected_context_v + 1 if task.expected_context_v is not None else None,
                        referenced_skus=skus_after,
                        reply_preview=reply_prev,
                        lesson=payload_after.get("_ai_lesson"), lesson_source=task.id,
                    )
                except Exception:
                    session.rollback()  # The receipt is committed. Memory failure cannot replay delivery.
            elif any(tok in upper_d for tok in (
                "HANDOFF_NO_LONGER_AI_AUTO", "HUMAN_ACTIVE", "META_TRIAL_STALE", "BRAIN_DRAFT_REVIEW",
                "STALE_AI_TURN", "VERSION_MISMATCH", "TASK_LEASE_INVALID", "HANDOFF_STATE",
                "AI_WAIT", "AI_EXPLICIT_HANDOFF:",
            )):
                clear_conversation_ai_activity(conv_id_for_ai, emit_event=True)
            else:
                human_err = paused_after or humanize_ai_failure_reason(str(detail or ""))
                set_conversation_ai_activity(
                    conv_id_for_ai, phase="blocked", level="error", label=human_err, detail=str(detail or "")[:240],
                )
        return ok, detail

    def _execute_connector_outbound_task_impl(
        self,
        session: Session,
        *,
        acc: Account,
        task: Task,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int | None,
    ) -> tuple[bool, str]:
        """
        Execute a bridged outbound reply task (`MESSENGER_SEND`) for API connectors (`ZALO` & `PANCAKE`)
        without requiring a Playwright Chrome window:
        - Synthesizes deferred AI reply if `task.origin == AI` and only `customer_text` is set.
        - Validates `authorize_dispatch` (fencing + catalog validator + `HUMAN_ACTIVE` guard).
        - Dispatches via `zalo_send_message` or `pancake_reply_conversation`.
        """
        payload = _task_payload(task)
        conv = session.get(Conversation, task.conversation_id) if task.conversation_id else None
        msg_text = str(payload.get("text") or "").strip()
        raw_ext_thread = str(payload.get("external_thread_id") or (conv.external_thread_id if conv else "") or "")
        ext_thread = raw_ext_thread.strip()

        if not msg_text and task.origin == TaskOrigin.AI.value and str(payload.get("customer_text") or "").strip():
            from app.ai.client import StatelessAIOrchestrator
            from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

            from app.core.models import HandoffState, Message

            def _handoff_ai_failure(reason_str: str) -> tuple[bool, str]:
                task.status = TaskStatus.CANCELLED_STALE.value
                task.error_message = reason_str[:240]
                if task.conversation_id:
                    fresh_conv = session.execute(
                        select(Conversation)
                        .where(Conversation.id == task.conversation_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    ).scalar_one_or_none()
                    if fresh_conv is not None:
                        hv_ok = (
                            task.expected_handoff_v is None
                            or fresh_conv.handoff_version == task.expected_handoff_v
                        )
                        cv_ok = (
                            task.expected_context_v is None
                            or fresh_conv.context_version == task.expected_context_v
                        )
                        if (
                            fresh_conv.handoff_state == HandoffState.AI_AUTO.value
                            and hv_ok
                            and cv_ok
                        ):
                            from app.autosale.inbox_pro import clear_conversation_ai_draft, mark_conversation_unread

                            fresh_conv.handoff_state = HandoffState.WAITING_HUMAN.value
                            fresh_conv.handoff_version = (fresh_conv.handoff_version or 1) + 1
                            clear_conversation_ai_draft(session, fresh_conv.id, commit=False)
                            mark_conversation_unread(session, fresh_conv.id, increment=False, manual=True, commit=False)
                            for other_ai in (
                                session.query(Task)
                                .filter(
                                    Task.conversation_id == fresh_conv.id,
                                    Task.id != task.id,
                                    Task.origin == TaskOrigin.AI.value,
                                    Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
                                )
                                .all()
                            ):
                                other_ai.status = TaskStatus.CANCELLED_STALE.value
                                other_ai.error_message = f"Cancelled after AI failure handoff:{reason_str}"[:240]
                session.commit()
                return False, reason_str

            if conv is None:
                return False, "STALE_AI_TURN"
            from app.core.desk_collab import get_ai_cancel_token

            aid, cid, tid = acc.id, conv.id, task.id
            versions = (conv.context_version, conv.handoff_version)
            start_cancel_token = get_ai_cancel_token(cid)
            if not self._valid_ai_turn(
                session, aid, tid, cid, worker_id, task_lease_generation, versions,
                expected_cancel_token=start_cancel_token,
            ):
                return False, "STALE_AI_TURN"
            persona_id = acc.persona_id or "sale_1"
            src_customer_text = str(payload.get("customer_text") or "").strip()
            history_turns: list[str] = []
            living_cust_mem: dict[str, Any] | None = None
            if conv is not None:
                from app.autosale.inbox_pro import (
                    build_conversation_history_with_profile,
                    build_living_customer_memory,
                )

                recent_msgs = (
                    session.query(Message)
                    .filter(Message.conversation_id == conv.id, Message.account_id == aid)
                    .order_by(Message.created_at.desc(), Message.id.desc())
                    .limit(settings.ai_recent_messages_limit)
                    .all()
                )
                history_turns = build_conversation_history_with_profile(
                    session, conv.id, recent_msgs, include_profile=False
                )
                living_cust_mem = build_living_customer_memory(session, conv)
                for msg in recent_msgs:
                    if msg.id == payload.get("last_customer_message_id") and msg.sender_origin == "CUSTOMER":
                        payload["_inbound_at"] = msg.created_at.isoformat()
                        break
            # Never wait on HTTP while holding the conversation, task or database connection.
            session.rollback()
            ai_orch = StatelessAIOrchestrator()
            if settings.ai_provider_mode in ("direct_9router", "cloud_ai"):
                try:
                    ok_auto, auto_out, auto_info = ai_orch.execute_autonomous_chat_reply(
                        session,
                        account_id=aid,
                        entity_id=cid,
                        persona_id=persona_id,
                        customer_text=src_customer_text,
                        catalog_adapter=self.catalog_adapter,
                        conversation_history=history_turns or None,
                        customer_memory=living_cust_mem,
                    )
                except Exception as exc:
                    ok_auto, auto_out, auto_info = False, None, f"PROVIDER_EXCEPTION:{type(exc).__name__}"

                if not self._valid_ai_turn(
                    session, aid, tid, cid, worker_id, task_lease_generation, versions,
                    expected_cancel_token=start_cancel_token,
                ):
                    return False, "STALE_AI_TURN"
                from app.autosale.inbox_pro import apply_chat_decision, chat_task_context

                if ok_auto and auto_out:
                    payload["_decision_at"] = utcnow().isoformat()
                    payload["_used_tools"] = bool(auto_out.get("tools_used"))
                    terminal = apply_chat_decision(session, conv, auto_out)
                    if terminal:
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        task.status = TaskStatus.CANCELLED_STALE.value
                        task.error_message = terminal[:240]
                        session.commit()
                        return False, terminal
                if not ok_auto or not auto_out:
                    from app.autosale.inbox_pro import humanize_ai_failure_reason

                    # Retry generation once, before dispatch. Never retry a trial, follow-up or send.
                    if (account_lock_generation is None and 0 < ai_orch.retry_delay <= 60
                            and task.idempotency_key.startswith(("msg:", "msg_ev:", "msg_batch:"))
                            and "_trial_mid" not in payload and not payload.get("_ai_retry")
                            and inspect(session.connection()).has_table(TaskSchedule.__tablename__)):
                        from app.core.realtime_bus import set_conversation_ai_activity

                        due = utcnow() + timedelta(seconds=ai_orch.retry_delay)
                        session.merge(TaskSchedule(task_id=tid, due_at=due))
                        task.payload_json = json.dumps(dict(payload, _ai_retry=True, due_at=due.isoformat()), ensure_ascii=False)
                        task.status, task.lease_owner, task.lease_until = TaskStatus.PENDING.value, None, None
                        session.commit()
                        set_conversation_ai_activity(cid, phase="queued", label="9Router đang bận, chờ thử lại một lần.")
                        return False, "AI_RETRY_SCHEDULED"
                    reason_stay = f"AI_RETRY_OR_FAIL:{auto_info}"[:240]
                    payload["_ai_paused_reason"] = humanize_ai_failure_reason(reason_stay)
                    task.payload_json = json.dumps(payload, ensure_ascii=False)
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = reason_stay
                    session.commit()
                    return False, reason_stay

                msg_text = str(auto_out["reply_text"])
                skus_auto = list(auto_out.get("referenced_skus") or [])
                snap_auto = dict(auto_out.get("catalog_snapshot_map") or {})
                payload["text"] = msg_text
                payload.update(chat_task_context(auto_out))
                task.referenced_skus_json = json.dumps(skus_auto)
                task.catalog_snapshot_json = json.dumps(snap_auto) if skus_auto else None
            else:
                chat_tpls = get_allowed_template_ids(session, persona_id=persona_id, task_type="chat")
                eff_type = "chat" if chat_tpls else "comment"
                allowed_tpls = (
                    chat_tpls if eff_type == "chat" else get_allowed_template_ids(session, persona_id=persona_id, task_type="comment")
                )
                try:
                    ok_ai, ai_out, ai_info = ai_orch.execute_stateless_workflow(
                        session,
                        account_id=aid,
                        entity_id=cid,
                        task_type=eff_type,
                        persona_id=persona_id,
                        customer_text=src_customer_text,
                        catalog_adapter=self.catalog_adapter,
                        conversation_history=history_turns or None,
                    )
                except Exception as exc:
                    ok_ai, ai_out, ai_info = False, None, f"PROVIDER_EXCEPTION:{type(exc).__name__}"

                if not self._valid_ai_turn(
                    session, aid, tid, cid, worker_id, task_lease_generation, versions,
                    expected_cancel_token=start_cancel_token,
                ):
                    return False, "STALE_AI_TURN"
                if (not ok_ai or not ai_out) and ai_info == "NO_SELLABLE_CATALOG_ITEMS":
                    from app.content.guardrail import generate_conversational_out_of_stock_reply

                    if conv is not None:
                        from app.core.realtime_bus import set_conversation_ai_activity

                        set_conversation_ai_activity(
                            conv.id,
                            phase="drafting",
                            label="Kho trống (0 máy) — AI đang soạn phản hồi lịch sự...",
                        )
                    msg_text = generate_conversational_out_of_stock_reply(
                        customer_text=src_customer_text,
                        conversation_history=history_turns or None,
                    )
                    payload["text"] = msg_text
                    task.payload_json = json.dumps(payload, ensure_ascii=False)
                    task.referenced_skus_json = "[]"
                    task.catalog_snapshot_json = None
                    session.flush()
                elif not ok_ai or not ai_out or ai_out.get("need_handoff") is True:
                    return _handoff_ai_failure(f"AI_HANDOFF_OR_FAIL:{ai_info}")
                else:
                    if conv is not None:
                        from app.core.realtime_bus import set_conversation_ai_activity

                        set_conversation_ai_activity(
                            conv.id,
                            phase="drafting",
                            label="AI đang soạn nội dung & kiểm tra giá chuẩn...",
                        )
                    render_res = render_and_validate_ai_output(
                        ai_output=ai_out,
                        allowed_templates=allowed_tpls,
                        catalog_adapter=self.catalog_adapter,
                        customer_source_text=src_customer_text,
                        max_length=1200,
                    )
                    if not render_res.passed or not render_res.rendered_text:
                        return _handoff_ai_failure(f"GUARDRAIL_BLOCKED:{render_res.failure_reason}")
                    msg_text = render_res.rendered_text
                    payload["text"] = msg_text
                    task.referenced_skus_json = json.dumps(render_res.referenced_skus)
                    task.catalog_snapshot_json = json.dumps(render_res.catalog_snapshot_map)

            payload["external_thread_id"] = ext_thread
            task.payload_json = json.dumps(payload, ensure_ascii=False)
            task.expected_context_v, task.expected_handoff_v = versions
            if account_lock_generation is None:
                task.status, task.lease_owner, task.lease_until = TaskStatus.PENDING.value, None, None
                session.commit()
                return True, "AI_REPLY_PREPARED"
            # Keep the task leased, release row locks for the source read. Dispatch checks versions again.
            session.commit()

        if account_lock_generation is None:
            return False, "STALE_AI_TURN"
        if "_trial_mid" in payload:
            from app.connectors.meta_trial import still_current

            if not still_current(session, task, ext_thread, payload):
                session.query(Task).filter_by(
                    id=task.id, status="LEASED", lease_owner=worker_id, lease_generation=task_lease_generation,
                ).update({"status": "CANCELLED_STALE", "error_message": "META_TRIAL_STALE"})
                session.commit()
                return False, "META_TRIAL_STALE"

        validator = self.catalog_adapter.make_task_validator(task=task)
        authorized, reason = authorize_dispatch(
            session,
            task_id=task.id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        if not msg_text:
            complete_task_dispatch(
                session,
                task_id=task.id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="EMPTY_CONNECTOR_TEXT",
            )
            return False, "EMPTY_CONNECTOR_TEXT"

        is_human_origin = task.origin == TaskOrigin.HUMAN.value
        if not is_human_origin and conv is not None:
            from app.core.realtime_bus import set_conversation_ai_activity

            set_conversation_ai_activity(
                conv.id,
                phase="sending",
                label="AI đang gửi tin nhắn tới khách...",
            )

        if ext_thread.startswith("zalo_oa:"):
            import re as _re_zoa

            from app.catalog.r2_storage import build_r2_public_url
            from app.connectors.meta_graph import sanitize_safe_https_attachment_url
            from app.connectors.oa_tiktok import zalo_oa_send_image, zalo_oa_send_message
            from app.core.models import MediaAsset

            zoa_parts = ext_thread.split(":", 2)
            zoa_id = zoa_parts[1] if len(zoa_parts) == 3 else None
            zoa_uid = zoa_parts[2] if len(zoa_parts) == 3 else ext_thread

            img_pat_zoa = _re_zoa.compile(r"\[Ảnh đính kèm:[^\]]*\]\(([^)]+)\)")
            zoa_img_urls: list[str] = []
            for raw_url in img_pat_zoa.findall(msg_text)[:4]:
                if raw_url.startswith("/api/media/files/"):
                    mid_tok = raw_url.rsplit("/", 1)[-1].split("?", 1)[0]
                    asset = session.get(MediaAsset, mid_tok)
                    pub = build_r2_public_url(asset.file_name) if asset is not None else ""
                    if not pub and asset is not None:
                        pub_base = (settings.meta_oauth_public_base_url or "").strip().rstrip("/")
                        if pub_base.startswith("https://"):
                            pub = f"{pub_base}/api/media/files/{asset.id}"
                    if pub:
                        zoa_img_urls.append(pub)
                else:
                    safe_u = sanitize_safe_https_attachment_url(raw_url)
                    if safe_u:
                        zoa_img_urls.append(safe_u)
            clean_zoa_text = img_pat_zoa.sub("", msg_text).strip()

            def _complete_zoa(
                outcome_status: TaskStatus,
                *,
                ext_mid: str | None = None,
                err: str | None = None,
            ) -> None:
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=outcome_status,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    external_msg_id=ext_mid,
                    error_message=err[:240] if err else None,
                )

            if len(zoa_img_urls) != len(img_pat_zoa.findall(msg_text)):
                _complete_zoa(TaskStatus.FAILED, err="MISSING_PUBLIC_IMAGE_URL")
                return False, "MISSING_PUBLIC_IMAGE_URL"
            sent_zoa_ids: list[str] = []
            if clean_zoa_text:
                res_zoa = zalo_oa_send_message(
                    session,
                    recipient_user_id=zoa_uid,
                    message=clean_zoa_text,
                    oa_id=zoa_id,
                )
                if not isinstance(res_zoa, dict) or res_zoa.get("ok") is not True:
                    err_zoa = str((res_zoa or {}).get("error") or "ZALO_OA_SEND_FAILED")[:240]
                    out_zoa = TaskStatus.UNCERTAIN if (res_zoa or {}).get("uncertain") else TaskStatus.FAILED
                    _complete_zoa(out_zoa, err=err_zoa)
                    return False, err_zoa
                sent_zoa_ids.append(str(res_zoa["message_id"]))

            for img_u in zoa_img_urls:
                res_zi = zalo_oa_send_image(
                    session,
                    recipient_user_id=zoa_uid,
                    image_url=img_u,
                    oa_id=zoa_id,
                )
                if not isinstance(res_zi, dict) or res_zi.get("ok") is not True:
                    err_zoa = str((res_zi or {}).get("error") or "ZALO_OA_IMAGE_FAILED")[:240]
                    out_zoa = (
                        TaskStatus.UNCERTAIN
                        if (sent_zoa_ids or (res_zi or {}).get("uncertain"))
                        else TaskStatus.FAILED
                    )
                    _complete_zoa(out_zoa, err=err_zoa)
                    return False, err_zoa
                sent_zoa_ids.append(str(res_zi["message_id"]))

            if not sent_zoa_ids:
                _complete_zoa(TaskStatus.FAILED, err="EMPTY_ZALO_OA_MESSAGE")
                return False, "EMPTY_ZALO_OA_MESSAGE"

            ext_mid = sent_zoa_ids[0]
            self._reconcile_connector_sent_message(
                session,
                conv=conv,
                acc=acc,
                task=task,
                payload=payload,
                msg_text=msg_text,
                remote_msg_id=ext_mid,
                source_id=f"br:zalo_oa:{task.id}",
            )
            _complete_zoa(TaskStatus.SUCCEEDED, ext_mid=ext_mid)
            return True, ext_mid

        if acc.channel_type == ChannelType.ZALO.value:
            import re as _re_zl

            from app.autosale.inbox_pro import resolve_media_asset_path
            from app.connectors import ctdozlite
            from app.connectors.zalo_mcp import zalo_send_image, zalo_send_message

            img_pat_zl = _re_zl.compile(r"\[(?:Ảnh|Tệp) đính kèm:[^\]]*\]\(/api/media/files/([A-Za-z0-9_-]+)\)")
            zl_media_ids = img_pat_zl.findall(msg_text)[:4]
            clean_zl_text = img_pat_zl.sub("", msg_text).strip()

            # external_thread_id format: "zalo:<conn_id>:<raw_tid>" or "<raw_tid>"
            _pre_parts = ext_thread.split(":", 2)
            _pre_conn_id = _pre_parts[1] if len(_pre_parts) == 3 and _pre_parts[0] == "zalo" else None
            _pre_linked = session.get(ExternalConnection, _pre_conn_id) if _pre_conn_id else None
            _pre_native_v2 = bool(
                _pre_linked
                and _pre_linked.connector_type == "zalo_ctdozlite"
                and ctdozlite.supports_v2_api(_pre_linked)
            )

            # Pre-validate all local media files BEFORE sending anything so missing assets have 0 side effects
            zl_image_paths: list[tuple[str, Any]] = []
            for z_mid in zl_media_ids:
                try:
                    _a_obj, z_fpath = resolve_media_asset_path(session, z_mid)
                except FileNotFoundError:
                    err_zm = f"MISSING_MEDIA_ASSET:{z_mid}"
                    complete_task_dispatch(
                        session,
                        task_id=task.id,
                        outcome=TaskStatus.FAILED,
                        worker_id=worker_id,
                        task_lease_generation=task_lease_generation,
                        account_lock_generation=account_lock_generation,
                        error_message=err_zm,
                    )
                    return False, err_zm
                if not str(_a_obj.mime_type or "").lower().startswith("image/") and not _pre_native_v2:
                    err_zm = f"UNSUPPORTED_FILE_ATTACHMENT:{z_mid}"
                    complete_task_dispatch(
                        session,
                        task_id=task.id,
                        outcome=TaskStatus.FAILED,
                        worker_id=worker_id,
                        task_lease_generation=task_lease_generation,
                        account_lock_generation=account_lock_generation,
                        error_message=err_zm,
                    )
                    return False, err_zm
                zl_image_paths.append((z_mid, z_fpath))

            if not clean_zl_text and not zl_image_paths:
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=TaskStatus.FAILED,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    error_message="EMPTY_ZALO_MESSAGE",
                )
                return False, "EMPTY_ZALO_MESSAGE"

            # external_thread_id format: "zalo:<conn_id>:<raw_tid>" or "<raw_tid>"
            parts = ext_thread.split(":", 2)
            conn_id = parts[1] if len(parts) == 3 and parts[0] == "zalo" else None
            raw_tid = parts[2] if len(parts) == 3 and parts[0] == "zalo" else ext_thread
            zalo_thread_type = 0
            if conv is not None:
                sem = session.get(ConversationContext, conv.id)
                if sem is not None and sem.peer_kind == "GROUP":
                    zalo_thread_type = 1

            def _is_uncertain_zalo_err(res_obj: dict[str, Any]) -> bool:
                if res_obj.get("uncertain") is True:
                    return True
                err_low = str(res_obj.get("error") or "").lower()
                return any(
                    tok in err_low
                    for tok in (
                        "timeout",
                        "timed out",
                        "uncertain",
                        "unconfirmed",
                        "giây chưa xong",
                        "quá thời gian",
                        "hết thời gian chờ",
                        "connection reset",
                        "socket hang up",
                    )
                )

            def _complete_zalo(
                outcome_status: TaskStatus,
                *,
                ext_mid: str | None = None,
                err: str | None = None,
            ) -> None:
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=outcome_status,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    external_msg_id=ext_mid,
                    error_message=err[:240] if err else None,
                )

            linked = session.get(ExternalConnection, conn_id) if conn_id else None
            if not conn_id or not raw_tid.strip() or (conv is not None and conv.account_id != task.account_id):
                _complete_zalo(TaskStatus.FAILED, err="ZALO_MISSING_CONNECTION_ID")
                return False, "ZALO_MISSING_CONNECTION_ID"
            if (
                linked is None
                or not linked.enabled
                or linked.status != "CONNECTED"
                or linked.connector_type not in ("zalo_ctdozlite", "zalo_personal")
                or linked.account_id != task.account_id
            ):
                _complete_zalo(TaskStatus.FAILED, err=f"ZALO_SOURCE_BINDING_MISMATCH:{conn_id}")
                return False, f"ZALO_SOURCE_BINDING_MISMATCH:{conn_id}"
            native = linked.connector_type == "zalo_ctdozlite"
            if "zalo_reply_to" in payload or "desk_reply_id" in payload:
                from app.core.message_parity import queued_quote_valid

                if conv is not None:
                    session.refresh(conv)
                if (not is_human_origin or not clean_zl_text
                        or not queued_quote_valid(session, conv, task.account_id, payload)):
                    _complete_zalo(TaskStatus.FAILED, err="QUOTE_TARGET_CHANGED")
                    return False, "QUOTE_TARGET_CHANGED"
            native_v2 = bool(native and ctdozlite.supports_v2_api(linked))
            if native and (
                (zl_image_paths and not native_v2)
                or payload.get("zalo_reply_to")
                or not conv
                or not is_human_origin
            ):
                _complete_zalo(TaskStatus.FAILED, err="CTDOZLITE_HUMAN_TEXT_ONLY")
                return False, "CTDOZLITE_HUMAN_TEXT_ONLY"
            sent_zl_ids: list[str] = []
            send_combined_caption_zl = False
            def _commit_zalo_part_receipt(part_mid: str) -> None:
                sent_zl_ids.append(part_mid)
                payload["sent_meta_message_ids"] = list(sent_zl_ids)
                task.payload_json = json.dumps(payload, ensure_ascii=False)
                if len(sent_zl_ids) == 1:
                    self._reconcile_connector_sent_message(
                        session,
                        conv=conv,
                        acc=acc,
                        task=task,
                        payload=payload,
                        msg_text=msg_text,
                        remote_msg_id=part_mid,
                        source_id=f"br:zalo:{task.id}",
                    )
                session.commit()
                session.refresh(task)
                session.refresh(acc)
                if conv is not None:
                    session.refresh(conv)

            if clean_zl_text and not send_combined_caption_zl:
                try:
                    if native and linked and conv:
                        res = ctdozlite.dispatch_text(session, linked, conv, clean_zl_text, "HUMAN" if is_human_origin else "AI")
                    else:
                        res = zalo_send_message(
                            session,
                            thread_id=raw_tid,
                            message=clean_zl_text,
                            **({"reply_to": payload["zalo_reply_to"]} if is_human_origin and payload.get("zalo_reply_to") else {}),
                            thread_type=zalo_thread_type,
                            connection_id=conn_id,
                            sender_origin="HUMAN" if is_human_origin else "AI",
                            expected_account_id=task.account_id,
                        )
                except Exception as exc:
                    err_str = f"ZALO_SEND_UNCERTAIN:{type(exc).__name__}"[:240]
                    _complete_zalo(TaskStatus.UNCERTAIN, err=err_str)
                    return False, err_str
                if not isinstance(res, dict) or res.get("ok") is not True or res.get("uncertain") is True:
                    res_dict = res if isinstance(res, dict) else {}
                    err_str = str(res_dict.get("error") or "ZALO_SEND_FAILED")[:240]
                    outcome_txt = (
                        TaskStatus.UNCERTAIN
                        if (not isinstance(res, dict) or _is_uncertain_zalo_err(res_dict))
                        else TaskStatus.FAILED
                    )
                    _complete_zalo(outcome_txt, err=err_str)
                    return False, err_str
                raw_txt_mid = res.get("message_id")
                txt_mid = (
                    str(raw_txt_mid).strip()
                    if isinstance(raw_txt_mid, (str, int)) and not isinstance(raw_txt_mid, bool)
                    else ""
                )
                if not txt_mid:
                    err_str = "ZALO_TEXT_MISSING_MESSAGE_ID"
                    _complete_zalo(TaskStatus.UNCERTAIN, err=err_str)
                    return False, err_str
                if zl_image_paths:
                    _commit_zalo_part_receipt(txt_mid)
                else:
                    sent_zl_ids.append(txt_mid)

            for z_mid, z_fpath in zl_image_paths:
                try:
                    if native and linked and conv:
                        if send_combined_caption_zl:
                            res_img_zl = ctdozlite.dispatch_file(
                                session, linked, conv, z_fpath, caption=clean_zl_text, origin="HUMAN"
                            )
                        else:
                            res_img_zl = ctdozlite.dispatch_file(session, linked, conv, z_fpath, origin="HUMAN")
                    else:
                        res_img_zl = zalo_send_image(
                            session,
                            thread_id=raw_tid,
                            image_path=z_fpath,
                            thread_type=zalo_thread_type,
                            connection_id=conn_id,
                            sender_origin="HUMAN" if is_human_origin else "AI",
                            expected_account_id=task.account_id,
                        )
                except Exception as exc:
                    if sent_zl_ids:
                        payload["sent_meta_message_ids"] = list(sent_zl_ids)
                        payload["partial_sent_count"] = len(sent_zl_ids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                    prefix = "PARTIAL_ZALO_SEND" if (clean_zl_text or sent_zl_ids) else "ZALO_IMAGE_UNCERTAIN"
                    err_zi = f"{prefix}:{z_mid}:{type(exc).__name__}"[:240]
                    _complete_zalo(TaskStatus.UNCERTAIN, err=err_zi)
                    return False, err_zi

                if not isinstance(res_img_zl, dict) or res_img_zl.get("ok") is not True or res_img_zl.get("uncertain") is True:
                    res_img_dict = res_img_zl if isinstance(res_img_zl, dict) else {}
                    raw_z_err = str(res_img_dict.get("error") or "ZALO_IMAGE_SEND_FAILED")
                    is_partial_zl = bool((clean_zl_text and not send_combined_caption_zl) or sent_zl_ids)
                    if sent_zl_ids:
                        payload["sent_meta_message_ids"] = list(sent_zl_ids)
                        payload["partial_sent_count"] = len(sent_zl_ids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                    is_uncertain_zl = (
                        is_partial_zl
                        or not isinstance(res_img_zl, dict)
                        or _is_uncertain_zalo_err(res_img_dict)
                    )
                    outcome_zl = TaskStatus.UNCERTAIN if is_uncertain_zl else TaskStatus.FAILED
                    if is_partial_zl:
                        prefix = "PARTIAL_ZALO_SEND"
                    elif outcome_zl == TaskStatus.UNCERTAIN:
                        prefix = "ZALO_IMAGE_UNCERTAIN"
                    else:
                        prefix = "ZALO_IMAGE_FAILED"
                    err_zi = f"{prefix}:{z_mid}:{raw_z_err}"[:240]
                    _complete_zalo(outcome_zl, err=err_zi)
                    return False, err_zi

                raw_img_mid = res_img_zl.get("message_id")
                img_mid = (
                    str(raw_img_mid).strip()
                    if isinstance(raw_img_mid, (str, int)) and not isinstance(raw_img_mid, bool)
                    else ""
                )
                if not img_mid:
                    if sent_zl_ids:
                        payload["sent_meta_message_ids"] = list(sent_zl_ids)
                        payload["partial_sent_count"] = len(sent_zl_ids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                    prefix = "PARTIAL_ZALO_SEND" if (clean_zl_text or sent_zl_ids) else "ZALO_IMAGE_MISSING_MESSAGE_ID"
                    err_zi = f"{prefix}:{z_mid}"[:240]
                    _complete_zalo(TaskStatus.UNCERTAIN, err=err_zi)
                    return False, err_zi
                if len(zl_image_paths) > 1:
                    _commit_zalo_part_receipt(img_mid)
                else:
                    sent_zl_ids.append(img_mid)

            if not sent_zl_ids:
                err_empty = "ZALO_SEND_MISSING_MESSAGE_ID"
                _complete_zalo(TaskStatus.UNCERTAIN, err=err_empty)
                return False, err_empty

            payload["sent_meta_message_ids"] = list(sent_zl_ids)
            task.payload_json = json.dumps(payload, ensure_ascii=False)
            session.flush()

            ext_mid = sent_zl_ids[0]
            self._reconcile_connector_sent_message(
                session,
                conv=conv,
                acc=acc,
                task=task,
                payload=payload,
                msg_text=msg_text,
                remote_msg_id=ext_mid,
                source_id=f"br:zalo:{task.id}",
            )
            _complete_zalo(TaskStatus.SUCCEEDED, ext_mid=ext_mid)
            return True, ext_mid

        pk_route: PancakeOutboundRoute | None = None
        is_prefixed_pk = ext_thread.startswith("pancake:")
        is_legacy_pk = (
            not is_prefixed_pk
            and acc.id.startswith("acc_pancake_")
            and not ext_thread.startswith(("meta_msg:", "meta_cmt:", "meta:"))
        )
        if is_prefixed_pk or is_legacy_pk:
            if conv is not None and conv.account_id != acc.id:
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=TaskStatus.FAILED,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    error_message="CONVERSATION_ACCOUNT_MISMATCH",
                )
                return False, "CONVERSATION_ACCOUNT_MISMATCH"
            if is_prefixed_pk:
                pk_target_thread = raw_ext_thread
            else:
                legacy_page_id = acc.id.removeprefix("acc_pancake_")
                if (
                    not legacy_page_id
                    or any(ch.isspace() for ch in legacy_page_id)
                    or not raw_ext_thread
                    or raw_ext_thread != ext_thread
                    or ":" in raw_ext_thread
                ):
                    pk_target_thread = ""
                else:
                    pk_target_thread = f"pancake:{legacy_page_id}:{raw_ext_thread}"
            parsed_pk = parse_pancake_thread_target(pk_target_thread)
            candidate_conns: list[ExternalConnection] = []
            if parsed_pk is not None:
                pk_pid = parsed_pk[0]
                candidate_conns = (
                    session.query(ExternalConnection)
                    .filter(
                        ExternalConnection.connector_type.in_(("pancake_chat", "meta_page")),
                        or_(
                            ExternalConnection.id == pk_pid,
                            ExternalConnection.external_id == pk_pid,
                        ),
                    )
                    .all()
                )
            payload_channel = str(payload.get("channel_type") or "").strip()
            conv_channel = (
                payload_channel
                if payload_channel and payload_channel != ChannelType.FANPAGE.value
                else (conv.channel_type if conv is not None else (payload_channel or acc.channel_type))
            )
            pk_route = resolve_pancake_outbound_route(
                account_id=acc.id,
                account_channel_type=acc.channel_type,
                conversation_channel_type=conv_channel,
                external_thread_id=pk_target_thread,
                connections=candidate_conns,
                allow_meta_fallback=is_prefixed_pk,
            )
            if pk_route.provider == "blocked":
                err_route = pk_route.reason or "PANCAKE_CONNECTION_UNAVAILABLE"
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=TaskStatus.FAILED,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    error_message=err_route[:240],
                )
                return False, err_route
            if payload.get("sent_meta_message_ids") or payload.get("partial_sent_count") is not None:
                err_sub = "NO_TRANSPORT_SUBSTITUTION_AFTER_PARTIAL_SEND"
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=TaskStatus.FAILED,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    error_message=err_sub,
                )
                return False, err_sub
            if conv is not None:
                has_ambiguous = (
                    session.query(Task.id)
                    .filter(
                        Task.conversation_id == conv.id,
                        Task.id != task.id,
                        Task.type == TaskType.MESSENGER_SEND.value,
                        Task.status.in_([TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value]),
                    )
                    .first()
                    is not None
                )
                if has_ambiguous:
                    err_sub = "NO_TRANSPORT_SUBSTITUTION_AFTER_UNCERTAIN_SEND"
                    complete_task_dispatch(
                        session,
                        task_id=task.id,
                        outcome=TaskStatus.FAILED,
                        worker_id=worker_id,
                        task_lease_generation=task_lease_generation,
                        account_lock_generation=account_lock_generation,
                        error_message=err_sub,
                    )
                    return False, err_sub
            if pk_route.provider == "meta_page":
                ext_thread = f"meta_msg:{pk_route.page_ref}:{pk_route.meta_psid}"

        if ext_thread.startswith(("meta_msg:", "meta_cmt:", "meta:")) or (
            acc.id.startswith("acc_meta_") and not ext_thread.startswith("pancake:")
        ):
            import inspect as _inspect
            import re as _re

            from app.autosale.inbox_pro import resolve_media_asset_path
            from app.catalog.r2_storage import build_r2_public_url
            from app.connectors.meta_graph import (
                build_meta_task_metadata,
                fb_page_reply_comment,
                fb_page_send_messenger_image,
                fb_page_send_messenger_reply,
                page_remote_id,
                sanitize_safe_https_attachment_url,
            )
            from app.core.models import MediaAsset

            def _meta_opt_kwargs(fn: Any, **candidates: Any) -> dict[str, Any]:
                try:
                    sig = _inspect.signature(fn)
                except (TypeError, ValueError):
                    return {}
                has_varkw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                return {
                    k: v
                    for k, v in candidates.items()
                    if v is not None and (has_varkw or k in sig.parameters)
                }

            def _meta_metadata_kwargs(fn: Any, *, single_part: bool) -> dict[str, Any]:
                if not single_part:
                    return {}
                meta_tag = build_meta_task_metadata(task.id, str(payload.get("dispatch_id") or ""))
                if not meta_tag:
                    return {}
                return _meta_opt_kwargs(fn, metadata=meta_tag)

            def _is_uncertain_meta_err(res_obj: dict[str, Any]) -> bool:
                if res_obj.get("uncertain") is True or res_obj.get("ok") is not False:
                    return True
                err_low = str(res_obj.get("error") or "").lower()
                return any(
                    tok in err_low
                    for tok in (
                        "timeout",
                        "timed out",
                        "readtimeout",
                        "connecttimeout",
                        "remoteprotocolerror",
                        "connection reset",
                        "connecterror",
                        "network error",
                        "unconfirmed",
                        "uncertain",
                        "non_json",
                        "transport_error",
                        "quá thời gian",
                    )
                )

            def _complete_meta(outcome_status: TaskStatus, *, ext_mid: str | None = None, err: str | None = None) -> None:
                complete_task_dispatch(
                    session,
                    task_id=task.id,
                    outcome=outcome_status,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    external_msg_id=ext_mid,
                    error_message=err[:240] if err else None,
                )

            # Extract any attached Media Library images `[Ảnh đính kèm: ...](/api/media/files/<id>)`
            img_pat = _re.compile(r"\[Ảnh đính kèm:[^\]]*\]\(/api/media/files/([A-Za-z0-9_-]+)\)")
            media_ids = img_pat.findall(msg_text)[:4] if "_trial_mid" not in payload else []
            clean_text = img_pat.sub("", msg_text).strip() if media_ids else msg_text

            if ext_thread.startswith("meta_cmt:"):
                cmt_parts = ext_thread.split(":", 2)
                page_ref_m = cmt_parts[1] if len(cmt_parts) >= 2 else acc.id.removeprefix("acc_meta_")
                target_cmt = cmt_parts[2] if len(cmt_parts) == 3 else ""
                try:
                    res_cmt = fb_page_reply_comment(
                        session,
                        comment_id=target_cmt,
                        message=clean_text or msg_text,
                        page_ref=page_ref_m,
                        account_id=acc.id,
                    )
                except Exception as exc:
                    err_c = f"META_COMMENT_SEND_UNCERTAIN:{type(exc).__name__}:{exc}"[:240]
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_c)
                    return False, err_c
                if not isinstance(res_cmt, dict):
                    res_cmt = {}
                if res_cmt.get("ok") is not True or res_cmt.get("uncertain") or res_cmt.get("error"):
                    err_c = str(res_cmt.get("error") or "META_COMMENT_SEND_FAILED")[:240]
                    status_c = TaskStatus.UNCERTAIN if _is_uncertain_meta_err(res_cmt) else TaskStatus.FAILED
                    _complete_meta(status_c, err=err_c)
                    return False, err_c
                raw_cmt_mid = page_remote_id(res_cmt.get("reply_id") or res_cmt.get("message_id"))
                if not raw_cmt_mid:
                    err_c = "META_COMMENT_MISSING_REPLY_ID"
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_c)
                    return False, err_c
                ext_cmt_mid = f"meta_out_{raw_cmt_mid}"
                self._reconcile_connector_sent_message(
                    session,
                    conv=conv,
                    acc=acc,
                    task=task,
                    payload=payload,
                    msg_text=clean_text or msg_text,
                    remote_msg_id=raw_cmt_mid,
                    source_id=f"br:meta:{task.id}",
                )
                _complete_meta(TaskStatus.SUCCEEDED, ext_mid=ext_cmt_mid)
                return True, ext_cmt_mid

            # Messenger outbound reply (`meta_msg:`): pre-validate ALL assets & public HTTPS URLs or local files before any side effect
            if not clean_text and not media_ids:
                _complete_meta(TaskStatus.FAILED, err="EMPTY_META_MESSAGE")
                return False, "EMPTY_META_MESSAGE"

            resolved_images: list[tuple[str, str, Path | None]] = []
            pub_base = (settings.meta_oauth_public_base_url or "").strip().rstrip("/")
            img_fn_accepts_path = bool(_meta_opt_kwargs(fb_page_send_messenger_image, image_path=Path(".")))
            for mid_asset in media_ids:
                asset_row = session.get(MediaAsset, mid_asset)
                if asset_row is None:
                    err_m = f"MISSING_MEDIA_ASSET:{mid_asset}"
                    _complete_meta(TaskStatus.FAILED, err=err_m)
                    return False, err_m
                local_img_path: Path | None = None
                try:
                    _asset_chk, local_img_path = resolve_media_asset_path(session, mid_asset)
                except FileNotFoundError:
                    local_img_path = None
                pub_img_url = build_r2_public_url(asset_row.file_name)
                if not pub_img_url and pub_base.startswith("https://"):
                    pub_img_url = f"{pub_base}/api/media/files/{asset_row.id}"
                safe_pub_url = sanitize_safe_https_attachment_url(pub_img_url) or ""
                if not safe_pub_url and (local_img_path is None or not img_fn_accepts_path):
                    err_m = f"MISSING_PUBLIC_IMAGE_URL:{mid_asset}"
                    _complete_meta(TaskStatus.FAILED, err=err_m)
                    return False, err_m
                resolved_images.append((str(mid_asset), safe_pub_url, local_img_path))

            msg_parts = ext_thread.split(":", 2)
            page_ref_m = msg_parts[1] if len(msg_parts) >= 2 else acc.id.removeprefix("acc_meta_")
            recip_psid = msg_parts[2] if len(msg_parts) == 3 else ext_thread
            sent_mids: list[str] = []

            is_meta_multipart = (1 if clean_text else 0) + len(resolved_images) > 1

            def _commit_meta_part_receipt(part_mid: str) -> None:
                sent_mids.append(part_mid)
                payload["sent_meta_message_ids"] = list(sent_mids)
                task.payload_json = json.dumps(payload, ensure_ascii=False)
                if len(sent_mids) == 1:
                    self._reconcile_connector_sent_message(
                        session,
                        conv=conv,
                        acc=acc,
                        task=task,
                        payload=payload,
                        msg_text=msg_text,
                        remote_msg_id=part_mid,
                        source_id=f"br:meta:{task.id}",
                    )
                session.commit()
                session.refresh(task)
                session.refresh(acc)
                if conv is not None:
                    session.refresh(conv)

            if clean_text:
                try:
                    res_txt = fb_page_send_messenger_reply(
                        session,
                        recipient_psid=recip_psid,
                        message=clean_text,
                        page_ref=page_ref_m,
                        account_id=acc.id,
                        **_meta_opt_kwargs(
                            fb_page_send_messenger_reply,
                            use_human_agent_tag=True if is_human_origin else None,
                        ),
                        **_meta_metadata_kwargs(fb_page_send_messenger_reply, single_part=not resolved_images),
                    )
                except Exception as exc:
                    err_t = f"META_TEXT_SEND_UNCERTAIN:{type(exc).__name__}:{exc}"[:240]
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_t)
                    return False, err_t
                if not isinstance(res_txt, dict):
                    res_txt = {}
                if res_txt.get("ok") is not True or res_txt.get("uncertain") or res_txt.get("error"):
                    err_t = str(res_txt.get("error") or "META_TEXT_SEND_FAILED")[:240]
                    status_t = TaskStatus.UNCERTAIN if _is_uncertain_meta_err(res_txt) else TaskStatus.FAILED
                    _complete_meta(status_t, err=err_t)
                    return False, err_t
                txt_mid = page_remote_id(res_txt.get("message_id"))
                if not txt_mid:
                    err_t = "META_TEXT_MISSING_MESSAGE_ID"
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_t)
                    return False, err_t
                if is_meta_multipart:
                    _commit_meta_part_receipt(txt_mid)
                else:
                    sent_mids.append(txt_mid)

            for mid_asset, pub_img_url, local_img_path in resolved_images:
                try:
                    res_img = fb_page_send_messenger_image(
                        session,
                        recipient_psid=recip_psid,
                        image_url=pub_img_url,
                        page_ref=page_ref_m,
                        account_id=acc.id,
                        **_meta_opt_kwargs(
                            fb_page_send_messenger_image,
                            image_path=local_img_path,
                            use_human_agent_tag=True if is_human_origin else None,
                        ),
                        **_meta_metadata_kwargs(
                            fb_page_send_messenger_image,
                            single_part=not clean_text and len(resolved_images) == 1,
                        ),
                    )
                except Exception as exc:
                    if sent_mids:
                        payload["sent_meta_message_ids"] = list(sent_mids)
                        payload["partial_sent_count"] = len(sent_mids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                    prefix = "PARTIAL_SEND_UNCERTAIN" if sent_mids else "META_IMAGE_SEND_UNCERTAIN"
                    err_i = f"{prefix}:{mid_asset}:{type(exc).__name__}:{exc}"[:240]
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_i)
                    return False, err_i

                if not isinstance(res_img, dict):
                    res_img = {}
                if res_img.get("ok") is not True or res_img.get("uncertain") or res_img.get("error"):
                    raw_err = str(res_img.get("error") or "META_IMAGE_SEND_FAILED")
                    if sent_mids:
                        payload["sent_meta_message_ids"] = list(sent_mids)
                        payload["partial_sent_count"] = len(sent_mids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                        err_i = f"PARTIAL_SEND_UNCERTAIN:{mid_asset}:{raw_err}"[:240]
                        _complete_meta(TaskStatus.UNCERTAIN, err=err_i)
                        return False, err_i
                    status_i = TaskStatus.UNCERTAIN if _is_uncertain_meta_err(res_img) else TaskStatus.FAILED
                    prefix = "META_IMAGE_SEND_UNCERTAIN" if status_i == TaskStatus.UNCERTAIN else "META_IMAGE_REJECTED"
                    err_i = f"{prefix}:{mid_asset}:{raw_err}"[:240]
                    _complete_meta(status_i, err=err_i)
                    return False, err_i

                img_mid = page_remote_id(res_img.get("message_id"))
                if not img_mid:
                    if sent_mids:
                        payload["sent_meta_message_ids"] = list(sent_mids)
                        payload["partial_sent_count"] = len(sent_mids)
                        task.payload_json = json.dumps(payload, ensure_ascii=False)
                        session.flush()
                    prefix = "PARTIAL_SEND_UNCERTAIN" if sent_mids else "META_IMAGE_MISSING_MESSAGE_ID"
                    err_i = f"{prefix}:{mid_asset}"[:240]
                    _complete_meta(TaskStatus.UNCERTAIN, err=err_i)
                    return False, err_i
                if is_meta_multipart:
                    _commit_meta_part_receipt(img_mid)
                else:
                    sent_mids.append(img_mid)

            payload["sent_meta_message_ids"] = list(sent_mids)
            task.payload_json = json.dumps(payload, ensure_ascii=False)
            session.flush()

            primary_meta_mid = sent_mids[0]
            ext_meta_mid = f"meta_out_{primary_meta_mid}"
            self._reconcile_connector_sent_message(
                session,
                conv=conv,
                acc=acc,
                task=task,
                payload=payload,
                msg_text=msg_text,
                remote_msg_id=primary_meta_mid,
                source_id=f"br:meta:{task.id}",
            )
            _complete_meta(TaskStatus.SUCCEEDED, ext_mid=ext_meta_mid)
            return True, ext_meta_mid

        # Pancake outbound reply — only executes when the single fail-closed resolver authorized pancake_chat
        if pk_route is None or pk_route.provider != "pancake_chat" or pk_route.connection is None:
            err_unknown = "UNSUPPORTED_CONNECTOR_TARGET"
            complete_task_dispatch(
                session,
                task_id=task.id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=err_unknown,
            )
            return False, err_unknown

        from app.connectors.pancake_chat import pancake_reply_conversation

        pk_page_id = pk_route.page_ref
        pk_conv_id = pk_route.peer_id
        try:
            res_pk = pancake_reply_conversation(
                session,
                conversation_id=pk_conv_id,
                message=msg_text,
                connection_id=pk_route.connection.id,
                account_id=acc.id,
                allow_human_active=is_human_origin,
            )
        except Exception as exc:
            err_pk = f"PANCAKE_SEND_UNCERTAIN:{type(exc).__name__}"[:240]
            complete_task_dispatch(
                session,
                task_id=task.id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=err_pk,
            )
            return False, err_pk

        if not isinstance(res_pk, dict) or res_pk.get("ok") is not True or res_pk.get("uncertain") is True:
            res_pk_dict = res_pk if isinstance(res_pk, dict) else {}
            err_pk = str(res_pk_dict.get("error") or "PANCAKE_SEND_FAILED")[:240]
            err_low = err_pk.lower()
            is_uncertain_pk = (
                not isinstance(res_pk, dict)
                or res_pk_dict.get("ok") is not False
                or res_pk_dict.get("uncertain") is True
                or any(tok in err_low for tok in ("timeout", "uncertain", "unconfirmed", "transport_error", "non_json"))
            )
            outcome_pk = TaskStatus.UNCERTAIN if is_uncertain_pk else TaskStatus.FAILED
            if conv is not None and conv.chatwoot_conversation_id and settings.chatwoot_api_access_token.strip():
                try:
                    from app.transport.chatwoot import ChatwootClient

                    ChatwootClient(dry_run=False).create_message(
                        chatwoot_conversation_id=conv.chatwoot_conversation_id,
                        content=f"⚠️ Chưa gửi được sang Pancake: {err_pk}",
                        message_type="outgoing",
                        private=True,
                        source_id=f"br:err:{task.id}",
                    )
                except Exception:
                    pass
            complete_task_dispatch(
                session,
                task_id=task.id,
                outcome=outcome_pk,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=err_pk,
            )
            return False, err_pk

        raw_id_val = res_pk.get("message_id")
        raw_pk_mid = (
            str(raw_id_val).strip()
            if isinstance(raw_id_val, (str, int)) and not isinstance(raw_id_val, bool)
            else ""
        )
        if not raw_pk_mid:
            err_pk = "PANCAKE_MISSING_MESSAGE_ID"
            complete_task_dispatch(
                session,
                task_id=task.id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=err_pk,
            )
            return False, err_pk

        ext_pk_mid = f"pk_out_{raw_pk_mid}"
        self._reconcile_connector_sent_message(
            session,
            conv=conv,
            acc=acc,
            task=task,
            payload=payload,
            msg_text=msg_text,
            remote_msg_id=f"pk_{pk_page_id}_{raw_pk_mid}"[:128],
            source_id=f"pancake:{pk_page_id}:{raw_pk_mid}"[:128],
        )
        complete_task_dispatch(
            session,
            task_id=task.id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_pk_mid,
        )
        return True, ext_pk_mid

    def _reconcile_connector_sent_message(
        self,
        session: Session,
        *,
        conv: Conversation | None,
        acc: Account,
        task: Task,
        payload: dict[str, Any],
        msg_text: str,
        remote_msg_id: str,
        source_id: str,
    ) -> None:
        """
        Keep local Inbox messages deduplicated & visible after connector send:
        - HUMAN reply: update the already-stored local Message's `external_msg_id` (and `source_id`
          for Pancake) to the real remote ID so webhook/polling echo never inserts a 2nd copy.
        - AI reply: insert a `SenderOrigin.AI` Message with the real remote ID & clear any AI draft.
        """
        from app.autosale.inbox_pro import clear_conversation_ai_draft, mark_conversation_read
        from app.core.models import Message, SenderOrigin

        if conv is None:
            return
        local_mid = str(payload.get("local_message_id") or "").strip()
        if task.origin == TaskOrigin.HUMAN.value and local_mid:
            local_msg = session.get(Message, local_mid)
            if local_msg is not None:
                if remote_msg_id:
                    exists_same = (
                        session.query(Message)
                        .filter(
                            Message.channel_type == local_msg.channel_type,
                            Message.account_id == local_msg.account_id,
                            Message.external_msg_id == remote_msg_id,
                            Message.id != local_msg.id,
                        )
                        .first()
                    )
                    if exists_same is None:
                        local_msg.external_msg_id = remote_msg_id[:128]
                if source_id.startswith("pancake:"):
                    local_msg.source_id = source_id[:128]
                session.flush()
            return

        if task.origin == TaskOrigin.AI.value and msg_text:
            exists_ai = (
                session.query(Message)
                .filter(
                    Message.channel_type == conv.channel_type,
                    Message.account_id == acc.id,
                    Message.external_msg_id == remote_msg_id[:128],
                )
                .first()
            )
            if exists_ai is None:
                session.add(
                    Message(
                        id=f"msg_ai_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=conv.channel_type,
                        account_id=acc.id,
                        external_msg_id=remote_msg_id[:128],
                        sender_origin=SenderOrigin.AI.value,
                        source_id=source_id[:128],
                        content_text=msg_text,
                        created_at=utcnow(),
                    )
                )
                conv.context_version = (conv.context_version or 1) + 1
            clear_conversation_ai_draft(session, conv.id, commit=False)
            if not payload.get("_ai_requested_sale"):
                mark_conversation_read(session, conv.id, commit=False)
            session.flush()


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
        self._last_connector_sync_mono: float = 0.0
        self._last_meta_poll: dict[str, datetime] = {}
        self._channel_health: dict[str, dict[str, Any]] = {}
        self._last_pancake_kb_sync_mono: float = 0.0
        self._omni_stop_event = threading.Event()
        self._omni_thread: threading.Thread | None = None
        self._omni_outbound_thread: threading.Thread | None = None
        self._in_flight_lock = threading.Lock()
        self._in_flight_connectors: set[str] = set()
        self._http_client_lock = threading.Lock()
        self._meta_http_client: httpx.Client | None = None
        self._pancake_http_client: httpx.Client | None = None
        self._connector_send_locks: dict[str, threading.Lock] = {}
        from app.connectors.ctdozlite_supervisor import ZaloProcessSupervisor

        self.zalo_supervisor = ZaloProcessSupervisor()

    def _get_meta_http_client(self) -> httpx.Client:
        with self._http_client_lock:
            if self._meta_http_client is None or self._meta_http_client.is_closed:
                self._meta_http_client = httpx.Client(
                    timeout=httpx.Timeout(12.0, connect=5.0),
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
                )
            return self._meta_http_client

    def _get_pancake_http_client(self) -> httpx.Client:
        with self._http_client_lock:
            if self._pancake_http_client is None or self._pancake_http_client.is_closed:
                self._pancake_http_client = httpx.Client(
                    timeout=httpx.Timeout(12.0, connect=5.0),
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
                )
            return self._pancake_http_client

    def start_omnichannel_sync_daemon(self) -> bool:
        """
        Dedicated low-latency background loops:
        1) Inbound connector polling loop (`citilap-omnichannel-sync`) every `connector_sync_interval_seconds` (default 2s)
           using keep-alive HTTP pools and non-blocking per-connector in-flight guards.
        2) Outbound connector dispatch loop (`citilap-connector-outbound`) waking immediately on queued AI/Human replies.
        """
        if settings.bridge_process_role == "api_only" or not settings.auto_omnichannel_sync_enabled or settings.offline_test_mode:
            return False
        with self._lock:
            self._omni_stop_event.clear()

            if self._omni_thread is None or not self._omni_thread.is_alive():
                def _omni_loop() -> None:
                    from app.core.realtime_bus import wait_omnichannel_sync

                    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="inbox-sync") as pool:
                        while not self._omni_stop_event.is_set():
                            try:
                                self._run_omnichannel_connectors_tick(db_mod.SessionLocal, pool=pool)
                            except Exception:
                                logging.getLogger(__name__).error("Inbox connector scan failed")
                            deadline = time.monotonic() + settings.connector_sync_interval_seconds
                            while not self._omni_stop_event.is_set():
                                remaining = deadline - time.monotonic()
                                if remaining <= 0 or wait_omnichannel_sync(min(0.25, remaining)):
                                    break

                t = threading.Thread(target=_omni_loop, name="citilap-omnichannel-sync", daemon=True)
                self._omni_thread = t
                t.start()

            if self._omni_outbound_thread is None or not self._omni_outbound_thread.is_alive():
                def _outbound_loop() -> None:
                    from app.core.realtime_bus import wait_connector_outbound

                    running: dict[str, Future[bool]] = {}
                    with ThreadPoolExecutor(max_workers=128, thread_name_prefix="inbox-ai") as pool:
                        while not self._omni_stop_event.is_set():
                            try:
                                self._dispatch_pending_connector_outbound_tasks(db_mod.SessionLocal, pool, running)
                            except Exception as exc:
                                self._last_error = f"INBOX_QUEUE:{type(exc).__name__}"
                            wait_connector_outbound(0.5)

                t_out = threading.Thread(target=_outbound_loop, name="citilap-connector-outbound", daemon=True)
                self._omni_outbound_thread = t_out
                t_out.start()
        return True

    def stop_omnichannel_sync_daemon(self) -> None:
        self._omni_stop_event.set()
        try:
            from app.core.realtime_bus import wake_connector_outbound, wake_omnichannel_sync

            wake_omnichannel_sync()
            wake_connector_outbound()
        except Exception:
            pass
        try:
            from app.connectors.zalo_mcp import zalo_live_pool

            zalo_live_pool.stop_all()
        except Exception:
            pass
        t = self._omni_thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        try:
            self.zalo_supervisor.stop_all_owned(db_mod.SessionLocal)
        except Exception:
            pass
        t_out = self._omni_outbound_thread
        if t_out is not None and t_out.is_alive():
            t_out.join(timeout=2.0)
        with self._http_client_lock:
            for c_attr in ("_meta_http_client", "_pancake_http_client"):
                cli = getattr(self, c_attr, None)
                if cli is not None:
                    try:
                        cli.close()
                    except Exception:
                        pass
                    setattr(self, c_attr, None)

    def _dispatch_pending_connector_outbound_tasks(
        self, session_factory: Any, pool: ThreadPoolExecutor, running: dict[str, Future[bool]],
    ) -> int:
        """The dispatcher never waits for slow AI calls. New turns remain in the durable queue."""
        if settings.offline_test_mode:
            return 0
        for cid, job in list(running.items()):
            if job.done():
                del running[cid]
                job.result()
        ready, pending, _ = self.orchestrator._connector_queue(session_factory)
        for aid, tid, cid in pending:
            if self._omni_stop_event.is_set() or len(running) >= settings.ai_parallel_conversations_max:
                break
            if cid not in running:
                running[cid] = pool.submit(self.orchestrator._prepare_connector_reply, session_factory, aid, tid, cid)
        sent = 0
        for aid, tid in ready:
            if self._omni_stop_event.is_set():
                break
            sent += self.orchestrator._send_ready(session_factory, aid, tid)
        return sent

    _CHANNEL_LATENCY_WINDOW = 64
    _CHANNEL_HEALTH_MAX_ENTRIES = 512
    _ALLOWED_SINGLE_ERROR_CODES = frozenset({
        "TIMEOUT",
        "OFFLINE",
        "ERROR",
        "UNAUTHORIZED",
        "FORBIDDEN",
        "RATE_LIMITED",
        "NOT_FOUND",
        "CONFLICT",
        "NEEDS_AUTH",
        "UNKNOWN",
    })

    @classmethod
    def normalize_health_error_code(cls, raw: Any) -> str | None:
        """Map connector errors/exceptions to a safe non-secret ASCII error code."""
        if raw is None:
            return None
        if isinstance(raw, BaseException):
            name = type(raw).__name__.lower()
            if "timeout" in name or isinstance(raw, TimeoutError):
                return "TIMEOUT"
            if "connect" in name or "network" in name or isinstance(raw, ConnectionError):
                return "NETWORK_ERROR"
            if "httpstatus" in name:
                return "UPSTREAM_HTTP_ERROR"
            if isinstance(raw, PermissionError):
                return "PERMISSION_DENIED"
            if isinstance(raw, ValueError):
                return "VALIDATION_ERROR"
            return "CONNECTOR_EXCEPTION"
        if isinstance(raw, dict):
            raw = raw.get("code") or raw.get("message") or ""
        if not isinstance(raw, str):
            return "CONNECTOR_ERROR"
        text = raw.strip()
        if not text:
            return None
        head = text.split(":", 1)[0].strip()
        if head in cls._ALLOWED_SINGLE_ERROR_CODES:
            return head
        if len(head) <= 48 and "_" in head:
            parts = head.split("_")
            if len(parts) >= 2 and all(
                len(p) >= 2 and p.isascii() and p.isalpha() and p.isupper() for p in parts
            ):
                if any(p in ("SECRET", "PASSWORD", "COOKIE", "BEARER", "CREDENTIAL") for p in parts):
                    return "AUTH_ERROR"
                return head
        low = text.lower()
        if any(k in low for k in ("401", "unauthorized", "access_token", "token", "auth", "đăng nhập", "expired", "hết hạn")):
            return "AUTH_ERROR"
        if any(k in low for k in ("403", "forbidden", "permission", "readonly", "quyền")):
            return "PERMISSION_DENIED"
        if any(k in low for k in ("429", "rate limit", "too many")):
            return "RATE_LIMITED"
        if "timeout" in low or "timed out" in low:
            return "TIMEOUT"
        if "offline" in low or "ngoại tuyến" in low:
            return "OFFLINE"
        if any(k in low for k in ("500", "502", "503", "504", "http ")):
            return "UPSTREAM_HTTP_ERROR"
        if any(k in low for k in ("network", "connect", "dns", "socket")):
            return "NETWORK_ERROR"
        return "CONNECTOR_ERROR"

    def _update_channel_health_locked(
        self,
        entry: dict[str, Any],
        *,
        state: str,
        checked_mono: float,
        duration_ms: int | None = None,
        error_code: Any = None,
        ingested: int | None = None,
        deduped: int | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        entry["state"] = state
        entry["checked"] = checked_mono
        if duration_ms is not None:
            dur = max(0, int(duration_ms))
            entry["duration_ms"] = dur
            durs = entry.get("durations")
            if not isinstance(durs, deque):
                durs = deque(maxlen=self._CHANNEL_LATENCY_WINDOW)
                entry["durations"] = durs
            durs.append(dur)
        if state == "OK":
            entry["success"] = checked_mono
            entry["success_at"] = _to_utc(now_utc) if now_utc is not None else utcnow()
            entry["last_error_code"] = None
        elif error_code is not None:
            entry["last_error_code"] = self.normalize_health_error_code(error_code)
        elif state == "ERROR":
            entry["last_error_code"] = entry.get("last_error_code") or "CONNECTOR_ERROR"
        if ingested is not None:
            entry["ingested_count"] = int(entry.get("ingested_count") or 0) + max(0, int(ingested))
        if deduped is not None:
            entry["deduped_count"] = int(entry.get("deduped_count") or 0) + max(0, int(deduped))

    def record_channel_health_sample(
        self,
        *,
        connection_id: str,
        kind: str,
        label: str,
        state: str,
        duration_ms: int | None = None,
        error_code: Any = None,
        ingested: int | None = None,
        deduped: int | None = None,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        """Record a bounded in-memory health sample for one connector connection."""
        checked = time.monotonic() if now_mono is None else float(now_mono)
        key = f"{kind}:{connection_id}"
        with self._in_flight_lock:
            if key not in self._channel_health and len(self._channel_health) >= self._CHANNEL_HEALTH_MAX_ENTRIES:
                oldest_key = min(
                    self._channel_health,
                    key=lambda k: float(self._channel_health[k].get("checked") or 0.0),
                )
                del self._channel_health[oldest_key]
            entry = self._channel_health.setdefault(
                key,
                {"connection_id": connection_id, "kind": kind, "label": label, "checked": checked, "state": state},
            )
            entry["connection_id"] = connection_id
            entry["kind"] = kind
            entry["label"] = label
            self._update_channel_health_locked(
                entry,
                state=state,
                checked_mono=checked,
                duration_ms=duration_ms,
                error_code=error_code,
                ingested=ingested,
                deduped=deduped,
                now_utc=now_utc,
            )

    def reset_channel_health(self) -> None:
        """Clear in-memory connector health metrics (offline tests)."""
        with self._in_flight_lock:
            self._channel_health.clear()

    @staticmethod
    def _persist_zalo_health(factory: Any, row: Any, state: str, duration_ms: int, retry: int) -> None:
        from app.connectors.ctdozlite import _safe_meta_dict

        try:
            with factory() as db:
                conn = db.get(ExternalConnection, row.id, with_for_update=True)
                if not conn or not conn.enabled or conn.connector_type != row.connector_type:
                    return
                meta = _safe_meta_dict(conn.meta_json)
                port = meta.get("api_port")
                if (meta.get("relay_mode") or port != _safe_meta_dict(row.meta_json).get("api_port")
                        or conn.external_id != row.external_id or conn.account_id != row.account_id):
                    return
                health = _safe_meta_dict(conn.health_json)
                health["local_poll"] = dict(state=state, port=port, checked_at=int(time.time()),
                                            duration_ms=duration_ms, retry_seconds=retry)
                conn.health_json = json.dumps(health)
                db.commit()
        except Exception:
            logging.getLogger(__name__).warning("Cannot record Zalo poll health for %s", row.id)

    def channel_health_snapshot(self, *, now_mono: float | None = None) -> dict[str, dict[str, Any]]:
        """Return a read-only copy of in-memory connector health keyed by connection_id."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        stale_after = max(15, 3 * settings.connector_sync_interval_seconds)
        with self._in_flight_lock:
            snapshot: dict[str, dict[str, Any]] = {}
            for key, entry in self._channel_health.items():
                cid = str(entry.get("connection_id") or key.partition(":")[2] or key)
                checked = float(entry.get("checked", now))
                age_checked = now - checked
                last = entry.get("success")
                durs_raw = entry.get("durations")
                if isinstance(durs_raw, deque):
                    durations = list(durs_raw)
                elif entry.get("duration_ms") is not None:
                    durations = [max(0, int(entry["duration_ms"]))]
                else:
                    durations = []
                snapshot[cid] = {
                    "connection_id": cid,
                    "label": entry.get("label", ""),
                    "kind": entry.get("kind", ""),
                    "state": "STALE" if age_checked > stale_after else entry.get("state", "UNKNOWN"),
                    "age": max(0, int(now - last)) if last is not None else None,
                    "duration_ms": entry.get("duration_ms"),
                    "durations_ms": durations,
                    "last_success_at": entry.get("success_at"),
                    "last_error_code": entry.get("last_error_code"),
                    "ingested_count": entry.get("ingested_count"),
                    "deduped_count": entry.get("deduped_count"),
                }
            return snapshot

    def inbox_channel_health(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._in_flight_lock:
            result = []
            for entry in self._channel_health.values():
                age = now - entry["checked"]
                last = entry.get("success")
                result.append({
                    "label": entry["label"], "kind": entry["kind"],
                    "state": "STALE" if age > max(15, 3 * settings.connector_sync_interval_seconds) else entry["state"],
                    "age": int(now - last) if last is not None else None,
                    "duration_ms": entry.get("duration_ms"),
                })
            return result

    def _run_omnichannel_connectors_tick(
        self, session_factory: Any, *, pool: ThreadPoolExecutor | None = None,
    ) -> dict[str, int]:
        counts = {"meta_msgs": 0, "pancake_msgs": 0, "zalo_msgs": 0}
        now = time.monotonic()
        gap = max(1.0, float(settings.connector_sync_interval_seconds))
        if settings.offline_test_mode or now - self._last_connector_sync_mono < gap:
            return counts
        self._last_connector_sync_mono = now
        if settings.bridge_process_role != "api_only":
            try:
                self.zalo_supervisor.reconcile_tick(session_factory)
            except Exception:
                logging.getLogger(__name__).warning("Zalo process supervisor tick failed")
        ingest = now - self._last_pancake_kb_sync_mono >= 60
        if ingest:
            self._last_pancake_kb_sync_mono = now

        from app.connectors.ctdozlite import _safe_meta_dict

        kinds = {"meta_page": "meta", "pancake_chat": "pk", "zalo_personal": "zalo", "zalo_ctdozlite": "zalo"}
        with session_factory() as db:
            connections = db.query(
                ExternalConnection.id, ExternalConnection.connector_type, ExternalConnection.label,
                ExternalConnection.home_dir, ExternalConnection.last_synced_at,
                ExternalConnection.meta_json, ExternalConnection.external_id, ExternalConnection.account_id,
            ).filter(ExternalConnection.enabled.is_(True), ExternalConnection.connector_type.in_(kinds.keys())).all()
        connections = [r for r in connections if r.connector_type != "zalo_ctdozlite"
                       or not _safe_meta_dict(r.meta_json).get("relay_mode")]
        active = {f"{kinds[row.connector_type]}:{row.id}" for row in connections}
        with self._in_flight_lock:
            for key in self._channel_health.keys() - active:
                del self._channel_health[key]
                self._last_meta_poll.pop(key.partition(":")[2], None)

        def scan(row: Any, kind: str, key: str, retry: bool) -> tuple[str, int]:
            start = time.monotonic()
            state = "ERROR"
            widen = False
            err_code: Any = None
            ingested: int | None = None
            deduped: int | None = None
            try:
                if row.connector_type == "zalo_ctdozlite" and settings.bridge_process_role == "all":
                    from app.core.zalo_reactions import dispatch_managed

                    with session_factory() as reaction_db:
                        dispatch_managed(reaction_db, row.id)
                with session_factory() as session:
                    if kind == "meta":
                        from app.connectors.meta_graph import META_CLOCK, sync_meta_page_conversations_to_inbox

                        started = utcnow() - timedelta(seconds=META_CLOCK.offset())
                        with self._in_flight_lock:
                            health = self._channel_health.get(key, {})
                            first = health.setdefault("first", started)
                            widen = health.get("widen", False)
                        previous = self._last_meta_poll.get(row.id)
                        if previous is None:
                            previous = first - timedelta(seconds=max(60, gap))
                            if row.last_synced_at:
                                previous = min(previous, _to_utc(row.last_synced_at))
                        previous = min(started - timedelta(seconds=gap), max(previous, started - timedelta(days=7)))
                        res = sync_meta_page_conversations_to_inbox(
                            session, connection_id=row.id, limit_conversations=50 if widen else 8,
                            limit_messages_per_conv=8, since_utc=previous - timedelta(seconds=3),
                            max_pages=16, client=self._get_meta_http_client(),
                        )
                        widen = bool(res.get("page_cap") or (widen and res.get("partial_read")))
                        if res.get("ok") and not res.get("partial_read"):
                            self._last_meta_poll[row.id] = started
                    elif kind == "pk":
                        from app.connectors.pancake_chat import sync_pancake_to_inbox_and_kb

                        res = sync_pancake_to_inbox_and_kb(
                            session, connection_id=row.id, limit_conversations=100 if retry else 8,
                            limit_messages_per_conv=100 if retry else 12, also_ingest_kb=ingest,
                            also_learn_brain=False, client=self._get_pancake_http_client(),
                        )
                        widen = bool(res.get("widen"))
                    else:
                        from app.connectors.zalo_mcp import build_zalo_push_url, sync_zalo_messages_to_inbox, zalo_live_pool

                        if row.connector_type == "zalo_personal" and row.home_dir:
                            zalo_live_pool.ensure_running(connection_id=row.id, home_dir=row.home_dir,
                                                          push_url=build_zalo_push_url(row.id))
                        res = sync_zalo_messages_to_inbox(session, connection_id=row.id)
                if res.get("skipped_offline"):
                    state = "OFFLINE"
                elif res.get("ok"):
                    state = "PARTIAL" if res.get("partial_read") else "OK"
                else:
                    err_code = res.get("error") or "CONNECTOR_ERROR"
                imported_count = int(res.get("messages_imported" if kind == "pk" else "imported_messages") or 0)
                if res.get("ok"):
                    ingested = imported_count
                    if "deduped_messages" in res:
                        deduped = int(res.get("deduped_messages") or 0)
                    elif "skipped_duplicates" in res:
                        deduped = int(res.get("skipped_duplicates") or 0)
                return kind, imported_count
            except Exception as exc:
                err_code = exc
                return kind, 0
            finally:
                end = time.monotonic()
                with self._in_flight_lock:
                    entry = self._channel_health.get(key)
                    if entry:
                        entry["connection_id"] = row.id
                        entry["widen"] = widen
                        self._update_channel_health_locked(
                            entry,
                            state=state,
                            checked_mono=end,
                            duration_ms=round((end - start) * 1000),
                            error_code=err_code,
                            ingested=ingested,
                            deduped=deduped,
                        )
                try:
                    if row.connector_type == "zalo_ctdozlite" and entry:
                        normalized = self.normalize_health_error_code(err_code)
                        sample = normalized if normalized in ("NEEDS_QR", "WRONG_UIN") else state
                        failures = min(6, entry.get("failures", 0) + 1) if state == "ERROR" else 0
                        delay = min(60, 2 ** failures) if failures else 0
                        entry.update(failures=failures, retry_at=end + delay)
                        if sample != entry.get("last_sample") or end >= entry.get("heartbeat", 0):
                            self._persist_zalo_health(session_factory, row, sample, round((end - start) * 1000), delay)
                            entry.update(last_sample=sample, heartbeat=end + 10)
                finally:
                    with self._in_flight_lock:
                        self._in_flight_connectors.discard(key)

        # Daemon submits at most one job per connection. Manual cycles wait for their own totals.
        executor = pool or ThreadPoolExecutor(max_workers=6)
        futures = []
        try:
            for row in connections:
                kind = kinds[row.connector_type]
                key = f"{kind}:{row.id}"
                with self._in_flight_lock:
                    if key in self._in_flight_connectors:
                        continue
                    entry = self._channel_health.setdefault(key, dict(kind=kind, checked=now, state="STARTING"))
                    entry["label"] = row.label
                    if row.connector_type == "zalo_ctdozlite":
                        binding = (row.external_id, _safe_meta_dict(row.meta_json).get("api_port"))
                        if entry.get("binding") != binding:
                            entry.update(binding=binding, retry_at=0, failures=0, heartbeat=0)
                        if now < entry["retry_at"]:
                            continue
                    retry = entry.get("widen") or entry["state"] in ("PARTIAL", "ERROR") or (
                        kind == "pk" and entry["state"] == "STARTING" and row.last_synced_at is not None
                        and (utcnow() - _to_utc(row.last_synced_at)).total_seconds() > max(15, gap * 3)
                    )
                    self._in_flight_connectors.add(key)
                try:
                    futures.append(executor.submit(scan, row, kind, key, retry))
                except RuntimeError:
                    with self._in_flight_lock:
                        self._in_flight_connectors.discard(key)
                    raise
            if pool is None:
                for future in as_completed(futures):
                    kind, count = future.result()
                    counts["pancake_msgs" if kind == "pk" else f"{kind}_msgs"] += count
        finally:
            if pool is None:
                executor.shutdown()
        return counts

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

    @staticmethod
    def _select_or_open_role_page(ctx: Any, fallback_page: Any, *, want_messenger: bool) -> Any:
        """
        Maintain separate persistent tabs inside a Sale's BrowserContext:
        - Tab A (`facebook.com`) for Group comments, posts, and Radar scans
        - Tab B (`messenger.com`) for Personal Messenger polling & replies
        Eliminates suspicious back-and-forth full-page reloads every 30s!
        """
        pages_attr = getattr(ctx, "pages", None)
        pages_list = pages_attr() if callable(pages_attr) else pages_attr
        if not isinstance(pages_list, list):
            return fallback_page
        domain = "messenger.com" if want_messenger else "facebook.com"
        for p in pages_list:
            host = urlsplit(str(getattr(p, "url", "") or "")).hostname or ""
            if host == domain or host.endswith("." + domain):
                return p
        new_page_fn = getattr(ctx, "new_page", None)
        if callable(new_page_fn) and len(pages_list) < 3:
            try:
                mp = new_page_fn()
                goto_fn = getattr(mp, "goto", None)
                if callable(goto_fn):
                    goto_fn(f"https://www.{domain}/", wait_until="domcontentloaded", timeout=10000)
                return mp
            except Exception:
                return None
        return None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._running)

    def _get_connector_send_lock(self, account_id: str) -> threading.Lock:
        with self._lock:
            lock = self._connector_send_locks.get(account_id)
            if lock is None:
                lock = threading.Lock()
                self._connector_send_locks[account_id] = lock
            return lock

    def dispatch_connector_human_task(
        self,
        account_id: str,
        task_id: str,
        *,
        session_factory: Any | None = None,
        async_dispatch: bool = True,
        max_lock_retries: int = 4,
        lock_retry_delay_s: float = 0.25,
    ) -> bool:
        """Dispatch a single newly queued HUMAN connector send immediately when the worker loop is stopped.

        When the background worker is already running, simply wakes the outbound dispatcher loop.
        When stopped, serializes per-account sends and runs ONLY `task_id` via
        `run_account_tick(..., only_task_id=task_id)` with bounded `SKIPPED_LOCK_BUSY` retries,
        without starting the global worker loop, replaying older queued PENDING tasks, or touching
        UNCERTAIN.
        """
        from app.core.realtime_bus import publish_inbox_event, wake_connector_outbound

        if settings.bridge_process_role == "api_only":
            return False
        logger = logging.getLogger(__name__)
        if self.is_running:
            wake_connector_outbound()
            return True

        factory = session_factory or db_mod.SessionLocal
        retries = max(0, int(max_lock_retries))
        delay_s = max(0.0, float(lock_retry_delay_s))

        def _publish_delivery_event(conv_id: str | None) -> None:
            try:
                publish_inbox_event(conv_id=conv_id or "", source="human_delivery", imported=0)
            except Exception:
                logger.exception(
                    "Failed to publish human_delivery SSE event (account=%s, task=%s)",
                    account_id,
                    task_id,
                )

        def _run_once() -> bool:
            conv_id_for_event: str | None = None
            try:
                with self._get_connector_send_lock(account_id):
                    for attempt in range(retries + 1):
                        if attempt > 0:
                            if delay_s > 0:
                                time.sleep(delay_s)
                            if self.is_running:
                                wake_connector_outbound()
                                return True

                        with factory() as pre_db:
                            if is_stop_all_enabled(pre_db):
                                return False
                            acc = pre_db.get(Account, account_id)
                            if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
                                return False
                            t = pre_db.get(Task, task_id)
                            if (
                                t is None
                                or t.account_id != account_id
                                or t.origin != TaskOrigin.HUMAN.value
                                or t.type != TaskType.MESSENGER_SEND.value
                                or t.status != TaskStatus.PENDING.value
                            ):
                                return False
                            if not is_connector_outbound_target(
                                channel_type=acc.channel_type,
                                account_id=acc.id,
                                external_thread_id=_extract_task_external_thread_id(pre_db, t),
                            ):
                                return False
                            conv_id_for_event = t.conversation_id

                        with factory() as exec_db:
                            result = self.orchestrator.run_account_tick(
                                exec_db,
                                account_id=account_id,
                                only_task_id=task_id,
                            )

                        action = str(result.get("action") or "") if isinstance(result, dict) else ""
                        if action == "SKIPPED_LOCK_BUSY":
                            if attempt < retries:
                                continue
                            logger.warning(
                                "Immediate connector human send stayed lock-busy after %d retries (account=%s, task=%s)",
                                retries,
                                account_id,
                                task_id,
                            )
                            _publish_delivery_event(conv_id_for_event)
                            return False
                        if action != "EXECUTED_CONNECTOR_REPLY":
                            _publish_delivery_event(conv_id_for_event)
                        return bool(isinstance(result, dict) and action == "EXECUTED_CONNECTOR_REPLY" and result.get("ok"))
            except Exception:
                logger.exception(
                    "Immediate connector human send failed (account=%s, task=%s)",
                    account_id,
                    task_id,
                )
                _publish_delivery_event(conv_id_for_event)
                return False
            return False

        if not async_dispatch:
            return _run_once()
        threading.Thread(
            target=_run_once,
            name=f"citilap-connector-send-{task_id[:8]}",
            daemon=True,
        ).start()
        return True

    def dispatch_personal_human_task(
        self,
        account_id: str,
        task_id: str,
        *,
        session_factory: Any | None = None,
        async_dispatch: bool = True,
    ) -> bool:
        """Dispatch one newly queued HUMAN Personal Messenger task.

        Uses the already-live managed browser when present. Outside `offline_test_mode`, if the
        account is already `LOGGED_IN`, auto-opens its persistent Chrome profile and waits up to
        15s before sending. Never starts the global worker loop and never replays older tasks.
        """
        if settings.bridge_process_role == "api_only":
            return False
        needs_browser_open = False
        if not self.orchestrator.supervisor.has_live_managed_session(account_id):
            if settings.offline_test_mode:
                return False
            sess_state = self.orchestrator.supervisor.get_account_session_state(account_id)
            if sess_state.get("login_state") != LOGIN_STATE_LOGGED_IN:
                return False
            needs_browser_open = True
        factory = session_factory or db_mod.SessionLocal

        def _mark_checkpoint(aid: str, _url: str) -> None:
            with factory() as cp_db:
                mark_account_checkpoint(cp_db, account_id=aid, reason="PERSONAL_SEND_LOGIN_CHECKPOINT")

        def _run_once() -> bool:
            conv_id_for_event: str | None = None
            with factory() as pre_db:
                t = pre_db.get(Task, task_id)
                if (
                    t is None
                    or t.account_id != account_id
                    or t.origin != TaskOrigin.HUMAN.value
                    or t.type != TaskType.MESSENGER_SEND.value
                    or t.status != TaskStatus.PENDING.value
                ):
                    return False
                conv_id_for_event = t.conversation_id
                if needs_browser_open and not self.orchestrator.supervisor.has_live_managed_session(account_id):
                    acc_row = pre_db.get(Account, account_id)
                    if (
                        acc_row is None
                        or acc_row.stop_flag
                        or acc_row.status != AccountStatus.ACTIVE.value
                        or is_stop_all_enabled(pre_db)
                    ):
                        return False
                    open_ok, _ = self.orchestrator.supervisor.open_account_login_browser(
                        account_id=account_id,
                        account_name=acc_row.name or account_id,
                        persona_id=acc_row.persona_id or "sale_1",
                        group_mode=acc_row.group_mode,
                        messenger_mode=acc_row.messenger_mode,
                        on_checkpoint_detected=_mark_checkpoint,
                    )
                    if not open_ok:
                        if conv_id_for_event:
                            from app.core.realtime_bus import publish_inbox_event

                            publish_inbox_event(conv_id=conv_id_for_event, source="human_delivery", imported=0)
                        return False

            if needs_browser_open and not self.orchestrator.supervisor.has_live_managed_session(account_id):
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not self.orchestrator.supervisor.has_live_managed_session(account_id):
                    time.sleep(0.5)
                if not self.orchestrator.supervisor.has_live_managed_session(account_id):
                    if conv_id_for_event:
                        from app.core.realtime_bus import publish_inbox_event

                        publish_inbox_event(conv_id=conv_id_for_event, source="human_delivery", imported=0)
                    return False

            def _exec_on_live_browser(_ctx: Any, live_page: Any) -> dict[str, Any]:
                with factory() as pw_session:
                    return self.orchestrator.run_account_tick(
                        pw_session,
                        account_id=account_id,
                        only_task_id=task_id,
                        page_selector=lambda want_msg_tab: self._select_or_open_role_page(
                            _ctx, live_page, want_messenger=want_msg_tab,
                        ),
                    )

            cmd_ok, cmd_res = self.orchestrator.supervisor.run_on_account_page(
                account_id,
                _exec_on_live_browser,
                timeout=45.0,
            )
            action = str(cmd_res.get("action") or "") if isinstance(cmd_res, dict) else ""
            if conv_id_for_event and (not cmd_ok or action != "EXECUTED_MESSENGER_SEND"):
                from app.core.realtime_bus import publish_inbox_event

                publish_inbox_event(conv_id=conv_id_for_event, source="human_delivery", imported=0)
            return bool(cmd_ok and isinstance(cmd_res, dict) and action == "EXECUTED_MESSENGER_SEND" and cmd_res.get("ok"))

        if not async_dispatch:
            return _run_once()
        threading.Thread(
            target=_run_once,
            name=f"citilap-personal-send-{task_id[:8]}",
            daemon=True,
        ).start()
        return True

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
        if settings.bridge_process_role == "api_only":
            return {"ok": False, "action": "API_ONLY", "processed": 0}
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
                session.rollback()
                if not self._omni_outbound_thread or not self._omni_outbound_thread.is_alive():
                    self.orchestrator.process_connector_conversations_parallel(factory, now_utc=now, prepare_only=True)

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
                    return self._select_or_open_role_page(ctx, fallback_page, want_messenger=want_messenger)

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
                            self.orchestrator._opened_shift[acc_id] = (utcnow() + timedelta(hours=7)).date().isoformat()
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
                                        page_selector=lambda want_msg_tab: _select_or_open_role_page(
                                            _ctx, live_page, want_messenger=want_msg_tab,
                                        ),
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
                        acc_session.info["defer_connector_ai"] = True
                        res = self.orchestrator.run_account_tick(
                            acc_session,
                            account_id=acc_id,
                            page=page,
                            start_browser=page is None and acc_channel == ChannelType.PERSONAL.value,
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
                connector_sync = self._run_omnichannel_connectors_tick(factory)
                summary = {
                    "ok": True,
                    "action": "CYCLE_COMPLETED",
                    "results": results,
                    "processed": processed,
                    "automation_results": automation_results,
                    "connector_sync": connector_sync,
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
        try:
            from app.core.realtime_bus import publish_realtime_event

            publish_realtime_event(
                topic="worker",
                event_type="worker_tick",
                data={
                    "ticks_completed": self._ticks_completed,
                    "processed": processed,
                    "action": str(summary.get("action") or ""),
                },
            )
            if any(
                isinstance(it, dict)
                and (
                    str(it.get("action") or "").startswith("EXECUTED_GROUP_")
                    or int(it.get("new_posts_count") or 0) > 0
                    or int(it.get("created_tasks") or 0) > 0
                )
                for it in results
            ):
                publish_realtime_event(
                    topic="leads",
                    event_type="leads_cycle_update",
                    data={"processed": processed, "ticks_completed": self._ticks_completed},
                )
        except Exception:
            pass
        return summary

    def persist_worker_flags(
        self,
        session: Session,
        *,
        enabled: bool,
        interval_seconds: float | None = None,
        max_post_age_hours: float | None = None,
    ) -> None:
        """Persist scanner auto-run state so reopening the tool resumes cleanly (honoring STOP_ALL)."""
        if not inspect(session.connection()).has_table(SystemFlag.__tablename__):
            return
        now_dt = utcnow()
        updates: dict[str, str] = {
            "WORKER_AUTO_SCAN_ENABLED": "TRUE" if enabled else "FALSE",
        }
        if interval_seconds is not None:
            updates["WORKER_INTERVAL_SECONDS"] = str(max(3.0, float(interval_seconds)))
        if max_post_age_hours is not None:
            updates["WORKER_MAX_POST_AGE_HOURS"] = str(max(0.0, float(max_post_age_hours)))
        for k, v in updates.items():
            row = session.get(SystemFlag, k)
            if row is None:
                session.add(SystemFlag(key=k, value=v, updated_at=now_dt))
            else:
                row.value = v
                row.updated_at = now_dt
        session.commit()

    def restore_persisted_state(self, session: Session) -> bool:
        """Restore persisted scanner running state on startup (no-op in offline_test_mode)."""
        if settings.bridge_process_role == "api_only" or settings.offline_test_mode:
            return False
        if not inspect(session.connection()).has_table(SystemFlag.__tablename__):
            return False
        flag_row = session.get(SystemFlag, "WORKER_AUTO_SCAN_ENABLED")
        flag_val = str(flag_row.value or "").strip().upper() if flag_row is not None else ""
        if flag_val == "FALSE":
            return False
        if flag_val != "TRUE":
            if is_stop_all_enabled(session):
                return False
            personal_ready = False
            personal_accounts = (
                session.query(Account)
                .filter(
                    Account.channel_type == ChannelType.PERSONAL.value,
                    Account.status == AccountStatus.ACTIVE.value,
                    Account.stop_flag.is_(False),
                )
                .all()
            )
            for acc in personal_accounts:
                if acc.group_mode in shift.SCAN_MODES and (
                    self.orchestrator.supervisor.get_account_session_state(acc.id).get("login_state")
                    == LOGIN_STATE_LOGGED_IN
                ):
                    personal_ready = True
                    break
            has_enabled_conn = False
            if not personal_ready and inspect(session.connection()).has_table(ExternalConnection.__tablename__):
                has_enabled_conn = (
                    session.query(ExternalConnection.id)
                    .filter(ExternalConnection.enabled.is_(True))
                    .first()
                    is not None
                )
            if not personal_ready and not has_enabled_conn:
                return False
        iv_row = session.get(SystemFlag, "WORKER_INTERVAL_SECONDS")
        age_row = session.get(SystemFlag, "WORKER_MAX_POST_AGE_HOURS")
        try:
            iv = float(iv_row.value) if iv_row and iv_row.value else 30.0
        except ValueError:
            iv = 30.0
        try:
            raw_age = float(age_row.value) if age_row and age_row.value else 1.5
            age_val: float | None = raw_age if raw_age > 0 else None
        except ValueError:
            age_val = 1.5
        ok, _ = self.start(interval_seconds=iv, max_post_age_hours=age_val)
        return ok

    def start(
        self,
        interval_seconds: float = 30.0,
        max_post_age_hours: float | None = 1.5,
    ) -> tuple[bool, str]:
        if settings.bridge_process_role == "api_only":
            return False, "API_ONLY"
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
