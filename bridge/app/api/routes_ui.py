"""Web UI Routes: Login, Overview, Accounts & Playwright Login, Leads/Groups, Chatwoot Hub, Publish & System."""
from __future__ import annotations

import hmac
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.api.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    attach_csrf_cookie,
    ensure_csrf_token,
    is_browser_html_navigation,
    issue_session_cookie_value,
    require_admin_read,
    require_admin_secret,
    safe_redirect_path,
    verify_admin_auth,
    verify_admin_form_csrf,
)
from app.api.routes_ops import build_system_diagnostics, infer_catalog_brand
from app.api.state import catalog_adapter, seed_initial_demo_data
from app.api.templating import POST_STATUS_LABELS, humanize_task_error, render_html
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.kpi import compute_business_kpi_report, summarize_ai_token_usage
from app.core.models import (
    Account,
    AuditLog,
    ChannelType,
    ContentTemplate,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    HandoffState,
    PublishPlan,
    Task,
    TaskStatus,
)
from app.core.worker import worker_manager
from app.db import get_db
from app.supervisor import LOGIN_STATE_LOGGED_IN, supervisor
from app.transport.playwright_facebook import extract_vn_phones

router = APIRouter()

_DESKTOP_LAUNCH_TOKEN: str | None = None


def set_desktop_launch_token(token: str | None) -> None:
    """Register an in-process ephemeral token for seamless native Desktop App auto-login."""
    global _DESKTOP_LAUNCH_TOKEN
    _DESKTOP_LAUNCH_TOKEN = token


@router.get("/desktop-launch", response_model=None)
def desktop_launch_auto_login(request: Request, token: str = "") -> Response:
    """Fail-closed localhost-only bootstrap for the native Windows CitiLap Studio desktop window."""
    if not _DESKTOP_LAUNCH_TOKEN or not token:
        raise HTTPException(status_code=403, detail="Desktop launch token invalid")
    if not hmac.compare_digest(token, _DESKTOP_LAUNCH_TOKEN):
        raise HTTPException(status_code=403, detail="Desktop launch token invalid")
    secret = require_admin_secret()
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=issue_session_cookie_value(settings.admin_username, secret),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    attach_csrf_cookie(resp, ensure_csrf_token(request))
    return resp


def _authorize_html_or_redirect(request: Request) -> RedirectResponse | None:
    """
    Fail-closed auth for HTML pages:
    - Always returns 503 if `ADMIN_API_TOKEN` is unconfigured.
    - For real browser HTML requests lacking credentials, redirects cleanly to `/login?next=...`.
    - For API/non-HTML callers (e.g. `Accept: */*`), raises 401 preserving Basic Auth/Token contracts.
    """
    require_admin_secret()
    try:
        verify_admin_auth(request)
        return None
    except HTTPException as exc:
        if exc.status_code == 401 and is_browser_html_navigation(request):
            next_path = safe_redirect_path(request.url.path, fallback="/")
            return RedirectResponse(url=f"/login?next={quote(next_path, safe='/?=&')}", status_code=303)
        raise


