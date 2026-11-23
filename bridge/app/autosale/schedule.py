"""Feature #7: Active Working Hours Schedule & Golden-Hour Rhythm per Sale Account."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.models import AccountSchedule, utcnow


def is_account_in_active_hours(
    db: Session,
    *,
    account_id: str,
    now_utc: datetime | None = None,
) -> tuple[bool, bool, str]:
    """
    Check whether `account_id` is currently within its configured working schedule.
    Returns `(allowed: bool, is_golden_hour: bool, reason: str)`.
    - If no `AccountSchedule` row exists or `enabled=False`, returns `(True, False, "SCHEDULE_UNRESTRICTED")`.
    - Supports `timezone_offset_hours == 0` (UTC) without coercing to +7.
    - Supports overnight work windows (`start > end`) and overnight break windows (`brk_s > brk_e`).
    - Explicit `start == end` contract: `work_start_hour == work_end_hour` fails closed as invalid config;
      `break_start_hour == break_end_hour` means no break window.
    - Invalid configuration (out-of-range hours/offset or invalid `golden_hours_csv`) fails closed.
    """
    sched = db.get(AccountSchedule, account_id)
    if sched is None or not sched.enabled:
        return True, False, "SCHEDULE_UNRESTRICTED"

    try:
        tz_offset = 7 if sched.timezone_offset_hours is None else int(sched.timezone_offset_hours)
        start_h = int(sched.work_start_hour)
        end_h = int(sched.work_end_hour)
        brk_s = int(sched.break_start_hour)
        brk_e = int(sched.break_end_hour)
    except (TypeError, ValueError):
        return False, False, "INVALID_SCHEDULE_CONFIG:non_integer_field"

    if not (-12 <= tz_offset <= 14):
        return False, False, f"INVALID_SCHEDULE_CONFIG:timezone_offset({tz_offset})"
    if not (0 <= start_h <= 23 and 0 <= end_h <= 23 and 0 <= brk_s <= 23 and 0 <= brk_e <= 23):
        return False, False, "INVALID_SCHEDULE_CONFIG:hour_out_of_range"
    if start_h == end_h:
        return False, False, f"INVALID_SCHEDULE_CONFIG:work_start_equals_end({start_h})"

    golden_hours: set[int] = set()
    raw_golden = (sched.golden_hours_csv or "").strip()
    if raw_golden:
        for tok in raw_golden.split(","):
            cleaned = tok.strip()
            if not cleaned:
                continue
            if not cleaned.isascii() or not cleaned.isdigit():
                return False, False, "INVALID_SCHEDULE_CONFIG:invalid_golden_hours"
            try:
                gh = int(cleaned)
            except ValueError:
                return False, False, "INVALID_SCHEDULE_CONFIG:invalid_golden_hours"
            if not (0 <= gh <= 23):
                return False, False, "INVALID_SCHEDULE_CONFIG:golden_hour_out_of_range"
            golden_hours.add(gh)

    ref = now_utc or utcnow()
    local_dt = ref + timedelta(hours=tz_offset)
    hour = local_dt.hour
    is_golden = hour in golden_hours

    in_work = (start_h <= hour < end_h) if start_h < end_h else (hour >= start_h or hour < end_h)
    if not in_work:
        return False, is_golden, f"OUTSIDE_WORK_HOURS({hour:02d}h not in {start_h:02d}h-{end_h:02d}h)"

    if brk_s != brk_e:
        in_break = (brk_s <= hour < brk_e) if brk_s < brk_e else (hour >= brk_s or hour < brk_e)
        if in_break:
            return False, is_golden, f"LUNCH_BREAK_WINDOW({brk_s:02d}h-{brk_e:02d}h)"

    return True, is_golden, "GOLDEN_HOUR_ACTIVE" if is_golden else "ACTIVE_WORK_HOURS"


def calculate_next_valid_send_time(
    db: Session,
    *,
    account_id: str,
    base_utc: datetime,
    max_days_ahead: int = 14,
) -> datetime:
    """
    ChatbotX-inspired `send-time-validator`: shift a scheduled UTC send time forward
    into the next valid working window for `account_id` (respecting work hours and
    lunch break in the account's local timezone).
    If no enabled schedule exists or config is invalid, returns `base_utc` unchanged.
    """
    sched = db.get(AccountSchedule, account_id)
    if sched is None or not sched.enabled:
        return base_utc

    try:
        tz_offset = 7 if sched.timezone_offset_hours is None else int(sched.timezone_offset_hours)
        start_h = int(sched.work_start_hour)
        end_h = int(sched.work_end_hour)
        brk_s = int(sched.break_start_hour)
        brk_e = int(sched.break_end_hour)
    except (TypeError, ValueError):
        return base_utc

    if not (-12 <= tz_offset <= 14):
        return base_utc
    if not (0 <= start_h <= 23 and 0 <= end_h <= 23 and 0 <= brk_s <= 23 and 0 <= brk_e <= 23):
        return base_utc
    if start_h == end_h:
        return base_utc

    candidate = base_utc
    max_hours = max(1, int(max_days_ahead)) * 24
    for _ in range(max_hours):
        allowed, _is_golden, _reason = is_account_in_active_hours(
            db, account_id=account_id, now_utc=candidate
        )
        if allowed:
            return candidate
        # Advance to the top of the next hour
        candidate = (candidate + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

    return base_utc


def add_working_seconds(
    db: Session,
    *,
    account_id: str,
    start_utc: datetime,
    seconds: int,
    max_days_ahead: int = 14,
) -> datetime:
    """
    Add `seconds` of working time starting from `start_utc`, skipping hours outside
    `account_id`'s enabled `AccountSchedule`. If no enabled schedule exists, adds
    plain wall-clock seconds.
    """
    if seconds <= 0:
        return start_utc

    sched = db.get(AccountSchedule, account_id)
    if sched is None or not sched.enabled:
        return start_utc + timedelta(seconds=seconds)

    remaining = int(seconds)
    cursor = start_utc
    max_steps = max(1, int(max_days_ahead)) * 24 + 48

    for _ in range(max_steps):
        allowed, _is_golden, _reason = is_account_in_active_hours(
            db, account_id=account_id, now_utc=cursor
        )
        next_hour = (cursor + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        if not allowed:
            cursor = next_hour
            continue
        secs_in_hour = int((next_hour - cursor).total_seconds())
        if secs_in_hour <= 0:
            secs_in_hour = 3600
        if remaining <= secs_in_hour:
            return cursor + timedelta(seconds=remaining)
        remaining -= secs_in_hour
        cursor = next_hour

    return start_utc + timedelta(seconds=seconds)


def working_seconds_between(
    db: Session,
    *,
    account_id: str,
    start_utc: datetime,
    end_utc: datetime,
) -> int:
    """Compute elapsed seconds between `start_utc` and `end_utc` within `account_id`'s working hours."""
    if end_utc <= start_utc:
        return 0
    sched = db.get(AccountSchedule, account_id)
    if sched is None or not sched.enabled:
        return int((end_utc - start_utc).total_seconds())

    total = 0
    cursor = start_utc
    max_steps = 24 * 30  # cap at 30 days
    for _ in range(max_steps):
        if cursor >= end_utc:
            break
        next_hour = (cursor + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        seg_end = end_utc if end_utc < next_hour else next_hour
        allowed, _is_golden, _reason = is_account_in_active_hours(
            db, account_id=account_id, now_utc=cursor
        )
        if allowed:
            total += max(0, int((seg_end - cursor).total_seconds()))
        cursor = seg_end
    return total
