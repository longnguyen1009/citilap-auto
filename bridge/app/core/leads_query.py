"""Cursor-Paginated Lead Query Engine & Serializer for `/leads` and `/api/leads/items`."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.api.templating import POST_STATUS_LABELS, humanize_task_error
from app.catalog.adapter import CatalogAdapter
from app.core.engine import QUOTA_COUNTED_STATUSES
from app.core.models import (
    Account,
    ChannelType,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    HuntReply,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.supervisor import supervisor
from app.transport.playwright_facebook import extract_vn_phones


def _normalize_dt_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_vn_ts(dt: datetime | None) -> str:
    norm = _normalize_dt_utc(dt)
    if norm is None:
        return ""
    vn_dt = norm.astimezone(UTC) + timedelta(hours=7)
    return vn_dt.strftime("%d/%m %H:%M")


def _encode_cursor(post: DiscoveredPost) -> str:
    norm = _normalize_dt_utc(post.created_at) or utcnow()
    return f"{norm.isoformat().replace('+00:00', 'Z')}|{post.id}"


def _decode_cursor(cursor: str) -> tuple[datetime, str] | None:
    raw = (cursor or "").strip()
    if "|" not in raw:
        return None
    ts_part, id_part = raw.split("|", 1)
    if not ts_part or not id_part:
        return None
    try:
        dt = datetime.fromisoformat(ts_part.replace("Z", "+00:00"))
        return _normalize_dt_utc(dt) or utcnow(), id_part
    except ValueError:
        return None


def decorate_post_items(
    posts: list[DiscoveredPost],
    groups_by_id: dict[str, FacebookGroup],
    tasks_by_post_id: dict[str, list[Task]] | None = None,
    *,
    catalog_adapter: CatalogAdapter,
) -> list[dict[str, Any]]:
    from app.autosale.inbox_pro import extract_lead_structured_signals

    items_by_sku = catalog_adapter.get_snapshot().items_by_sku
    task_status_meta = {
        TaskStatus.PENDING.value: {"label": "Đang chờ gửi", "badge": "info"},
        TaskStatus.LEASED.value: {"label": "Đang xử lý...", "badge": "warn"},
        TaskStatus.SENDING.value: {"label": "Đang gửi comment...", "badge": "warn"},
        TaskStatus.SUCCEEDED.value: {"label": "Đã gửi thành công", "badge": "ok"},
        TaskStatus.UNCERTAIN.value: {"label": "Cần kiểm tra / Gửi lại", "badge": "danger"},
        TaskStatus.FAILED.value: {"label": "Gửi lỗi", "badge": "danger"},
        TaskStatus.CANCELLED_STALE.value: {"label": "Đã hủy — Bấm Gửi lại", "badge": "danger"},
        TaskStatus.BLOCKED_CATALOG_CHANGED.value: {"label": "Chặn do giá kho đổi", "badge": "danger"},
    }
    decorated: list[dict[str, Any]] = []
    for p in posts:
        grp = groups_by_id.get(p.group_id)
        phones = extract_vn_phones(f"{p.content_text or ''} {p.author_name or ''}")
        tasks = (tasks_by_post_id or {}).get(p.id, [])
        latest_task = tasks[0] if tasks else None
        t_meta = task_status_meta.get(latest_task.status) if latest_task else None
        task_error_human = (
            humanize_task_error(latest_task.error_message)
            if latest_task is not None and latest_task.error_message
            else ""
        )

        effective_status_meta = POST_STATUS_LABELS.get(p.status, {"label": p.status, "badge": "neutral"})
        is_retry = False
        if p.status == DiscoveredPostStatus.NEW.value and latest_task is not None:
            if latest_task.status == TaskStatus.SUCCEEDED.value:
                effective_status_meta = POST_STATUS_LABELS[DiscoveredPostStatus.COMMENTED.value]
            elif latest_task.status in (
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED_STALE.value,
                TaskStatus.BLOCKED_CATALOG_CHANGED.value,
            ):
                effective_status_meta = {"label": "Gửi chưa thành công", "badge": "danger"}
                is_retry = True

        uncertain = p.status == "UNCERTAIN" or bool(latest_task and latest_task.status == "UNCERTAIN")
        locked = (uncertain or bool(p.external_comment_id) or p.status == "COMMENTED" or p.intent == "SKIP:OWNER"
                  or bool(latest_task and latest_task.status in ("LEASED", "SENDING", "SUCCEEDED")))
        attempts = []
        for task in tasks:
            if task.status != "UNCERTAIN":
                continue
            try:
                payload = json.loads(task.payload_json or "{}")
            except ValueError:
                payload = {}
            text = payload.get("text") if isinstance(payload, dict) else None
            when = _format_vn_ts(task.sending_started_at)
            attempts.append({
                "task_id": task.id,
                "label": f"Lượt cần kiểm tra · {task.account_id}" + (f" · {when}" if when else ""),
                "text": text if isinstance(text, str) and text.strip() else "Không có nội dung lần gửi.",
            })
        if uncertain:
            effective_status_meta = {"label": "Cần đối soát", "badge": "danger"}
            is_retry = False
        can_approve = (
            not locked and p.status in (DiscoveredPostStatus.SHADOW_LOGGED.value, DiscoveredPostStatus.NEW.value)
            and bool(p.rendered_comment_text)
            and bool(p.fb_post_id)
            and (latest_task is None or latest_task.status != TaskStatus.PENDING.value)
        )
        can_skip = not locked and p.status != DiscoveredPostStatus.SKIPPED.value
        signals = extract_lead_structured_signals(
            p.content_text or "",
            stored_budget_vnd=p.customer_budget_vnd,
            recommended_skus_json=p.recommended_skus_json,
            items_by_sku=items_by_sku,
        )
        decorated.append(
            {
                "post": p,
                "group_name": grp.name if grp and grp.name else p.group_id,
                "phones": phones,
                "signals": signals,
                "attempt": attempts[0] if attempts else None, "attempts": attempts,
                "locked": locked, "uncertain": uncertain,
                "can_approve": can_approve,
                "is_retry": is_retry,
                "can_skip": can_skip,
                "task": latest_task,
                "task_meta": t_meta,
                "task_error_human": task_error_human,
                "effective_status_meta": effective_status_meta,
            }
        )
    return decorated


def serialize_decorated_lead(item: dict[str, Any]) -> dict[str, Any]:
    p: DiscoveredPost = item["post"]
    t: Task | None = item.get("task")
    dt_norm = _normalize_dt_utc(p.created_at)
    return {
        "id": p.id,
        "fb_post_id": p.fb_post_id,
        "group_id": p.group_id,
        "group_name": item["group_name"],
        "author_id": p.author_id,
        "author_name": p.author_name or p.author_id or "Khách Facebook",
        "content_text": p.content_text or "",
        "post_url": p.post_url or "",
        "status": p.status,
        "assigned_account_id": p.assigned_account_id or "acc_sale_1",
        "intent": p.intent or "",
        "lead_score": p.lead_score,
        "customer_budget_vnd": p.customer_budget_vnd,
        "rendered_comment_text": p.rendered_comment_text or "",
        "has_customer_reply": bool(p.has_customer_reply),
        "created_at_iso": dt_norm.isoformat() if dt_norm else "",
        "created_at_vn": _format_vn_ts(p.created_at),
        "phones": item["phones"],
        "signals": item["signals"],
        "effective_status_meta": item["effective_status_meta"],
        "task": (
            {
                "id": t.id,
                "status": t.status,
                "error_message": t.error_message or "",
            }
            if t is not None
            else None
        ),
        "task_meta": item["task_meta"],
        "task_error_human": item["task_error_human"],
        "attempt": item["attempt"], "attempts": item["attempts"],
        "locked": item["locked"], "uncertain": item["uncertain"], "overdue": item.get("overdue"),
        "can_approve": bool(item["can_approve"]),
        "is_retry": bool(item["is_retry"]),
        "can_skip": bool(item["can_skip"]),
    }


def _build_use_case_sql_filter(clean_uc: str) -> Any | None:
    from app.autosale.inbox_pro import _USE_CASE_RULES

    for label, kws in _USE_CASE_RULES:
        if label == clean_uc:
            return or_(*[DiscoveredPost.content_text.ilike(f"%{kw}%") for kw in kws])
    return None


def _build_phone_sql_filter() -> Any:
    return or_(
        DiscoveredPost.content_text.ilike("%03%"),
        DiscoveredPost.content_text.ilike("%05%"),
        DiscoveredPost.content_text.ilike("%07%"),
        DiscoveredPost.content_text.ilike("%08%"),
        DiscoveredPost.content_text.ilike("%09%"),
        DiscoveredPost.content_text.ilike("%+84%"),
        DiscoveredPost.author_name.ilike("%0%"),
    )


def _load_comment_tasks(db: Session, posts: list[DiscoveredPost]) -> dict[str, list[Task]]:
    if not posts:
        return {}
    keys = {f"comment:{p.fb_post_id}": p.id for p in posts if p.fb_post_id}
    rows = db.query(Task).filter(
        Task.type == TaskType.GROUP_COMMENT.value,
        or_(Task.discovered_post_id.in_([p.id for p in posts]), Task.idempotency_key.in_(list(keys))),
    ).order_by(
        (Task.status == "UNCERTAIN").desc(),
        Task.status.in_(("LEASED", "SENDING", "SUCCEEDED")).desc(),
        (Task.status == "PENDING").desc(), Task.created_at.desc(), Task.id.desc(),
    )
    result: dict[str, list[Task]] = {}
    for task in rows:
        for pid in {task.discovered_post_id, keys.get(task.idempotency_key)}:
            if pid:
                result.setdefault(pid, []).append(task)
    return result


def _needs_check():
    pending = select(Task).where(Task.type == "GROUP_COMMENT", Task.status == "UNCERTAIN")
    return or_(DiscoveredPost.status == "UNCERTAIN",
               DiscoveredPost.id.in_(pending.with_only_columns(Task.discovered_post_id)),
               ("comment:" + DiscoveredPost.fb_post_id).in_(pending.with_only_columns(Task.idempotency_key)))


def _overdue(now):
    return select(HuntReply.post_id, func.min(HuntReply.due_at).label("due")).join(
        DiscoveredPost, DiscoveredPost.id == HuntReply.post_id
    ).where(
        HuntReply.state.in_(("OPEN", "LATER")), HuntReply.due_at <= now,
        HuntReply.account_id == DiscoveredPost.assigned_account_id,
    ).group_by(HuntReply.post_id)


def compute_leads_summary_stats(
    db: Session,
    *,
    groups: list[FacebookGroup],
    personal_accounts: list[Account],
) -> dict[str, Any]:
    """Compute KPIs, status pill counts, group ROI stats, and Sale lanes via SQL aggregates (no full-table .all())."""
    now = utcnow()
    active_task_rows = (
        db.query(Task.account_id, Task.discovered_post_id)
        .filter(
            Task.type == TaskType.GROUP_COMMENT.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value]),
        )
        .all()
    )
    queued_post_ids: set[str] = set()
    pending_by_account: dict[str, int] = {}
    for acc_id, dp_id in active_task_rows:
        if dp_id:
            queued_post_ids.add(dp_id)
        if acc_id:
            pending_by_account[acc_id] = pending_by_account.get(acc_id, 0) + 1

    # SQL aggregate for group ROI stats
    group_stats: dict[str, dict[str, int]] = {}
    grp_rows = (
        db.query(
            DiscoveredPost.group_id,
            func.count(DiscoveredPost.id),
            func.sum(case((DiscoveredPost.intent == "BUY_LAPTOP", 1), else_=0)),
            func.sum(case((DiscoveredPost.status == DiscoveredPostStatus.COMMENTED.value, 1), else_=0)),
        )
        .group_by(DiscoveredPost.group_id)
        .all()
    )
    for gid, tot, buyers, cmted in grp_rows:
        group_stats[gid] = {
            "total": int(tot or 0),
            "buyers": int(buyers or 0),
            "commented": int(cmted or 0),
        }

    # SQL aggregate for overall KPI & status counts
    agg_row = db.query(
        func.count(DiscoveredPost.id),
        func.sum(case((DiscoveredPost.intent == "BUY_LAPTOP", 1), else_=0)),
        func.sum(case((DiscoveredPost.status == DiscoveredPostStatus.SHADOW_LOGGED.value, 1), else_=0)),
        func.sum(case((DiscoveredPost.status == DiscoveredPostStatus.COMMENTED.value, 1), else_=0)),
        func.sum(case((DiscoveredPost.status == DiscoveredPostStatus.SKIPPED.value, 1), else_=0)),
        func.sum(case((DiscoveredPost.has_customer_reply.is_(True), 1), else_=0)),
    ).one()

    total_posts_count = int(agg_row[0] or 0)
    buyer_leads_count = int(agg_row[1] or 0)
    shadow_logged_count = int(agg_row[2] or 0)
    commented_count = int(agg_row[3] or 0)
    skipped_count = int(agg_row[4] or 0)
    replied_count = int(agg_row[5] or 0)
    queued_tasks_count = sum(pending_by_account.values())
    reply_rate_pct = round((replied_count / commented_count) * 100) if commented_count > 0 else 0

    groups_by_account: dict[str, int] = {}
    for g in groups:
        if g.assigned_account_id and g.allow_comment:
            groups_by_account[g.assigned_account_id] = groups_by_account.get(g.assigned_account_id, 0) + 1

    # Mirror dispatch accounting, including unresolved sends and the UTC day boundary.
    hour = now - timedelta(hours=1)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sent = func.coalesce(Task.sending_started_at, Task.completed_at, Task.created_at)
    usage = {
        aid: (hourly, daily)
        for aid, hourly, daily in db.query(
            Task.account_id, func.count().filter(sent >= hour), func.count().filter(sent >= day)
        ).filter(
            Task.type == TaskType.GROUP_COMMENT.value,
            Task.status.in_(QUOTA_COUNTED_STATUSES),
            sent >= min(hour, day),
        ).group_by(Task.account_id)
    }
    sale_lanes: list[dict[str, Any]] = []
    active_browsers_count = 0
    for acc in personal_accounts:
        st = supervisor.get_account_session_state(acc.id)
        is_running = bool(st.get("browser_running"))
        if is_running:
            active_browsers_count += 1
        gap_rem = 0
        if acc.last_action_at is not None and acc.min_action_gap_seconds:
            last_dt = _normalize_dt_utc(acc.last_action_at)
            if last_dt is not None:
                elapsed = (now - last_dt).total_seconds()
                if elapsed < acc.min_action_gap_seconds:
                    gap_rem = max(0, int(acc.min_action_gap_seconds - elapsed))
        hourly, daily = usage.get(acc.id, (0, 0))
        sale_lanes.append(
            {
                "account": acc,
                "account_id": acc.id,
                "account_name": acc.name or acc.id,
                "group_mode": acc.group_mode,
                "stop_flag": bool(acc.stop_flag),
                "status": acc.status,
                "comments_last_hour": hourly,
                "max_comments_per_hour": acc.max_comments_per_hour,
                "comments_sent_today": daily,
                "max_comments_per_day": int(acc.max_comments_per_day or 0),
                "browser_running": is_running,
                "login_state": st.get("login_state", "NOT_LOGGED_IN"),
                "groups_count": groups_by_account.get(acc.id, 0),
                "pending_comments": pending_by_account.get(acc.id, 0),
                "gap_remaining_seconds": gap_rem,
            }
        )

    newest_post = (
        db.query(DiscoveredPost)
        .order_by(DiscoveredPost.created_at.desc(), DiscoveredPost.id.desc())
        .first()
    )

    return {
        "as_of": now,
        "queued_post_ids": queued_post_ids,
        "pending_by_account": pending_by_account,
        "group_stats": group_stats,
        "total_posts_count": total_posts_count,
        "buyer_leads_count": buyer_leads_count,
        "shadow_logged_count": shadow_logged_count,
        "commented_count": commented_count,
        "skipped_count": skipped_count,
        "replied_count": replied_count,
        "queued_tasks_count": queued_tasks_count,
        "reply_rate_pct": reply_rate_pct,
        "status_counts": {
            "ALL": total_posts_count,
            "UNCERTAIN": db.query(DiscoveredPost).filter(_needs_check()).count(),
            "OVERDUE": db.query(_overdue(now).subquery()).count(),
            "SHADOW_LOGGED": shadow_logged_count,
            "QUEUED": len(queued_post_ids),
            "COMMENTED": commented_count,
            "REPLIED": replied_count,
            "SKIPPED": skipped_count,
        },
        "sale_lanes": sale_lanes,
        "active_browsers_count": active_browsers_count,
        "active_groups_count": sum(1 for g in groups if g.allow_comment),
        "auto_comment_sales_count": sum(
            1
            for a in personal_accounts
            if not a.stop_flag and a.status == "ACTIVE" and a.group_mode == "AI_AUTO"
        ),
        "active_sales_count": sum(1 for a in personal_accounts if not a.stop_flag and a.status == "ACTIVE"),
        "newest_post_id": newest_post.id if newest_post else "",
    }


def query_leads_page_data(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    status: str = "ALL",
    q: str = "",
    group_id: str = "",
    account_id: str = "",
    min_score: int = 0,
    has_phone: int = 0,
    use_case: str = "",
    cursor: str = "",
    limit: int = 50,
    post_ids_csv: str = "",
) -> dict[str, Any]:
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    groups_by_id = {g.id: g for g in groups}
    personal_accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )
    summary = compute_leads_summary_stats(
        db, groups=groups, personal_accounts=personal_accounts
    )

    clean_post_ids = [pid.strip() for pid in post_ids_csv.split(",") if pid.strip()]
    queued_post_ids: set[str] = summary["queued_post_ids"]
    safe_limit = max(1, min(200, int(limit or 50)))
    clean_status = (status or "ALL").strip()
    search_q = (q or "").strip()
    clean_grp = (group_id or "").strip()
    clean_acc = (account_id or "").strip()
    clean_uc = (use_case or "").strip()
    want_phone = bool(int(has_phone or 0))

    base_q = db.query(DiscoveredPost)
    if clean_post_ids:
        base_q = base_q.filter(DiscoveredPost.id.in_(clean_post_ids[:100]))
        safe_limit = 100
    if clean_status == "UNCERTAIN":
        base_q = base_q.filter(_needs_check())
    elif clean_status == "OVERDUE":
        base_q = base_q.filter(DiscoveredPost.id.in_(_overdue(summary["as_of"]).with_only_columns(HuntReply.post_id)))
    elif clean_status == "REPLIED":
        base_q = base_q.filter(DiscoveredPost.has_customer_reply.is_(True))
    elif clean_status == "QUEUED":
        if queued_post_ids:
            base_q = base_q.filter(DiscoveredPost.id.in_(queued_post_ids))
        else:
            base_q = base_q.filter(DiscoveredPost.id == "__none__")
    elif clean_status in (
        DiscoveredPostStatus.SHADOW_LOGGED.value,
        DiscoveredPostStatus.COMMENTED.value,
        DiscoveredPostStatus.SKIPPED.value,
        DiscoveredPostStatus.NEW.value,
    ):
        base_q = base_q.filter(DiscoveredPost.status == clean_status)

    if clean_grp:
        base_q = base_q.filter(DiscoveredPost.group_id == clean_grp)
    if clean_acc:
        base_q = base_q.filter(DiscoveredPost.assigned_account_id == clean_acc)
    if int(min_score or 0) > 0:
        base_q = base_q.filter(DiscoveredPost.lead_score >= int(min_score))
    if search_q:
        like_pat = f"%{search_q}%"
        base_q = base_q.filter(
            (DiscoveredPost.content_text.ilike(like_pat))
            | (DiscoveredPost.author_name.ilike(like_pat))
            | (DiscoveredPost.rendered_comment_text.ilike(like_pat))
        )
    if want_phone:
        base_q = base_q.filter(_build_phone_sql_filter())
    if clean_uc:
        uc_filter = _build_use_case_sql_filter(clean_uc)
        if uc_filter is not None:
            base_q = base_q.filter(uc_filter)

    # Apply keyset cursor filter if supplied
    paged_q = base_q
    decoded_cursor = _decode_cursor(cursor)
    if decoded_cursor is not None:
        c_dt, c_id = decoded_cursor
        # SQLite may compare naive or aware datetimes depending on dialect; handle cleanly
        c_dt_naive = c_dt.replace(tzinfo=None)
        bind_dialect = getattr(getattr(db.get_bind(), "dialect", None), "name", "")
        cmp_dt = c_dt_naive if bind_dialect == "sqlite" else c_dt
        paged_q = paged_q.filter(
            or_(
                DiscoveredPost.created_at < cmp_dt,
                and_(DiscoveredPost.created_at == cmp_dt, DiscoveredPost.id < c_id),
            )
        )

    need_python_verify = want_phone or bool(clean_uc)
    if not need_python_verify:
        total_matched = int(base_q.count())
        rows = (
            paged_q.order_by(DiscoveredPost.created_at.desc(), DiscoveredPost.id.desc())
            .limit(safe_limit + 1)
            .all()
        )
        has_more = len(rows) > safe_limit
        page_posts = rows[:safe_limit]
        tasks_map = _load_comment_tasks(db, page_posts)
        decorated = decorate_post_items(
            page_posts, groups_by_id, tasks_by_post_id=tasks_map, catalog_adapter=catalog_adapter
        )
    else:
        # Accurate batch-scan across entire matching SQL result set so items beyond 120 are NEVER dropped!
        collected_decorated: list[dict[str, Any]] = []
        scan_q = paged_q.order_by(DiscoveredPost.created_at.desc(), DiscoveredPost.id.desc())
        batch_offset = 0
        batch_size = max(100, safe_limit * 2)
        exhausted = False
        while len(collected_decorated) < safe_limit + 1:
            batch_rows = scan_q.offset(batch_offset).limit(batch_size).all()
            if not batch_rows:
                exhausted = True
                break
            batch_offset += len(batch_rows)
            tasks_map = _load_comment_tasks(db, batch_rows)
            batch_dec = decorate_post_items(
                batch_rows, groups_by_id, tasks_by_post_id=tasks_map, catalog_adapter=catalog_adapter
            )
            for it in batch_dec:
                if want_phone and not it["phones"]:
                    continue
                if clean_uc and clean_uc not in (it["signals"].get("use_cases") or []):
                    continue
                collected_decorated.append(it)
                if len(collected_decorated) >= safe_limit + 1:
                    break
            if len(batch_rows) < batch_size:
                exhausted = True
                break
        has_more = len(collected_decorated) > safe_limit or (not exhausted and len(collected_decorated) > safe_limit)
        decorated = collected_decorated[:safe_limit]

        # Exact verified total count across pre-filtered rows
        if cursor:
            total_matched = int(base_q.count())
        else:
            all_pre = base_q.with_entities(DiscoveredPost.id, DiscoveredPost.content_text, DiscoveredPost.author_name).all()
            if want_phone and not clean_uc:
                total_matched = sum(1 for _id, ctxt, aname in all_pre if extract_vn_phones(f"{ctxt or ''} {aname or ''}"))
            else:
                from app.autosale.inbox_pro import extract_lead_structured_signals

                cnt = 0
                for _id, ctxt, aname in all_pre:
                    if want_phone and not extract_vn_phones(f"{ctxt or ''} {aname or ''}"):
                        continue
                    if clean_uc:
                        sig = extract_lead_structured_signals(ctxt or "")
                        if clean_uc not in (sig.get("use_cases") or []):
                            continue
                    cnt += 1
                total_matched = cnt

    if decorated and summary["status_counts"]["OVERDUE"]:
        due = dict(db.execute(_overdue(summary["as_of"]).where(
            HuntReply.post_id.in_([it["post"].id for it in decorated])
        )).all())
        for it in decorated:
            if it["post"].id in due:
                it["overdue"] = _format_vn_ts(due[it["post"].id])

    next_cursor = _encode_cursor(decorated[-1]["post"]) if (has_more and decorated) else ""

    return {
        **summary,
        "groups": groups,
        "groups_by_id": groups_by_id,
        "personal_accounts": personal_accounts,
        "decorated_leads": decorated,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "total_matched": total_matched,
    }