def _decorate_post_items(
    posts: list[DiscoveredPost],
    groups_by_id: dict[str, FacebookGroup],
    tasks_by_post_id: dict[str, Task] | None = None,
) -> list[dict[str, Any]]:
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
        latest_task = (tasks_by_post_id or {}).get(p.id)
        t_meta = task_status_meta.get(latest_task.status) if latest_task else None
        task_error_human = (
            humanize_task_error(latest_task.error_message)
            if latest_task is not None and latest_task.error_message
            else ""
        )

        # Truthful effective post status: never claim "Đã duyệt — Đang chờ gửi" when the latest task already failed/cancelled/uncertain!
        effective_status_meta = POST_STATUS_LABELS.get(p.status, {"label": p.status, "badge": "neutral"})
        is_retry = False
        if p.status == DiscoveredPostStatus.NEW.value and latest_task is not None:
            if latest_task.status == TaskStatus.SUCCEEDED.value:
                effective_status_meta = POST_STATUS_LABELS[DiscoveredPostStatus.COMMENTED.value]
            elif latest_task.status == TaskStatus.UNCERTAIN.value:
                effective_status_meta = {"label": "Chưa xác nhận — Cần kiểm tra", "badge": "danger"}
                is_retry = True
            elif latest_task.status in (
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED_STALE.value,
                TaskStatus.BLOCKED_CATALOG_CHANGED.value,
            ):
                effective_status_meta = {"label": "Gửi chưa thành công", "badge": "danger"}
                is_retry = True

        can_approve = (
            p.status in (DiscoveredPostStatus.SHADOW_LOGGED.value, DiscoveredPostStatus.NEW.value)
            and bool(p.rendered_comment_text)
            and bool(p.fb_post_id)
            and not (
                latest_task is not None
                and latest_task.status in (TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value, TaskStatus.SUCCEEDED.value)
            )
        )
        can_skip = p.status not in (DiscoveredPostStatus.SKIPPED.value, DiscoveredPostStatus.COMMENTED.value)
        decorated.append(
            {
                "post": p,
                "group_name": grp.name if grp and grp.name else p.group_id,
                "phones": phones,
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


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/") -> HTMLResponse:
    require_admin_secret()
    return render_html(
        request,
        "login.html",
        {
            "default_username": settings.admin_username,
            "next_url": safe_redirect_path(next, fallback="/"),
            "error_message": None,
        },
        db=None,
        issue_csrf=False,
    )


@router.post("/login", response_model=None)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
) -> Response:
    secret = require_admin_secret()
    safe_next = safe_redirect_path(next, fallback="/")

    user_ok = hmac.compare_digest(username.strip(), settings.admin_username)
    pass_ok = hmac.compare_digest(password.strip(), secret)
    if not (user_ok and pass_ok):
        return render_html(
            request,
            "login.html",
            {
                "default_username": username.strip() or settings.admin_username,
                "next_url": safe_next,
                "error_message": "Tên đăng nhập hoặc mã ADMIN_API_TOKEN chưa đúng. Hãy kiểm tra lại file .env.",
            },
            db=None,
            issue_csrf=False,
        )

    resp = RedirectResponse(url=safe_next, status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=issue_session_cookie_value(settings.admin_username, secret),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    attach_csrf_cookie(resp, ensure_csrf_token(request))
    return resp


@router.post("/logout")
def logout_submit(
    request: Request,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
) -> RedirectResponse:
    verify_admin_form_csrf(request, csrf_token)
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/", response_model=None)
def overview_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    accounts = db.query(Account).order_by(Account.id).all()
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    groups_by_id = {g.id: g for g in groups}
    recent_posts_rows = db.query(DiscoveredPost).order_by(DiscoveredPost.created_at.desc()).limit(15).all()
    recent_post_ids = [p.id for p in recent_posts_rows]
    overview_tasks_by_post_id: dict[str, Task] = {}
    if recent_post_ids:
        for t in (
            db.query(Task)
            .filter(Task.discovered_post_id.in_(recent_post_ids))
            .order_by(Task.created_at.desc())
            .all()
        ):
            if t.discovered_post_id and t.discovered_post_id not in overview_tasks_by_post_id:
                overview_tasks_by_post_id[t.discovered_post_id] = t
    uncertain_tasks = (
        db.query(Task)
        .filter(Task.status.in_([TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value]))
        .order_by(Task.created_at.desc())
        .limit(15)
        .all()
    )

    sale_profiles = supervisor.list_sale_profiles_status(accounts)
    logged_in_sales_count = sum(1 for p in sale_profiles if p.get("login_state") == LOGIN_STATE_LOGGED_IN)
    running_browsers_count = sum(1 for p in sale_profiles if p.get("browser_running"))
    active_groups_count = sum(1 for g in groups if g.allow_comment or g.allow_post)

    # Real-time Sale KPI Leaderboard (per personal Sale account)
    all_posts_rows = db.query(DiscoveredPost).all()
    all_convs_rows = db.query(Conversation).all()
    groups_per_acc: dict[str, int] = {}
    for g in groups:
        if g.assigned_account_id:
            groups_per_acc[g.assigned_account_id] = groups_per_acc.get(g.assigned_account_id, 0) + 1

    sale_leaderboard: list[dict[str, Any]] = []
    for acc in accounts:
        if acc.channel_type != ChannelType.PERSONAL.value:
            continue
        acc_posts = [p for p in all_posts_rows if p.assigned_account_id == acc.id]
        buyer_cnt = sum(1 for p in acc_posts if p.intent == "BUY_LAPTOP")
        commented_cnt = sum(1 for p in acc_posts if p.status == DiscoveredPostStatus.COMMENTED.value)
        replied_cnt = sum(1 for p in acc_posts if p.has_customer_reply)
        acc_convs = [c for c in all_convs_rows if c.account_id == acc.id]
        won_cnt = sum(1 for c in acc_convs if c.lead_outcome == "WON")
        reply_rate = round((replied_cnt / commented_cnt) * 100) if commented_cnt > 0 else 0
        sale_leaderboard.append(
            {
                "account": acc,
                "groups_count": groups_per_acc.get(acc.id, 0),
                "buyer_leads": buyer_cnt,
                "commented_count": commented_cnt,
                "replied_count": replied_cnt,
                "reply_rate_pct": reply_rate,
                "conversations_count": len(acc_convs),
                "won_count": won_cnt,
            }
        )
    sale_leaderboard.sort(
        key=lambda row: (row["won_count"], row["replied_count"], row["commented_count"], row["buyer_leads"]),
        reverse=True,
    )

    sellable_items = catalog_adapter.get_sellable_items(limit=100)
    step_catalog_ok = len(sellable_items) > 0 and not catalog_adapter.is_stale()
    stop_all = is_stop_all_enabled(db)
    kpi = compute_business_kpi_report(db)

    completed_steps = sum(
        [
            1 if step_catalog_ok else 0,
            1 if logged_in_sales_count > 0 else 0,
            1 if active_groups_count > 0 else 0,
            1 if not stop_all else 0,
        ]
    )

    catalog_source_label = (
        "Google Sheets thật" if settings.catalog_source_mode == "google_sheets" else "File CSV mẫu"
    )
    ai_mode_labels = {
        "direct_9router": "9Router AI",
        "dify_workflow": "Dify Workflow",
        "heuristic_fallback": "Chế độ lọc nội bộ (Offline)",
    }

    queued_tasks_count = (
        db.query(Task)
        .filter(Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value]))
        .count()
    )

    return render_html(
        request,
        "overview.html",
        {
            "completed_steps": completed_steps,
            "step_catalog_ok": step_catalog_ok,
            "sellable_count": len(sellable_items),
            "catalog_source_label": catalog_source_label,
            "ai_mode_label": ai_mode_labels.get(settings.ai_provider_mode, settings.ai_provider_mode),
            "policy_version": catalog_adapter.policy_version,
            "logged_in_sales_count": logged_in_sales_count,
            "total_sales_count": len(sale_profiles),
            "running_browsers_count": running_browsers_count,
            "active_groups_count": active_groups_count,
            "queued_tasks_count": queued_tasks_count,
            "chatwoot_configured": bool(settings.chatwoot_api_access_token.strip()),
            "chatwoot_account_id": settings.chatwoot_account_id,
            "pending_posts_count": db.query(DiscoveredPost)
            .filter(DiscoveredPost.status == DiscoveredPostStatus.SHADOW_LOGGED.value)
            .count(),
            "total_posts_count": db.query(DiscoveredPost).count(),
            "uncertain_tasks": uncertain_tasks,
            "recent_posts": _decorate_post_items(
                recent_posts_rows, groups_by_id, tasks_by_post_id=overview_tasks_by_post_id
            ),
            "sale_leaderboard": sale_leaderboard,
            "kpi": kpi,
            "worker_status": worker_manager.status(),
        },
        db=db,
        active_nav="overview",
    )


