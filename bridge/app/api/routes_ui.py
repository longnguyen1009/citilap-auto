"""Web UI Routes: Login, Overview, Accounts & Playwright Login, Leads/Groups, Chatwoot Hub, Publish & System."""
from __future__ import annotations

import hmac
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.api.auth import (
    SALE_SESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    attach_csrf_cookie,
    ensure_csrf_token,
    is_browser_html_navigation,
    issue_sale_session_cookie_value,
    issue_session_cookie_value,
    parse_sale_session_cookie,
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
from app.core.desk_reads import staff_states
from app.core.desk_collab import (
    DeskPrincipal,
    DeskSession,
    DeskUser,
    DeskUserPolicy,
    authenticate_desk_principal,
    build_principal_from_user,
    compute_team_kpi_report,
    ensure_principal_permission,
    hash_desk_token,
    is_phone_like_query,
    list_assignable_desk_users,
    load_assignments_and_presence_map,
    mask_phone_numbers,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import QuotaUsage, is_stop_all_enabled, quota_by_account
from app.core.kpi import compute_business_kpi_report, system_token_usage
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    ContentTemplate,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    HandoffState,
    PublishPlan,
    Task,
    TaskStatus,
)
from app.core.startup_sync import sync_coordinator
from app.core.worker import worker_manager
from app.db import SessionLocal, get_db
from app.supervisor import LOGIN_STATE_LOGGED_IN, supervisor
from app.transport.playwright_facebook import extract_vn_phones

router = APIRouter()

_DESKTOP_LAUNCH_TOKEN: str | None = None


def set_desktop_launch_token(token: str | None) -> None:
    """Register an in-process ephemeral token for seamless native Desktop App auto-login."""
    global _DESKTOP_LAUNCH_TOKEN
    _DESKTOP_LAUNCH_TOKEN = token


@router.get("/desktop-launch", response_model=None)
async def desktop_launch_auto_login(request: Request, token: str = "") -> Response:
    """Fail-closed localhost-only bootstrap for the native Windows CitiLap Studio desktop window."""
    global _DESKTOP_LAUNCH_TOKEN
    if (not request.client or request.client.host != "127.0.0.1" or not _DESKTOP_LAUNCH_TOKEN
            or not token.isascii() or not hmac.compare_digest(token, _DESKTOP_LAUNCH_TOKEN)):
        raise HTTPException(status_code=403, detail="Desktop launch token invalid")
    secret = require_admin_secret()
    # No await between comparison and consumption on the desktop server's single event loop.
    _DESKTOP_LAUNCH_TOKEN = None
    resp = RedirectResponse(url="/", status_code=303,
                            headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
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


def _authorize_html_or_redirect(request: Request, db: Session | None = None) -> RedirectResponse | None:
    """
    Fail-closed auth for Admin-only HTML pages:
    - Always returns 503 if `ADMIN_API_TOKEN` is unconfigured.
    - If a valid Desk Sale session cookie is present on browser navigation, redirect safely to `/inbox`.
    - For real browser HTML requests lacking credentials, redirects cleanly to `/login?next=...`.
    - For API/non-HTML callers (e.g. `Accept: */*`), raises 401 preserving Basic Auth/Token contracts.
    """
    secret = require_admin_secret()
    try:
        verify_admin_auth(request)
        return None
    except HTTPException as exc:
        if exc.status_code == 401 and is_browser_html_navigation(request):
            sale_sid = parse_sale_session_cookie(request.cookies.get(SALE_SESSION_COOKIE_NAME), secret)
            if sale_sid:
                def _check_sale_active(sess_db: Session) -> bool:
                    ensure_desk_sync_tables(sess_db)
                    row = (
                        sess_db.query(DeskSession.id)
                        .join(DeskUser, DeskUser.id == DeskSession.user_id)
                        .filter(
                            DeskSession.id == sale_sid,
                            DeskSession.revoked_at.is_(None),
                            DeskUser.is_active.is_(True),
                        )
                        .first()
                    )
                    return row is not None

                is_active_sale = False
                if db is not None:
                    is_active_sale = _check_sale_active(db)
                else:
                    with SessionLocal() as tmp_db:
                        is_active_sale = _check_sale_active(tmp_db)
                if is_active_sale:
                    msg = quote("Tài khoản Sale chỉ truy cập Hộp chat", safe="")
                    return RedirectResponse(url=f"/inbox?msg={msg}&kind=warn", status_code=303)
            next_path = safe_redirect_path(request.url.path, fallback="/")
            return RedirectResponse(url=f"/login?next={quote(next_path, safe='/?=&')}", status_code=303)
        raise


def _authorize_inbox_html_or_redirect(
    request: Request,
    db: Session,
) -> tuple[DeskPrincipal | None, RedirectResponse | None]:
    """Authenticate Master Admin or Desk Sale session for `/inbox` HTML."""
    require_admin_secret()
    try:
        principal = authenticate_desk_principal(request, db, is_mutation=False)
    except HTTPException as exc:
        if exc.status_code == 401 and is_browser_html_navigation(request):
            return None, RedirectResponse(url="/login?next=/inbox", status_code=303)
        raise
    ensure_principal_permission(principal, "view")
    return principal, None


def _decorate_post_items(
    posts: list[DiscoveredPost],
    groups_by_id: dict[str, FacebookGroup],
    tasks_by_post_id: dict[str, Task] | None = None,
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
    db: Session = Depends(get_db),
) -> Response:
    secret = require_admin_secret()
    safe_next = safe_redirect_path(next, fallback="/")
    clean_user = username.strip()
    clean_pass = password.strip()

    user_ok = hmac.compare_digest(clean_user, settings.admin_username)
    pass_ok = hmac.compare_digest(clean_pass, secret)
    if user_ok and pass_ok:
        resp = RedirectResponse(url=safe_next, status_code=303)
        resp.delete_cookie(key=SALE_SESSION_COOKIE_NAME, path="/")
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=issue_session_cookie_value(settings.admin_username, secret),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
            secure=(request.url.scheme == "https"),
        )
        attach_csrf_cookie(resp, ensure_csrf_token(request))
        return resp

    # Branch 2: Desk Sale login using DeskUser.username + DeskSession raw token (ctk_...)
    if clean_user and clean_pass:
        ensure_desk_sync_tables(db)
        tok_hash = hash_desk_token(clean_pass)
        row = (
            db.query(DeskSession, DeskUser)
            .join(DeskUser, DeskUser.id == DeskSession.user_id)
            .filter(
                DeskUser.username == clean_user.lower(),
                DeskSession.token_sha256 == tok_hash,
                DeskSession.revoked_at.is_(None),
                DeskUser.is_active.is_(True),
            )
            .first()
        )
        if row is not None:
            sess_row, user_row = row
            policy_row = db.get(DeskUserPolicy, user_row.id, populate_existing=True)
            principal = build_principal_from_user(
                user_row,
                policy_row,
                auth_kind="desk_sale_cookie",
                session_id=sess_row.id,
            )
            if not principal.has_permission("view"):
                return render_html(
                    request,
                    "login.html",
                    {
                        "default_username": clean_user,
                        "next_url": safe_next,
                        "error_message": "Tài khoản Sale chưa được cấp quyền xem Hộp chat.",
                    },
                    db=None,
                    issue_csrf=False,
                )
            inbox_dest = safe_next if safe_next.startswith("/inbox") else "/inbox"
            resp = RedirectResponse(url=inbox_dest, status_code=303)
            resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
            resp.set_cookie(
                key=SALE_SESSION_COOKIE_NAME,
                value=issue_sale_session_cookie_value(sess_row.id, secret),
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                samesite="lax",
                path="/",
                secure=(request.url.scheme == "https"),
            )
            attach_csrf_cookie(resp, ensure_csrf_token(request))
            return resp

    return render_html(
        request,
        "login.html",
        {
            "default_username": clean_user or settings.admin_username,
            "next_url": safe_next,
            "error_message": "Tên đăng nhập hoặc mật khẩu/token chưa đúng. Vui lòng kiểm tra lại.",
        },
        db=None,
        issue_csrf=False,
    )


@router.post("/logout")
def logout_submit(
    request: Request,
    csrf_token: str | None = Form(None),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    authenticate_desk_principal(request, db, is_mutation=False)
    verify_admin_form_csrf(request, csrf_token)
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    resp.delete_cookie(key=SALE_SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/", response_model=None)
def overview_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request, db=db)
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

    # Real-time Sale KPI Leaderboard via SQL GROUP BY aggregation (zero full-table scan)
    post_agg_rows = (
        db.query(
            DiscoveredPost.assigned_account_id,
            func.sum(case((DiscoveredPost.intent == "BUY_LAPTOP", 1), else_=0)),
            func.sum(case((DiscoveredPost.status == DiscoveredPostStatus.COMMENTED.value, 1), else_=0)),
            func.sum(case((DiscoveredPost.has_customer_reply.is_(True), 1), else_=0)),
        )
        .filter(DiscoveredPost.assigned_account_id.isnot(None))
        .group_by(DiscoveredPost.assigned_account_id)
        .all()
    )
    post_stats_by_acc: dict[str, tuple[int, int, int]] = {
        str(acc_id): (int(b or 0), int(c or 0), int(r or 0))
        for acc_id, b, c, r in post_agg_rows
        if acc_id
    }

    conv_agg_rows = (
        db.query(
            Conversation.account_id,
            func.count(Conversation.id),
            func.sum(case((Conversation.lead_outcome == "WON", 1), else_=0)),
        )
        .group_by(Conversation.account_id)
        .all()
    )
    conv_stats_by_acc: dict[str, tuple[int, int]] = {
        str(acc_id): (int(cnt or 0), int(won or 0))
        for acc_id, cnt, won in conv_agg_rows
        if acc_id
    }

    groups_per_acc: dict[str, int] = {}
    for g in groups:
        if g.assigned_account_id:
            groups_per_acc[g.assigned_account_id] = groups_per_acc.get(g.assigned_account_id, 0) + 1

    usage = quota_by_account(db)
    sale_leaderboard: list[dict[str, Any]] = []
    for acc in accounts:
        if acc.channel_type != ChannelType.PERSONAL.value:
            continue
        buyer_cnt, commented_cnt, replied_cnt = post_stats_by_acc.get(acc.id, (0, 0, 0))
        convs_cnt, won_cnt = conv_stats_by_acc.get(acc.id, (0, 0))
        reply_rate = round((replied_cnt / commented_cnt) * 100) if commented_cnt > 0 else 0
        sale_leaderboard.append(
            {
                "account": acc,
                "quota": usage.get(acc.id, QuotaUsage()),
                "groups_count": groups_per_acc.get(acc.id, 0),
                "buyer_leads": buyer_cnt,
                "commented_count": commented_cnt,
                "replied_count": replied_cnt,
                "reply_rate_pct": reply_rate,
                "conversations_count": convs_cnt,
                "won_count": won_cnt,
            }
        )
    sale_leaderboard.sort(
        key=lambda row: (row["won_count"], row["replied_count"], row["commented_count"], row["buyer_leads"]),
        reverse=True,
    )

    waiting_human_count = int(
        db.query(func.count(Conversation.id))
        .filter(Conversation.handoff_state == HandoffState.WAITING_HUMAN.value)
        .scalar()
        or 0
    )
    waiting_human_convs = (
        db.query(Conversation)
        .filter(Conversation.handoff_state == HandoffState.WAITING_HUMAN.value)
        .order_by(Conversation.created_at.desc())
        .limit(6)
        .all()
    )
    enabled_connections_count = int(
        db.query(func.count(ExternalConnection.id))
        .filter(ExternalConnection.enabled.is_(True))
        .scalar()
        or 0
    )
    proposed_ai_decisions_count = int(
        db.query(func.count(AIAgentDecision.id))
        .filter(AIAgentDecision.status == "PROPOSED")
        .scalar()
        or 0
    )
    sync_status = sync_coordinator.status(db=None)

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
        "cloud_ai": "Cloud AI Đa nhà cung cấp",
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
            "waiting_human_count": waiting_human_count,
            "waiting_human_convs": waiting_human_convs,
            "enabled_connections_count": enabled_connections_count,
            "proposed_ai_decisions_count": proposed_ai_decisions_count,
            "sync_status": sync_status,
        },
        db=db,
        active_nav="overview",
    )


