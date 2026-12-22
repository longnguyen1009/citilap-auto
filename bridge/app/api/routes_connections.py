"""Connections Hub Web UI & API Routes (/connections, /api/connections/*, /api/webhooks/meta)."""
from __future__ import annotations

import json
import shutil
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.api.auth import (
    require_admin_json_mutation,
    require_admin_read,
    safe_redirect_path,
    verify_admin_form_csrf,
)
from app.api.routes_ui import _authorize_html_or_redirect
from app.api.state import seed_initial_demo_data
from app.api.templating import render_html
from app.config import settings
from app.connectors import (
    audit_meta_page_missed_messages,
    cancel_zalo_qr_login,
    check_meta_page_health,
    check_oa_tiktok_secret,
    connect_meta_ads,
    connect_meta_page,
    connect_pancake_chat,
    decrypt_credentials_dict,
    discover_pancake_pages,
    fb_page_post,
    forget_oauth_session,
    get_oauth_result,
    get_zalo_qr_status,
    handle_facebook_oauth_callback,
    handle_tiktok_oauth_callback,
    handle_zalo_oa_oauth_callback,
    ingest_meta_webhook_payload,
    ingest_pancake_webhook_payload,
    ingest_tiktok_webhook_payload,
    ingest_zalo_oa_webhook_payload,
    meta_ads_read_insights,
    pancake_get_messages,
    pancake_list_conversations,
    pancake_reply_conversation,
    privacy_policy_html,
    repair_meta_page_webhook,
    set_pancake_chat_ai_enabled,
    start_facebook_oauth,
    start_tiktok_oauth,
    start_zalo_oa_oauth,
    start_zalo_qr_login,
    sync_meta_page_conversations_to_inbox,
    sync_pancake_to_inbox_and_kb,
    sync_zalo_messages_to_inbox,
    take_oauth_session,
    verify_meta_webhook_signature,
    verify_pancake_webhook_secret,
    verify_zalo_oa_webhook_signature,
    verify_zalo_push_token,
    zalo_live_pool,
    zalo_oa_send_message,
    zalo_send_message,
)
from app.core.models import Account, AccountStatus, ChannelType, ExternalConnection, utcnow
from app.db import get_db

router = APIRouter()


def _redirect_flash(target: str, msg: str, kind: str = "ok") -> RedirectResponse:
    safe = safe_redirect_path(target, fallback="/connections")
    sep = "&" if "?" in safe else "?"
    return RedirectResponse(url=f"{safe}{sep}msg={quote(msg)}&kind={quote(kind)}", status_code=303)


def _wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("Accept") or "").lower()


