"""Bounded per-account reading journal. Never persist post bodies in telemetry."""

from __future__ import annotations

import json
from datetime import UTC, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.autosale.schedule import is_account_in_active_hours
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountLock,
    AccountSchedule,
    AccountStatus,
    ChannelType,
    FacebookGroup,
    GroupMode,
    HuntProgress,
    Task,
    TaskStatus,
    utcnow,
)
from app.supervisor import LOGIN_STATE_LOGGED_IN


class HuntOptions(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", "../.env"), env_file_encoding="utf-8", extra="ignore")
    hunting_auto_open_accounts: str = "*"


options = HuntOptions()
SCAN_MODES = {GroupMode.SHADOW.value, GroupMode.AI_DRAFT.value, GroupMode.AI_AUTO.value}


def is_auto_open_enabled(account_id: str, raw_accounts: str | None = None) -> bool:
    """Return True when auto-opening a logged-in Chrome profile is enabled for `account_id`."""
    raw = options.hunting_auto_open_accounts if raw_accounts is None else raw_accounts
    tokens = {x.strip() for x in str(raw or "").split(",") if x.strip()}
    if not tokens:
        return False
    return "*" in tokens or "ALL" in {t.upper() for t in tokens} or account_id in tokens


def valid_reader(db: Session, account_id: str, owner: str, generation: int) -> bool:
    if is_stop_all_enabled(db):
        return False
    row = (
        db.query(Account.id)
        .join(AccountLock)
        .filter(
            Account.id == account_id,
            Account.status == AccountStatus.ACTIVE.value,
            Account.stop_flag.is_(False),
            AccountLock.lock_owner == owner,
            AccountLock.lock_generation == generation,
            AccountLock.lock_until > utcnow(),
        )
        .first()
    )
    return row is not None and is_account_in_active_hours(db, account_id=account_id)[0]


def begin(db: Session, account_id: str, group_id: str) -> HuntProgress:
    key = (account_id, group_id)
    row = db.get(HuntProgress, key)
    if row is None:
        row = HuntProgress(account_id=account_id, group_id=group_id)
        db.add(row)
    elif row.updated_at.replace(tzinfo=UTC) < utcnow() - timedelta(minutes=45):
        row.anchor = None
        row.depth = 0
    row.state = "READING"
    row.updated_at = utcnow()
    db.commit()
    return row


def finish(db: Session, row: HuntProgress, result: dict[str, Any]) -> None:
    now = utcnow()
    state = result["slice_status"]
    depth = result.get("depth", 0)
    # Restart at the top regularly. Never advance past a failed/partial slice.
    if result.get("ok") and state == "SLICE_COMPLETED":
        row.anchor = result.get("anchor") if depth < 12 else None
        row.depth = depth if row.anchor else 0
    elif state == "ANCHOR_MISSING":
        row.anchor, row.depth = None, 0
    event = {
        "ts": now.timestamp(),
        "time": (now + timedelta(hours=7)).strftime("%d/%m %H:%M:%S"),
        "state": state,
        "read": result.get("read_count", 0),
        "expanded": result.get("expanded", 0),
        "photos": result.get("photos", 0),
        "understood": result.get("understood", 0),
        "comments": result.get("comments", 0),
        "review": result.get("review", 0),
        "partial": result.get("partial", 0),
        "new": result.get("new_posts_count", 0),
        "seen": result.get("already_seen_count", 0),
        "resume": bool(result.get("resumed")),
    }
    row.events_json = json.dumps([event, *json.loads(row.events_json)[:9]])
    row.updated_at, row.state = now, state
    db.commit()


def board(db: Session, supervisor: Any, running: bool) -> list[dict[str, Any]]:
    from app.core.leads_query import needs_comment_check
    from app.core.models import DiscoveredPost, TaskSchedule
    from app.hunting import care, journey

    stopped = is_stop_all_enabled(db)
    queue = dict(
        db.query(Task.account_id, func.count(Task.id))
        .filter(
            Task.status == TaskStatus.PENDING.value,
            ~Task.id.in_(db.query(TaskSchedule.task_id).filter(TaskSchedule.due_at > utcnow())),
        )
        .group_by(Task.account_id)
        .all()
    )
    unresolved = dict(
        db.query(DiscoveredPost.assigned_account_id, func.count(DiscoveredPost.id))
        .filter(needs_comment_check())
        .group_by(DiscoveredPost.assigned_account_id)
        .all()
    )
    history: dict[str, list[Any]] = {}
    for progress, name in (
        db.query(HuntProgress, FacebookGroup.name)
        .join(FacebookGroup, FacebookGroup.id == HuntProgress.group_id)
        .order_by(HuntProgress.updated_at.desc())
    ):
        history.setdefault(progress.account_id, []).append((progress, name))
    rows = []
    for sale in (
        db.query(Account).filter(Account.channel_type == ChannelType.PERSONAL.value).order_by(Account.id)
    ):
        state = supervisor.get_account_session_state(sale.id)
        working, golden, reason = is_account_in_active_hours(db, account_id=sale.id)
        schedule = db.get(AccountSchedule, sale.id)
        hours = "Không giới hạn giờ"
        if schedule and schedule.enabled:
            hours = (
                f"{schedule.work_start_hour:02d}–{schedule.work_end_hour:02d}h · "
                f"nghỉ {schedule.break_start_hour:02d}–{schedule.break_end_hour:02d}h "
                f"(UTC{schedule.timezone_offset_hours:+d})"
            )
        entries = history.get(sale.id, [])
        latest, group = entries[0] if entries else (None, "")
        browser = "Đã đăng nhập"
        if state.get("login_state") == "CHECKPOINT_REQUIRED":
            browser = "Cần xác minh"
        elif state.get("browser_starting"):
            browser = "Đang mở Chrome"
        elif not state.get("browser_running"):
            browser = ("Đã lưu đăng nhập · Chưa kết nối Chrome" if state.get("login_state") == LOGIN_STATE_LOGGED_IN
                       else "Chưa kết nối Chrome")
        elif state.get("login_state") != LOGIN_STATE_LOGGED_IN:
            browser = "Chờ đăng nhập"
        if stopped or sale.stop_flag or sale.status != AccountStatus.ACTIVE.value:
            plan = "Đã dừng" if stopped or sale.stop_flag else "Kiểm tra tài khoản"
        elif not running:
            plan = "Quét nền đang tắt"
        elif not working:
            plan = "Nghỉ giữa ca" if "LUNCH" in reason else "Ngoài ca hoặc lịch chưa hợp lệ"
        elif browser != "Đã đăng nhập":
            plan = "Chờ phiên Facebook"
        elif latest and latest.state == "READING":
            stale = latest.updated_at.replace(tzinfo=UTC) < utcnow() - timedelta(minutes=2)
            plan = "Lượt đọc gián đoạn" if stale else "Đang đọc nhóm"
        elif queue.get(sale.id):
            plan = f"{queue[sale.id]} tác vụ chờ"
        elif sale.group_mode not in SCAN_MODES:
            plan = "Tắt tìm bài"
        else:
            plan = "Chờ lượt đọc nhóm · giờ vàng" if golden else "Chờ lượt đọc nhóm"
        events = [dict(e, group=name) for p, name in entries for e in json.loads(p.events_json)]
        events.sort(key=lambda e: e["ts"], reverse=True)
        auto = sale.id in {a.strip() for a in options.hunting_auto_open_accounts.split(",")}
        from app.hunting.cases import ranked
        rows.append(
            dict(
                account_id=sale.id,
                disconnected=not state.get("browser_running") and not state.get("browser_starting"),
                unresolved=unresolved.get(sale.id, 0),
                priorities=ranked(db, sale.id),
                replies=care.queue(db, sale.id),
                deals=journey.summary(db, sale.id),
                name=sale.name or sale.id,
                browser=browser,
                hours=hours,
                plan=plan,
                auto=auto,
                group=group,
                saved=sum(bool(p.anchor) for p, _ in entries),
                events=events[:8],
            )
        )
    return rows