@router.get("/accounts", response_model=None)
def accounts_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    accounts = db.query(Account).order_by(Account.id).all()
    profiles_by_id = {p["account_id"]: p for p in supervisor.list_sale_profiles_status(accounts)}
    groups_count_by_acc: dict[str, int] = {}
    for g in db.query(FacebookGroup).all():
        if g.assigned_account_id:
            groups_count_by_acc[g.assigned_account_id] = groups_count_by_acc.get(g.assigned_account_id, 0) + 1

    sale_cards = [
        {
            "account": acc,
            "profile": profiles_by_id[acc.id],
            "groups_count": groups_count_by_acc.get(acc.id, 0),
        }
        for acc in accounts
        if acc.channel_type == ChannelType.PERSONAL.value and acc.id in profiles_by_id
    ]
    fanpage_account = next((a for a in accounts if a.channel_type == ChannelType.FANPAGE.value), None)

    return render_html(
        request,
        "accounts.html",
        {
            "sale_cards": sale_cards,
            "fanpage_account": fanpage_account,
            "meta_page_configured": bool(settings.meta_page_id.strip() and settings.meta_page_access_token.strip()),
        },
        db=db,
        active_nav="accounts",
    )


@router.get("/leads", response_model=None)
def leads_page(
    request: Request,
    tab: str = "leads",
    status: str = "ALL",
    q: str = "",
    group_id: str = "",
    account_id: str = "",
    min_score: int = 0,
    has_phone: int = 0,
    db: Session = Depends(get_db),
) -> Response:
    from app.core.models import TaskType, utcnow

    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    active_tab = tab if tab in ("leads", "groups", "pipeline") else "leads"
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    groups_by_id = {g.id: g for g in groups}
    personal_accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )

    # Latest GROUP_COMMENT task per discovered_post_id
    recent_cmt_tasks = (
        db.query(Task)
        .filter(Task.type == TaskType.GROUP_COMMENT.value, Task.discovered_post_id.isnot(None))
        .order_by(Task.created_at.desc())
        .limit(400)
        .all()
    )
    tasks_by_post_id: dict[str, Task] = {}
    queued_post_ids: set[str] = set()
    pending_by_account: dict[str, int] = {}
    for t in recent_cmt_tasks:
        if t.discovered_post_id and t.discovered_post_id not in tasks_by_post_id:
            tasks_by_post_id[t.discovered_post_id] = t
        if t.status in (TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value):
            if t.discovered_post_id:
                queued_post_ids.add(t.discovered_post_id)
            pending_by_account[t.account_id] = pending_by_account.get(t.account_id, 0) + 1

    query = db.query(DiscoveredPost)
    if status == "REPLIED":
        query = query.filter(DiscoveredPost.has_customer_reply.is_(True))
    elif status == "QUEUED":
        if queued_post_ids:
            query = query.filter(DiscoveredPost.id.in_(queued_post_ids))
        else:
            query = query.filter(DiscoveredPost.id == "__none__")
    elif status in (
        DiscoveredPostStatus.SHADOW_LOGGED.value,
        DiscoveredPostStatus.COMMENTED.value,
        DiscoveredPostStatus.SKIPPED.value,
        DiscoveredPostStatus.NEW.value,
    ):
        query = query.filter(DiscoveredPost.status == status)

    if group_id.strip():
        query = query.filter(DiscoveredPost.group_id == group_id.strip())
    if account_id.strip():
        query = query.filter(DiscoveredPost.assigned_account_id == account_id.strip())
    if min_score > 0:
        query = query.filter(DiscoveredPost.lead_score >= int(min_score))

    search_q = q.strip()
    if search_q:
        like_pat = f"%{search_q}%"
        query = query.filter(
            (DiscoveredPost.content_text.ilike(like_pat))
            | (DiscoveredPost.author_name.ilike(like_pat))
            | (DiscoveredPost.rendered_comment_text.ilike(like_pat))
        )

    posts = query.order_by(DiscoveredPost.created_at.desc()).limit(100 if has_phone else 60).all()
    newest_post = db.query(DiscoveredPost).order_by(DiscoveredPost.created_at.desc()).first()
    decorated_leads = _decorate_post_items(posts, groups_by_id, tasks_by_post_id=tasks_by_post_id)
    if has_phone:
        decorated_leads = [it for it in decorated_leads if it["phones"]]

    # Group ROI stats (posts scanned, buyer leads, commented per group)
    group_stats: dict[str, dict[str, int]] = {}
    for p_row in db.query(DiscoveredPost).all():
        gs = group_stats.setdefault(p_row.group_id, {"total": 0, "buyers": 0, "commented": 0})
        gs["total"] += 1
        if p_row.intent == "BUY_LAPTOP":
            gs["buyers"] += 1
        if p_row.status == DiscoveredPostStatus.COMMENTED.value:
            gs["commented"] += 1

    # Mini KPI stats
    total_posts_count = db.query(DiscoveredPost).count()
    buyer_leads_count = db.query(DiscoveredPost).filter(DiscoveredPost.intent == "BUY_LAPTOP").count()
    commented_count = (
        db.query(DiscoveredPost).filter(DiscoveredPost.status == DiscoveredPostStatus.COMMENTED.value).count()
    )
    replied_count = db.query(DiscoveredPost).filter(DiscoveredPost.has_customer_reply.is_(True)).count()
    queued_tasks_count = sum(pending_by_account.values())
    reply_rate_pct = round((replied_count / commented_count) * 100) if commented_count > 0 else 0

    # Multi-Sale lanes summary (for managing 1..N Sale accounts running AI_AUTO simultaneously)
    groups_by_account: dict[str, int] = {}
    for g in groups:
        if g.assigned_account_id and g.allow_comment:
            groups_by_account[g.assigned_account_id] = groups_by_account.get(g.assigned_account_id, 0) + 1

    now_dt = utcnow()
    sale_lanes: list[dict[str, Any]] = []
    active_browsers_count = 0
    for acc in personal_accounts:
        st = supervisor.get_account_session_state(acc.id)
        is_running = bool(st.get("browser_running"))
        if is_running:
            active_browsers_count += 1
        gap_rem = 0
        if acc.last_action_at is not None and acc.min_action_gap_seconds:
            last_dt = acc.last_action_at
            if last_dt.tzinfo is None:
                from datetime import timezone

                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (now_dt - last_dt).total_seconds()
            if elapsed < acc.min_action_gap_seconds:
                gap_rem = max(0, int(acc.min_action_gap_seconds - elapsed))
        sale_lanes.append(
            {
                "account": acc,
                "browser_running": is_running,
                "login_state": st.get("login_state", "NOT_LOGGED_IN"),
                "groups_count": groups_by_account.get(acc.id, 0),
                "pending_comments": pending_by_account.get(acc.id, 0),
                "gap_remaining_seconds": gap_rem,
            }
        )

    active_groups_count = sum(1 for g in groups if g.allow_comment)
    auto_comment_sales_count = sum(
        1
        for a in personal_accounts
        if not a.stop_flag and a.status == "ACTIVE" and a.group_mode == "AI_AUTO"
    )
    active_sales_count = sum(
        1 for a in personal_accounts if not a.stop_flag and a.status == "ACTIVE"
    )

    from app.autosale.pipeline import list_pipeline_board

    pipeline_board = list_pipeline_board(db, account_id=account_id.strip() or None)

    return render_html(
        request,
        "leads.html",
        {
            "active_tab": active_tab,
            "pipeline_board": pipeline_board,
            "sellable_items": catalog_adapter.get_sellable_items(limit=100),
            "status_filter": status,
            "search_query": search_q,
            "group_filter": group_id.strip(),
            "account_filter": account_id.strip(),
            "min_score_filter": int(min_score),
            "has_phone_filter": int(has_phone),
            "groups": groups,
            "group_stats": group_stats,
            "personal_accounts": personal_accounts,
            "sale_lanes": sale_lanes,
            "total_posts_count": total_posts_count,
            "buyer_leads_count": buyer_leads_count,
            "commented_count": commented_count,
            "replied_count": replied_count,
            "queued_tasks_count": queued_tasks_count,
            "reply_rate_pct": reply_rate_pct,
            "newest_post_id": newest_post.id if newest_post else "",
            "active_browsers_count": active_browsers_count,
            "active_groups_count": active_groups_count,
            "auto_comment_sales_count": auto_comment_sales_count,
            "active_sales_count": active_sales_count,
            "worker_status": worker_manager.status(),
            "lead_items": decorated_leads,
        },
        db=db,
        active_nav="leads",
    )