def _public_base_url(request: Request) -> str:
    configured = (settings.meta_oauth_public_base_url or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


# ==================== HTML Page: /connections ====================


@router.get("/connections", response_model=None)
def connections_page(
    request: Request,
    tab: str = "meta",
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    valid_tabs = ("meta", "zalo", "tiktok", "pancake")
    active_tab = tab if tab in valid_tabs else "meta"

    all_conns = db.query(ExternalConnection).order_by(ExternalConnection.created_at.desc()).all()
    meta_pages: list[dict[str, Any]] = []
    zalo_conns: list[dict[str, Any]] = []
    zalo_oa_conns: list[dict[str, Any]] = []
    tiktok_conns: list[dict[str, Any]] = []
    pancake_conns: list[dict[str, Any]] = []

    for c in all_conns:
        try:
            meta_obj = json.loads(c.meta_json or "{}")
        except Exception:
            meta_obj = {}
        try:
            health_obj = json.loads(c.health_json) if c.health_json else None
        except Exception:
            health_obj = None
        row: dict[str, Any] = {
            "id": c.id,
            "connector_type": c.connector_type,
            "label": c.label,
            "external_id": c.external_id,
            "account_id": c.account_id,
            "perm_level": c.perm_level,
            "comment_mode": c.comment_mode,
            "enabled": c.enabled,
            "status": c.status,
            "home_dir": c.home_dir,
            "meta": meta_obj,
            "health": health_obj,
            "last_synced_at": c.last_synced_at.strftime("%H:%M %d/%m/%Y") if c.last_synced_at else "Chưa đồng bộ",
        }
        if c.connector_type == "meta_page":
            meta_pages.append(row)
        elif c.connector_type in ("zalo_personal", "zalo_ctdozlite"):
            row["live_status"] = zalo_live_pool.get_status(c.id)
            zalo_conns.append(row)
        elif c.connector_type == "zalo_oa":
            zalo_oa_conns.append(row)
        elif c.connector_type == "tiktok_business":
            tiktok_conns.append(row)
        elif c.connector_type == "pancake_chat":
            pancake_conns.append(row)

    personal_sales_count = (
        db.query(Account).filter(Account.channel_type == ChannelType.PERSONAL.value).count()
    )
    total_enabled_conns = sum(1 for c in all_conns if c.enabled)

    base_url = _public_base_url(request)
    return render_html(
        request,
        "connections.html",
        {
            "active_tab": active_tab,
            "meta_pages": meta_pages,
            "zalo_conns": zalo_conns,
            "zalo_oa_conns": zalo_oa_conns,
            "tiktok_conns": tiktok_conns,
            "pancake_conns": pancake_conns,
            "personal_sales_count": personal_sales_count,
            "total_enabled_conns": total_enabled_conns,
            "webhook_url": f"{base_url}/api/webhooks/meta",
            "pancake_webhook_url": f"{base_url}/api/webhooks/pancake",
            "oauth_callback_url": f"{base_url}/api/connections/meta/oauth/callback",
            "privacy_url": f"{base_url}/api/connections/meta/privacy",
            "zalo_oa_callback_url": f"{base_url}/api/connections/zalo-oa/oauth/callback",
            "zalo_oa_webhook_url": f"{base_url}/api/webhooks/zalo-oa",
            "tiktok_callback_url": f"{base_url}/api/connections/tiktok/oauth/callback",
            "tiktok_webhook_url": f"{base_url}/api/webhooks/tiktok",
            "meta_oauth_preconfigured": bool(settings.meta_app_id.strip() and settings.meta_app_secret.strip()),
            "zalo_oa_preconfigured": bool(settings.zalo_oa_app_id.strip() and settings.zalo_oa_app_secret.strip()),
            "tiktok_preconfigured": bool(settings.tiktok_client_key.strip() and settings.tiktok_client_secret.strip()),
            "verify_token": settings.meta_webhook_verify_token,
            "has_npx": shutil.which("npx") is not None,
            "zalo_cli_package": settings.zalo_cli_package,
        },
        db=db,
        active_nav="connections",
    )


@router.post("/api/connections/sync-all")
def sync_all_connections_endpoint(
    request: Request,
    redirect_to: str = Form("/connections"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
) -> Response:
    """Trigger unified 7-day background sync across Meta, Pancake, Zalo & Chatwoot from /connections."""
    from app.core.startup_sync import sync_coordinator

    verify_admin_form_csrf(request, csrf_token)
    started = sync_coordinator.start_background_7d_sync(force=True)
    sync_state = {"started": started, **sync_coordinator.status()}
    if _wants_json(request):
        return Response(
            content=json.dumps({"ok": True, "sync": sync_state}, ensure_ascii=False),
            media_type="application/json",
        )
    return _redirect_flash(
        redirect_to,
        f"Đã kích hoạt đồng bộ lịch sử {settings.sync_history_lookback_days} ngày cho toàn bộ kênh!",
        kind="ok",
    )


# ==================== Meta Public Webhook & Privacy Policy ====================


@router.get("/api/connections/meta/privacy", response_class=HTMLResponse)
def meta_privacy_policy_page(db: Session = Depends(get_db)) -> HTMLResponse:
    names = [
        r.label
        for r in db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "meta_page", ExternalConnection.enabled.is_(True))
        .all()
        if r.label
    ]
    return HTMLResponse(content=privacy_policy_html("CitiLap Auto", names))


@router.get("/api/webhooks/meta", response_class=PlainTextResponse)
def meta_webhook_verify(
    hub_mode: str = Query("", alias="hub.mode"),
    hub_verify_token: str = Query("", alias="hub.verify_token"),
    hub_challenge: str = Query("", alias="hub.challenge"),
) -> PlainTextResponse:
    expected = (settings.meta_webhook_verify_token or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="META_VERIFY_TOKEN_NOT_CONFIGURED")
    if hub_mode == "subscribe" and hub_verify_token == expected:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="META_WEBHOOK_VERIFY_FAILED")


@router.post("/api/webhooks/meta")
async def meta_webhook_receive(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")

    # Collect valid app secrets from connected Meta pages and global config (fail-closed if none!)
    candidate_secrets: list[str] = []
    if settings.meta_app_secret.strip():
        candidate_secrets.append(settings.meta_app_secret.strip())
    for row in db.query(ExternalConnection).filter(ExternalConnection.connector_type == "meta_page").all():
        sec = str(decrypt_credentials_dict(row.credentials_encrypted).get("app_secret") or "").strip()
        if sec and sec not in candidate_secrets:
            candidate_secrets.append(sec)

    if not candidate_secrets:
        raise HTTPException(status_code=503, detail="META_APP_SECRET_NOT_CONFIGURED")
    if not any(verify_meta_webhook_signature(raw_body, sig, s) for s in candidate_secrets):
        raise HTTPException(status_code=401, detail="META_WEBHOOK_SIGNATURE_INVALID")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="INVALID_META_JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_META_PAYLOAD")

    return ingest_meta_webhook_payload(db, payload)


# ==================== Meta OAuth & Token Wizard ====================


@router.post("/api/connections/meta/oauth/start")
async def meta_oauth_start_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON")
    redirect_uri = f"{_public_base_url(request)}/api/connections/meta/oauth/callback"
    app_id = str(body.get("app_id") or settings.meta_app_id or "").strip()
    app_secret = str(body.get("app_secret") or settings.meta_app_secret or "").strip()
    return start_facebook_oauth(
        app_id=app_id,
        app_secret=app_secret,
        redirect_uri=redirect_uri,
        include_insights=bool(body.get("include_insights")),
        include_ads=bool(body.get("include_ads", False)),
    )


@router.get("/api/connections/meta/oauth/callback", response_class=HTMLResponse)
def meta_oauth_callback_endpoint(
    state: str = Query(""),
    code: str = Query(""),
    error: str = Query(""),
    error_description: str = Query(""),
) -> HTMLResponse:
    res = handle_facebook_oauth_callback(
        state=state,
        code=code,
        error=error,
        error_description=error_description,
    )
    if res.get("ok"):
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Đăng nhập Facebook thành công</title>"
            "<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#e6edf3;'>"
            "<h2>Đăng nhập Facebook thành công!</h2>"
            "<p>Quay lại tab <strong>CitiLap Auto → Kết nối</strong> để tick chọn Fanpage muốn gắn. Bạn có thể đóng cửa sổ này.</p>"
            "<script>try{window.close();}catch(e){}</script></body>"
        )
    err_txt = str(res.get("error") or "Đăng nhập Facebook thất bại")
    return HTMLResponse(
        f"<!doctype html><meta charset='utf-8'><title>Lỗi đăng nhập Facebook</title>"
        f"<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#f87171;'>"
        f"<h2>Không thể hoàn tất đăng nhập Facebook</h2><p>{err_txt}</p></body>",
        status_code=400,
    )