@router.get("/accounts", response_model=None)
def accounts_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request, db=db)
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

    usage = quota_by_account(db)
    sale_cards: list[dict[str, Any]] = [
        {
            "account": acc,
            "profile": profiles_by_id[acc.id],
            "quota": usage.get(acc.id, QuotaUsage()),
            "groups_count": groups_count_by_acc.get(acc.id, 0),
        }
        for acc in accounts
        if acc.channel_type == ChannelType.PERSONAL.value and acc.id in profiles_by_id
    ]
    fanpage_account = next((a for a in accounts if a.channel_type == ChannelType.FANPAGE.value), None)

    from app.core.models import ExternalConnection

    ext_counts = {"meta": 0, "zalo": 0, "tiktok": 0, "pancake": 0, "total": 0}
    for conn_type, _cnt_id in db.query(ExternalConnection.connector_type, ExternalConnection.id).all():
        if conn_type == "meta_page":
            ext_counts["meta"] += 1
        elif conn_type in ("zalo_personal", "zalo_ctdozlite", "zalo_oa"):
            ext_counts["zalo"] += 1
        elif conn_type == "tiktok_business":
            ext_counts["tiktok"] += 1
        elif conn_type == "pancake_chat":
            ext_counts["pancake"] += 1
    ext_counts["total"] = ext_counts["meta"] + ext_counts["zalo"] + ext_counts["tiktok"] + ext_counts["pancake"]

    fleet_kpi = {
        "total_sales": len(sale_cards),
        "logged_in_count": sum(
            1 for item in sale_cards if item["profile"].get("login_state") == LOGIN_STATE_LOGGED_IN
        ),
        "browsers_open_count": sum(1 for item in sale_cards if item["profile"].get("browser_running")),
        "auto_group_count": sum(
            1
            for item in sale_cards
            if item["account"].group_mode == GroupMode.AI_AUTO.value
            and not item["account"].stop_flag
            and item["account"].status == AccountStatus.ACTIVE.value
        ),
        "needs_attention_count": sum(
            1
            for item in sale_cards
            if item["account"].stop_flag or item["account"].status != AccountStatus.ACTIVE.value
        ),
        "comments_today": sum(item["quota"].comments_sent_today for item in sale_cards),
        "comments_max": sum(int(item["account"].max_comments_per_day or 0) for item in sale_cards),
        "posts_today": sum(item["quota"].posts_sent_today for item in sale_cards),
        "posts_max": sum(int(item["account"].max_posts_per_day or 0) for item in sale_cards),
    }

    return render_html(
        request,
        "accounts.html",
        {
            "sale_cards": sale_cards,
            "default_hour": settings.default_max_comments_per_hour,
            "default_day": settings.default_max_comments_per_day,
            "fanpage_account": fanpage_account,
            "fleet_kpi": fleet_kpi,
            "ext_counts": ext_counts,
            "meta_page_configured": bool(settings.meta_page_id.strip() and settings.meta_page_access_token.strip()),
        },
        db=db,
        active_nav="accounts",
    )