@router.get("/settings", response_model=None)
def settings_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    """Unified App Settings, APIs & Keys Center."""
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    snap = catalog_adapter.get_snapshot()
    return render_html(
        request,
        "settings.html",
        {
            "cfg": settings,
            "catalog_version": snap.snapshot_version,
            "catalog_stale": catalog_adapter.is_stale(),
            "sellable_count": len(catalog_adapter.get_sellable_items(limit=200)),
            "has_ninerouter_key": bool(settings.ninerouter_api_key.strip()),
            "has_chatwoot_token": bool(settings.chatwoot_api_access_token.strip()),
            "has_chatwoot_webhook_secret": bool(settings.chatwoot_webhook_secret.strip()),
            "has_meta_token": bool(settings.meta_page_access_token.strip()),
            "has_telegram_token": bool(settings.telegram_bot_token.strip()),
        },
        db=db,
        active_nav="settings",
    )


@router.get("/inbox", response_model=None)
def inbox_chatwoot_hub_page(
    request: Request,
    channel: str | None = None,
    q: str = "",
    handoff: str = "",
    outcome: str = "",
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    accounts = db.query(Account).order_by(Account.id).all()
    accounts_map = {a.id: (a.name or a.id) for a in accounts}
    omnichannel_accounts = [
        a
        for a in accounts
        if a.channel_type
        in (
            ChannelType.ZALO.value,
            ChannelType.TIKTOK.value,
            ChannelType.WEBSITE.value,
        )
    ]

    valid_channels = (
        ChannelType.PERSONAL.value,
        ChannelType.FANPAGE.value,
        ChannelType.ZALO.value,
        ChannelType.TIKTOK.value,
        ChannelType.WEBSITE.value,
    )
    query = db.query(Conversation)
    if channel in valid_channels:
        query = query.filter(Conversation.channel_type == channel)
    if handoff.strip() in {h.value for h in HandoffState}:
        query = query.filter(Conversation.handoff_state == handoff.strip())
    if outcome.strip() in ("QUALIFIED", "WON", "LOST"):
        query = query.filter(Conversation.lead_outcome == outcome.strip())
    search_q = q.strip()
    if search_q:
        like_pat = f"%{search_q}%"
        query = query.filter(
            (Conversation.customer_name.ilike(like_pat))
            | (Conversation.external_thread_id.ilike(like_pat))
            | (Conversation.order_code.ilike(like_pat))
            | (Conversation.source_tag.ilike(like_pat))
        )
    conversations = query.order_by(Conversation.created_at.desc()).limit(60).all()
    waiting_human_count = sum(1 for c in conversations if c.handoff_state == HandoffState.WAITING_HUMAN.value)

    from app.autosale.response_sla import get_sla_map_for_conversations

    sla_map = get_sla_map_for_conversations(db, [c.id for c in conversations])
    sla_breached_count = sum(1 for v in sla_map.values() if v["status"] == "BREACHED")
    sla_breaching_count = sum(1 for v in sla_map.values() if v["status"] == "BREACHING")

    webhook_url_hint = (
        f"{str(request.base_url).rstrip('/')}/api/webhooks/chatwoot?webhook_token=<CHATWOOT_WEBHOOK_SECRET>"
        if settings.chatwoot_webhook_auth_mode == "v3_14_shared_token"
        else f"{str(request.base_url).rstrip('/')}/api/webhooks/chatwoot"
    )

    sellable_items = catalog_adapter.get_sellable_items(limit=100)
    catalog_stale = catalog_adapter.is_stale()
    catalog_error = catalog_adapter.last_refresh_error

    return render_html(
        request,
        "inbox.html",
        {
            "conversations": conversations,
            "sla_map": sla_map,
            "sla_breached_count": sla_breached_count,
            "sla_breaching_count": sla_breaching_count,
            "accounts_map": accounts_map,
            "channel_filter": channel,
            "search_query": search_q,
            "handoff_filter": handoff.strip(),
            "outcome_filter": outcome.strip(),
            "waiting_human_count": waiting_human_count,
            "chatwoot_api_configured": bool(settings.chatwoot_api_access_token.strip()),
            "chatwoot_account_id": settings.chatwoot_account_id,
            "chatwoot_webhook_auth_mode": settings.chatwoot_webhook_auth_mode,
            "webhook_url_hint": webhook_url_hint,
            "omnichannel_accounts": omnichannel_accounts,
            "sellable_items": sellable_items,
            "catalog_stale": catalog_stale,
            "catalog_error": catalog_error,
        },
        db=db,
        active_nav="inbox",
    )


@router.get("/chat", response_model=None)
def legacy_chat_redirect(request: Request) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir
    return RedirectResponse(url="/inbox", status_code=303)


@router.get("/publish", response_model=None)
def publish_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    import json

    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    accounts = db.query(Account).order_by(Account.id).all()
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    groups_by_id = {g.id: g for g in groups}
    sellable_items = catalog_adapter.get_sellable_items(limit=500)
    publish_plans = db.query(PublishPlan).order_by(PublishPlan.created_at.desc()).limit(40).all()
    templates = db.query(ContentTemplate).order_by(ContentTemplate.persona_id, ContentTemplate.id).all()

    # Build lightweight brand list & JSON catalog payload for search-first product picker (never dump all cards into DOM)
    catalog_brands_set: set[str] = set()
    catalog_items_payload: list[dict[str, Any]] = []
    for it in sellable_items:
        brand = infer_catalog_brand(it.model_name, it.sku)
        catalog_brands_set.add(brand)
        catalog_items_payload.append(
            {
                "sku": it.sku,
                "model_name": it.model_name,
                "brand": brand,
                "specs_summary": it.specs_summary,
                "price_vnd": int(it.price_vnd or 0),
                "battery_test": it.battery_test or "",
            }
        )

    # Attach latest task status + humanized error to each publish plan
    plan_ids = [pp.id for pp in publish_plans]
    plan_tasks_by_id: dict[str, dict[str, Any]] = {}
    if plan_ids:
        pub_tasks = (
            db.query(Task)
            .filter(Task.publish_plan_id.in_(plan_ids))
            .order_by(Task.created_at.desc())
            .all()
        )
        task_meta_map = {
            TaskStatus.PENDING.value: {"label": "Đang chờ đăng", "badge": "info"},
            TaskStatus.LEASED.value: {"label": "Đang mở Group...", "badge": "warn"},
            TaskStatus.SENDING.value: {"label": "Đang đăng bài...", "badge": "warn"},
            TaskStatus.SUCCEEDED.value: {"label": "Đã đăng lên Facebook", "badge": "ok"},
            TaskStatus.UNCERTAIN.value: {"label": "Cần kiểm tra trên Group", "badge": "danger"},
            TaskStatus.FAILED.value: {"label": "Đăng lỗi", "badge": "danger"},
            TaskStatus.CANCELLED_STALE.value: {"label": "Đã hủy", "badge": "danger"},
            TaskStatus.BLOCKED_CATALOG_CHANGED.value: {"label": "Chặn do kho đổi", "badge": "danger"},
        }
        for t in pub_tasks:
            if t.publish_plan_id and t.publish_plan_id not in plan_tasks_by_id:
                plan_tasks_by_id[t.publish_plan_id] = {
                    "task": t,
                    "meta": task_meta_map.get(t.status, {"label": t.status, "badge": "neutral"}),
                    "error_human": humanize_task_error(t.error_message) if t.error_message else "",
                    "can_retry": t.status
                    in (
                        TaskStatus.FAILED.value,
                        TaskStatus.UNCERTAIN.value,
                        TaskStatus.CANCELLED_STALE.value,
                        TaskStatus.BLOCKED_CATALOG_CHANGED.value,
                    ),
                }

    # Live Sale browser & mode readiness map for publish guidance
    account_readiness: dict[str, dict[str, Any]] = {}
    for acc in accounts:
        st = supervisor.get_account_session_state(acc.id) if acc.channel_type == ChannelType.PERSONAL.value else {}
        account_readiness[acc.id] = {
            "channel_type": acc.channel_type,
            "name": acc.name or acc.id,
            "group_mode": acc.group_mode,
            "stop_flag": bool(acc.stop_flag),
            "status": acc.status,
            "browser_running": bool(st.get("browser_running")),
            "login_state": st.get("login_state", "NOT_LOGGED_IN"),
        }

    pending_publish_tasks = (
        db.query(Task)
        .filter(
            Task.publish_plan_id.isnot(None),
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value]),
        )
        .count()
    )

    return render_html(
        request,
        "publish.html",
        {
            "accounts": accounts,
            "groups": groups,
            "groups_by_id": groups_by_id,
            "sellable_items": sellable_items,
            "total_sellable_count": len(sellable_items),
            "catalog_brands": sorted(catalog_brands_set),
            "catalog_items_json": json.dumps(catalog_items_payload, ensure_ascii=False).replace("<", "\\u003c"),
            "sample_item": sellable_items[0] if sellable_items else None,
            "publish_plans": publish_plans,
            "plan_tasks_by_id": plan_tasks_by_id,
            "pending_publish_tasks": pending_publish_tasks,
            "account_readiness_json": json.dumps(account_readiness, ensure_ascii=False).replace("<", "\\u003c"),
            "templates": templates,
        },
        db=db,
        active_nav="publish",
    )


