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
    Check whether `account_id` is currently within its configured working schedule (local VN time UTC+7).
    Returns `(allowed: bool, is_golden_hour: bool, reason: str)`.
    If no `AccountSchedule` row exists or `enabled=False`, always returns `(True, False, "SCHEDULE_UNRESTRICTED")`.
    """
    sched = db.get(AccountSchedule, account_id)
    if sched is None or not sched.enabled:
        return True, False, "SCHEDULE_UNRESTRICTED"

    ref = now_utc or utcnow()
    local_dt = ref + timedelta(hours=int(sched.timezone_offset_hours or 7))
    hour = local_dt.hour

    golden_hours = {
        int(tok.strip())
        for tok in (sched.golden_hours_csv or "").split(",")
        if tok.strip().isdigit()
    }
    is_golden = hour in golden_hours

    start_h = int(sched.work_start_hour)
    end_h = int(sched.work_end_hour)
    in_work = (start_h <= hour < end_h) if start_h <= end_h else (hour >= start_h or hour < end_h)
    if not in_work:
        return False, is_golden, f"OUTSIDE_WORK_HOURS({hour:02d}h not in {start_h:02d}h-{end_h:02d}h)"

    brk_s = int(sched.break_start_hour)
    brk_e = int(sched.break_end_hour)
    if brk_s < brk_e and brk_s <= hour < brk_e:
        return False, is_golden, f"LUNCH_BREAK_WINDOW({brk_s:02d}h-{brk_e:02d}h)"

    return True, is_golden, "GOLDEN_HOUR_ACTIVE" if is_golden else "ACTIVE_WORK_HOURS"