@router.get("/api/leads/context/{post_id}", response_class=HTMLResponse)
def hunt_context(
    post_id: str,
    db: Session = Depends(get_db),
    _auth: str = Depends(require_admin_read),
) -> HTMLResponse:
    import json

    from app.api.templating import jinja_env
    from app.core.models import HuntContext

    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Bài viết không tồn tại")
    row = db.get(HuntContext, (post.group_id, post.fb_post_id)) if post.fb_post_id else None
    from app.core.models import HuntCase
    from app.hunting.care import history
    from app.hunting.journey import panel
    case = db.get(HuntCase, post.fb_post_id) if post.fb_post_id else None
    html = jinja_env.get_template("hunt_context.html").render(
        note=json.loads(row.notes_json) if row else None, post=post,
        case=json.loads(case.details_json) if case else None, care=history(db, post),
        journey=panel(db, post, catalog_adapter),
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.post("/api/leads/reconcile/{post_id}")
def reconcile_comment(post_id: str, request: Request, task_id: str = Form(...),
                      csrf_token: str | None = Form(None), db: Session = Depends(get_db),
                      _auth: str = Depends(require_admin_read)) -> dict[str, Any]:
    from app.hunting.receipt import reconcile

    verify_admin_form_csrf(request, csrf_token)
    result = reconcile(db, supervisor, post_id, task_id)
    if result == "VERIFIED":
        from app.core.realtime_bus import publish_realtime_event
        publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post_id})
    return {"ok": result == "VERIFIED", "result": result}