@router.get("/system", response_model=None)
def system_page(
    request: Request,
    task_status: str = "ALL",
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    snap = catalog_adapter.get_snapshot()
    task_q = db.query(Task)
    clean_ts = task_status.strip().upper()
    if clean_ts == "UNCERTAIN":
        task_q = task_q.filter(Task.status.in_([TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value]))
    elif clean_ts in {s.value for s in TaskStatus}:
        task_q = task_q.filter(Task.status == clean_ts)
    tasks = task_q.order_by(Task.created_at.desc()).limit(50).all()
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    personal_accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )
    all_audit_logs = db.query(AuditLog).order_by(AuditLog.created_at.desc()).all()
    ai_usage = summarize_ai_token_usage(all_audit_logs)

    return render_html(
        request,
        "system.html",
        {
            "catalog_source_mode": settings.catalog_source_mode,
            "catalog_version": snap.snapshot_version,
            "catalog_stale": catalog_adapter.is_stale(),
            "ai_provider_mode": settings.ai_provider_mode,
            "policy_version": catalog_adapter.policy_version,
            "ai_usage": ai_usage,
            "tasks": tasks,
            "task_status_filter": clean_ts,
            "recent_audit_logs": all_audit_logs[:30],
            "groups": groups,
            "personal_accounts": personal_accounts,
            "diagnostics": build_system_diagnostics(db),
        },
        db=db,
        active_nav="system",
    )