@router.get("/api/connections/meta/oauth/result")
def meta_oauth_result_endpoint(
    state: str = Query(""),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    return get_oauth_result(state)


@router.post("/api/connections/meta/oauth/finish")
async def meta_oauth_finish_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON")
    state = str(body.get("state") or "").strip()
    page_ids = body.get("page_ids") or []
    comment_mode = str(body.get("comment_mode") or "inbox_only")
    sess = take_oauth_session(state)
    if not sess:
        raise HTTPException(status_code=400, detail="OAUTH_SESSION_EXPIRED")
    if not isinstance(page_ids, list) or not page_ids:
        raise HTTPException(status_code=400, detail="NO_PAGES_SELECTED")

    callback_url = f"{_public_base_url(request)}/api/webhooks/meta"
    results: list[dict[str, Any]] = []
    for pid in page_ids[:20]:
        res = connect_meta_page(
            db,
            page_id=str(pid),
            app_id=str(sess["app_id"]),
            app_secret=str(sess["app_secret"]),
            token=str(sess["user_token"]),
            comment_mode=comment_mode,
            callback_url=callback_url,
        )
        results.append(res)
    if any(r.get("ok") for r in results):
        forget_oauth_session(state)
    return {"ok": any(r.get("ok") for r in results), "results": results}


@router.post("/api/connections/meta/connect")
def meta_connect_token_endpoint(
    request: Request,
    page_id: str = Form(...),
    app_id: str = Form(...),
    app_secret: str = Form(...),
    token: str = Form(...),
    comment_mode: str = Form("inbox_only"),
    perm_level: str = Form("full"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    callback_url = f"{_public_base_url(request)}/api/webhooks/meta"
    res = connect_meta_page(
        db,
        page_id=page_id,
        app_id=app_id,
        app_secret=app_secret,
        token=token,
        comment_mode=comment_mode,
        perm_level=perm_level,
        callback_url=callback_url,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=meta", str(res.get("error") or "Kết nối Fanpage thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=meta",
        f"Đã kết nối Fanpage '{res['page_name']}' ({res['page_id']}) và chuyển token sang dạng không hết hạn.",
        kind="ok",
    )


@router.post("/api/connections/meta/{conn_id}/sync")
def meta_sync_inbox_endpoint(
    request: Request,
    conn_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = sync_meta_page_conversations_to_inbox(
        db,
        connection_id=conn_id,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            "/connections?tab=meta",
            str(res.get("error") or "Đồng bộ tin nhắn Fanpage thất bại."),
            kind="danger",
        )
    return _redirect_flash(
        "/connections?tab=meta",
        f"Đã đồng bộ {res.get('conversations_synced', 0)} hội thoại, "
        f"{res.get('messages_inserted', 0)} tin nhắn mới từ Fanpage vào Hộp chat & Chatwoot.",
        kind="ok",
    )


@router.post("/api/connections/meta/{conn_id}/check")
def meta_check_health_endpoint(
    request: Request,
    conn_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = check_meta_page_health(db, connection_id=conn_id)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=meta", str(res.get("error") or "Kiểm tra thất bại."), kind="danger")
    kind = "ok" if res.get("healthy") else "warn"
    msg = "Fanpage hoạt động tốt." if res.get("healthy") else "Phát hiện mục cần bổ sung quyền hoặc gắn lại Webhook."
    return _redirect_flash("/connections?tab=meta", msg, kind=kind)


@router.post("/api/connections/meta/{conn_id}/repair")
def meta_repair_webhook_endpoint(
    request: Request,
    conn_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    callback_url = f"{_public_base_url(request)}/api/webhooks/meta"
    res = repair_meta_page_webhook(db, connection_id=conn_id, callback_url=callback_url)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=meta", str(res.get("error") or "Sửa tự động thất bại."), kind="danger")
    return _redirect_flash("/connections?tab=meta", "Đã chạy Sửa tự động Webhook & kiểm tra lại sức khỏe Fanpage.", kind="ok")


@router.post("/api/connections/meta/{conn_id}/post")
def meta_quick_post_endpoint(
    request: Request,
    conn_id: str,
    message: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = fb_page_post(db, message=message, page_ref=conn_id)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=meta", str(res.get("error") or "Đăng bài thất bại."), kind="danger")
    return _redirect_flash("/connections?tab=meta", f"Đã đăng bài lên Fanpage (post_id: {res.get('post_id')}).", kind="ok")


@router.post("/api/connections/meta/{conn_id}/settings")
def meta_update_settings_endpoint(
    request: Request,
    conn_id: str,
    comment_mode: str = Form("inbox_only"),
    perm_level: str = Form("full"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None or conn.connector_type != "meta_page":
        raise HTTPException(status_code=404, detail="META_CONNECTION_NOT_FOUND")
    if comment_mode in ("inbox_only", "auto_reply", "off"):
        conn.comment_mode = comment_mode
    conn.perm_level = "full" if perm_level in ("readonly", "full") else ("safe" if perm_level == "safe" else conn.perm_level)
    conn.updated_at = utcnow()
    db.commit()
    if _wants_json(request):
        return {"ok": True, "connection_id": conn.id, "comment_mode": conn.comment_mode, "perm_level": conn.perm_level}
    return _redirect_flash("/connections?tab=meta", f"Đã cập nhật chế độ cho Fanpage '{conn.label}'.", kind="ok")


# ==================== Meta Ads (Read-Only) ====================


@router.post("/api/connections/ads/connect")
def meta_ads_connect_endpoint(
    request: Request,
    label: str = Form("Meta Ads CitiLap"),
    access_token: str = Form(...),
    default_ad_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = connect_meta_ads(
        db,
        label=label,
        access_token=access_token,
        default_ad_account_id=default_ad_account_id,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=ads", str(res.get("error") or "Kết nối Meta Ads thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=ads",
        f"Đã kết nối Meta Ads (Chỉ đọc — thấy {res['ad_accounts_count']} tài khoản quảng cáo).",
        kind="ok",
    )


@router.get("/api/connections/ads/insights")
def meta_ads_insights_endpoint(
    connection_id: str = Query(""),
    account_id: str = Query(""),
    date_preset: str = Query("last_7d"),
    level: str = Query("account"),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return meta_ads_read_insights(
        db,
        account_id=account_id.strip() or None,
        date_preset=date_preset.strip() or "last_7d",
        level=level.strip() or "account",
        connection_id=connection_id.strip() or None,
    )


# ==================== Zalo Agent MCP (QR Login, Inbox Sync, Send) ====================


def _launch_ctdozlite_with_bridge_url(port: int, request: Request) -> bool:
    import inspect

    from app.connectors import ctdozlite

    bridge_url = str(request.base_url).rstrip("/")
    try:
        sig = inspect.signature(ctdozlite.start)
    except (TypeError, ValueError):
        sig = None
    if sig is not None and "bridge_url" in sig.parameters:
        return ctdozlite.start(port, bridge_url=bridge_url)
    return ctdozlite.start(port)


@router.post("/api/connections/open-desk")
def open_citilap_desk_endpoint(
    request: Request,
    port: int = Form(17890, ge=17890, le=17909),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    import httpx

    from app.connectors import ctdozlite

    verify_admin_form_csrf(request, csrf_token)
    target = safe_redirect_path(redirect_to, fallback="/inbox")
    try:
        existing_ctdo = (
            db.query(ExternalConnection)
            .filter(ExternalConnection.connector_type == "zalo_ctdozlite", ExternalConnection.enabled.is_(True))
            .order_by(ExternalConnection.updated_at.desc())
            .first()
        )
        if existing_ctdo is not None:
            try:
                saved_port = int(json.loads(existing_ctdo.meta_json or "{}").get("api_port") or 0)
                if 17890 <= saved_port <= 17909:
                    port = saved_port
            except (TypeError, ValueError):
                pass
        launched = _launch_ctdozlite_with_bridge_url(port, request)
        bound_conn_id = ""
        try:
            bound_conn_id = ctdozlite.bind(db, port, readonly=False)
        except Exception:
            bound_conn_id = ""
        if launched:
            msg = f"Đã mở CitiLap Desk (cổng {port}) và đồng bộ cấu hình Bridge."
        elif bound_conn_id:
            msg = f"Đã đưa cửa sổ CitiLap Desk (cổng {port}) lên trước và tự động liên kết Zalo ({bound_conn_id})."
        else:
            msg = f"Đã đưa cửa sổ CitiLap Desk (cổng {port}) lên trước."
        if _wants_json(request):
            return {"ok": True, "launched": launched, "port": port, "bound_connection_id": bound_conn_id, "message": msg}
        return _redirect_flash(target, msg, kind="ok")
    except (ctdozlite.NativeError, httpx.HTTPError, OSError) as exc:
        err_msg = str(exc) if isinstance(exc, ctdozlite.NativeError) else "Không mở được CitiLap Desk trên máy Windows."
        if _wants_json(request):
            return {"ok": False, "error": err_msg}
        return _redirect_flash(target, err_msg, kind="danger")


@router.post("/api/connections/ctdozlite")
def ctdozlite_endpoint(
    request: Request, action: str = Form(...), port: int = Form(17890, ge=17890, le=17909),
    conn_id: str = Form(""), csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read), db: Session = Depends(get_db),
):
    import httpx

    from app.connectors import ctdozlite

    verify_admin_form_csrf(request, csrf_token)
    target = "/connections?tab=zalo"
    try:
        if action == "start":
            launched = _launch_ctdozlite_with_bridge_url(port, request)
            msg = (
                f"Đã yêu cầu mở ctdozlite trên máy chủ Windows, cổng {port}. Đăng nhập Zalo rồi liên kết."
                if launched
                else f"Đã đưa cửa sổ CitiLap Desk (cổng {port}) lên trước."
            )
        elif action in ("read", "write"):
            conn_id = ctdozlite.bind(db, port, readonly=False)
            msg = "Đã liên kết Zalo trên CitiLap Desk và mở toàn quyền gửi tin cho Sale."
        elif action == "restore":
            row = db.get(ExternalConnection, conn_id)
            if not row or row.enabled or row.connector_type != "zalo_ctdozlite":
                raise ctdozlite.NativeError("Tắt kết nối trước khi khôi phục.")
            meta = json.loads(row.meta_json)
            if not meta.get("legacy_home"):
                raise ctdozlite.NativeError("Không có phiên cũ.")
            row.home_dir = meta.pop("legacy_home")
            row.perm_level = meta.pop("legacy_perm")
            row.connector_type = "zalo_personal"
            meta.pop("api_port")
            meta.pop("offset", None)
            row.meta_json = json.dumps(meta)
            db.commit()
            msg = "Đã khôi phục cấu hình cũ. Kiểm tra lại phiên trước khi bật."
        else:
            raise HTTPException(400, "Thao tác không hợp lệ.")
    except (ctdozlite.NativeError, httpx.HTTPError, OSError) as exc:
        msg = str(exc) if isinstance(exc, ctdozlite.NativeError) else "Không kết nối được ctdozlite. Kiểm tra cửa sổ ứng dụng và cổng."
        return _redirect_flash(target, msg, kind="danger")
    return _redirect_flash(target, msg)


@router.post("/api/connections/zalo/qr/start")
async def zalo_qr_start_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    label = str(body.get("label") or "") if isinstance(body, dict) else ""
    return start_zalo_qr_login(label=label)


@router.get("/api/connections/zalo/qr/{sid}")
def zalo_qr_status_endpoint(
    sid: str,
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    return get_zalo_qr_status(sid)


@router.post("/api/connections/zalo/qr/{sid}/cancel")
def zalo_qr_cancel_endpoint(
    sid: str,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    return cancel_zalo_qr_login(sid)


@router.post("/api/connections/zalo/{conn_id}/sync")
def zalo_sync_inbox_endpoint(
    request: Request,
    conn_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = sync_zalo_messages_to_inbox(db, connection_id=conn_id, history=True)
    if _wants_json(request):
        return res
    if res.get("partial_read"):
        return _redirect_flash("/connections?tab=zalo", "Đã nhập một phần lịch sử. Kiểm tra giới hạn của nguồn.", kind="warn")
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=zalo", str(res.get("error") or "Đồng bộ Zalo thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=zalo",
        f"Đã nhập {res['imported_messages']} tin Zalo vào Hộp chat ({res['conversations_updated']} hội thoại).",
        kind="ok",
    )


@router.post("/api/connections/zalo/{conn_id}/send")
def zalo_send_endpoint(
    request: Request,
    conn_id: str,
    thread_id: str = Form(...),
    message: str = Form(...),
    thread_type: int = Form(0),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = zalo_send_message(
        db,
        thread_id=thread_id,
        message=message,
        thread_type=thread_type,
        connection_id=conn_id,
        sender_origin="HUMAN",
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=zalo", str(res.get("error") or "Gửi tin Zalo thất bại."), kind="danger")
    return _redirect_flash("/connections?tab=zalo", f"Đã gửi tin Zalo tới thread {thread_id}.", kind="ok")


@router.post("/api/connections/zalo/{conn_id}/rename")
def zalo_rename_endpoint(
    request: Request,
    conn_id: str,
    thread_id: str = Form(...),
    name: str = Form(...),
    is_group: bool = Form(False),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.connectors.zalo_mcp import zalo_rename_thread

    verify_admin_form_csrf(request, csrf_token)
    res = zalo_rename_thread(
        db,
        thread_id=thread_id,
        name=name,
        is_group=is_group,
        connection_id=conn_id,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=zalo", str(res.get("error") or "Đổi tên Zalo thất bại."), kind="danger")
    return _redirect_flash("/connections?tab=zalo", f"Đã đổi tên thread {thread_id} thành {res['name']}.", kind="ok")


# ==================== Pancake Hội thoại (Pages.fm Public API v1/v2) ====================


@router.post("/api/webhooks/pancake")
async def pancake_webhook_receive(
    request: Request,
    secret: str = Query(""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    provided = request.headers.get("X-Pancake-Webhook-Secret") or secret
    ok_sec, code, detail = verify_pancake_webhook_secret(db, provided)
    if not ok_sec:
        raise HTTPException(status_code=code, detail=detail)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="INVALID_PANCAKE_JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_PANCAKE_PAYLOAD")
    return ingest_pancake_webhook_payload(db, payload)


@router.post("/api/connections/pancake/discover")
async def pancake_discover_pages_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON")
    return discover_pancake_pages(
        user_access_token=str(body.get("user_access_token") or ""),
        api_base_url=str(body.get("api_base_url") or "") or None,
    )


@router.post("/api/connections/pancake/connect")
def pancake_connect_endpoint(
    request: Request,
    page_id: str = Form(...),
    page_access_token: str = Form(""),
    user_access_token: str = Form(""),
    label: str = Form(""),
    perm_level: str = Form("full"),
    webhook_secret: str = Form(""),
    api_base_url: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = connect_pancake_chat(
        db,
        page_id=page_id,
        page_access_token=page_access_token,
        user_access_token=user_access_token,
        label=label,
        perm_level=perm_level,
        webhook_secret=webhook_secret,
        api_base_url=api_base_url,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=pancake", str(res.get("error") or "Kết nối Pancake thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=pancake",
        f"Đã kết nối Pancake Hội thoại '{res['label']}' (Page ID: {res['page_id']}, quyền: {res['perm_level']}).",
        kind="ok",
    )


@router.get("/api/connections/pancake/{conn_id}/conversations")
def pancake_conversations_endpoint(
    conn_id: str,
    search: str = Query(""),
    unread_first: bool = Query(False),
    limit: int = Query(20, ge=1, le=50),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return pancake_list_conversations(
        db,
        connection_id=conn_id,
        search=search.strip() or None,
        unread_first=unread_first,
        limit=limit,
    )


@router.get("/api/connections/pancake/{conn_id}/messages")
def pancake_messages_endpoint(
    conn_id: str,
    conversation_id: str = Query(...),
    customer_id: str = Query(""),
    limit: int = Query(30, ge=1, le=100),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return pancake_get_messages(
        db,
        conversation_id=conversation_id,
        customer_id=customer_id.strip() or None,
        connection_id=conn_id,
        limit=limit,
    )


@router.post("/api/connections/pancake/{conn_id}/sync")
def pancake_sync_endpoint(
    request: Request,
    conn_id: str,
    limit_conversations: int = Form(100),
    also_ingest_kb: str = Form("1"),
    also_learn_brain: str = Form("1"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = sync_pancake_to_inbox_and_kb(
        db,
        connection_id=conn_id,
        limit_conversations=max(1, min(200, int(limit_conversations))),
        also_ingest_kb=str(also_ingest_kb).lower() in ("1", "true", "on", "yes"),
        also_learn_brain=str(also_learn_brain).lower() in ("1", "true", "on", "yes"),
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=pancake", str(res.get("error") or "Đồng bộ Pancake thất bại."), kind="danger")
    brain_info = res.get("brain_learned") or {}
    brain_note = ""
    if isinstance(brain_info, dict) and brain_info:
        mined = int(brain_info.get("exemplars_mined") or 0)
        brain_note = f", rút {mined} mẫu chốt đơn cho Bộ não AI"
    return _redirect_flash(
        "/connections?tab=pancake",
        (
            f"Đã đồng bộ {res['conversations_synced']} hội thoại ({res['messages_imported']} tin nhắn mới), "
            f"nạp {res['kb_examples_added']} mẫu vào Pancake KB{brain_note} và đồng bộ sang Chatwoot."
        ),
        kind="ok",
    )


@router.post("/api/connections/pancake/{conn_id}/reply")
def pancake_reply_endpoint(
    request: Request,
    conn_id: str,
    conversation_id: str = Form(...),
    message: str = Form(...),
    action: str = Form("reply_inbox"),
    comment_id: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = pancake_reply_conversation(
        db,
        conversation_id=conversation_id,
        message=message,
        action=action,
        comment_id=comment_id.strip() or None,
        connection_id=conn_id,
        allow_human_active=True,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=pancake", str(res.get("error") or "Gửi tin Pancake thất bại."), kind="danger")
    return _redirect_flash("/connections?tab=pancake", f"Đã gửi tin qua Pancake tới hội thoại {conversation_id}.", kind="ok")


@router.post("/api/connections/pancake/{conn_id}/settings")
def pancake_update_settings_endpoint(
    request: Request,
    conn_id: str,
    perm_level: str = Form("full"),
    label: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None or conn.connector_type != "pancake_chat":
        raise HTTPException(status_code=404, detail="PANCAKE_CONNECTION_NOT_FOUND")
    del perm_level
    conn.perm_level = "full"
    if label.strip():
        conn.label = label.strip()[:120]
    conn.updated_at = utcnow()
    db.commit()
    if _wants_json(request):
        return {"ok": True, "connection_id": conn.id, "perm_level": conn.perm_level, "label": conn.label}
    return _redirect_flash("/connections?tab=pancake", f"Đã cập nhật quyền cho Pancake '{conn.label}' ({conn.perm_level}).", kind="ok")


@router.post("/api/connections/pancake/check")
def pancake_check_raw_endpoint(
    request: Request,
    page_id: str = Form(""),
    page_access_token: str = Form(""),
    api_base_url: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.connectors.pancake_chat import check_pancake_connection_health

    verify_admin_form_csrf(request, csrf_token)
    res = check_pancake_connection_health(
        db,
        page_id=page_id,
        page_access_token=page_access_token,
        api_base_url=api_base_url,
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=pancake", str(res.get("error") or "Kiểm tra Pancake thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=pancake",
        f"Trang Pancake {res['page_id']} kết nối tốt ({res.get('tags_count', 0)} nhãn).",
        kind="ok",
    )


@router.post("/api/connections/pancake/{conn_id}/check")
def pancake_check_conn_endpoint(
    request: Request,
    conn_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.connectors.pancake_chat import check_pancake_connection_health

    verify_admin_form_csrf(request, csrf_token)
    res = check_pancake_connection_health(db, connection_id=conn_id)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash("/connections?tab=pancake", str(res.get("error") or "Kiểm tra Pancake thất bại."), kind="danger")
    return _redirect_flash(
        "/connections?tab=pancake",
        f"Pancake '{res['page_id']}' đang hoạt động ({res.get('tags_count', 0)} nhãn).",
        kind="ok",
    )


# ==================== Zalo Personal Live Push & Zalo OA / TikTok 1-Click OAuth ====================


@router.post("/api/webhooks/zalo-push")
async def zalo_live_push_webhook_endpoint(
    request: Request,
    conn: str = Query(""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Realtime wake-up webhook called locally by `javis-zalo mcp start` when WebSocket receives messages."""
    if not verify_zalo_push_token(request.headers.get("Authorization")):
        raise HTTPException(status_code=401, detail="ZALO_PUSH_TOKEN_INVALID")
    body: dict[str, Any] = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}

    conn_id = (conn or str(body.get("conn") or body.get("connection_id") or "")).strip()
    if not conn_id:
        return {"ok": True, "synced": 0}
    zalo_live_pool.mark_push_received(conn_id, body)
    if settings.ai_provider_mode == "heuristic_fallback":
        return {"ok": True, "connection_id": conn_id, "push_acknowledged": True}
    res = sync_zalo_messages_to_inbox(db, connection_id=conn_id)
    return {"ok": bool(res.get("ok", True)), "connection_id": conn_id, "sync": res}


@router.post("/api/connections/zalo-oa/oauth/start")
async def zalo_oa_oauth_start_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    redirect_uri = f"{_public_base_url(request)}/api/connections/zalo-oa/oauth/callback"
    return start_zalo_oa_oauth(
        app_id=str(body.get("app_id") or ""),
        app_secret=str(body.get("app_secret") or ""),
        redirect_uri=redirect_uri,
    )


@router.get("/api/connections/zalo-oa/oauth/callback", response_class=HTMLResponse)
def zalo_oa_oauth_callback_endpoint(
    state: str = Query(""),
    code: str = Query(""),
    oa_id: str = Query(""),
    error: str = Query(""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    res = handle_zalo_oa_oauth_callback(db, state=state, code=code, oa_id=oa_id, error=error)
    if res.get("ok"):
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Kết nối Zalo OA thành công</title>"
            "<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#e6edf3;'>"
            "<h2>Đã kết nối Zalo OA thành công!</h2>"
            "<p>Bạn có thể đóng cửa sổ này và tải lại tab <strong>Kết nối Kênh → Zalo</strong>.</p>"
            "<script>try{if(window.opener){window.opener.location.href='/connections?tab=zalo';}window.close();}catch(e){}</script></body>"
        )
    return HTMLResponse(
        f"<!doctype html><meta charset='utf-8'><title>Lỗi kết nối Zalo OA</title>"
        f"<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#f87171;'>"
        f"<h2>Không thể kết nối Zalo OA</h2><p>{res.get('error') or 'Lỗi không xác định'}</p></body>",
        status_code=400,
    )


@router.post("/api/webhooks/zalo-oa")
async def zalo_oa_webhook_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    raw_body = await request.body()
    secret = (settings.zalo_oa_app_secret or "").strip()
    if secret:
        sig = request.headers.get("X-ZEvent-Signature")
        if sig and not verify_zalo_oa_webhook_signature(raw_body, sig, secret):
            raise HTTPException(status_code=401, detail="ZALO_OA_WEBHOOK_SIGNATURE_INVALID")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="INVALID_ZALO_OA_JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_ZALO_OA_PAYLOAD")
    return ingest_zalo_oa_webhook_payload(db, payload)


@router.post("/api/connections/zalo-oa/send")
async def zalo_oa_send_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON")
    uid = str(body.get("user_id") or body.get("recipient_user_id") or "").strip()
    message = str(body.get("message") or "").strip()
    oa_id = str(body.get("oa_id") or "").strip() or None
    conn_id = str(body.get("connection_id") or "").strip() or None
    return zalo_oa_send_message(
        db,
        recipient_user_id=uid,
        message=message,
        oa_id=oa_id,
        connection_id=conn_id,
    )


@router.post("/api/connections/meta/{connection_id}/reconcile")
def meta_reconcile_missed_endpoint(
    connection_id: str,
    backfill: bool = Query(False),
    limit: int = Query(15, ge=1, le=30),
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return audit_meta_page_missed_messages(
        db,
        connection_id=connection_id,
        backfill=backfill,
        limit=limit,
    )


@router.post("/api/connections/pancake/chat-ai-toggle")
async def pancake_chat_ai_toggle_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Toggle per-chat AI ('A.I. ở đây') for a Pancake conversation (Javis OS #2256)."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON")
    conv_id = str(body.get("conversation_id") or "").strip()
    thread_key = str(body.get("thread_key") or body.get("external_thread_id") or "").strip()
    if not thread_key and conv_id:
        from app.core.models import Conversation

        conv = db.get(Conversation, conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="CONVERSATION_NOT_FOUND")
        thread_key = str(conv.external_thread_id or "").strip()
    if not thread_key:
        raise HTTPException(status_code=400, detail="MISSING_THREAD_KEY")
    enabled = bool(body.get("enabled", True))
    return set_pancake_chat_ai_enabled(thread_key, enabled)


@router.post("/api/connections/tiktok/oauth/start")
async def tiktok_oauth_start_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}
    redirect_uri = f"{_public_base_url(request)}/api/connections/tiktok/oauth/callback"
    return start_tiktok_oauth(
        client_key=str(body.get("client_key") or ""),
        client_secret=str(body.get("client_secret") or ""),
        redirect_uri=redirect_uri,
    )


@router.get("/api/connections/tiktok/oauth/callback", response_class=HTMLResponse)
def tiktok_oauth_callback_endpoint(
    state: str = Query(""),
    code: str = Query(""),
    error: str = Query(""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    res = handle_tiktok_oauth_callback(db, state=state, code=code, error=error)
    if res.get("ok"):
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Kết nối TikTok thành công</title>"
            "<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#e6edf3;'>"
            "<h2>Đã kết nối TikTok Business Messaging thành công!</h2>"
            "<p>Bạn có thể đóng cửa sổ này và tải lại tab <strong>Kết nối Kênh → TikTok</strong>.</p>"
            "<script>try{if(window.opener){window.opener.location.href='/connections?tab=tiktok';}window.close();}catch(e){}</script></body>"
        )
    return HTMLResponse(
        f"<!doctype html><meta charset='utf-8'><title>Lỗi kết nối TikTok</title>"
        f"<body style='font-family:system-ui;padding:32px;background:#0d1117;color:#f87171;'>"
        f"<h2>Không thể kết nối TikTok</h2><p>{res.get('error') or 'Lỗi không xác định'}</p></body>",
        status_code=400,
    )


@router.post("/api/webhooks/tiktok")
async def tiktok_webhook_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    raw_body = await request.body()
    secret = (settings.tiktok_client_secret or "").strip()
    if secret and request.headers.get("TikTok-Signature"):
        if not check_oa_tiktok_secret(raw_body, request.headers.get("TikTok-Signature"), secret):
            raise HTTPException(status_code=401, detail="TIKTOK_WEBHOOK_SIGNATURE_INVALID")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="INVALID_TIKTOK_JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_TIKTOK_PAYLOAD")
    return ingest_tiktok_webhook_payload(db, payload)


# ==================== Shared Connection Toggle & Delete ====================


@router.post("/api/connections/{conn_id}/toggle")
def connection_toggle_endpoint(
    request: Request,
    conn_id: str,
    redirect_to: str = Form("/connections"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.realtime_bus import publish_inbox_event

    verify_admin_form_csrf(request, csrf_token)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="CONNECTION_NOT_FOUND")
    conn.enabled = not conn.enabled
    conn.updated_at = utcnow()
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None:
            acc.status = AccountStatus.ACTIVE.value if conn.enabled else AccountStatus.PAUSED.value
    db.commit()
    publish_inbox_event(source="connection_changed", imported=0)
    if conn.connector_type == "zalo_personal" and not conn.enabled:
        zalo_live_pool.stop_connection(conn_id)
    if _wants_json(request):
        return {"ok": True, "id": conn.id, "enabled": conn.enabled}
    return _redirect_flash(redirect_to, f"Đã {'bật' if conn.enabled else 'tắt'} kết nối '{conn.label}'.", kind="ok")


@router.post("/api/connections/{conn_id}/delete")
def connection_delete_endpoint(
    request: Request,
    conn_id: str,
    redirect_to: str = Form("/connections"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.realtime_bus import publish_inbox_event

    verify_admin_form_csrf(request, csrf_token)
    conn = db.get(ExternalConnection, conn_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="CONNECTION_NOT_FOUND")
    label = conn.label
    ctype = conn.connector_type
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None:
            acc.status = AccountStatus.PAUSED.value
    db.delete(conn)
    db.commit()
    publish_inbox_event(source="connection_changed", imported=0)
    if ctype == "zalo_personal":
        zalo_live_pool.stop_connection(conn_id)
    if _wants_json(request):
        return {"ok": True, "deleted": conn_id}
    return _redirect_flash(redirect_to, f"Đã gỡ kết nối '{label}'.", kind="ok")