@router.post("/api/leads/journey/{post_id}")
def hunt_journey_action(
    post_id: str, request: Request, action: str = Form(...), latest: str = Form(...),
    conversation_id: str = Form(""), text: str = Form(""), stage: str = Form(""),
    expected_stage: str = Form(""), sku: str = Form(""), price: int = Form(0),
    csrf_token: str | None = Form(None), db: Session = Depends(get_db),
    _auth: str = Depends(require_admin_read),
) -> dict[str, bool]:
    from sqlalchemy.exc import IntegrityError
    from app.hunting.journey import apply

    verify_admin_form_csrf(request, csrf_token)
    try:
        apply(db, post_id, action, latest=latest, conversation_id=conversation_id, text=text,
              stage=stage, expected_stage=expected_stage, sku=sku, price=price, catalog=catalog_adapter)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Cơ hội vừa thay đổi. Mở lại để kiểm tra.") from exc
    return {"ok": True}


@router.post("/api/leads/replies/{reply_id}/action")
def update_hunt_reply(
    reply_id: str,
    request: Request,
    action: str = Form(...),
    csrf_token: str | None = Form(None),
    db: Session = Depends(get_db),
    _auth: str = Depends(require_admin_read),
) -> dict[str, bool]:
    from app.hunting.care import resolve

    verify_admin_form_csrf(request, csrf_token)
    if not resolve(db, reply_id, action):
        raise HTTPException(status_code=409, detail="Phản hồi đã đóng hoặc thao tác không hợp lệ")
    return {"ok": True}