@router.get("/extension", response_class=HTMLResponse)
def legacy_extension_console_compat(
    request: Request,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """
    Backwards-compatible route retained for existing integration tests.
    The primary UI now uses Playwright-first management at `/accounts` and Chatwoot at `/inbox`.
    """
    csrf_token = ensure_csrf_token(request)
    html_body = """<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="color-scheme" content="light dark">
  <title>RevidAPI × CitiLap Social — Chế độ tương thích</title>
  <link rel="stylesheet" href="/static/app.css">
</head>
<body style="padding: 32px; max-width: 720px; margin: 0 auto;">
  <div class="card">
    <h1 class="page-title">RevidAPI × CitiLap Social (Tương thích cũ)</h1>
    <p class="card-desc" style="margin: 10px 0 18px;">
      CitiLap Auto đã chuyển sang quản lý 5 trình duyệt Chrome trực tiếp bằng <strong>Playwright</strong> và gom hội thoại tập trung trên <strong>Chatwoot</strong> để đơn giản hóa thao tác.
    </p>
    <div class="inline-row">
      <a href="/accounts" class="btn btn-primary">Mở trang Tài khoản &amp; Trình duyệt Playwright →</a>
      <a href="/leads" class="btn">Mở trang Săn khách Group</a>
      <a href="/inbox" class="btn">Mở Hộp chat Chatwoot</a>
    </div>
  </div>
</body>
</html>"""
    resp = HTMLResponse(content=html_body)
    attach_csrf_cookie(resp, csrf_token)
    return resp