@router.get("/api/leads/shift-board", response_class=HTMLResponse)
def hunting_shift_board(
    db: Session = Depends(get_db),
    _auth: str = Depends(require_admin_read),
) -> HTMLResponse:
    from app.api.templating import jinja_env
    from app.hunting.shift import board

    data = board(db, supervisor, worker_manager.status()["running"])
    return HTMLResponse(jinja_env.get_template("hunt_board.html").render(shifts=data),
                        headers={"Cache-Control": "no-store"})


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
    use_case: str = "",
    db: Session = Depends(get_db),
) -> Response:
    from app.autosale.pipeline import list_pipeline_board
    from app.core.leads_query import query_leads_page_data
    from app.hunting.shift import board

    redir = _authorize_html_or_redirect(request, db=db)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    active_tab = tab if tab in ("leads", "groups", "pipeline") else "leads"
    data = query_leads_page_data(
        db,
        catalog_adapter=catalog_adapter,
        status=status,
        q=q,
        group_id=group_id,
        account_id=account_id,
        min_score=min_score,
        has_phone=has_phone,
        use_case=use_case,
        limit=50,
    )
    pipeline_board = list_pipeline_board(db, account_id=account_id.strip() or None)

    return render_html(
        request,
        "leads.html",
        {
            "active_tab": active_tab,
            "pipeline_board": pipeline_board,
            "sellable_items": catalog_adapter.get_sellable_items(limit=100),
            "status_filter": status,
            "search_query": q.strip(),
            "group_filter": group_id.strip(),
            "account_filter": account_id.strip(),
            "min_score_filter": int(min_score),
            "has_phone_filter": int(has_phone),
            "use_case_filter": use_case.strip(),
            "groups": data["groups"],
            "group_stats": data["group_stats"],
            "personal_accounts": data["personal_accounts"],
            "sale_lanes": data["sale_lanes"],
            "total_posts_count": data["total_posts_count"],
            "buyer_leads_count": data["buyer_leads_count"],
            "commented_count": data["commented_count"],
            "replied_count": data["replied_count"],
            "queued_tasks_count": data["queued_tasks_count"],
            "reply_rate_pct": data["reply_rate_pct"],
            "status_counts": data["status_counts"],
            "newest_post_id": data["newest_post_id"],
            "active_browsers_count": data["active_browsers_count"],
            "active_groups_count": data["active_groups_count"],
            "auto_comment_sales_count": data["auto_comment_sales_count"],
            "active_sales_count": data["active_sales_count"],
            "worker_status": worker_manager.status(),
            "lead_items": data["decorated_leads"],
            "shifts": board(db, supervisor, worker_manager.status()["running"]),
            "has_more": data["has_more"],
            "next_cursor": data["next_cursor"],
            "total_matched": data["total_matched"],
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
    redir = _authorize_html_or_redirect(request, db=db)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    snap = catalog_adapter.get_snapshot()
    from app.ai.providers import PROVIDER_PRESETS, get_breaker_state, get_provider_order, load_cloud_providers
    from app.autosale.closing_suite import VIETQR_BANKS, get_vietqr_bank_config

    vietqr_cfg = get_vietqr_bank_config(db)
    cloud_providers = load_cloud_providers(include_secrets=False)
    cloud_order = ",".join(get_provider_order())
    cloud_breakers = get_breaker_state()
    from app.core.desk_collab import (
        DeskSaleToken,
        DeskSession,
        DeskUser,
        DeskUserPolicy,
        compute_team_kpi_report,
        pop_one_time_minted_token,
        serialize_desk_user,
    )
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    raw_desk_users = db.query(DeskUser).order_by(DeskUser.username.asc()).all()
    raw_desk_sessions = db.query(DeskSession).order_by(DeskSession.created_at.desc()).all()
    raw_desk_policies = db.query(DeskUserPolicy).all()
    policies_by_uid = {p.user_id: p for p in raw_desk_policies}
    sessions_by_uid: dict[str, list[DeskSession]] = {}
    for ds in raw_desk_sessions:
        sessions_by_uid.setdefault(ds.user_id, []).append(ds)
    desk_users_list = [
        serialize_desk_user(u, sessions=sessions_by_uid.get(u.id, []), policy=policies_by_uid.get(u.id))
        for u in raw_desk_users
    ]
    desk_team_kpi = compute_team_kpi_report(db)
    minted_token_info = pop_one_time_minted_token(request.query_params.get("minted_ref"))
    if minted_token_info:
        token_hash = hash_desk_token(minted_token_info["token"])
        if not any(s.token_sha256 == token_hash and s.revoked_at is None for s in raw_desk_sessions):
            minted_token_info = None
    accounts_list = db.query(Account).order_by(Account.id.asc()).all()

    response = render_html(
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
            "vietqr_banks": list(VIETQR_BANKS),
            "vietqr_config": vietqr_cfg,
            "cloud_ai_providers": cloud_providers,
            "cloud_ai_presets": list(PROVIDER_PRESETS),
            "cloud_ai_order": cloud_order,
            "cloud_ai_breakers": cloud_breakers,
            "desk_users_list": desk_users_list,
            "desk_team_kpi": desk_team_kpi,
            "minted_token_info": minted_token_info,
            "recoverable_sessions": {row[0] for row in db.query(DeskSaleToken.session_id).all()},
            "accounts_list": accounts_list,
        },
        db=db,
        active_nav="settings",
    )
    response.headers["Cache-Control"] = "private, no-store"
    # Keep Origin on form POSTs while excluding minted_ref and other query data.
    response.headers["Referrer-Policy"] = "strict-origin"
    return response


@router.get("/inbox", response_model=None)
def inbox_chatwoot_hub_page(
    request: Request,
    channel: str | None = None,
    account_id: str = "",
    q: str = "",
    handoff: str = "",
    outcome: str = "",
    who: str = "",
    bucket: str = "",
    tag: str = "",
    focus: str = "",
    order: str = "",
    db: Session = Depends(get_db),
) -> Response:
    principal, redir = _authorize_inbox_html_or_redirect(request, db)
    if redir is not None:
        return redir
    assert principal is not None

    if db.query(Account).count() == 0 and principal.is_master_token:
        seed_initial_demo_data(db)

    scoped_allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    can_use_ai = principal.has_permission("ai")
    can_assign = principal.has_permission("assign")
    can_read_attachments = principal.has_permission("read_attachments")
    is_sale_web_session = not principal.is_master_token

    all_accounts = db.query(Account).order_by(Account.id).all()
    accounts = [a for a in all_accounts if principal.can_access_account(a.id)]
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

    from app.autosale.closing_suite import VIETQR_BANKS, get_vietqr_bank_config
    from app.autosale.inbox_pro import (
        PRESET_CONVERSATION_TAGS,
        VALID_INBOX_BUCKETS,
        compute_conversation_who_state,
        compute_inbox_filter_and_channel_counts,
        ensure_inbox_pro_defaults,
        fetch_latest_messages_and_counts,
        find_matched_message_snippets_by_conv,
        get_conversation_yield_map,
        inbox_conversation_page,
        inbox_window_metadata,
        list_active_inbox_accounts,
        list_media_library,
    )
    from app.core.desk_collab import list_saved_views, normalize_server_origin
    from app.core.engine import is_stop_all_enabled
    from app.core.models import QuickReplyShortcut
    from app.core.message_semantics import (
        conversation_context_map,
        native_group_avatar,
        native_group_count,
        native_group_crm_alias,
        native_group_title,
    )

    search_q = q.strip()
    from app.autosale.inbox_media import restricted_text
    clean_account_id = account_id.strip()
    # Older overview links carry only the conversation ID.
    legacy_id = request.query_params.get("conv")
    if legacy_id:
        if focus and focus != legacy_id:
            raise HTTPException(status_code=400, detail="Hai mã hội thoại không khớp.")
        focus = legacy_id
        if not clean_account_id:
            clean_account_id = db.query(Conversation.account_id).filter_by(id=focus).scalar() or ""
    page_limit = 60
    clean_who = "" if focus else who.strip().lower()
    if clean_who not in ("you", "ai", "owner", "log"):
        clean_who = ""
    who_counts = dict.fromkeys(("all", "you", "ai", "owner", "log", "unread"), 0)
    clean_bucket = (bucket or "").strip().lower()
    if clean_bucket not in VALID_INBOX_BUCKETS:
        clean_bucket = ""
    clean_tag = (tag or "").strip()[:64]
    blocked_filter = (
        (bool(clean_account_id) and not principal.can_access_account(clean_account_id))
        or (not can_view_phone and bool(search_q) and is_phone_like_query(search_q))
    )
    if focus and clean_account_id and not principal.can_access_account(clean_account_id):
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")

    if blocked_filter:
        conversations: list[Conversation] = []
        has_more_convs = False
        filter_counts = {
            "all": 0,
            "mine": 0,
            "unassigned": 0,
            "unread": 0,
            "waiting_sale": 0,
            "overdue": 0,
            "ai": 0,
            "failed": 0,
            "needs_reconciliation": 0,
        }
        channel_counts = {
            "ALL": 0,
            "ZALO": 0,
            "FANPAGE": 0,
            "PANCAKE": 0,
            "PERSONAL": 0,
            "TIKTOK": 0,
            "WEBSITE": 0,
        }
        account_counts: dict[str, int] = {}
    else:
        raw_conversations, who_counts, _total_unused, next_c = inbox_conversation_page(
            db,
            channel=channel or "",
            peer=request.query_params.get("peer", "") if request.query_params.get("view") != "classic" else "",
            account_id=clean_account_id,
            q=search_q,
            handoff=handoff,
            outcome=outcome,
            limit=page_limit,
            offset=0,
            cursor="",
            stop_all=is_stop_all_enabled(db),
            who=clean_who,
            tag=clean_tag,
            unread_only=False,
            unread_first=order == "unread",
            bucket=clean_bucket,
            viewer_user_id=principal.user_id,
            allowed_account_ids=scoped_allowed,
        )
        has_more_convs = next_c is not None
        conversations = raw_conversations[:page_limit]
        filter_counts, channel_counts, account_counts = compute_inbox_filter_and_channel_counts(
            db,
            allowed_account_ids=scoped_allowed,
            viewer_user_id=principal.user_id,
            channel=channel or "",
            account_id=clean_account_id,
            peer=request.query_params.get("peer", "") if request.query_params.get("view") != "classic" else "",
            q=search_q,
            handoff=handoff,
            outcome=outcome,
        )

    active_inbox_accounts = [
        opt for opt in list_active_inbox_accounts(db)
        if principal.can_access_account(str(opt.get("id") or ""))
    ]
    saved_views = list_saved_views(
        db,
        user_id=principal.user_id,
        server_origin=normalize_server_origin(str(request.base_url)),
        principal=principal,
    )
    if focus:
        from app.autosale.inbox_pro import _apply_active_connection_filter

        if not clean_account_id:
            focus_acc_id = db.query(Conversation.account_id).filter_by(id=focus).scalar() or ""
            if focus_acc_id and not principal.can_access_account(focus_acc_id):
                raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
            clean_account_id = focus_acc_id
        if clean_account_id and not principal.can_access_account(clean_account_id):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        target = _apply_active_connection_filter(db, db.query(Conversation)).filter_by(
            id=focus, account_id=clean_account_id,
        ).first()
        if not target:
            raise HTTPException(status_code=403 if principal.account_scope_restricted else 404,
                                detail="ACCOUNT_FORBIDDEN" if principal.account_scope_restricted else "Không tìm thấy hội thoại của sale này.")
        conversations = [target, *(c for c in conversations if c.id != target.id)][:page_limit]
    waiting_human_count = sum(1 for c in conversations if c.handoff_state == HandoffState.WAITING_HUMAN.value)

    ensure_inbox_pro_defaults(db)
    vietqr_cfg = get_vietqr_bank_config(db)
    conv_ids = [c.id for c in conversations]
    context_map = conversation_context_map(db, conv_ids)
    inbox_states_map, sla_map, tags_by_conv = inbox_window_metadata(db, conv_ids)
    staff_states(db, principal.user_id, conv_ids, inbox_states_map)
    sla_breached_count = sum(1 for v in sla_map.values() if v["status"] == "BREACHED")
    sla_breaching_count = sum(1 for v in sla_map.values() if v["status"] == "BREACHING")

    yield_map = get_conversation_yield_map(db, conv_ids)
    assignments_map, presence_map = load_assignments_and_presence_map(db, conv_ids)
    desk_sales = list_assignable_desk_users(db) if can_assign else []
    media_lib = list_media_library(db) if can_read_attachments else {"folders": [], "total_assets": 0}
    quick_replies = db.query(QuickReplyShortcut).order_by(QuickReplyShortcut.shortcut.asc()).all()
    last_msg_by_conv, msg_count_by_conv = fetch_latest_messages_and_counts(db, conv_ids)

    matched_snippets = find_matched_message_snippets_by_conv(db, conv_ids, search_q) if search_q else {}
    accounts_obj_map = {a.id: a for a in accounts}
    stop_all_now = is_stop_all_enabled(db)
    cw_base = settings.chatwoot_base_url.rstrip("/")
    conv_cards: list[dict[str, Any]] = []
    for c in conversations:
        last_m = last_msg_by_conv.get(c.id)
        ist = inbox_states_map.get(c.id) or {}
        is_pancake = str(c.account_id or "").startswith("acc_pancake_") or str(c.external_thread_id or "").startswith("pancake:")
        ch_short = (
            "Pancake"
            if is_pancake
            else (
                "Messenger"
                if c.channel_type == ChannelType.PERSONAL.value
                else ("Fanpage" if c.channel_type == ChannelType.FANPAGE.value else c.channel_type)
            )
        )
        cw_url = (
            f"{cw_base}/app/accounts/{settings.chatwoot_account_id}/conversations/{c.chatwoot_conversation_id}"
            if (c.chatwoot_conversation_id and principal.is_master_token)
            else ""
        )
        from app.autosale.inbox_pro import format_inbox_vn_timestamp
        who_info = compute_conversation_who_state(
            c,
            account=accounts_obj_map.get(c.account_id),
            is_unread=bool(ist.get("is_unread")),
            ai_draft_text=str(ist.get("ai_draft_text") or "") if can_use_ai else "",
            stop_all=stop_all_now,
            yield_until=yield_map.get(c.id),
        )
        sem = context_map.get(c.id)
        disp_cust_name = native_group_title(sem) or c.customer_name or c.external_thread_id
        disp_crm_alias = native_group_crm_alias(c, sem)
        disp_last_text = matched_snippets.get(c.id) or ((last_m.content_text or "").strip() if last_m else "")
        disp_ai_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
        disp_order_code = c.order_code or ""
        if not can_view_phone:
            disp_cust_name = mask_phone_numbers(disp_cust_name)
            disp_crm_alias = mask_phone_numbers(disp_crm_alias)
            disp_last_text = mask_phone_numbers(disp_last_text)
            disp_ai_draft = mask_phone_numbers(disp_ai_draft)
            disp_order_code = mask_phone_numbers(disp_order_code)
        conv_cards.append(
            {
                "conv": c,
                "display_customer_name": disp_cust_name,
                "crm_alias": disp_crm_alias,
                "member_count": native_group_count(sem),
                "avatar_url": native_group_avatar(sem) if can_read_attachments else "",
                "display_order_code": disp_order_code,
                "account_name": accounts_map.get(c.account_id, c.account_id or ""),
                "last_message_text": restricted_text(disp_last_text, can_read_attachments),
                "last_sender_origin": last_m.sender_origin if last_m else "",
                "last_message_at": format_inbox_vn_timestamp(last_m.created_at) if last_m else "",
                "messages_count": msg_count_by_conv.get(c.id, 0),
                "channel_short": ch_short,
                "is_pancake": is_pancake,
                "peer_kind": sem.peer_kind if sem is not None else "PERSON",
                "peer_display_name": (
                    mask_phone_numbers(sem.display_name or "") if (sem is not None and not can_view_phone) else (sem.display_name if sem is not None else disp_cust_name)
                ),
                "chatwoot_thread_url": cw_url,
                "is_unread": bool(ist.get("is_unread")),
                "unread_count": int(ist.get("unread_count") or 0),
                "marked_unread_manually": bool(ist.get("marked_unread_manually")),
                "ai_draft_text": disp_ai_draft,
                "assignment": assignments_map.get(c.id),
                "presence": presence_map.get(c.id, []),
                **who_info,
            }
        )
    if focus:
        conv_cards.sort(key=lambda item: item["conv"].id != focus)
    conv_cards = conv_cards[:page_limit]
    personal_sale_names = [
        (a.name or a.id)
        for a in accounts
        if a.channel_type == ChannelType.PERSONAL.value and (a.name or a.id)
    ]

    webhook_url_hint = (
        f"{str(request.base_url).rstrip('/')}/api/webhooks/chatwoot?webhook_token=<CHATWOOT_WEBHOOK_SECRET>"
        if settings.chatwoot_webhook_auth_mode == "v3_14_shared_token"
        else f"{str(request.base_url).rstrip('/')}/api/webhooks/chatwoot"
    )

    sellable_items = catalog_adapter.get_sellable_items(limit=100)
    catalog_stale = catalog_adapter.is_stale()
    catalog_error = catalog_adapter.last_refresh_error

    desk_profiles = []
    if principal.is_master_token:
        from app.connectors import ctdozlite

        for conn in db.query(ExternalConnection).filter_by(
            connector_type="zalo_ctdozlite", enabled=True
        ).order_by(ExternalConnection.label, ExternalConnection.id):
            try:
                port = ctdozlite._port(conn)
            except ctdozlite.NativeError:
                continue
            desk_profiles.append({"id": conn.id, "label": conn.label, "port": port,
                                  "selected": conn.account_id == clean_account_id})

    from app.config import normalize_safe_admin_base_url

    admin_base_url = (
        normalize_safe_admin_base_url(settings.citilap_admin_base_url)
        if (not is_sale_web_session and principal.has_permission("admin"))
        else ""
    )
    citilap_admin_links = (
        [
            {"key": "customers", "label": "Khách hàng", "url": f"{admin_base_url}/customers"},
            {"key": "inventory", "label": "Tồn kho", "url": f"{admin_base_url}/inventory"},
            {"key": "orders", "label": "Đơn hàng", "url": f"{admin_base_url}/orders"},
            {"key": "reservations", "label": "Giữ máy", "url": f"{admin_base_url}/reservations"},
        ]
        if admin_base_url
        else []
    )

    resp = render_html(
        request,
        "inbox.html",
        {
            "desk_profiles": desk_profiles,
            "citilap_admin_links": citilap_admin_links,
            "tag_filter": clean_tag,
            "conversations": [item["conv"] for item in conv_cards],
            "conv_cards": conv_cards,
            "selected_conv_id": conv_cards[0]["conv"].id if conv_cards else "",
            "personal_sale_names": personal_sale_names,
            "preset_tags": list(PRESET_CONVERSATION_TAGS),
            "tags_by_conv": tags_by_conv,
            "media_folders": media_lib["folders"],
            "media_total_assets": media_lib["total_assets"],
            "quick_replies": quick_replies,
            "sla_map": sla_map,
            "sla_breached_count": sla_breached_count,
            "sla_breaching_count": sla_breaching_count,
            "accounts_map": accounts_map,
            "active_inbox_accounts": active_inbox_accounts,
            "account_filter": clean_account_id,
            "channel_filter": channel,
            "search_query": search_q,
            "handoff_filter": handoff.strip(),
            "outcome_filter": outcome.strip(),
            "who_filter": clean_who,
            "bucket_filter": clean_bucket,
            "filter_counts": filter_counts,
            "channel_counts": channel_counts,
            "account_counts": account_counts,
            "saved_views": saved_views,
            "current_actor_id": principal.user_id,
            "current_principal": principal.to_public_dict(),
            "is_sale_web_session": is_sale_web_session,
            "has_more_convs": has_more_convs,
            "waiting_human_count": waiting_human_count,
            "who_counts": who_counts,
            "desk_sales": desk_sales,
            "chatwoot_api_configured": bool(settings.chatwoot_api_access_token.strip()),
            "chatwoot_account_id": settings.chatwoot_account_id,
            "chatwoot_webhook_auth_mode": settings.chatwoot_webhook_auth_mode,
            "webhook_url_hint": webhook_url_hint,
            "omnichannel_accounts": omnichannel_accounts,
            "sellable_items": sellable_items,
            "catalog_stale": catalog_stale,
            "catalog_error": catalog_error,
            "vietqr_banks": list(VIETQR_BANKS),
            "vietqr_config": vietqr_cfg if principal.is_master_token else {"bank_bin": vietqr_cfg.get("bank_bin", "970422"), "bank_short_name": vietqr_cfg.get("bank_short_name", "MBBank"), "account_no": "", "account_name": vietqr_cfg.get("account_name", "")},
        },
        db=db,
        active_nav="inbox",
    )
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@router.get("/chat", response_model=None)
def legacy_chat_redirect(request: Request, db: Session = Depends(get_db)) -> Response:
    redir = _authorize_html_or_redirect(request, db=db)
    if redir is not None:
        return redir
    return RedirectResponse(url="/inbox", status_code=303)


@router.get("/publish", response_model=None)
def publish_page(
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    import json

    redir = _authorize_html_or_redirect(request, db=db)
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

    from app.autosale.closing_suite import inspect_publish_plans_stock_health
    from app.autosale.inbox_pro import ensure_inbox_pro_defaults, list_media_library
    from app.core.models import ExternalConnection, PublishPlanStatus
    from sqlalchemy import func

    ensure_inbox_pro_defaults(db)
    pub_media_lib = list_media_library(db)
    skus_with_real_photo = {
        str(a.get("sku") or "").strip().upper()
        for a in (pub_media_lib.get("assets") or [])
        if str(a.get("sku") or "").strip()
    }
    for row in catalog_items_payload:
        row["has_real_photo"] = str(row.get("sku") or "").strip().upper() in skus_with_real_photo

    total_publish_plans_count = db.query(func.count(PublishPlan.id)).scalar() or 0
    has_more_plans = total_publish_plans_count > len(publish_plans)
    pending_approval_count = (
        db.query(func.count(PublishPlan.id))
        .filter(PublishPlan.status.in_([PublishPlanStatus.PENDING_APPROVAL.value, PublishPlanStatus.SUBMITTED.value]))
        .scalar()
        or 0
    )
    approved_plans_count = (
        db.query(func.count(PublishPlan.id))
        .filter(PublishPlan.status == PublishPlanStatus.APPROVED.value)
        .scalar()
        or 0
    )
    meta_conns = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.connector_type == "meta_page",
            ExternalConnection.enabled.is_(True),
        )
        .all()
    )
    conn_by_acc = {c.account_id: c for c in meta_conns if c.account_id}
    fanpage_targets: list[dict[str, str]] = []
    seen_fp_ids: set[str] = set()
    for acc in accounts:
        if acc.channel_type != ChannelType.FANPAGE.value:
            continue
        conn = conn_by_acc.get(acc.id)
        tgt_id = (
            (conn.external_id or "").strip()
            if (conn is not None and (conn.external_id or "").strip())
            else ("fanpage_main" if acc.id == "acc_fanpage_main" else acc.id)
        )
        if tgt_id in seen_fp_ids:
            continue
        seen_fp_ids.add(tgt_id)
        label = (conn.label if conn and conn.label else None) or acc.name or "Fanpage CitiLap"
        fanpage_targets.append(
            {
                "target_id": tgt_id,
                "label": label,
                "account_id": acc.id,
            }
        )
    if not fanpage_targets:
        fanpage_targets.append(
            {
                "target_id": "fanpage_main",
                "label": "Fanpage Chính CitiLap",
                "account_id": "acc_fanpage_main",
            }
        )

    plan_stock_health = inspect_publish_plans_stock_health(publish_plans, catalog_adapter)
    sold_out_plans_count = sum(1 for v in plan_stock_health.values() if v.get("needs_sold_out_sync"))
    attention_plans_count = sold_out_plans_count + sum(
        1
        for pp in publish_plans
        if pp.status in (PublishPlanStatus.REJECTED.value, PublishPlanStatus.BLOCKED_CATALOG_CHANGED.value)
        or (plan_tasks_by_id.get(pp.id) or {}).get("can_retry")
    )
    pub_kpi = {
        "total": int(total_publish_plans_count),
        "queued": int(pending_publish_tasks),
        "pending_approval": int(pending_approval_count),
        "approved": int(approved_plans_count),
        "attention": int(attention_plans_count),
        "sold_out": int(sold_out_plans_count),
    }
    post_intro_templates = [t for t in templates if t.task_type == "post" and t.slot_type == "INTRO"]
    post_outro_templates = [t for t in templates if t.task_type == "post" and t.slot_type == "OUTRO"]

    return render_html(
        request,
        "publish.html",
        {
            "accounts": accounts,
            "groups": groups,
            "groups_by_id": groups_by_id,
            "fanpage_targets": fanpage_targets,
            "sellable_items": sellable_items,
            "total_sellable_count": len(sellable_items),
            "catalog_brands": sorted(catalog_brands_set),
            "catalog_items_json": json.dumps(catalog_items_payload, ensure_ascii=False).replace("<", "\\u003c"),
            "sample_item": sellable_items[0] if sellable_items else None,
            "publish_plans": publish_plans,
            "has_more_plans": has_more_plans,
            "pub_kpi": pub_kpi,
            "plan_tasks_by_id": plan_tasks_by_id,
            "pending_publish_tasks": pending_publish_tasks,
            "account_readiness_json": json.dumps(account_readiness, ensure_ascii=False).replace("<", "\\u003c"),
            "templates": templates,
            "post_intro_templates": post_intro_templates,
            "post_outro_templates": post_outro_templates,
            "media_folders": pub_media_lib["folders"],
            "media_total_assets": pub_media_lib["total_assets"],
            "plan_stock_health": plan_stock_health,
            "sold_out_plans_count": sold_out_plans_count,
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
    redir = _authorize_html_or_redirect(request, db=db)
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
    recent_audit_logs = db.query(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(30).all()
    ai_usage = system_token_usage(db)
    from app.autosale.sales_tools import list_deposit_reconciliations, list_sales_shipments
    from app.core.observability_rollout import build_observability_snapshot

    observability = build_observability_snapshot(db)
    accounting_deposits = [
        d
        for d in list_deposit_reconciliations(db, limit=100)
        if d["status"] in ("ACCOUNTING_QUEUE", "MATCHED_PENDING_REVIEW")
    ]
    pending_cod_shipments = list_sales_shipments(db, cod_status="COLLECTED_PENDING_RECONCILE", limit=100)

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
            "recent_audit_logs": recent_audit_logs,
            "groups": groups,
            "personal_accounts": personal_accounts,
            "diagnostics": build_system_diagnostics(db),
            "team_kpi": compute_team_kpi_report(db),
            "observability": observability,
            "accounting_deposits": accounting_deposits,
            "pending_cod_shipments": pending_cod_shipments,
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
