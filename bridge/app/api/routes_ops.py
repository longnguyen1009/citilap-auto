"""Operational, Browser Login Control, Group Management, Publish & KPI API Routes."""
from __future__ import annotations

import csv
import io
import json
import re
import uuid
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.ai.client import process_pancake_chat_export_for_kb
from app.api.auth import (
    require_admin_json_mutation,
    require_admin_read,
    safe_redirect_path,
    verify_admin_auth,
    verify_admin_form_csrf,
)
from app.api.state import catalog_adapter
from app.config import COMMENT_DAILY_CAP, COMMENT_HOURLY_CAP, settings
from app.content.guardrail import validate_manual_comment_edit
from app.core.desk_reads import staff_states, write_staff_read
from app.core.desk_collab import (
    DeskPrincipal,
    apply_principal_capabilities_to_contract,
    authenticate_desk_principal,
    ensure_principal_permission,
    get_authorized_conversation_for_principal,
    is_phone_like_query,
    mask_phone_numbers,
    resolve_effective_sender_name,
    resolve_web_inbox_principal,
)
from app.core.engine import (
    commit_takeover,
    is_stop_all_enabled,
    mark_account_checkpoint,
    normalize_stable_author_id,
    post_restore_quarantine,
    record_group_negative_feedback,
    set_account_stop_flag,
    set_stop_all,
    stop_all_state,
)
from app.core import zalo_reactions
from app.core.message_history import (
    _map_task_status_to_delivery,
    _resolve_account_inactive_reason,
    _sanitize_task_error_text,
    fetch_message_history,
    fetch_message_history_around,
    forwardable_text,
    project_visible_message_content,
    search_message_history,
)
from app.core.kpi import (
    MessengerAIConsultant,
    compute_business_kpi_report,
    tag_conversation_sales_outcome,
)
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    AuthorLead,
    ChannelType,
    ContentTemplate,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    OutboundDispatch,
    PublishPlanStatus,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.poc_runner import run_offline_poc_suite
from app.core.sync import handle_chatwoot_message_webhook, observe_personal_messenger_event, resolve_conversation_inbox_type
from app.core.worker import is_connector_outbound_target, worker_manager
from app.db import SessionLocal, get_db
from app.supervisor import supervisor
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient
from app.transport.playwright_facebook import GroupPlaywrightDriver

router = APIRouter()


def require_web_inbox_read(request: Request, db: Session = Depends(get_db)) -> DeskPrincipal:
    return resolve_web_inbox_principal(request, db)


def require_web_inbox_post_read(request: Request, db: Session = Depends(get_db)) -> DeskPrincipal:
    """Authenticate POST-body read endpoints with existing web auth, same-origin, and CSRF guards."""
    principal = authenticate_desk_principal(request, db, is_mutation=True)
    ensure_principal_permission(principal, "view")
    return principal


class ConversationHistorySearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=200)
    cursor: str | None = Field(default=None, max_length=512)
    limit: int = Field(default=20, ge=1, le=50)
    scan_limit: int = Field(default=400, ge=1, le=1000)


class GroupScanSimulatePayload(BaseModel):
    group_id: str = "grp_sv"
    account_id: str = "acc_sale_1"
    fb_post_id: str | None = None
    author_id: str | None = "fb_user_991"
    author_name: str | None = "Nguyễn Văn A"
    content_text: str = "Cần tìm máy tầm 10tr học kế toán, pin ổn, có phím số càng tốt"


class PancakeKBProcessPayload(BaseModel):
    conversations: list[dict[str, Any]] = []
    train_ratio: float = 0.70


def _redirect_with_flash(target: str, msg: str, kind: str = "ok") -> RedirectResponse:
    safe = safe_redirect_path(target, fallback="/")
    sep = "&" if "?" in safe else "?"
    return RedirectResponse(
        url=f"{safe}{sep}msg={quote(msg)}&kind={quote(kind)}",
        status_code=303,
    )


@router.get("/health")
def health_check(db: Session = Depends(get_db)) -> dict[str, Any]:
    catalog_version = "unavailable"
    catalog_stale = True
    sellable_count = 0
    catalog_error: str | None = None
    try:
        snap = catalog_adapter.get_snapshot()
        catalog_version = snap.snapshot_version
        catalog_stale = catalog_adapter.is_stale()
        sellable_count = len(catalog_adapter.get_sellable_items(limit=100))
    except Exception as exc:
        catalog_error = str(exc)[:200]
    res: dict[str, Any] = {
        "status": "ok",
        "stop_all": is_stop_all_enabled(db),
        "catalog_version": catalog_version,
        "catalog_stale": catalog_stale,
        "sellable_skus_count": sellable_count,
        "policy_version": catalog_adapter.policy_version,
    }
    if catalog_error:
        res["catalog_error"] = catalog_error
    return res


# ==================== Playwright Browser Login Control ====================


@router.get("/api/accounts/browser-status")
def list_accounts_browser_status(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )
    return {
        "ok": True,
        "accounts": [supervisor.get_account_session_state(a.id) for a in accounts],
    }


def _make_checkpoint_callback() -> Any:
    def _on_checkpoint(acc_id: str, url: str) -> None:
        with SessionLocal() as s:
            mark_account_checkpoint(s, account_id=acc_id, reason=f"Playwright login detected checkpoint: {url}")

    return _on_checkpoint


@router.post("/api/accounts/{account_id}/browser/open")
def open_account_browser_endpoint(
    request: Request,
    account_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")

    ok, detail = supervisor.open_account_login_browser(
        account_id=acc.id,
        account_name=acc.name or acc.id,
        persona_id=acc.persona_id or "sale_1",
        group_mode=acc.group_mode,
        messenger_mode=acc.messenger_mode,
        on_checkpoint_detected=_make_checkpoint_callback(),
    )
    if ok and not settings.offline_test_mode and not is_stop_all_enabled(db):
        from app.core.models import SystemFlag
        from app.hunting import shift

        if acc.group_mode in shift.SCAN_MODES:
            flag_row = db.get(SystemFlag, "WORKER_AUTO_SCAN_ENABLED")
            if flag_row is None or str(flag_row.value or "").strip().upper() != "FALSE":
                worker_manager.start()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": ok, "account_id": acc.id, "detail": detail}
    if not ok:
        return _redirect_with_flash("/accounts", f"Không thể mở trình duyệt cho {acc.name}: {detail}", kind="danger")
    return _redirect_with_flash(
        "/accounts",
        f"Đã mở cửa sổ Chrome cho {acc.name}. Hãy đăng nhập Facebook trên cửa sổ vừa hiện ra — hệ thống sẽ tự xác nhận.",
        kind="info",
    )


@router.post("/api/accounts/{account_id}/browser/close")
def close_account_browser_endpoint(
    request: Request,
    account_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    ok, detail = supervisor.close_account_browser(acc.id)
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": ok, "account_id": acc.id, "detail": detail}
    return _redirect_with_flash("/accounts", f"Đã đóng cửa sổ Chrome của {acc.name}.", kind="ok")


@router.post("/api/accounts/{account_id}/launch-browser")
def launch_account_browser_profile_endpoint(
    request: Request,
    account_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Backwards-compatible alias delegating to the Playwright login browser launcher."""
    return open_account_browser_endpoint(
        request=request,
        account_id=account_id,
        csrf_token=csrf_token,
        _auth=_auth,
        db=db,
    )


# ==================== System & Account Controls ====================


@router.post("/api/system/stop-all")
def toggle_stop_all_endpoint(
    request: Request,
    enabled: bool = Form(...),
    stop_version: str = Form(""),
    redirect_to: str = Form("/"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        set_stop_all(db, enabled=enabled, actor="admin_ui", expected_version=None if enabled else stop_version)
    except ValueError:
        db.rollback()
        return _redirect_with_flash(redirect_to, "Trạng thái đã đổi. Kiểm tra lại trước khi cho phép gửi.", kind="warn")
    msg = (
        "Đã bật chế độ Tạm dừng toàn hệ thống."
        if enabled
        else "Đã tắt chế độ Tạm dừng — hệ thống được phép chạy theo cấu hình từng tài khoản."
    )
    from app.core.realtime_bus import publish_inbox_event

    publish_inbox_event(source="stop_all", imported=0)
    return _redirect_with_flash(redirect_to, msg, kind="warn" if enabled else "ok")


@router.post("/api/accounts/{account_id}/toggle-stop")
def toggle_account_stop_endpoint(
    request: Request,
    account_id: str,
    stop_flag: bool = Form(...),
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        set_account_stop_flag(db, account_id=account_id, stop_flag=stop_flag, actor="admin_ui")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    from app.core.desk_sync import record_desk_sync_event

    record_desk_sync_event(
        db,
        event_type="system.updated",
        account_id=account_id,
        entity_id=account_id,
        source="account_stop",
        payload={"account_id": account_id, "stop_flag": bool(stop_flag)},
        commit=True,
        defer_broadcast=True,
    )
    msg = f"Đã {'tạm dừng' if stop_flag else 'cho chạy lại'} tài khoản {account_id}."
    return _redirect_with_flash(redirect_to, msg, kind="warn" if stop_flag else "ok")


@router.post("/api/accounts/{account_id}/mode")
def update_account_mode_endpoint(
    request: Request,
    account_id: str,
    group_mode: str = Form(...),
    messenger_mode: str = Form(...),
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    valid_group_modes = {m.value for m in GroupMode}
    valid_messenger_modes = {m.value for m in MessengerMode}
    if group_mode not in valid_group_modes:
        raise HTTPException(status_code=400, detail=f"Invalid group_mode: {group_mode}")
    if messenger_mode not in valid_messenger_modes:
        raise HTTPException(status_code=400, detail=f"Invalid messenger_mode: {messenger_mode}")

    acc = db.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(read=False, key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    acc.group_mode = group_mode
    acc.messenger_mode = messenger_mode
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(
        topic="accounts",
        event_type="account_mode_updated",
        data={"account_id": acc.id, "group_mode": acc.group_mode, "messenger_mode": acc.messenger_mode},
    )
    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "account_id": acc.id,
            "name": acc.name or acc.id,
            "group_mode": acc.group_mode,
            "messenger_mode": acc.messenger_mode,
        }
    return _redirect_with_flash(redirect_to, f"Đã cập nhật chế độ hoạt động cho {acc.name or acc.id}.", kind="ok")


@router.post("/api/accounts/bulk-action")
def bulk_accounts_action_endpoint(
    request: Request,
    action: str = Form(...),
    group_mode: str = Form(""),
    messenger_mode: str = Form(""),
    account_ids_csv: str = Form(""),
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Fleet bulk action for multi-Sale orchestration with strict busy-task & NEEDS_HUMAN_AUTH guards."""
    from app.core.realtime_bus import publish_realtime_event

    verify_admin_form_csrf(request, csrf_token)
    clean_action = (action or "").strip()
    allowed_actions = {
        "close_idle_browsers",
        "set_modes",
        "reset_all_quotas",
        "pause_all_sales",
        "resume_stopped_sales",
    }
    if clean_action not in allowed_actions:
        raise HTTPException(status_code=400, detail=f"Hành động hàng loạt không hợp lệ: {clean_action}")

    q = db.query(Account).filter(Account.channel_type == ChannelType.PERSONAL.value)
    target_ids = [s.strip() for s in account_ids_csv.split(",") if s.strip()]
    if target_ids:
        q = q.filter(Account.id.in_(target_ids))
    accounts = q.order_by(Account.id).all()

    affected = 0
    skipped_busy = 0
    skipped_auth = 0
    msg = ""

    if clean_action == "close_idle_browsers":
        busy_ids = {
            row[0]
            for row in db.query(Task.account_id)
            .filter(Task.status.in_([TaskStatus.LEASED.value, TaskStatus.SENDING.value]))
            .distinct()
            .all()
        }
        for acc in accounts:
            st = supervisor.get_account_session_state(acc.id)
            if not st.get("browser_running"):
                continue
            if acc.id in busy_ids:
                skipped_busy += 1
                continue
            ok, _detail = supervisor.close_account_browser(acc.id)
            if ok:
                affected += 1
        msg = f"Đã đóng {affected} cửa sổ Chrome rảnh để giải phóng RAM" + (
            f" (giữ lại {skipped_busy} Chrome đang chạy tác vụ)." if skipped_busy else "."
        )
    elif clean_action == "set_modes":
        valid_gm = {m.value for m in GroupMode}
        valid_mm = {m.value for m in MessengerMode}
        clean_gm = group_mode.strip()
        clean_mm = messenger_mode.strip()
        if clean_gm and clean_gm not in valid_gm:
            raise HTTPException(status_code=400, detail=f"Invalid group_mode: {clean_gm}")
        if clean_mm and clean_mm not in valid_mm:
            raise HTTPException(status_code=400, detail=f"Invalid messenger_mode: {clean_mm}")
        for acc in accounts:
            if clean_gm:
                acc.group_mode = clean_gm
            if clean_mm:
                acc.messenger_mode = clean_mm
            affected += 1
        db.commit()
        msg = f"Đã áp dụng chế độ mới cho {affected} nick Sale."
    elif clean_action == "reset_all_quotas":
        for acc in accounts:
            acc.comments_sent_today = 0
            acc.posts_sent_today = 0
            affected += 1
        db.commit()
        msg = f"Đã đặt lại bộ đếm lưu sẵn cho {affected} Sale. Các lượt gửi trong lịch sử vẫn được tính."
    elif clean_action == "pause_all_sales":
        for acc in accounts:
            if not acc.stop_flag:
                acc.stop_flag = True
                affected += 1
        db.commit()
        msg = f"Đã tạm dừng an toàn {affected} nick Sale."
    elif clean_action == "resume_stopped_sales":
        for acc in accounts:
            if acc.status == AccountStatus.NEEDS_HUMAN_AUTH.value:
                skipped_auth += 1
                continue
            if acc.stop_flag and acc.status == AccountStatus.ACTIVE.value:
                acc.stop_flag = False
                affected += 1
        db.commit()
        msg = f"Đã bật chạy lại {affected} nick Sale đang tạm dừng" + (
            f" (giữ nguyên {skipped_auth} nick đang cần xác minh Checkpoint/2FA tay)." if skipped_auth else "."
        )

    publish_realtime_event(
        topic="accounts",
        event_type="bulk_action",
        data={"action": clean_action, "affected": affected},
    )
    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "action": clean_action,
            "affected": affected,
            "skipped_busy": skipped_busy,
            "skipped_auth": skipped_auth,
            "message": msg,
        }
    return _redirect_with_flash(redirect_to, msg, kind="ok")


@router.post("/api/accounts/{account_id}/settings")
def update_account_settings_endpoint(
    request: Request,
    account_id: str,
    name: str = Form(...),
    persona_id: str = Form("sale_1"),
    chatwoot_inbox_id: str = Form(""),
    max_comments_per_hour: int | None = Form(None, ge=1, le=COMMENT_HOURLY_CAP),
    max_comments_per_day: int | None = Form(None, ge=1, le=COMMENT_DAILY_CAP),
    max_posts_per_day: int = Form(2),
    min_action_gap_seconds: int | None = Form(None, ge=30, le=3600),
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")

    cleaned_name = name.strip()[:120]
    if not cleaned_name:
        return _redirect_with_flash(redirect_to, "Tên hiển thị tài khoản không được để trống.", kind="danger")

    allowed_personas = {"sale_1", "sale_2", "sale_3", "sale_4", "sale_5"}
    if persona_id not in allowed_personas:
        return _redirect_with_flash(redirect_to, f"Phong cách Sale không hợp lệ: {persona_id}", kind="danger")

    parsed_inbox_id = acc.chatwoot_inbox_id
    inbox_raw = chatwoot_inbox_id.strip()
    if inbox_raw:
        try:
            inbox_num = int(inbox_raw)
            if inbox_num <= 0:
                raise ValueError("Inbox ID must be > 0")
            conflict = (
                db.query(Account)
                .filter(Account.chatwoot_inbox_id == inbox_num, Account.id != acc.id)
                .first()
            )
            if conflict is not None:
                return _redirect_with_flash(
                    redirect_to,
                    f"Chatwoot Inbox #{inbox_num} đang được gán cho tài khoản {conflict.id}.",
                    kind="danger",
                )
            parsed_inbox_id = inbox_num
        except ValueError:
            return _redirect_with_flash(redirect_to, "Chatwoot Inbox ID phải là số nguyên dương.", kind="danger")

    acc.name = cleaned_name
    acc.persona_id = persona_id
    acc.chatwoot_inbox_id = parsed_inbox_id
    acc.max_comments_per_hour = max_comments_per_hour or acc.max_comments_per_hour
    acc.max_comments_per_day = max_comments_per_day or acc.max_comments_per_day
    acc.max_posts_per_day = max(0, min(10, int(max_posts_per_day)))
    if min_action_gap_seconds is not None:
        acc.min_action_gap_seconds = min_action_gap_seconds
    db.commit()

    if acc.channel_type == ChannelType.PERSONAL.value:
        supervisor.ensure_account_profile_initialized(
            account_id=acc.id,
            account_name=acc.name,
            persona_id=acc.persona_id,
            group_mode=acc.group_mode,
            messenger_mode=acc.messenger_mode,
        )

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "account_id": acc.id,
            "name": acc.name,
            "persona_id": acc.persona_id,
            "chatwoot_inbox_id": acc.chatwoot_inbox_id,
            "max_comments_per_hour": acc.max_comments_per_hour,
            "max_comments_per_day": acc.max_comments_per_day,
        }
    return _redirect_with_flash(redirect_to, f"Đã lưu cài đặt chi tiết cho {acc.name}.", kind="ok")


@router.post("/api/accounts/add")
def add_sale_account_endpoint(
    request: Request,
    name: str = Form(...),
    persona_id: str = Form("sale_1"),
    chatwoot_inbox_id: str = Form(""),
    group_mode: str = Form("SHADOW"),
    messenger_mode: str = Form("AI_DRAFT"),
    max_comments_per_hour: int | None = Form(None, ge=1, le=COMMENT_HOURLY_CAP),
    max_comments_per_day: int | None = Form(None, ge=1, le=COMMENT_DAILY_CAP),
    max_posts_per_day: int = Form(2),
    min_action_gap_seconds: int = Form(180),
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    cleaned_name = name.strip()[:120]
    if not cleaned_name:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail="Tên nick Facebook Sale không được để trống.")
        return _redirect_with_flash(redirect_to, "Tên nick Facebook Sale không được để trống.", kind="danger")

    allowed_personas = {"sale_1", "sale_2", "sale_3", "sale_4", "sale_5"}
    clean_persona = persona_id if persona_id in allowed_personas else "sale_1"

    valid_group_modes = {m.value for m in GroupMode}
    valid_messenger_modes = {m.value for m in MessengerMode}
    clean_group_mode = group_mode if group_mode in valid_group_modes else GroupMode.SHADOW.value
    clean_messenger_mode = messenger_mode if messenger_mode in valid_messenger_modes else MessengerMode.AI_DRAFT.value

    parsed_inbox_id: int | None = None
    inbox_raw = chatwoot_inbox_id.strip()
    if inbox_raw:
        try:
            inbox_num = int(inbox_raw)
            if inbox_num <= 0:
                raise ValueError("Inbox ID must be > 0")
            conflict = db.query(Account).filter(Account.chatwoot_inbox_id == inbox_num).first()
            if conflict is not None:
                err = f"Chatwoot Inbox #{inbox_num} đang được gán cho tài khoản {conflict.id}."
                if "application/json" in (request.headers.get("Accept") or ""):
                    raise HTTPException(status_code=409, detail=err)
                return _redirect_with_flash(redirect_to, err, kind="danger")
            parsed_inbox_id = inbox_num
        except ValueError:
            if "application/json" in (request.headers.get("Accept") or ""):
                raise HTTPException(status_code=400, detail="Chatwoot Inbox ID phải là số nguyên dương.")
            return _redirect_with_flash(redirect_to, "Chatwoot Inbox ID phải là số nguyên dương.", kind="danger")

    existing_ids = {
        row[0]
        for row in db.query(Account.id).filter(Account.channel_type == ChannelType.PERSONAL.value).all()
    }
    next_num = 1
    while f"acc_sale_{next_num}" in existing_ids:
        next_num += 1
    new_account_id = f"acc_sale_{next_num}"

    acc = Account(
        id=new_account_id,
        channel_type=ChannelType.PERSONAL.value,
        name=cleaned_name,
        persona_id=clean_persona,
        status=AccountStatus.ACTIVE.value,
        group_mode=clean_group_mode,
        messenger_mode=clean_messenger_mode,
        chatwoot_inbox_id=parsed_inbox_id,
        max_comments_per_hour=max_comments_per_hour or settings.default_max_comments_per_hour,
        max_comments_per_day=max_comments_per_day or settings.default_max_comments_per_day,
        max_posts_per_day=max(0, min(10, int(max_posts_per_day))),
        min_action_gap_seconds=max(30, min(3600, int(min_action_gap_seconds))),
        stop_flag=False,
        created_at=utcnow(),
    )
    db.add(acc)
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=new_account_id,
            action="SALE_ACCOUNT_ADDED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "name": cleaned_name,
                    "persona_id": clean_persona,
                    "chatwoot_inbox_id": parsed_inbox_id,
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()

    supervisor.ensure_account_profile_initialized(
        account_id=acc.id,
        account_name=acc.name or acc.id,
        persona_id=acc.persona_id or "sale_1",
        group_mode=acc.group_mode,
        messenger_mode=acc.messenger_mode,
    )

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "account_id": acc.id,
            "name": acc.name,
            "persona_id": acc.persona_id,
            "chatwoot_inbox_id": acc.chatwoot_inbox_id,
        }
    return _redirect_with_flash(
        redirect_to,
        f"Đã thêm nick Facebook Sale mới '{acc.name}' ({acc.id}). Bấm 'Mở Chrome đăng nhập Facebook' để đăng nhập!",
        kind="ok",
    )


@router.post("/api/system/post-restore-quarantine")
def run_quarantine_endpoint(
    request: Request,
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    count = post_restore_quarantine(db, enforce_stop_all=True)
    from app.core.realtime_bus import publish_inbox_event

    publish_inbox_event(source="post_restore_quarantine", imported=0)
    return _redirect_with_flash(
        redirect_to,
        f"Đã bật Tạm dừng khẩn cấp và cách ly {count} tác vụ cũ.",
        kind="warn",
    )


_CATALOG_BRAND_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Dell", ("dell", "latitude", "inspiron", "xps", "vostro", "precision", "alienware")),
    ("Lenovo", ("lenovo", "thinkpad", "thinkbook", "legion", "ideapad", "loq", "yoga")),
    ("HP", ("hp ", "hp-", "elitebook", "probook", "zbook", "pavilion", "victus", "omen", "envy", "spectre")),
    ("Asus", ("asus", "vivobook", "zenbook", "tuf", "rog", "expertbook", "strix", "zephyrus")),
    ("Acer", ("acer", "nitro", "predator", "swift", "aspire", "helios")),
    ("MSI", ("msi", "katana", "cyborg", "stealth", "thin", "crosshair", "vector", "prestige", "modern")),
    ("Apple / MacBook", ("macbook", "apple", "m1", "m2", "m3", "m4")),
    ("Surface", ("surface",)),
    ("LG", ("lg gram", "lg ")),
    ("Gigabyte", ("gigabyte", "aorus")),
    ("Razer", ("razer", "blade")),
)


def infer_catalog_brand(model_name: str, sku: str = "") -> str:
    hay = f" {(model_name or '').lower()} {(sku or '').lower()} "
    for brand_label, tokens in _CATALOG_BRAND_PATTERNS:
        if any(tok in hay for tok in tokens):
            return brand_label
    return "Khác"


def _release_same_post_author_retry_reservation(
    db: Session,
    *,
    account_id: str,
    fb_post_id: str,
    stable_author_id: str,
    actor: str = "owner_ui",
) -> bool:
    """
    Operator-verified retry release: if an earlier attempt on the EXACT same `(account_id, fb_post_id)`
    failed/uncertain/cancelled after reserving `AuthorLead`, release only that exact same-post
    reservation so the operator's explicit retry isn't immediately self-blocked by F2 cooldown.
    Never touches reservations belonging to a different post or different account.
    """
    lead = db.get(AuthorLead, stable_author_id)
    if (
        lead is None
        or lead.last_commented_at is None
        or lead.last_commented_by_account_id != account_id
        or lead.last_commented_post_id != fb_post_id
    ):
        return False
    lead.last_commented_at = None
    db.add(
        AuditLog(
            actor=actor,
            account_id=account_id,
            action="OPERATOR_RETRY_AUTHOR_RELEASE",
            result="RELEASED",
            details_json=json.dumps(
                {
                    "author_id": stable_author_id,
                    "fb_post_id": fb_post_id,
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    return True


def _humanize_publish_create_error(raw: str) -> str:
    low = (raw or "").lower()
    if "stop_all is active" in low or "is stopped" in low:
        return "Tài khoản đang tạm dừng hoặc hệ thống đang bật STOP_ALL. Hãy bấm 'Bật cho phép chạy' trên thanh trên cùng trước."
    if "not allowed to enqueue group_post" in low:
        return "Nick Sale đang ở chế độ Nháp/Tắt nên chưa được phép đăng bài Group. Hãy vào mục Tài khoản (hoặc Săn khách) bật chế độ 'Tự động gửi (AI_AUTO)' cho nick này."
    if "allow_post=false" in low:
        return "Group này đang tắt quyền 'Cho đăng bài'. Hãy vào Săn khách → tab Danh sách Group và tích bật 'Đăng bài' cho Group này."
    if "not assigned to group" in low:
        return "Nick Sale bạn chọn không được phân công phụ trách Group này. Hãy chọn đúng nick Sale phụ trách Group hoặc đổi phân công Group."
    if "not found" in low:
        return f"Không tìm thấy dữ liệu đích/tài khoản ({raw})."
    return raw


@router.get("/api/catalog/search")
def search_catalog_items_endpoint(
    q: str = "",
    brand: str = "",
    price_range: str = "",
    limit: int = 8,
    offset: int = 0,
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    """Search & filter in-stock (CON_HANG) catalog items without rendering all products at once."""
    all_items = catalog_adapter.get_sellable_items(limit=500)
    brands_set: set[str] = set()
    enriched: list[tuple[Any, str]] = []
    for it in all_items:
        b = infer_catalog_brand(it.model_name, it.sku)
        brands_set.add(b)
        enriched.append((it, b))

    clean_q = q.strip().lower()
    tokens = [tok for tok in clean_q.split() if tok]
    clean_brand = brand.strip().lower()
    clean_price = price_range.strip().lower()

    matched: list[dict[str, Any]] = []
    for it, b in enriched:
        if clean_brand and b.lower() != clean_brand:
            continue
        p = int(it.price_vnd or 0)
        if clean_price == "under_10" and p >= 10_000_000:
            continue
        if clean_price == "10_15" and not (10_000_000 <= p <= 15_000_000):
            continue
        if clean_price == "15_20" and not (15_000_000 < p <= 20_000_000):
            continue
        if clean_price == "over_20" and p <= 20_000_000:
            continue
        if tokens:
            hay = f"{it.model_name} {it.sku} {it.specs_summary} {it.battery_test or ''} {b} {p}".lower()
            if not all(tok in hay for tok in tokens):
                continue
        matched.append(
            {
                "sku": it.sku,
                "model_name": it.model_name,
                "brand": b,
                "specs_summary": it.specs_summary,
                "price_vnd": p,
                "battery_test": it.battery_test or "",
                "warranty_note": it.warranty_note or "",
            }
        )

    safe_limit = max(1, min(30, int(limit)))
    safe_offset = max(0, int(offset))
    page_items = matched[safe_offset : safe_offset + safe_limit]
    return {
        "ok": True,
        "stale": catalog_adapter.is_stale(),
        "total_in_stock": len(all_items),
        "total_matched": len(matched),
        "offset": safe_offset,
        "limit": safe_limit,
        "brands": sorted(brands_set),
        "items": page_items,
    }


def _reload_all_catalog_adapters() -> None:
    from app.core.worker import worker_manager

    catalog_adapter.reload_from_settings()
    worker_adapter = worker_manager.orchestrator.catalog_adapter
    if worker_adapter is not catalog_adapter:
        worker_adapter.reload_from_settings()


@router.post("/api/catalog/refresh")
def refresh_catalog_endpoint(
    request: Request,
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    _reload_all_catalog_adapters()
    snap = catalog_adapter.prepare_snapshot(force_refresh=True)
    if snap is None or catalog_adapter.is_stale():
        return _redirect_with_flash(
            redirect_to,
            "Không thể làm mới kho máy từ nguồn cấu hình. Kiểm tra file CSV / Google Sheets trong .env.",
            kind="danger",
        )
    return _redirect_with_flash(
        redirect_to,
        f"Đã làm mới kho máy thành công ({len(catalog_adapter.get_sellable_items(limit=200))} máy sẵn hàng).",
        kind="ok",
    )


@router.post("/api/tasks/{task_id}/resolve-uncertain")
def resolve_uncertain_task_endpoint(
    request: Request,
    task_id: str,
    resolution: str = Form(...),
    expected_status: str = Form(...),
    expected_generation: int = Form(..., ge=0),
    external_msg_id: str = Form("", max_length=128),
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if resolution not in (
        TaskStatus.SUCCEEDED.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED_STALE.value,
    ):
        raise HTTPException(status_code=400, detail="Invalid resolution status")
    if expected_status not in (TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value):
        raise HTTPException(400, "Chỉ đối soát tác vụ chưa rõ kết quả hoặc bị cách ly sau khôi phục.")
    changed = db.scalar(
        update(Task)
        .where(Task.id == task_id, Task.status == expected_status, Task.lease_generation == expected_generation)
        .values(status=resolution, completed_at=utcnow(), error_message=None)
        .returning(Task.id)
    )
    if not changed:
        db.rollback()
        raise HTTPException(409, "Tác vụ đã thay đổi. Tải lại trang để kiểm tra kết quả.")
    delivery = {
        TaskStatus.SUCCEEDED.value: "sent",
        TaskStatus.FAILED.value: "failed",
        TaskStatus.CANCELLED_STALE.value: "cancelled",
    }[resolution]
    dispatches = db.scalars(select(OutboundDispatch).where(OutboundDispatch.task_id == task_id).with_for_update()).all()
    if delivery == "sent" and task.type == TaskType.MESSENGER_SEND.value:
        if len(dispatches) != 1 or dispatches[0].account_id != task.account_id:
            db.rollback()
            raise HTTPException(409, "Không xác định được bản ghi gửi của tài khoản.")
        receipt = (external_msg_id or "").strip()
        saved = (dispatches[0].external_msg_id or "").strip()
        if saved and receipt and saved != receipt:
            db.rollback()
            raise HTTPException(409, "Mã tin nhắn không khớp bản ghi đã lưu.")
        receipt = saved or receipt
        if receipt.lower() in ("", "none", "null", "undefined") or any(ch.isspace() for ch in receipt):
            db.rollback()
            raise HTTPException(422, "Cần mã tin nhắn đã đối chiếu trên kênh gốc.")
        dispatches[0].external_msg_id = receipt
    for dispatch in dispatches:
        if delivery in ("failed", "cancelled") and (dispatch.external_msg_id or "").strip():
            db.rollback()
            raise HTTPException(
                409,
                "Tác vụ đã có biên nhận tin nhắn trên kênh gốc — chỉ có thể đối soát là Đã gửi thành công.",
            )
        if dispatch.delivery_status not in ("queued", "sending", "uncertain", delivery):
            db.rollback()
            raise HTTPException(409, "Kết quả khác với xác nhận đã lưu. Kiểm tra lại trên kênh gốc.")
        dispatch.delivery_status = delivery
    db.add(AuditLog(
        actor="admin_ui", action="RESOLVE_UNCERTAIN", account_id=task.account_id, task_id=task_id,
        result=resolution, details_json=json.dumps({"previous_status": expected_status, "generation": expected_generation}),
    ))
    from sqlalchemy.exc import IntegrityError

    try:
        if task.type == TaskType.MESSENGER_SEND.value:
            from app.core.desk_sync import record_desk_sync_event

            local_mid = None
            try:
                tp = json.loads(task.payload_json or "{}")
                if isinstance(tp, dict):
                    local_mid = tp.get("local_message_id")
            except Exception:
                local_mid = None
            record_desk_sync_event(
                db,
                event_type="delivery.updated",
                conversation_id=task.conversation_id,
                account_id=task.account_id,
                entity_id=task.id,
                source="resolve_uncertain",
                payload={
                    "task_id": task.id,
                    "message_id": local_mid,
                    "delivery_status": delivery,
                    "resolution": resolution,
                },
                commit=False,
                defer_broadcast=True,
            )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Không thể lưu biên nhận. Kiểm tra mã trùng trên tài khoản.") from exc
    return _redirect_with_flash(redirect_to, f"Đã đối soát tác vụ {task.id} → {resolution}.", kind="ok")


# ==================== Groups, Leads & Approval ====================


@router.post("/api/groups/add")
def add_group_endpoint(
    request: Request,
    name: str = Form(...),
    fb_group_id: str = Form(...),
    assigned_account_id: str = Form("acc_sale_1"),
    allow_comment: bool = Form(False),
    allow_post: bool = Form(False),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    raw = fb_group_id.strip()
    m_url = re.search(r"facebook\.com/groups/([^/?#]+)", raw)
    normalized_fb_id = m_url.group(1) if m_url else raw
    if not normalized_fb_id:
        raise HTTPException(status_code=400, detail="Thiếu ID hoặc link Group Facebook")

    resolved_assigned_id: str | None = None
    clean_assign = (assigned_account_id or "").strip()
    if clean_assign and clean_assign != "SHARED_ALL":
        acc = db.get(Account, clean_assign)
        if not acc:
            raise HTTPException(status_code=404, detail="Assigned account not found")
        resolved_assigned_id = acc.id

    existing = db.query(FacebookGroup).filter(FacebookGroup.fb_group_id == normalized_fb_id).first()
    if existing is not None:
        existing.name = name.strip()[:250] or existing.name
        existing.assigned_account_id = resolved_assigned_id
        existing.allow_comment = bool(allow_comment)
        existing.allow_post = bool(allow_post)
        db.commit()
        return _redirect_with_flash("/leads?tab=groups", f"Đã cập nhật thông tin nhóm {existing.name}.", kind="ok")

    slug = re.sub(r"[^a-zA-Z0-9]+", "_", normalized_fb_id).strip("_")[:36] or uuid.uuid4().hex[:8]
    internal_id = f"grp_{slug}"
    if db.get(FacebookGroup, internal_id) is not None:
        internal_id = f"grp_{uuid.uuid4().hex[:8]}"

    db.add(
        FacebookGroup(
            id=internal_id,
            fb_group_id=normalized_fb_id[:120],
            name=name.strip()[:250] or f"Group {normalized_fb_id}",
            assigned_account_id=resolved_assigned_id,
            allow_comment=bool(allow_comment),
            allow_post=bool(allow_post),
            created_at=utcnow(),
        )
    )
    db.commit()
    return _redirect_with_flash("/leads?tab=groups", f"Đã thêm nhóm {name.strip()} thành công.", kind="ok")


@router.post("/api/groups/bulk-add")
def bulk_add_groups_endpoint(
    request: Request,
    groups_text: str = Form(...),
    assigned_account_id: str = Form("AUTO_DISTRIBUTE"),
    allow_comment: bool = Form(True),
    allow_post: bool = Form(True),
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    lines = [ln.strip() for ln in groups_text.splitlines() if ln.strip()]
    if not lines:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail="Danh sách Group không được để trống.")
        return _redirect_with_flash(redirect_to, "Hãy dán ít nhất 1 link hoặc ID Group Facebook.", kind="warn")

    target_accounts: list[Account] = []
    if assigned_account_id == "AUTO_DISTRIBUTE":
        target_accounts = (
            db.query(Account)
            .filter(
                Account.channel_type == ChannelType.PERSONAL.value,
                Account.stop_flag.is_(False),
                Account.status == AccountStatus.ACTIVE.value,
            )
            .order_by(Account.id)
            .all()
        )
        if not target_accounts:
            target_accounts = (
                db.query(Account)
                .filter(Account.channel_type == ChannelType.PERSONAL.value)
                .order_by(Account.id)
                .all()
            )
    else:
        acc = db.get(Account, assigned_account_id)
        if acc is None:
            raise HTTPException(status_code=404, detail="Assigned account not found")
        target_accounts = [acc]

    if not target_accounts:
        return _redirect_with_flash(redirect_to, "Chưa có nick Sale nào để gán Group.", kind="danger")

    # Start round-robin from the account currently holding the fewest groups
    group_counts: dict[str, int] = {
        a.id: db.query(FacebookGroup).filter(FacebookGroup.assigned_account_id == a.id).count()
        for a in target_accounts
    }
    added_ids: list[str] = []
    skipped_duplicates = 0
    seen_fb_ids: set[str] = set()
    seen_internal_ids: set[str] = set()

    for line in lines:
        custom_name: str | None = None
        raw_ref = line
        if "|" in line:
            parts = [p.strip() for p in line.split("|", 1)]
            if parts[0] and parts[1]:
                custom_name = parts[0][:250]
                raw_ref = parts[1]

        m_url = re.search(r"facebook\.com/groups/([^/?#\s]+)", raw_ref)
        normalized_fb_id = (m_url.group(1) if m_url else raw_ref.split()[0]).strip().strip("/")
        if not normalized_fb_id:
            continue

        if normalized_fb_id in seen_fb_ids:
            skipped_duplicates += 1
            continue

        existing = db.query(FacebookGroup).filter(FacebookGroup.fb_group_id == normalized_fb_id).first()
        if existing is not None:
            seen_fb_ids.add(normalized_fb_id)
            skipped_duplicates += 1
            continue

        seen_fb_ids.add(normalized_fb_id)
        chosen_acc = min(target_accounts, key=lambda a: (group_counts.get(a.id, 0), a.id))
        group_counts[chosen_acc.id] = group_counts.get(chosen_acc.id, 0) + 1

        slug = re.sub(r"[^a-zA-Z0-9]+", "_", normalized_fb_id).strip("_")[:36] or uuid.uuid4().hex[:8]
        internal_id = f"grp_{slug}"
        if internal_id in seen_internal_ids or db.get(FacebookGroup, internal_id) is not None:
            internal_id = f"grp_{uuid.uuid4().hex[:8]}"
        seen_internal_ids.add(internal_id)

        db.add(
            FacebookGroup(
                id=internal_id,
                fb_group_id=normalized_fb_id[:120],
                name=custom_name or f"Group {normalized_fb_id}",
                assigned_account_id=chosen_acc.id,
                allow_comment=bool(allow_comment),
                allow_post=bool(allow_post),
                created_at=utcnow(),
            )
        )
        added_ids.append(internal_id)

    db.add(
        AuditLog(
            actor="owner_ui",
            action="GROUPS_BULK_ADDED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "added_count": len(added_ids),
                    "skipped_duplicates": skipped_duplicates,
                    "assigned_mode": assigned_account_id,
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()

    msg = f"Đã nhập thêm {len(added_ids)} Group Facebook"
    if skipped_duplicates:
        msg += f" (bỏ qua {skipped_duplicates} Group đã tồn tại)"
    if assigned_account_id == "AUTO_DISTRIBUTE":
        msg += f" và tự chia đều cho {len(target_accounts)} nick Sale."
    else:
        msg += f" cho {target_accounts[0].name or target_accounts[0].id}."

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "added_count": len(added_ids),
            "added_ids": added_ids,
            "skipped_duplicates": skipped_duplicates,
        }
    return _redirect_with_flash(redirect_to, msg, kind="ok" if added_ids else "info")


@router.post("/api/groups/{group_id}/delete")
def delete_group_endpoint(
    request: Request,
    group_id: str,
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    grp = db.get(FacebookGroup, group_id)
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")

    active_sending = (
        db.query(Task)
        .filter(
            Task.status == TaskStatus.SENDING.value,
            Task.payload_json.contains(grp.id),
        )
        .first()
    )
    if active_sending is not None:
        err = f"Không thể xóa nhóm '{grp.name}' vì đang có tác vụ {active_sending.id} ở trạng thái SENDING."
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=409, detail=err)
        return _redirect_with_flash(redirect_to, err, kind="danger")

    grp_name = grp.name
    db.delete(grp)
    db.add(
        AuditLog(
            actor="owner_ui",
            action="GROUP_DELETED",
            result="SUCCEEDED",
            details_json=json.dumps({"group_id": group_id, "name": grp_name}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_group_id": group_id}
    return _redirect_with_flash(redirect_to, f"Đã xóa Group '{grp_name}'.", kind="ok")


@router.post("/api/groups/simulate-scan")
def simulate_group_scan_endpoint(
    payload: GroupScanSimulatePayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_adapter)
    post_id = payload.fb_post_id or f"P_{uuid.uuid4().hex[:8]}"
    post, task = pipeline.process_scanned_post(
        db,
        group_id=payload.group_id,
        account_id=payload.account_id,
        fb_post_id=post_id,
        author_id=payload.author_id,
        author_name=payload.author_name,
        content_text=payload.content_text,
    )
    return {
        "discovered_post_id": post.id,
        "fb_post_id": post.fb_post_id,
        "status": post.status,
        "lead_score": post.lead_score,
        "rendered_comment_text": post.rendered_comment_text,
        "created_task_id": task.id if task else None,
    }


@router.post("/api/groups/simulate-scan-form")
def simulate_group_scan_form_endpoint(
    request: Request,
    group_id: str = Form("grp_sv"),
    account_id: str = Form("acc_sale_1"),
    author_name: str = Form("Khách Thử Nghiệm (Sandbox)"),
    content_text: str = Form("Cần tìm laptop tầm 10tr học kế toán có phím số, pin ổn"),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_adapter)
    post_id = f"P_UI_{uuid.uuid4().hex[:8]}"
    author_id = f"fb_ui_author_{uuid.uuid4().hex[:6]}"
    post, _task = pipeline.process_scanned_post(
        db,
        group_id=group_id,
        account_id=account_id,
        fb_post_id=post_id,
        author_id=author_id,
        author_name=author_name,
        content_text=content_text,
        created_timestamp=int(utcnow().timestamp()) - 300,
    )
    return _redirect_with_flash(
        redirect_to,
        f"Đã chạy thử lọc nhu cầu ({post.status}, điểm {post.lead_score or 0}/100).",
        kind="info",
    )


@router.post("/api/discovered-posts/{post_id}/approve-comment")
def approve_shadow_comment_endpoint(
    request: Request,
    post_id: str,
    edited_comment_text: str | None = Form(None),
    dispatch_now: bool = Form(False),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    from app.hunting.cases import can_transfer
    if not can_transfer(db, post, approving=True):
        raise HTTPException(status_code=409, detail="HUNT_COMMENT_LOCKED")
    if not post.fb_post_id or not post.rendered_comment_text:
        raise HTTPException(
            status_code=400,
            detail="SHADOW_POST_MISSING_FB_POST_ID_OR_RENDERED_COMMENT",
        )

    if edited_comment_text is not None and edited_comment_text.strip():
        ok_edit, edit_res = validate_manual_comment_edit(edited_comment_text)
        if not ok_edit:
            if "application/json" in (request.headers.get("Accept") or ""):
                raise HTTPException(status_code=400, detail=edit_res)
            return _redirect_with_flash(
                redirect_to,
                f"Nội dung chỉnh sửa bị chốt an toàn chặn ({edit_res}).",
                kind="danger",
            )
        post.rendered_comment_text = edit_res

    try:
        rec_skus = json.loads(post.recommended_skus_json or "[]")
    except Exception:
        rec_skus = []
    if not isinstance(rec_skus, list) or not rec_skus:
        raise HTTPException(status_code=400, detail="SHADOW_POST_MISSING_RECOMMENDED_SKUS")

    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        raise HTTPException(status_code=409, detail="BLOCKED_CATALOG_STALE")

    snapshot_map: dict[str, dict[str, Any]] = {}
    for sku in rec_skus:
        item = snap.items_by_sku.get(str(sku))
        if item is None or item.status != "CON_HANG":
            post.status = DiscoveredPostStatus.BLOCKED_CATALOG_CHANGED.value
            db.commit()
            raise HTTPException(status_code=409, detail=f"BLOCKED_CATALOG_CHANGED:{sku}")
        snapshot_map[item.sku] = item.commercial_fingerprint()

    stable_author_id = normalize_stable_author_id(post.author_id)
    if stable_author_id is None:
        stable_author_id = f"fb_approved_{post.id}"
        post.author_id = stable_author_id

    account_id = post.assigned_account_id or "acc_sale_1"
    idem_key = f"comment:{post.fb_post_id}"
    existing_task = db.query(Task).filter(Task.idempotency_key == idem_key).first()
    payload_str = json.dumps(
        {
            "fb_post_id": post.fb_post_id,
            "group_id": post.group_id,
            "author_id": stable_author_id,
            "post_url": post.post_url,
            "text": post.rendered_comment_text,
        },
        ensure_ascii=False,
    )
    if existing_task is None:
        task = Task(
            id=f"tsk_cmt_{uuid.uuid4().hex[:10]}",
            account_id=account_id,
            discovered_post_id=post.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=10,
            idempotency_key=idem_key,
            status=TaskStatus.PENDING.value,
            payload_json=payload_str,
            referenced_skus_json=json.dumps(rec_skus),
            catalog_snapshot_json=json.dumps(snapshot_map),
            expected_policy_v=catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        db.add(task)
    elif existing_task.status == TaskStatus.SUCCEEDED.value:
        task = existing_task
        post.status = DiscoveredPostStatus.COMMENTED.value
        db.commit()
        if "application/json" in (request.headers.get("Accept") or ""):
            return {
                "ok": True,
                "discovered_post_id": post.id,
                "status": post.status,
                "task_id": task.id,
                "already_succeeded": True,
            }
        return _redirect_with_flash(redirect_to, "Bài viết này đã được bình luận thành công trước đó.", kind="info")
    elif existing_task.status in (
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED_STALE.value,
        TaskStatus.BLOCKED_CATALOG_CHANGED.value,
    ):
        # Owner explicitly approved/retried this comment -> release same-post reservation & requeue to PENDING
        _release_same_post_author_retry_reservation(
            db,
            account_id=account_id,
            fb_post_id=post.fb_post_id,
            stable_author_id=stable_author_id,
            actor="owner_ui",
        )
        task = existing_task
        task.account_id = account_id
        task.status = TaskStatus.PENDING.value
        task.lease_owner = None
        task.error_message = None
        task.completed_at = None
        task.payload_json = payload_str
        task.referenced_skus_json = json.dumps(rec_skus)
        task.catalog_snapshot_json = json.dumps(snapshot_map)
        task.expected_policy_v = catalog_adapter.policy_version
    else:
        raise HTTPException(status_code=409, detail="HUNT_COMMENT_LOCKED")

    post.status = DiscoveredPostStatus.NEW.value
    db.commit()

    dispatch_summary: dict[str, Any] | None = None
    if dispatch_now and not is_stop_all_enabled(db):
        dispatch_summary = worker_manager.run_single_cycle()
        db.refresh(task)
        db.refresh(post)

    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post.id, "status": post.status})

    if "application/json" in (request.headers.get("Accept") or ""):
        out_json: dict[str, Any] = {
            "ok": True,
            "discovered_post_id": post.id,
            "status": post.status,
            "task_id": task.id,
            "task_status": task.status,
        }
        if dispatch_summary is not None:
            out_json["dispatch_summary"] = dispatch_summary
        return out_json

    if dispatch_summary is not None:
        from app.api.templating import humanize_task_error

        if task.status == TaskStatus.SUCCEEDED.value:
            return _redirect_with_flash(redirect_to, "Đã gửi bình luận lên Facebook thành công!", kind="ok")
        if task.status in (TaskStatus.FAILED.value, TaskStatus.CANCELLED_STALE.value, TaskStatus.UNCERTAIN.value):
            err_vi = humanize_task_error(task.error_message) or task.status
            return _redirect_with_flash(redirect_to, f"Chưa gửi được bình luận: {err_vi}", kind="warn")
        return _redirect_with_flash(
            redirect_to,
            "Đã đưa bình luận vào hàng đợi gửi. Hãy đảm bảo cửa sổ Chrome của nick Sale đang mở và hết thời gian nghỉ giãn cách.",
            kind="info",
        )

    worker_note = ""
    if not worker_manager.status().get("running"):
        worker_note = " (Lưu ý: Quét & Gửi tự động đang tắt — hãy bấm 'Bật Quét tự động' hoặc 'Gửi ngay hàng đợi'.)"
    return _redirect_with_flash(redirect_to, f"Đã duyệt bình luận và đưa vào hàng đợi gửi.{worker_note}", kind="ok")


@router.post("/api/discovered-posts/{post_id}/skip")
def skip_discovered_post_endpoint(
    request: Request,
    post_id: str,
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    from app.hunting.cases import can_transfer
    if not can_transfer(db, post):
        raise HTTPException(status_code=409, detail="HUNT_COMMENT_LOCKED")
    post.status = DiscoveredPostStatus.SKIPPED.value
    for t in (
        db.query(Task)
        .filter(
            Task.discovered_post_id == post.id,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .all()
    ):
        t.status = TaskStatus.CANCELLED_STALE.value
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post.id, "status": post.status})
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "discovered_post_id": post.id, "status": post.status}
    return _redirect_with_flash(redirect_to, "Đã đánh dấu bỏ qua bài viết.", kind="info")


@router.post("/api/discovered-posts/{post_id}/open-conversation")
def open_conversation_from_post_endpoint(
    request: Request,
    post_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")

    account_id = post.assigned_account_id or "acc_sale_1"
    ext_thread_id = post.author_id or f"fb_thread_{post.id}"
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.PERSONAL.value,
            Conversation.account_id == account_id,
            Conversation.external_thread_id == ext_thread_id,
        )
        .first()
    )
    if conv is None:
        conv = Conversation(
            id=f"conv_grp_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.PERSONAL.value,
            account_id=account_id,
            external_thread_id=ext_thread_id,
            customer_name=post.author_name or post.author_id or f"Khách Group {post.group_id}",
            source_tag=f"src:group:{post.group_id}",
            handoff_state=HandoffState.AI_DRAFT.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        db.add(conv)
        db.flush()
        db.add(
            Message(
                id=f"msg_lead_{uuid.uuid4().hex[:10]}",
                conversation_id=conv.id,
                channel_type=ChannelType.PERSONAL.value,
                account_id=account_id,
                external_msg_id=f"m_grp_{post.fb_post_id or post.id}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=f"[Nguồn bài Group {post.group_id}]\n{post.content_text}",
                created_at=utcnow(),
            )
        )
        if post.rendered_comment_text:
            db.add(
                Message(
                    id=f"msg_draft_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=ChannelType.PERSONAL.value,
                    account_id=account_id,
                    external_msg_id=f"m_cmt_draft_{post.id}",
                    sender_origin=SenderOrigin.AI.value,
                    source_id=f"br:grp_draft:{post.id}",
                    content_text=f"[AI NHÁP PRIVATE NOTE — TỪ BÀI GROUP]\n{post.rendered_comment_text}",
                    created_at=utcnow(),
                )
            )
        db.commit()

    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "conversation_id": conv.id, "source_tag": conv.source_tag}
    return _redirect_with_flash("/inbox", f"Đã tạo hồ sơ hội thoại cho khách {conv.customer_name}.", kind="ok")


@router.post("/api/groups/{group_id}/config")
def update_group_config_endpoint(
    request: Request,
    group_id: str,
    assigned_account_id: str = Form(""),
    allow_comment: bool = Form(False),
    allow_post: bool = Form(False),
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    grp = db.get(FacebookGroup, group_id)
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")
    clean_assign = (assigned_account_id or "").strip()
    if clean_assign and clean_assign != "SHARED_ALL":
        acc = db.get(Account, clean_assign)
        if not acc:
            raise HTTPException(status_code=404, detail="Assigned account not found")
        grp.assigned_account_id = acc.id
    else:
        grp.assigned_account_id = None
    grp.allow_comment = bool(allow_comment)
    grp.allow_post = bool(allow_post)
    db.commit()
    return _redirect_with_flash(redirect_to, f"Đã lưu cấu hình nhóm {grp.name}.", kind="ok")


@router.post("/api/groups/{group_id}/negative-feedback")
def report_group_negative_feedback_endpoint(
    request: Request,
    group_id: str,
    reason: str = Form("Admin xóa comment / từ chối bài đăng (F4)"),
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        grp = record_group_negative_feedback(db, group_id=group_id, reason=reason)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "group_id": grp.id,
            "negative_feedback_count": grp.negative_feedback_count,
            "allow_comment": grp.allow_comment,
            "allow_post": grp.allow_post,
        }
    return _redirect_with_flash(redirect_to, f"Đã ghi nhận cảnh báo cho nhóm {grp.name}.", kind="warn")


@router.post("/api/groups/{group_id}/reset-feedback")
def reset_group_negative_feedback_endpoint(
    request: Request,
    group_id: str,
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    grp = db.get(FacebookGroup, group_id)
    if not grp:
        raise HTTPException(status_code=404, detail="Group not found")
    grp.negative_feedback_count = 0
    grp.last_feedback_reason = None
    grp.allow_comment = True
    grp.allow_post = True
    db.commit()
    return _redirect_with_flash(redirect_to, f"Đã mở lại quyền cho nhóm {grp.name}.", kind="ok")


# ==================== Publish Plans & Templates ====================


@router.post("/api/publish-plans/create")
def create_publish_plan_endpoint(
    request: Request,
    account_id: str = Form("acc_sale_1"),
    target_type: str = Form("GROUP"),
    target_id: str = Form("grp_sv"),
    skus_csv: str = Form("CL-DL-3520-01,CL-TP-T14G2-01"),
    intro_template_id: str = Form("post_intro_featured"),
    outro_template_id: str = Form("post_outro_standard"),
    attach_spec_card: bool = Form(False),
    media_asset_ids_csv: str = Form(""),
    batch_targets_csv: str = Form(""),
    dispatch_now: bool = Form(False),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.realtime_bus import publish_realtime_event

    verify_admin_form_csrf(request, csrf_token)
    skus = [s.strip() for s in skus_csv.split(",") if s.strip()]
    if not skus:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail="At least 1 SKU is required")
        return _redirect_with_flash(redirect_to, "Hãy tìm và chọn ít nhất 1 mẫu máy còn hàng trước khi tạo bài.", kind="warn")

    media_ids = [m.strip() for m in media_asset_ids_csv.split(",") if m.strip()]
    publisher = MetaPagesPublisher()
    intro_clean = intro_template_id.strip() or "post_intro_featured"
    outro_clean = outro_template_id.strip() or "post_outro_standard"

    batch_specs: list[tuple[str, str, str]] = []
    if batch_targets_csv.strip():
        seen_targets: set[tuple[str, str]] = set()
        for raw_entry in batch_targets_csv.split(","):
            parts = [p.strip() for p in raw_entry.split(":")]
            if len(parts) < 2 or not parts[1]:
                continue
            b_type = "PAGE" if parts[0].upper() == "PAGE" else "GROUP"
            b_tid = parts[1]
            b_acc = (parts[2] if len(parts) >= 3 and parts[2] else account_id).strip()
            if (b_type, b_tid) in seen_targets:
                continue
            seen_targets.add((b_type, b_tid))
            batch_specs.append((b_type, b_tid, b_acc))
            if len(batch_specs) >= 25:
                break

    if batch_specs:
        created_plans: list[Any] = []
        created_tasks: list[Any] = []
        batch_errors: list[str] = []
        for b_type, b_tid, b_acc in batch_specs:
            try:
                p_obj, t_obj = publisher.create_publish_plan(
                    db,
                    account_id=b_acc,
                    target_type=b_type,
                    target_id=b_tid,
                    skus=skus,
                    catalog_adapter=catalog_adapter,
                    intro_template_id=intro_clean,
                    outro_template_id=outro_clean,
                    attach_spec_card=bool(attach_spec_card),
                    extra_media_asset_ids=media_ids,
                )
                created_plans.append(p_obj)
                created_tasks.append(t_obj)
            except ValueError as exc:
                batch_errors.append(f"{b_tid}: {_humanize_publish_create_error(str(exc))}")

        if not created_plans:
            err_msg = " | ".join(batch_errors[:4]) or "Không tạo được chiến dịch đăng hàng loạt."
            if "application/json" in (request.headers.get("Accept") or ""):
                raise HTTPException(status_code=400, detail=err_msg)
            return _redirect_with_flash(redirect_to, f"Không tạo được bài đăng: {err_msg}", kind="danger")

        batch_dispatch_summary: dict[str, Any] | None = None
        if dispatch_now and not is_stop_all_enabled(db):
            batch_dispatch_summary = worker_manager.run_single_cycle()
            for p_obj in created_plans:
                db.refresh(p_obj)
            for t_obj in created_tasks:
                db.refresh(t_obj)

        publish_realtime_event(
            topic="publish",
            event_type="batch_plans_created",
            data={"count": len(created_plans), "plan_ids": [p.id for p in created_plans]},
        )

        if "application/json" in (request.headers.get("Accept") or ""):
            out_batch: dict[str, Any] = {
                "ok": True,
                "plan_id": created_plans[0].id,
                "task_id": created_tasks[0].id,
                "status": created_plans[0].status,
                "task_status": created_tasks[0].status,
                "rendered_text": created_plans[0].rendered_text,
                "created_count": len(created_plans),
                "plan_ids": [p.id for p in created_plans],
                "task_ids": [t.id for t in created_tasks],
                "errors": batch_errors,
            }
            if batch_dispatch_summary is not None:
                out_batch["dispatch_summary"] = batch_dispatch_summary
            return out_batch

        ok_cnt = len(created_plans)
        warn_suffix = f" (Bỏ qua {len(batch_errors)} đích: {batch_errors[0]})" if batch_errors else ""
        if batch_dispatch_summary is not None:
            return _redirect_with_flash(
                redirect_to,
                f"Đã tạo {ok_cnt} bài đăng hàng loạt & chạy chu kỳ gửi Facebook.{warn_suffix}",
                kind="warn" if batch_errors else "ok",
            )
        return _redirect_with_flash(
            redirect_to,
            f"Đã tạo {ok_cnt} kế hoạch đăng hàng loạt vào hàng đợi.{warn_suffix}",
            kind="warn" if batch_errors else "ok",
        )

    try:
        plan, task = publisher.create_publish_plan(
            db,
            account_id=account_id,
            target_type=target_type,
            target_id=target_id,
            skus=skus,
            catalog_adapter=catalog_adapter,
            intro_template_id=intro_clean,
            outro_template_id=outro_clean,
            attach_spec_card=bool(attach_spec_card),
            extra_media_asset_ids=media_ids,
        )
    except ValueError as exc:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_with_flash(
            redirect_to,
            f"Không tạo được bài đăng: {_humanize_publish_create_error(str(exc))}",
            kind="danger",
        )

    dispatch_summary: dict[str, Any] | None = None
    if dispatch_now and not is_stop_all_enabled(db):
        dispatch_summary = worker_manager.run_single_cycle()
        db.refresh(task)
        db.refresh(plan)

    publish_realtime_event(
        topic="publish",
        event_type="plan_created",
        data={"plan_id": plan.id, "status": plan.status},
    )

    if "application/json" in (request.headers.get("Accept") or ""):
        out_res: dict[str, Any] = {
            "ok": True,
            "plan_id": plan.id,
            "task_id": task.id,
            "status": plan.status,
            "task_status": task.status,
            "rendered_text": plan.rendered_text,
        }
        if dispatch_summary is not None:
            out_res["dispatch_summary"] = dispatch_summary
        return out_res

    if dispatch_summary is not None:
        from app.api.templating import humanize_task_error

        if task.status == TaskStatus.SUCCEEDED.value:
            return _redirect_with_flash(
                redirect_to,
                f"Đã tạo và đăng bài {plan.id} lên Facebook thành công!",
                kind="ok",
            )
        if task.status in (TaskStatus.FAILED.value, TaskStatus.CANCELLED_STALE.value, TaskStatus.UNCERTAIN.value):
            err_vi = humanize_task_error(task.error_message) or task.status
            return _redirect_with_flash(
                redirect_to,
                f"Đã tạo bài {plan.id} nhưng chưa đăng thành công: {err_vi}",
                kind="warn",
            )
        return _redirect_with_flash(
            redirect_to,
            f"Đã tạo bài {plan.id} trong hàng đợi. Hãy đảm bảo Chrome của nick {account_id} đang mở và hết thời gian nghỉ giãn cách.",
            kind="info",
        )

    return _redirect_with_flash(redirect_to, f"Đã tạo kế hoạch đăng bài {plan.id} và đưa vào hàng đợi.", kind="ok")


@router.post("/api/publish-plans/{plan_id}/retry")
def retry_publish_plan_endpoint(
    request: Request,
    plan_id: str,
    dispatch_now: bool = Form(True),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.api.templating import humanize_task_error
    from app.core.models import PublishPlan

    verify_admin_form_csrf(request, csrf_token)
    plan = db.get(PublishPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="PublishPlan not found")

    if is_stop_all_enabled(db):
        return _redirect_with_flash(
            redirect_to,
            "Đang bật STOP_ALL toàn hệ thống. Hãy tắt STOP_ALL trước khi đăng lại.",
            kind="warn",
        )

    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        return _redirect_with_flash(redirect_to, "Kho máy đang cũ (CATALOG_STALE) — hãy làm mới kho máy trước.", kind="danger")

    try:
        rec_skus = json.loads(plan.referenced_skus_json or "[]")
    except Exception:
        rec_skus = []
    snapshot_map: dict[str, dict[str, Any]] = {}
    for sku in rec_skus:
        it = snap.items_by_sku.get(str(sku))
        if it is None or it.status != "CON_HANG":
            plan.status = PublishPlanStatus.BLOCKED_CATALOG_CHANGED.value
            db.commit()
            return _redirect_with_flash(
                redirect_to,
                f"Không thể đăng lại vì máy {sku} hiện không còn CON_HANG trên kho.",
                kind="danger",
            )
        snapshot_map[it.sku] = it.commercial_fingerprint()

    existing_task = (
        db.query(Task)
        .filter(Task.publish_plan_id == plan.id)
        .order_by(Task.created_at.desc())
        .first()
    )
    task_type = TaskType.PAGE_POST.value if plan.target_type == "PAGE" else TaskType.GROUP_POST.value
    payload_str = json.dumps(
        {
            "plan_id": plan.id,
            "target_type": plan.target_type,
            "target_id": plan.target_id,
            "text": plan.rendered_text,
            "image_urls": json.loads(plan.image_paths_json or "[]"),
        },
        ensure_ascii=False,
    )
    if existing_task is None:
        task = Task(
            id=f"tsk_pub_{uuid.uuid4().hex[:10]}",
            account_id=plan.account_id,
            publish_plan_id=plan.id,
            origin=TaskOrigin.AI.value,
            type=task_type,
            priority=15,
            idempotency_key=f"post:{plan.account_id}:{plan.id}:{uuid.uuid4().hex[:6]}",
            status=TaskStatus.PENDING.value,
            payload_json=payload_str,
            referenced_skus_json=json.dumps(rec_skus),
            catalog_snapshot_json=json.dumps(snapshot_map),
            expected_policy_v=catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        db.add(task)
    elif existing_task.status == TaskStatus.SUCCEEDED.value:
        return _redirect_with_flash(redirect_to, f"Bài đăng {plan.id} đã được gửi thành công trước đó.", kind="info")
    else:
        task = existing_task
        task.status = TaskStatus.PENDING.value
        task.lease_owner = None
        task.error_message = None
        task.completed_at = None
        task.payload_json = payload_str
        task.referenced_skus_json = json.dumps(rec_skus)
        task.catalog_snapshot_json = json.dumps(snapshot_map)
        task.expected_policy_v = catalog_adapter.policy_version

    plan.status = PublishPlanStatus.PLANNED.value
    plan.updated_at = utcnow()
    db.commit()

    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="publish", event_type="plan_retried", data={"plan_id": plan.id})

    if dispatch_now:
        worker_manager.run_single_cycle()
        db.refresh(task)
        if task.status == TaskStatus.SUCCEEDED.value:
            return _redirect_with_flash(redirect_to, f"Đã đăng lại bài {plan.id} thành công!", kind="ok")
        if task.status in (TaskStatus.FAILED.value, TaskStatus.CANCELLED_STALE.value, TaskStatus.UNCERTAIN.value):
            return _redirect_with_flash(
                redirect_to,
                f"Thử đăng lại {plan.id} chưa thành công: {humanize_task_error(task.error_message) or task.status}",
                kind="warn",
            )
    return _redirect_with_flash(redirect_to, f"Đã đưa bài đăng {plan.id} trở lại hàng đợi.", kind="ok")


@router.post("/api/publish-plans/{plan_id}/state")
def update_publish_plan_state_endpoint(
    request: Request,
    plan_id: str,
    dom_state: str = Form(...),
    external_post_id: str | None = Form(None),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    driver = GroupPlaywrightDriver()
    try:
        plan = driver.update_publish_plan_approval_state(
            db,
            plan_id=plan_id,
            dom_state=dom_state,
            external_post_id=external_post_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if plan.status == PublishPlanStatus.REJECTED.value and plan.target_type == "GROUP":
        try:
            record_group_negative_feedback(
                db,
                group_id=plan.target_id,
                reason=f"PublishPlan {plan.id} bị từ chối duyệt (REJECTED)",
            )
        except ValueError:
            pass

    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "plan_id": plan.id, "status": plan.status}
    return _redirect_with_flash(redirect_to, f"Đã cập nhật trạng thái bài đăng {plan.id}.", kind="ok")


@router.post("/api/templates/add")
def add_template_endpoint(
    request: Request,
    template_id: str = Form(...),
    persona_id: str = Form(...),
    slot_type: str = Form(...),
    task_type: str = Form("comment"),
    need_tag: str = Form("general"),
    text_template: str = Form(...),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    existing = db.get(ContentTemplate, template_id)
    if existing:
        existing.text_template = text_template
        existing.persona_id = persona_id
        existing.slot_type = slot_type
        existing.task_type = task_type
        existing.need_tag = need_tag
        existing.version = (existing.version or 1) + 1
    else:
        db.add(
            ContentTemplate(
                id=template_id,
                persona_id=persona_id,
                slot_type=slot_type,
                task_type=task_type,
                need_tag=need_tag,
                text_template=text_template,
                approved_by="owner_ui",
                is_approved=True,
                version=1,
            )
        )
    db.commit()
    return _redirect_with_flash(redirect_to, f"Đã lưu mẫu câu {template_id}.", kind="ok")


# ==================== Conversations, Handoff, KPI & Pancake KB ====================


@router.post("/api/conversations/{conversation_id}/takeover")
def takeover_conversation_endpoint(
    conversation_id: str,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        acked_at = commit_takeover(db, conversation_id=conversation_id, actor="admin_ui")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    conv = db.get(Conversation, conversation_id)
    return {
        "status": "ok",
        "conversation_id": conversation_id,
        "handoff_state": conv.handoff_state if conv else "HUMAN_ACTIVE",
        "handoff_version": conv.handoff_version if conv else None,
        "takeover_acked_at": acked_at.isoformat(),
    }


@router.post("/api/conversations/{conversation_id}/outcome")
def set_conversation_outcome_endpoint(
    request: Request,
    conversation_id: str,
    outcome: str = Form(...),
    order_code: str | None = Form(None),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    verify_admin_form_csrf(request, csrf_token)
    try:
        conv = tag_conversation_sales_outcome(
            db,
            conversation_id=conversation_id,
            outcome=outcome,
            order_code=order_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "status": "ok",
        "conversation_id": conv.id,
        "lead_outcome": conv.lead_outcome,
        "order_code": conv.order_code,
    }


def change_inbox_handoff(
    db: Session, conversation_id: str, handoff_state: str, expected_handoff_version: int,
) -> Conversation:
    allowed_handoff_states = {
        HandoffState.HUMAN_ACTIVE.value,
        HandoffState.AI_DRAFT.value,
        HandoffState.AI_AUTO.value,
        HandoffState.WAITING_HUMAN.value,
    }
    if handoff_state not in allowed_handoff_states:
        raise HTTPException(status_code=400, detail=f"Invalid handoff_state: {handoff_state}")
    conv = (
        db.execute(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conflict = "Quyền trả lời đã thay đổi. Kiểm tra chế độ hiện tại trước khi thao tác lại."
    if conv.handoff_version != expected_handoff_version:
        raise HTTPException(409, conflict)
    if handoff_state == HandoffState.HUMAN_ACTIVE.value:
        from app.autosale.inbox_pro import clear_conversation_ai_draft

        clear_conversation_ai_draft(db, conv.id, commit=False)
        commit_takeover(db, conversation_id=conv.id, actor="chat_ui_operator")
    else:
        from app.autosale.smart_delay import cancel_inbound_message_batch
        from app.core.desk_collab import ConversationAssignment
        from app.core.desk_sync import ensure_desk_sync_tables

        # SQLite ignores FOR UPDATE. Check the displayed version in the write itself.
        changed = db.scalar(
            update(Conversation)
            .where(Conversation.id == conversation_id, Conversation.handoff_version == expected_handoff_version)
            .values(handoff_state=handoff_state, handoff_version=expected_handoff_version + 1)
            .returning(Conversation.id)
        )
        if not changed:
            db.rollback()
            raise HTTPException(409, conflict)
        ensure_desk_sync_tables(db)
        stale_asgn = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if stale_asgn is not None and stale_asgn.assigned_user_id is not None:
            stale_asgn.assigned_user_id = None
            stale_asgn.assigned_display_name = ""
            stale_asgn.assignment_reason = "handoff_reset"
            stale_asgn.sla_deadline_at = None
            stale_asgn.updated_at = utcnow()
        cancel_inbound_message_batch(db, conversation_id=conv.id)
        db.commit()
    return conv


@router.post("/api/chat/{conversation_id}/assign-sale")
def assign_conversation_sale_endpoint(
    request: Request,
    conversation_id: str,
    target_user_id: str = Form(""),
    expected_handoff_version: int | None = Form(None),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> Response:
    from fastapi.responses import JSONResponse
    from app.core.desk_collab import (
        TakeoverConflictError,
        assign_conversation_from_admin_web,
        claim_conversation_for_principal,
        serialize_assignment,
    )

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "assign")
    conv = get_authorized_conversation_for_principal(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    clean_target = (target_user_id or "").strip()
    if clean_target == "__owner__" and not (principal.is_master_token or principal.role in ("OWNER", "ADMIN")):
        raise HTTPException(status_code=403, detail="Chỉ Chủ shop/Admin mới có thể giao về Chủ shop.")
    try:
        if not principal.is_master_token and clean_target in ("", "__self__", principal.user_id):
            ensure_principal_permission(principal, "send")
            assignment = claim_conversation_for_principal(
                db,
                conv,
                principal,
                expected_handoff_version=expected_handoff_version,
            )
        else:
            assignment = assign_conversation_from_admin_web(
                db,
                conv,
                target_user_id=clean_target,
                actor_name=principal.display_name or "Chủ shop",
                expected_handoff_version=expected_handoff_version,
            )
    except TakeoverConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Tài khoản Sale này không được cấp quyền cho kênh của hội thoại.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản Sale.") from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return JSONResponse(
            {
                "ok": True,
                "conversation_id": conv.id,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "assignment": serialize_assignment(assignment),
            }
        )
    return RedirectResponse(url=safe_redirect_path(redirect_to, fallback="/inbox"), status_code=303)


@router.post("/api/chat/{conversation_id}/set-handoff")
def set_conversation_handoff_state_endpoint(
    request: Request,
    conversation_id: str,
    handoff_state: str = Form(...),
    expected_handoff_version: int = Form(..., ge=0),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    clean_ho = (handoff_state or "").strip().upper()
    if clean_ho in (HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value):
        ensure_principal_permission(principal, "ai")
    else:
        ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    conv = change_inbox_handoff(db, conversation_id, handoff_state, expected_handoff_version)
    ai_res: dict[str, Any] = {}
    if handoff_state in (HandoffState.AI_DRAFT.value, HandoffState.AI_AUTO.value):
        last_msg = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .first()
        )
        if last_msg is not None and last_msg.sender_origin == SenderOrigin.CUSTOMER.value:
            from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation

            try:
                ai_res = trigger_ai_for_inbound_conversation(
                    db,
                    conversation_id=conv.id,
                    customer_text=last_msg.content_text or "",
                    catalog_adapter=catalog_adapter,
                    event_id=(last_msg.external_msg_id or last_msg.id),
                    commit=True,
                )
            except Exception as exc:
                db.rollback()
                ai_res = {
                    "ok": False,
                    "action": f"AI_TRIGGER_ERROR:{type(exc).__name__}",
                    "error": f"AI chưa thể tạo gợi ý ({type(exc).__name__}).",
                }
    db.refresh(conv)
    if conv.handoff_version != expected_handoff_version + 1:
        raise HTTPException(409, "Quyền trả lời đã thay đổi.")
    from app.core.desk_sync import record_desk_sync_event

    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="web_handoff",
        payload={
            "conversation_id": conv.id,
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
        },
        commit=True,
        defer_broadcast=True,
    )
    if "application/json" in (request.headers.get("Accept") or "").lower():
        ai_error = str(ai_res.get("error") or "")
        if not ai_error and ai_res.get("ok") is False and ai_res.get("action"):
            ai_error = str(ai_res.get("action"))
        return {
            "ok": True,
            "conversation_id": conv.id,
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
            "ai_action": ai_res.get("action"),
            "ai_draft_text": ai_res.get("draft_text") or "",
            "ai_error": ai_error,
        }
    return _redirect_with_flash(redirect_to, f"Đã chuyển quyền hội thoại sang {handoff_state}.", kind="ok")


@router.post("/api/chat/{conversation_id}/mark-read")
def mark_conversation_read_endpoint(
    request: Request,
    conversation_id: str,
    expected_context_version: int | None = Form(None),
    last_seen_message_id: str | None = Form(None),
    expected_unread_version: str | None = Form(None),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import mark_conversation_read

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    if not principal.is_master_token:
        return write_staff_read(
            db, principal.user_id, conv, expected_context_version=expected_context_version,
            last_seen_message_id=last_seen_message_id, expected_unread_version=expected_unread_version,
        )
    st = mark_conversation_read(
        db,
        conv.id,
        expected_context_version=expected_context_version,
        last_seen_message_id=last_seen_message_id,
        expected_unread_version=expected_unread_version,
        commit=False,
    )
    if st.get("marked_read"):
        from app.core.desk_sync import record_desk_sync_event

        ev_r = record_desk_sync_event(
            db,
            event_type="read_watermark.updated",
            conversation_id=conv.id,
            account_id=conv.account_id,
            entity_id=conv.id,
            source="web_read",
            payload={
                "conversation_id": conv.id,
                "is_unread": False,
                "unread_count": 0,
                "marked_unread_manually": False,
                "last_seen_message_id": last_seen_message_id or None,
                "unread_version": st.get("unread_version"),
            },
            commit=True,
            defer_broadcast=True,
        )
        return {"ok": True, "conversation_id": conv.id, **st, "sync_cursor": ev_r["cursor"]}
    db.commit()
    return {"ok": True, "conversation_id": conv.id, **st}


@router.post("/api/chat/{conversation_id}/mark-unread")
def mark_conversation_unread_endpoint(
    request: Request,
    conversation_id: str,
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import mark_conversation_unread
    from app.core.desk_sync import record_desk_sync_event

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(
        db, principal, conversation_id, with_for_update=True, populate_existing=True
    )
    if not principal.is_master_token:
        return write_staff_read(db, principal.user_id, conv, manual=True)
    st = mark_conversation_unread(db, conv.id, increment=False, manual=True, commit=False)
    ev_u = record_desk_sync_event(
        db,
        event_type="read_watermark.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="web_unread",
        payload={
            "conversation_id": conv.id,
            "is_unread": bool(st.get("is_unread", True)),
            "unread_count": int(st.get("unread_count") or 1),
            "marked_unread_manually": True,
            "unread_version": st.get("unread_version"),
        },
        commit=True,
        defer_broadcast=True,
    )
    return {"ok": True, "conversation_id": conv.id, **st, "sync_cursor": ev_u["cursor"]}


@router.post("/api/chat/{conversation_id}/outcome-form")
def set_conversation_outcome_form_endpoint(
    request: Request,
    conversation_id: str,
    outcome: str = Form(...),
    order_code: str | None = Form(None),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
):
    from app.core.desk_collab import record_outcome_attribution
    from app.core.desk_sync import record_desk_sync_event

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    conv = tag_conversation_sales_outcome(
        db,
        conversation_id=conversation_id,
        outcome=outcome,
        order_code=order_code,
    )
    record_outcome_attribution(db, conv, principal, outcome=conv.lead_outcome or outcome)
    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="web_outcome",
        payload={
            "conversation_id": conv.id,
            "lead_outcome": conv.lead_outcome or "",
            "order_code": conv.order_code or "",
        },
        commit=True,
        defer_broadcast=True,
    )
    if "application/json" in (request.headers.get("Accept") or "").lower():
        return {
            "ok": True,
            "conversation_id": conv.id,
            "lead_outcome": conv.lead_outcome,
            "order_code": conv.order_code,
        }
    return _redirect_with_flash(redirect_to, "Đã lưu kết quả chốt đơn.", kind="ok")


@router.post("/api/chat/{conversation_id}/simulate-inbound")
def simulate_chat_inbound_endpoint(
    request: Request,
    conversation_id: str,
    customer_text: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    ext_msg_id = f"m_ui_in_{uuid.uuid4().hex[:8]}"
    if conv.channel_type == ChannelType.PERSONAL.value:
        observe_personal_messenger_event(
            db,
            account_id=conv.account_id,
            external_thread_id=conv.external_thread_id,
            external_msg_id=ext_msg_id,
            is_outgoing_on_dom=False,
            content_text=customer_text,
            customer_name=conv.customer_name,
        )
    else:
        handle_chatwoot_message_webhook(
            db,
            inbox_type="FANPAGE_NATIVE",
            account_id=conv.account_id,
            external_thread_id=conv.external_thread_id,
            external_msg_id=ext_msg_id,
            message_type="incoming",
            private=False,
            source_id=None,
            content_text=customer_text,
            chatwoot_conversation_id=conv.chatwoot_conversation_id,
            customer_name=conv.customer_name,
        )

    db.refresh(conv)
    if conv.handoff_state in (HandoffState.AI_DRAFT.value, HandoffState.AI_AUTO.value):
        cw_client = ChatwootClient(dry_run=True)
        consultant = MessengerAIConsultant(
            catalog_adapter=catalog_adapter,
            chatwoot_client=cw_client,
        )
        res = consultant.handle_customer_turn(
            db,
            conversation_id=conv.id,
            customer_text=customer_text,
        )
        draft_txt = res.get("draft_text") or res.get("rendered_text")
        if draft_txt:
            prefix = (
                "[AI NHÁP PRIVATE NOTE — CHƯA GỬI KHÁCH]\n"
                if res.get("action") == "AI_DRAFT_PRIVATE_NOTE_CREATED"
                else "[AI TỰ ĐỘNG TRẢ LỜI (AI_AUTO)]\n"
            )
            db.add(
                Message(
                    id=f"msg_ai_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    account_id=conv.account_id,
                    external_msg_id=f"m_ai_{uuid.uuid4().hex[:8]}",
                    sender_origin=SenderOrigin.AI.value,
                    source_id=f"br:ui:{uuid.uuid4().hex[:8]}",
                    content_text=f"{prefix}{draft_txt}",
                )
            )
            db.commit()

    return RedirectResponse(url="/inbox", status_code=303)


_UNRESOLVED_TRANSPORT_STATUSES: tuple[str, ...] = (
    TaskStatus.SENDING.value,
    TaskStatus.UNCERTAIN.value,
    TaskStatus.QUARANTINED_RESTORE.value,
)


def ensure_no_unresolved_transport_send(db: Session, conv: Conversation) -> None:
    """Fail closed with HTTP 409 if an outbound MESSENGER_SEND attempt is unresolved on this thread/account."""
    rows = list(
        db.scalars(
            select(Task)
            .where(
                Task.conversation_id == conv.id,
                Task.account_id == conv.account_id,
                Task.type == TaskType.MESSENGER_SEND.value,
                Task.status.in_(_UNRESOLVED_TRANSPORT_STATUSES),
            )
            .order_by(Task.created_at.asc(), Task.id.asc())
            .execution_options(populate_existing=True)
        ).all()
    )
    if not rows:
        return
    priority = {
        TaskStatus.UNCERTAIN.value: 0,
        TaskStatus.QUARANTINED_RESTORE.value: 1,
        TaskStatus.SENDING.value: 2,
    }
    rows.sort(key=lambda t: (priority.get(t.status, 9), str(t.created_at or ""), t.id))
    primary = rows[0]
    err = _sanitize_task_error_text(primary.error_message)
    err_suffix = f": {err}" if err else ""
    if primary.status == TaskStatus.UNCERTAIN.value:
        raise HTTPException(
            409,
            f"Tin chưa có xác nhận (tác vụ {primary.id}{err_suffix}). Kiểm tra lịch sử và đối soát trong Hệ thống của Bridge.",
        )
    raise HTTPException(
        409,
        f"Có tin đang gửi hoặc bị cách ly (tác vụ {primary.id}{err_suffix}). Kiểm tra trong Hệ thống của Bridge.",
    )


def private_reply_request_keys(db: Session, conv: Conversation, request_id: str) -> list[str]:
    """Use the same exact ID for collision checks and receipts, regardless of JSON spacing or LIKE case."""
    if not request_id or conv.channel_type != ChannelType.FANPAGE.value:
        return []
    keys: list[str] = []
    for key, raw in db.execute(
        select(Task.idempotency_key, Task.payload_json).where(
            Task.account_id == conv.account_id, Task.conversation_id == conv.id,
            Task.idempotency_key.startswith("meta_private:", autoescape=True),
            Task.payload_json.contains(json.dumps(request_id), autoescape=True),
        )
    ):
        try:
            body = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(body, dict) and body.get("desk_request_id") == request_id:
            keys.append(key)
    return keys


def check_private_reply_request_id_conflict(
    db: Session, conv: Conversation, private_key: str, client_request_id: str,
) -> None:
    """Reject reuse across plain sends or other comments, including FAILED attempts."""
    if not client_request_id:
        return
    if db.scalar(select(Task.id).where(Task.idempotency_key == f"desk:{conv.id}:{client_request_id}")) is not None:
        raise HTTPException(409, "Mã yêu cầu đã dùng cho nội dung khác.")
    if any(key != private_key for key in private_reply_request_keys(db, conv, client_request_id)):
        raise HTTPException(409, "Mã yêu cầu đã dùng cho nội dung khác.")


def _send_private_comment_reply(
    db: Session,
    conv: Conversation,
    target_id: str,
    page_id: str,
    text: str,
    *,
    request_digest: str = "",
    desk_request_id: str = "",
) -> dict[str, Any]:
    from app.connectors.meta_graph import (
        fb_page_private_reply_comment,
        reconcile_fanpage_uncertain_tasks_with_recorded_receipts,
    )
    from app.core.engine import acquire_account_lock, complete_task_dispatch, release_account_lock

    owner = f"private_{uuid.uuid4().hex}"
    conv_id = conv.id
    account_id = conv.account_id
    prior_versions = (conv.context_version, conv.handoff_version)
    # Release any prior read/row locks so lock order stays strictly L1 -> L2 -> L5 -> L4 -> L6.
    db.rollback()
    lock = acquire_account_lock(db, account_id, owner, ttl_seconds=120)
    if not lock:
        raise HTTPException(409, "Tài khoản đang bận hoặc đã dừng. Chưa gửi tin riêng.")
    try:
        locked_conv = db.get(Conversation, conv_id, with_for_update=True, populate_existing=True)
        if locked_conv is None:
            raise HTTPException(404, "Conversation not found")
        if locked_conv.channel_type == ChannelType.FANPAGE.value:
            reconciled_ids = reconcile_fanpage_uncertain_tasks_with_recorded_receipts(db, locked_conv)
            if reconciled_ids:
                db.commit()
                locked_conv = db.get(Conversation, conv_id, with_for_update=True, populate_existing=True)
                if locked_conv is None:
                    raise HTTPException(404, "Conversation not found")
        from app.core.desk_collab import guard_reply_versions

        guard_reply_versions(db, locked_conv, None, *prior_versions)
        latest = (
            db.query(Message.id, Message.external_msg_id)
            .filter_by(account_id=account_id, conversation_id=locked_conv.id, sender_origin=SenderOrigin.CUSTOMER.value)
            .order_by(Message.created_at.desc(), Message.id.desc()).first()
        )
        if (locked_conv.account_id != account_id or locked_conv.channel_type != ChannelType.FANPAGE.value
                or not (locked_conv.external_thread_id or "").startswith(f"meta_cmt:{page_id}:")
                or not latest or latest.id != target_id or not latest.external_msg_id):
            raise HTTPException(409, "Bình luận đã thay đổi. Kiểm tra người nhận rồi chọn lại Nhắn riêng.")

        key = f"meta_private:{account_id}:{latest.external_msg_id}"
        task = db.query(Task).filter_by(idempotency_key=key).populate_existing().first()
        if task and task.status != TaskStatus.FAILED.value:
            raise HTTPException(409, "Bình luận này đã có lần gửi. Kiểm tra Messenger trước khi tiếp tục.")
        check_private_reply_request_id_conflict(db, locked_conv, key, desk_request_id)
        ensure_no_unresolved_transport_send(db, locked_conv)
        if not task:
            task = Task(id=owner, account_id=account_id, conversation_id=locked_conv.id,
                        origin=TaskOrigin.HUMAN.value, type=TaskType.MESSENGER_SEND.value, idempotency_key=key)
            db.add(task)
        payload_data: dict[str, Any] = {"dispatch_id": owner}
        if request_digest:
            payload_data["desk_digest"] = request_digest
        if desk_request_id:
            payload_data["desk_request_id"] = desk_request_id
        task.payload_json = json.dumps(payload_data)
        task.status = TaskStatus.SENDING.value
        task.sending_started_at = utcnow()
        task.completed_at = task.error_message = None
        task.lease_owner = owner
        task.lease_generation = generation = (task.lease_generation or 0) + 1
        task.lease_until = lock.lock_until
        db.flush()
        dispatch = db.scalar(select(OutboundDispatch).where(OutboundDispatch.task_id == task.id))
        if not dispatch:
            dispatch = OutboundDispatch(dispatch_id=owner, source_id=f"br:{owner}", task_id=task.id,
                                        account_id=account_id, channel_type=locked_conv.channel_type)
            db.add(dispatch)
        else:
            payload_data["dispatch_id"] = dispatch.dispatch_id
            task.payload_json = json.dumps(payload_data)
        dispatch.delivery_status = "sending"
        db.commit()
        try:
            result = fb_page_private_reply_comment(
                db, comment_id=latest.external_msg_id, message=text, page_ref=page_id, account_id=account_id,
            )
        except Exception:
            db.rollback()
            result = {"ok": False, "uncertain": True, "error": "Chưa xác nhận được kết quả từ Meta."}
        if result.get("ok") and not str(result.get("message_id") or "").strip():
            result = {"ok": False, "uncertain": True, "error": "Meta chưa xác nhận mã tin nhắn."}
        outcome = TaskStatus.SUCCEEDED if result.get("ok") else (
            TaskStatus.UNCERTAIN if result.get("uncertain") else TaskStatus.FAILED
        )
        complete_task_dispatch(
            db, task.id, outcome, worker_id=owner, task_lease_generation=generation,
            account_lock_generation=lock.lock_generation, error_message=result.get("error"),
            external_msg_id=result.get("message_id") if result.get("ok") else None,
        )
        return {**result, "task_id": task.id}
    finally:
        db.rollback()
        # Synchronous HTTP only. No browser context survives this call.
        release_account_lock(
            db, account_id, owner, lock.lock_generation,
            fence_callback=lambda a, w, g: (a, w, g) == (account_id, owner, lock.lock_generation),
        )


@router.post("/api/chat/{conversation_id}/messages/{message_id}/reaction")
def web_react(
    request: Request, conversation_id: str, message_id: str, payload: zalo_reactions.ReactionRequest,
    principal: DeskPrincipal = Depends(require_web_inbox_read), db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, None)
    return JSONResponse(zalo_reactions.enqueue(db, principal, conversation_id, message_id, payload),
                        headers={"Cache-Control": "private, no-store"})


@router.post("/api/chat/{conversation_id}/messages/{message_id}/forward")
def web_forward_text(
    request: Request, conversation_id: str, message_id: str,
    target_id: str = Form(..., min_length=1, max_length=64),
    confirmation: str = Form("", max_length=160),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
):
    from app.api.routes_desk import forward_zalo_text

    verify_admin_form_csrf(request, csrf_token)
    return forward_zalo_text(db, principal, conversation_id, message_id, target_id, confirmation)


@router.post("/api/chat/{conversation_id}/human-reply")
def send_human_reply_from_chat_ui_endpoint(
    request: Request,
    conversation_id: str,
    reply_text: str = Form(""),
    media_asset_ids_csv: str = Form(""),
    sender_name: str = Form(""),
    reply_mode: str = Form("default"),
    private_target_id: str = Form(""),
    reply_to_id: str = Form("", max_length=64),
    learn_reply: bool = Form(False),
    edit_reason: str = Form(""),
    draft_instruction: str = Form(""),
    original_draft_text: str = Form(""),
    expected_context_version: int | None = Form(None, ge=0),
    expected_handoff_version: int | None = Form(None, ge=0),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
):
    from app.autosale.inbox_pro import (
        learn_confirmed_reply_from_inbox,
        resolve_media_asset_path,
    )
    from app.connectors import ctdozlite
    from app.core.desk_collab import ConversationAssignment, guard_reply_versions, record_human_send_attribution
    from app.core.desk_media import principal_can_access_media_asset

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    if original_draft_text.strip() or learn_reply:
        ensure_principal_permission(principal, "ai")
    mode = reply_mode.strip().lower()
    private_reply = mode == "private_reply"
    conv = get_authorized_conversation_for_principal(
        db,
        principal,
        conversation_id,
        with_for_update=not private_reply,
        populate_existing=True,
    )
    if (
        not principal.is_master_token
        and principal.role == "SALE"
        and conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    ):
        asgn = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if asgn is not None and asgn.assigned_user_id and asgn.assigned_user_id != principal.user_id:
            raise HTTPException(
                status_code=409,
                detail="Hội thoại đang do đồng nghiệp khác phụ trách — hãy Tiếp quản trước khi gửi.",
            )
    effective_sender_name = resolve_effective_sender_name(principal, sender_name)

    from app.autosale.semantic_memory import EDIT_REASONS

    if edit_reason and edit_reason not in EDIT_REASONS:
        raise HTTPException(status_code=400, detail="Invalid edit reason")
    zalo_reply_to = ""
    clean_reply_to_id = ""
    if reply_to_id:
        from app.core.message_parity import resolve_outbound_quote_target

        parent = resolve_outbound_quote_target(db, conv=conv, reply_to_id=reply_to_id)
        if (
            not conv.external_thread_id.startswith("zalo:")
            or conv.channel_type != ChannelType.ZALO.value
            or parent is None
            or not reply_text.strip()
            or reply_mode != "default"
            or settings.ai_provider_mode == "heuristic_fallback"
        ):
            raise HTTPException(422, "Không thể trích dẫn tin này trên Zalo.")
        clean_reply_to_id = parent.id
        zalo_reply_to = parent.external_msg_id
    max_reply_media = 4
    raw_media_ids = [m.strip() for m in (media_asset_ids_csv or "").split(",") if m.strip()]
    media_ids = list(dict.fromkeys(raw_media_ids))
    if media_ids:
        ensure_principal_permission(principal, "read_attachments")
        for mid in media_ids:
            if not principal_can_access_media_asset(db, principal, mid):
                raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
    if conv.external_thread_id.startswith("zalo:"):
        from app.core.models import ExternalConnection

        parts = conv.external_thread_id.split(":", 2)
        conn_ref = parts[1].strip() if len(parts) == 3 else ""
        raw_tid_z = parts[2].strip() if len(parts) == 3 else ""
        linked = db.get(ExternalConnection, conn_ref) if conn_ref else None
        if not conn_ref or not raw_tid_z:
            raise HTTPException(403, "Nguồn hội thoại Zalo không hợp lệ.")
        if (
            linked is None
            or not linked.enabled
            or linked.status != "CONNECTED"
            or linked.account_id != conv.account_id
            or linked.connector_type not in ("zalo_ctdozlite", "zalo_personal")
        ):
            raise HTTPException(403, "Kết nối Zalo của hội thoại không tồn tại, đã tắt, đổi liên kết hoặc chưa sẵn sàng.")
        if linked and linked.connector_type == "zalo_ctdozlite":
            from app.core.message_semantics import upsert_conversation_context
            from app.core.models import ConversationContext

            ctx = db.get(ConversationContext, conv.id)
            if ctx is not None and (ctx.native_thread_id or "").strip() and (ctx.native_thread_id or "").strip() != raw_tid_z:
                raise HTTPException(403, "Mã luồng Zalo không khớp ngữ cảnh gốc của hội thoại.")
            if ctx is None or ctx.provider != "ctdozlite":
                is_grp = bool(ctx is not None and ctx.peer_kind == "GROUP")
                ctx = upsert_conversation_context(
                    db,
                    conversation_id=conv.id,
                    peer_kind="GROUP" if is_grp else "PERSON",
                    thread_type="group" if is_grp else "user",
                    native_thread_id=raw_tid_z,
                    display_name=(conv.customer_name or raw_tid_z)[:256],
                    provider="ctdozlite",
                    evidence={"threadType": "group" if is_grp else "user", "threadName": conv.customer_name or ""},
                )
                db.flush()
            if not ctx or ctx.provider != "ctdozlite":
                raise HTTPException(403, "Kết nối ctdozlite chưa sẵn sàng.")
            if reply_to_id:
                raise HTTPException(422, "ctdozlite chưa hỗ trợ trích dẫn tin nhắn qua REST.")
            if media_ids and not ctdozlite.supports_v2_api(linked):
                raise HTTPException(422, "ctdozlite chỉ hỗ trợ gửi văn bản qua REST.")
    elif conv.external_thread_id.startswith(("meta_msg:", "meta_cmt:", "meta:", "zalo_oa:", "pancake:")):
        from app.core.models import ConversationContext, ExternalConnection

        ext_prefix, _, ext_tail = conv.external_thread_id.partition(":")
        ext_ref, _, ext_peer = ext_tail.partition(":")
        kinds_map = {
            "meta_msg": ("meta_page",),
            "meta_cmt": ("meta_page",),
            "meta": ("meta_page",),
            "zalo_oa": ("zalo_oa",),
            "pancake": ("pancake_chat",),
        }
        expected_kinds = kinds_map.get(ext_prefix, ())
        if expected_kinds and ext_ref:
            matched_conns = (
                db.query(ExternalConnection)
                .filter(
                    ExternalConnection.connector_type.in_(expected_kinds),
                    (ExternalConnection.id == ext_ref) | (ExternalConnection.external_id == ext_ref),
                )
                .all()
            )
            if len(matched_conns) > 1:
                raise HTTPException(403, "Nguồn kết nối bị trùng lặp — không thể gửi an toàn.")
            if len(matched_conns) == 1:
                mc_conn = matched_conns[0]
                if (
                    not mc_conn.enabled
                    or mc_conn.status != "CONNECTED"
                    or mc_conn.account_id != conv.account_id
                ):
                    raise HTTPException(403, "Kết nối gốc của hội thoại đã tắt, đổi liên kết hoặc chưa sẵn sàng.")
        ctx_chk = db.get(ConversationContext, conv.id)
        if (
            ctx_chk is not None
            and (ctx_chk.native_thread_id or "").strip()
            and ext_peer.strip()
            and (ctx_chk.native_thread_id or "").strip() != ext_peer.strip()
        ):
            raise HTTPException(403, "Mã luồng hội thoại không khớp ngữ cảnh gốc.")
    if len(media_ids) > max_reply_media:
        raise HTTPException(
            status_code=400,
            detail=f"Tối đa {max_reply_media} ảnh đính kèm mỗi lần gửi (đang chọn {len(media_ids)} ảnh).",
        )

    attached_titles: list[str] = []
    missing_media_ids: list[str] = []
    for mid in media_ids:
        try:
            asset, _fpath = resolve_media_asset_path(db, mid)
        except FileNotFoundError:
            missing_media_ids.append(mid)
            continue
        attached_titles.append(f"[Ảnh đính kèm: {asset.title}](/api/media/files/{asset.id})")
    if missing_media_ids:
        missing_list = ", ".join(missing_media_ids)
        raise HTTPException(
            status_code=422,
            detail=f"Ảnh đính kèm không khả dụng hoặc đã bị xóa: {missing_list}. Vui lòng gỡ ảnh lỗi rồi thử gửi lại.",
        )

    effective_text = (reply_text or "").strip()
    if "[Ảnh đính kèm:" in effective_text or "[Tệp đính kèm:" in effective_text:
        raise HTTPException(422, "Chọn ảnh hoặc tệp từ thư viện để gửi.")
    if attached_titles:
        effective_text = (effective_text + "\n" + "\n".join(attached_titles)).strip()
    if not effective_text:
        raise HTTPException(status_code=400, detail="Reply text or media attachment required")

    # Javis OS `private_reply` mode: send 1-on-1 Messenger DM to the author of a Fanpage comment (`meta_cmt:`)
    ext_tid = conv.external_thread_id or ""
    if mode not in {"default", "comment", "private_reply"} or (private_target_id and not private_reply):
        raise HTTPException(400, "Chế độ trả lời không hợp lệ.")
    if private_reply and (conv.channel_type != ChannelType.FANPAGE.value
                          or not re.fullmatch(r"meta_cmt:[^:\s]+:.+", ext_tid)):
        raise HTTPException(400, "Chỉ nhắn riêng từ bình luận Fanpage.")
    last_cust = None
    last_cust_id: str | None = None
    if learn_reply:
        last_cust = (
            db.query(Message.id, Message.external_msg_id)
            .filter_by(account_id=conv.account_id, conversation_id=conv.id, sender_origin=SenderOrigin.CUSTOMER.value)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .first()
        )
        last_cust_id = last_cust.id if last_cust else None
    if private_reply:
        if media_ids:
            raise HTTPException(
                status_code=400,
                detail="Nhắn riêng từ bình luận Fanpage (Private Reply) của Meta chỉ hỗ trợ tin nhắn chữ lần đầu.",
            )
        if len(effective_text) > 1900:
            raise HTTPException(400, "Tin nhắn riêng tối đa 1.900 ký tự.")
    if conv.channel_type == ChannelType.FANPAGE.value:
        from app.connectors.meta_graph import reconcile_fanpage_uncertain_tasks_with_recorded_receipts

        reconciled_ids = reconcile_fanpage_uncertain_tasks_with_recorded_receipts(db, conv)
        if reconciled_ids:
            db.commit()
            conv = get_authorized_conversation_for_principal(
                db,
                principal,
                conversation_id,
                with_for_update=not private_reply,
                populate_existing=True,
            )
    guard_reply_versions(db, conv, principal, expected_context_version, expected_handoff_version)
    ensure_no_unresolved_transport_send(db, conv)
    if private_reply:
        expected_context_version = conv.context_version
        expected_handoff_version = conv.handoff_version
        page_ref_priv = ext_tid.split(":", 2)[1]
        priv_res = _send_private_comment_reply(db, conv, private_target_id, page_ref_priv, effective_text)
        if not priv_res.get("ok"):
            priv_status = (
                "blocked"
                if priv_res.get("blocked_by_stop_all")
                else ("uncertain" if priv_res.get("uncertain") else "failed")
            )
            if priv_status == "uncertain":
                from app.core.realtime_bus import publish_inbox_event

                publish_inbox_event(conv_id=conversation_id, source="human_private_reply", imported=0)
            return {
                "ok": True,
                "action": "PRIVATE_REPLY",
                "conversation_id": conversation_id,
                "delivery_status": priv_status,
                "dispatch_detail": _sanitize_task_error_text(priv_res.get("error")),
            }
        from app.autosale.inbox_pro import (
            clear_conversation_ai_draft,
            get_account_yield_minutes,
            record_human_yield_window,
        )

        conv_locked = db.get(Conversation, conversation_id, with_for_update=True, populate_existing=True)
        if not conv_locked:
            db.rollback()
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not principal.can_access_account(conv_locked.account_id):
            db.rollback()
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        conv = conv_locked
        note_msg = Message(
            id=f"msg_privnote_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            channel_type=conv.channel_type,
            account_id=conv.account_id,
            external_msg_id=f"priv_note_{priv_res.get('message_id') or uuid.uuid4().hex[:8]}"[:128],
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            source_id=f"cw:human_ui:{effective_sender_name[:24]}:{uuid.uuid4().hex[:6]}",
            content_text=f"[Đã nhắn riêng Messenger] {(reply_text or '').strip()}",
            created_at=utcnow(),
        )
        db.add(note_msg)
        priv_task_id = priv_res.get("task_id")
        if priv_task_id:
            priv_task = db.get(Task, priv_task_id, with_for_update=True, populate_existing=True)
            if priv_task and priv_task.conversation_id == conv.id and priv_task.account_id == conv.account_id:
                try:
                    priv_payload = json.loads(priv_task.payload_json or "{}")
                except (TypeError, ValueError):
                    priv_payload = {}
                if not isinstance(priv_payload, dict):
                    priv_payload = {}
                priv_task.payload_json = json.dumps({**priv_payload, "local_message_id": note_msg.id})
        pre_bump_context_version = conv.context_version
        conv.context_version = (conv.context_version or 1) + 1
        if conv.handoff_version == expected_handoff_version:
            yield_min_priv = get_account_yield_minutes(db, conv.account_id)
            if yield_min_priv < 0:
                conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
                conv.handoff_version = (conv.handoff_version or 1) + 1
            elif yield_min_priv > 0:
                if conv.handoff_state == HandoffState.WAITING_HUMAN.value:
                    conv.handoff_state = HandoffState.AI_DRAFT.value
                record_human_yield_window(db, conv.id, minutes=yield_min_priv, commit=False)
        if pre_bump_context_version == expected_context_version:
            clear_conversation_ai_draft(db, conv.id, commit=False)
        record_human_send_attribution(
            db, conv, principal, approved_ai_draft=bool(original_draft_text.strip())
        )
        db.commit()
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(conv_id=conv.id, source="human_private_reply", imported=1)
        learned_priv: dict[str, Any] | None = None
        if learn_reply and last_cust_id and priv_res.get("message_id"):
            learned_priv = learn_confirmed_reply_from_inbox(
                db,
                conversation_id=conv.id,
                customer_message_id=last_cust_id,
                sent_text=(reply_text or "").strip(),
                instruction=draft_instruction,
                original_draft=original_draft_text, edit_reason=edit_reason,
            )
        return {
            "ok": True,
            "action": "PRIVATE_REPLY_SENT",
            "reply_mode": "private_reply",
            "conversation_id": conv.id,
            "message_id": note_msg.id,
            "delivery_status": "sent",
            "dispatch_detail": None,
            "learned": learned_priv,
        }

    clean_sender = effective_sender_name
    src_id = (
        f"cw:human_ui:{clean_sender}:{uuid.uuid4().hex[:8]}"
        if clean_sender
        else f"cw:human_ui:{uuid.uuid4().hex[:8]}"
    )

    inbox_type = resolve_conversation_inbox_type(conv)
    if not inbox_type or inbox_type == "TIKTOK_API_CHANNEL":
        raise HTTPException(422, "Kênh này chưa hỗ trợ gửi tin.")
    outcome = handle_chatwoot_message_webhook(
        db,
        inbox_type=inbox_type,
        account_id=conv.account_id,
        external_thread_id=conv.external_thread_id,
        external_msg_id=f"m_hum_ui_{uuid.uuid4().hex[:8]}",
        message_type="outgoing",
        private=False,
        source_id=src_id,
        content_text=effective_text,
        staff_sender=principal,
        approved_ai_draft=bool(original_draft_text.strip()),
        desk_media_ids=media_ids,
        desk_caption=(reply_text or "").strip(),
        desk_reply_id=clean_reply_to_id,
        zalo_reply_to=zalo_reply_to,
        edit_reason=edit_reason,
        learn_customer_id=last_cust.id if learn_reply and last_cust and (
            draft_instruction.strip() or original_draft_text.strip() and original_draft_text.strip() != reply_text.strip()
        ) else None,
        chatwoot_conversation_id=conv.chatwoot_conversation_id,
        customer_name=conv.customer_name,
    )

    relay_zalo = conv.channel_type == ChannelType.ZALO.value and ctdozlite.is_zalo_relay_mode_account(db, conv.account_id)
    chatwoot_synced: bool | None = None
    tick_res: dict[str, Any] | None = None
    tick_error: str | None = None
    if settings.ai_provider_mode != "heuristic_fallback":
        if settings.chatwoot_api_access_token.strip():
            try:
                from app.transport.chatwoot import sync_single_conversation_to_chatwoot

                db.refresh(conv)
                sync_single_conversation_to_chatwoot(db, conv)
                chatwoot_synced = True
            except Exception:
                chatwoot_synced = False
        if not relay_zalo and is_connector_outbound_target(
            channel_type=conv.channel_type,
            account_id=conv.account_id,
            external_thread_id=conv.external_thread_id,
        ):
            try:
                tick_res = worker_manager.orchestrator.run_account_tick(db, account_id=conv.account_id)
            except Exception as exc:
                tick_error = str(exc)[:240]

    task_obj = db.get(Task, outcome.created_task_id) if outcome.created_task_id else None
    if task_obj is not None:
        db.refresh(task_obj)
    task_status = task_obj.status if task_obj is not None else None
    dispatch_action = str(tick_res.get("action")) if isinstance(tick_res, dict) and tick_res.get("action") else None
    tick_same_task = bool(
        isinstance(tick_res, dict)
        and outcome.created_task_id
        and tick_res.get("task_id") == outcome.created_task_id
    )
    raw_tick_detail = (
        str(tick_res.get("detail"))
        if isinstance(tick_res, dict) and tick_res.get("detail")
        else None
    )
    raw_detail = (
        (task_obj.error_message if task_obj and task_obj.error_message else None)
        or (raw_tick_detail if (tick_same_task or dispatch_action in ("SKIPPED_OUTSIDE_SCHEDULE", "SKIPPED_STOP_ALL", "SKIPPED_ACCOUNT_INACTIVE")) else None)
        or tick_error
    )

    if outcome.created_task_id is None:
        if outcome.action == "HUMAN_TAKEOVER":
            delivery_status = "recorded_only"
            dispatch_detail: str | None = None
        else:
            delivery_status = "ignored"
            dispatch_detail = outcome.action
    else:
        acc_chk = db.get(Account, conv.account_id)
        delivery_status, dispatch_detail = _map_task_status_to_delivery(
            task_status,
            dispatch_action=dispatch_action,
            dispatch_detail=raw_detail,
            tick_ok=bool(tick_res.get("ok")) if isinstance(tick_res, dict) and "ok" in tick_res else None,
            tick_same_task=tick_same_task,
            stop_all_enabled=is_stop_all_enabled(db),
            account_inactive_reason=_resolve_account_inactive_reason(acc_chk),
            tick_error=tick_error,
        )

    learned_flag = bool(task_obj and db.info.pop("learned_task_id", None) == task_obj.id)
    if not learned_flag and learn_reply and last_cust and delivery_status == "sent" and task_status == TaskStatus.SUCCEEDED.value:
        learn_res = learn_confirmed_reply_from_inbox(
            db,
            conversation_id=conv.id,
            customer_message_id=last_cust.id,
            sent_text=(reply_text or "").strip(),
            instruction=draft_instruction,
            original_draft=original_draft_text, edit_reason=edit_reason,
        )
        learned_flag = bool(learn_res.get("learned"))

    from app.core.realtime_bus import publish_inbox_event, wake_connector_outbound

    publish_inbox_event(conv_id=conv.id, source="human_reply", imported=1)
    if outcome.created_task_id:
        if not relay_zalo and conv.channel_type != ChannelType.PERSONAL.value and not settings.offline_test_mode:
            if task_status == TaskStatus.PENDING.value:
                worker_manager.dispatch_connector_human_task(conv.account_id, outcome.created_task_id)
            else:
                wake_connector_outbound()
        else:
            wake_connector_outbound()

    if "application/json" in (request.headers.get("Accept") or "").lower():
        return {
            "ok": True,
            "action": outcome.action,
            "conversation_id": conv.id,
            "message_id": outcome.message_id,
            "created_task_id": outcome.created_task_id,
            "handoff_state": outcome.handoff_state,
            "delivery_status": delivery_status,
            "task_status": task_status,
            "dispatch_action": dispatch_action,
            "dispatch_detail": dispatch_detail,
            "chatwoot_synced": chatwoot_synced,
            "learned": learned_flag,
        }
    return RedirectResponse(url="/inbox", status_code=303)


@router.post("/api/chat/{conversation_id}/ai-suggest")
def suggest_ai_reply_for_conversation_endpoint(
    request: Request,
    conversation_id: str,
    instruction: str = Form(""),
    persist_draft: bool = Form(True),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Generate a Truth-Guardrail-validated AI reply suggestion for the Sale without auto-sending.
    Supports Javis OS `instruction` ('lệnh cho AI' typed directly in the composer) + `CustomerProfile` context!
    """
    from app.ai.client import StatelessAIOrchestrator
    from app.autosale.inbox_pro import (
        build_conversation_history_with_profile,
        build_living_customer_memory,
        save_conversation_ai_draft,
    )
    from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "ai")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)

    clean_inst = " ".join((instruction or "").split())[:500]
    last_inbound = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.account_id == conv.account_id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    if last_inbound is None and settings.ai_provider_mode not in ("direct_9router", "cloud_ai"):
        last_inbound = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
            .first()
        )
    base_customer_text = (last_inbound.content_text if last_inbound else "").strip()
    acc = db.get(Account, conv.account_id)
    persona_id = (acc.persona_id if acc and acc.persona_id else None) or "sale_1"
    recent_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id, Message.account_id == conv.account_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(settings.ai_recent_messages_limit)
        .all()
    )
    history_turns = build_conversation_history_with_profile(
        db, conv.id, recent_msgs, include_profile=False
    )

    ai = StatelessAIOrchestrator()
    if settings.ai_provider_mode in ("direct_9router", "cloud_ai"):
        from app.brain.customer_profiles import record_ai_consultation_thought

        original_versions = (conv.context_version, conv.handoff_version)
        aid, cid = conv.account_id, conv.id
        memory = build_living_customer_memory(db, conv)
        db.rollback()
        db.info["ai_read_only"] = True
        ok_auto, auto_out, auto_info = ai.execute_autonomous_chat_reply(
            db,
            account_id=aid,
            entity_id=cid,
            persona_id=persona_id,
            customer_text=base_customer_text,
            catalog_adapter=catalog_adapter,
            conversation_history=history_turns,
            customer_memory=memory,
            sale_instruction=clean_inst,
        )
        conv_after = db.get(Conversation, cid, with_for_update=True, populate_existing=True)
        if conv_after is None or not principal.can_access_account(conv_after.account_id) or (conv_after.context_version, conv_after.handoff_version) != original_versions:
            db.rollback()
            return {"ok": False, "error": "Hội thoại vừa thay đổi. Hãy đọc tin mới trước khi soạn lại."}
        conv = conv_after
        if not ok_auto or not auto_out:
            err_hint = f"AI chưa thể gợi ý câu trả lời ({auto_info})."
            try:
                record_ai_consultation_thought(
                    db,
                    conversation_id=conv.id,
                    paused_reason=err_hint,
                    commit=True,
                )
            except Exception:
                pass
            return {"ok": False, "error": err_hint}
        if auto_out.get("decision") == "wait":
            if persist_draft:
                from app.autosale.inbox_pro import clear_conversation_ai_draft

                clear_conversation_ai_draft(db, conv.id, commit=True)
            return {"ok": True, "conversation_id": conv.id, "decision": "wait",
                    "reason": auto_out.get("reason"), "sale_request": auto_out.get("sale_request"), "draft_text": ""}
        if auto_out.get("need_handoff"):
            if auto_out.get("opt_out"):
                from app.autosale.inbox_pro import record_customer_opt_out

                record_customer_opt_out(db, conv.id)
            reason = auto_out.get("handoff_reason") or "Sale cần trực tiếp hỗ trợ."
            record_ai_consultation_thought(
                db, conversation_id=conv.id, paused_reason=reason,
                thought_summary=auto_out.get("ai_thought_summary", ""),
                preview_only=True, commit=True,
            )
            return {"ok": False, "error": reason}
        auto_reply_txt = str(auto_out["reply_text"])
        deep_thought_txt = str(auto_out.get("deep_thinking") or auto_out.get("ai_thought_summary") or "").strip()
        updated_ctx_txt = str(auto_out.get("updated_customer_context") or "").strip()
        if persist_draft:
            save_conversation_ai_draft(
                db,
                conv.id,
                draft_text=auto_reply_txt,
                context_version=conv.context_version,
                commit=False,
            )
        all_skus_suggest = list(
            dict.fromkeys([*(auto_out.get("referenced_skus") or []), *(auto_out.get("sap_ve_skus") or [])])
        )
        try:
            record_ai_consultation_thought(
                db,
                conversation_id=conv.id,
                thought_summary=deep_thought_txt,
                updated_context=updated_ctx_txt,
                preview_only=True,
                referenced_skus=all_skus_suggest,
                paused_reason=(
                    str(auto_out.get("handoff_reason") or "").strip()
                    if auto_out.get("need_handoff") is True
                    else ""
                ),
                reply_preview=auto_reply_txt[:160],
                commit=False,
            )
        except Exception:
            pass
        db.commit()
        return {
            "ok": True,
            "conversation_id": conv.id,
            "draft_text": auto_reply_txt,
            "decision": auto_out.get("decision"),
            "sale_request": auto_out.get("sale_request"),
            "claims": auto_out.get("claims", []),
            "instruction": clean_inst,
            "referenced_skus": all_skus_suggest,
            "deep_thinking": deep_thought_txt,
            "ai_thought_summary": deep_thought_txt,
            "updated_customer_context": updated_ctx_txt,
            "quality": auto_out.get("quality"),
            "autonomous_ai": True,
        }

    if clean_inst and base_customer_text:
        customer_text = f"{base_customer_text}\n[Chỉ dẫn của Sale cho câu trả lời này: {clean_inst}]"
    elif clean_inst:
        customer_text = clean_inst
    else:
        customer_text = base_customer_text or "Khách cần tư vấn laptop văn phòng / sinh viên còn hàng."

    if clean_inst:
        history_turns.append(f"SALE_INSTRUCTION: {clean_inst}")
    allowed_tpls = get_allowed_template_ids(db, persona_id=persona_id, task_type="chat")
    effective_task_type = "chat"
    if not allowed_tpls:
        allowed_tpls = get_allowed_template_ids(db, persona_id="sale_1", task_type="chat")
    if not allowed_tpls:
        effective_task_type = "comment"
        allowed_tpls = get_allowed_template_ids(db, persona_id=persona_id, task_type="comment") or get_allowed_template_ids(
            db, persona_id="sale_1", task_type="comment"
        )

    original_versions = (conv.context_version, conv.handoff_version)
    aid, cid = conv.account_id, conv.id
    db.rollback()
    ok, ai_output, info = ai.execute_stateless_workflow(
        db,
        account_id=aid,
        entity_id=cid,
        task_type=effective_task_type,
        persona_id=persona_id,
        customer_text=customer_text,
        catalog_adapter=catalog_adapter,
        conversation_history=history_turns,
    )
    if (not ok or not ai_output) and info == "NO_SELLABLE_CATALOG_ITEMS":
        from app.content.guardrail import generate_conversational_out_of_stock_reply

        oos_draft = generate_conversational_out_of_stock_reply(
            customer_text=customer_text,
            conversation_history=history_turns,
        )
        if persist_draft:
            locked_conv = db.get(Conversation, cid, with_for_update=True, populate_existing=True)
            if locked_conv is None or (locked_conv.context_version, locked_conv.handoff_version) != original_versions:
                db.rollback()
                return {"ok": False, "error": "Hội thoại vừa thay đổi. Hãy đọc tin mới trước khi soạn lại."}
            save_conversation_ai_draft(
                db,
                locked_conv.id,
                draft_text=oos_draft,
                context_version=locked_conv.context_version,
                commit=True,
            )
        return {
            "ok": True,
            "conversation_id": cid,
            "draft_text": oos_draft,
            "instruction": clean_inst,
            "referenced_skus": [],
            "out_of_stock_fallback": True,
        }
    if not ok or not ai_output:
        return {"ok": False, "error": f"AI chưa thể gợi ý câu trả lời ({info})."}

    render_res = render_and_validate_ai_output(
        ai_output=ai_output,
        allowed_templates=allowed_tpls,
        catalog_adapter=catalog_adapter,
        customer_source_text=customer_text,
    )
    if not render_res.passed or not render_res.rendered_text:
        return {"ok": False, "error": f"Chốt kiểm giá chặn gợi ý ({render_res.failure_reason})."}

    if persist_draft:
        locked_conv = db.get(Conversation, cid, with_for_update=True, populate_existing=True)
        if locked_conv is None or (locked_conv.context_version, locked_conv.handoff_version) != original_versions:
            db.rollback()
            return {"ok": False, "error": "Hội thoại vừa thay đổi. Hãy đọc tin mới trước khi soạn lại."}
        save_conversation_ai_draft(
            db,
            locked_conv.id,
            draft_text=render_res.rendered_text,
            context_version=locked_conv.context_version,
            commit=True,
        )

    return {
        "ok": True,
        "conversation_id": cid,
        "draft_text": render_res.rendered_text,
        "instruction": clean_inst,
        "referenced_skus": render_res.referenced_skus,
    }


@router.post("/api/inbox/sync-chatwoot")
def sync_omnichannel_to_chatwoot_endpoint(
    request: Request,
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.config import REPO_ROOT
    from app.transport.chatwoot import provision_and_sync_all_to_chatwoot

    verify_admin_form_csrf(request, csrf_token)
    if not settings.chatwoot_api_access_token.strip():
        msg = "Chưa có CHATWOOT_API_ACCESS_TOKEN. Hãy nhập token trong mục Cài đặt trước."
        if "application/json" in (request.headers.get("Accept") or "").lower():
            return {"ok": False, "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    cw_low = settings.chatwoot_base_url.lower()
    if ("127.0.0.1" in cw_low or "localhost" in cw_low) and settings.chatwoot_webhook_auth_mode == "hmac":
        settings.chatwoot_webhook_auth_mode = "v3_14_shared_token"
        try:
            env_path = REPO_ROOT / ".env"
            if env_path.exists():
                _upsert_env_file(env_path, {"CHATWOOT_WEBHOOK_AUTH_MODE": "v3_14_shared_token"})
        except Exception:
            pass

    is_local_cw = "127.0.0.1" in cw_low or "localhost" in cw_low
    res = provision_and_sync_all_to_chatwoot(
        db,
        bridge_webhook_url=None if is_local_cw else str(request.base_url).rstrip("/"),
    )
    if "application/json" in (request.headers.get("Accept") or "").lower():
        return res
    if not res.get("ok"):
        return _redirect_with_flash(
            redirect_to,
            str(res.get("error") or "Đồng bộ sang Chatwoot thất bại."),
            kind="danger",
        )
    msg = (
        f"Đã đồng bộ 2 chiều Chatwoot thành công: gắn {res.get('inboxes_ready', 0)} Inbox kênh "
        f"(Messenger / Pancake / Zalo), đẩy {res.get('conversations_synced', 0)} hội thoại và "
        f"{res.get('messages_pushed', 0)} tin nhắn lên Chatwoot!"
    )
    return _redirect_with_flash(redirect_to, msg, kind="ok")


@router.get("/api/inbox/live")
def list_inbox_conversations_live_endpoint(
    response: Response,
    order: str = "",
    peer: str = "",
    channel: str = "",
    account_id: str = "",
    q: str = "",
    handoff: str = "",
    outcome: str = "",
    who: str = "",
    bucket: str = "",
    tag: str = "",
    unread_only: bool = False,
    cursor: str = Query(default="", max_length=128),
    limit: int = Query(default=60, ge=1, le=300),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.api.templating import HANDOFF_STATE_LABELS
    from app.autosale.inbox_pro import (
        compute_conversation_who_state,
        compute_inbox_filter_and_channel_counts,
        format_inbox_vn_timestamp,
        inbox_conversation_page,
    )
    from app.autosale.inbox_projection import (
        build_thread_contract,
        channel_short_label,
        load_thread_window_context,
    )
    from app.core.desk_collab import load_assignments_and_presence_map
    from app.core.models import ExternalConnection

    response.headers["Cache-Control"] = "no-store, private"
    can_view_phone = principal.has_permission("view_phone")
    can_use_ai = principal.has_permission("ai")
    scoped_allowed = principal.allowed_account_ids if principal.account_scope_restricted else None
    empty_filter_counts = {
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
    empty_channel_counts = {
        "ALL": 0,
        "ZALO": 0,
        "FANPAGE": 0,
        "PANCAKE": 0,
        "PERSONAL": 0,
        "TIKTOK": 0,
        "WEBSITE": 0,
    }

    ai_visibility_allowed = bool(
        principal.is_master_token
        or (
            principal.account_scope_restricted
            and principal.allowed_account_ids
            and principal.has_permission("view")
            and (principal.has_permission("ai") or principal.has_permission("admin"))
        )
    )
    if (account_id.strip() and not principal.can_access_account(account_id.strip())) or (
        not can_view_phone and q.strip() and is_phone_like_query(q)
    ):
        authorized_ids = [
            a.id for a in db.query(Account).all() if principal.can_access_account(a.id)
        ]
        return {
            "ok": True,
            "has_more": False,
            "next_cursor": None,
            "total": 0,
            "limit": min(300, max(1, int(limit))),
            "waiting_human_count": 0,
            "unread_total_count": 0,
            "who_counts": {"you": 0, "ai": 0, "owner": 0, "log": 0, "all": 0, "unread": 0},
            "filter_counts": empty_filter_counts,
            "channel_counts": empty_channel_counts,
            "account_counts": {},
            "authorized_account_ids": authorized_ids,
            "ai_visibility_allowed": ai_visibility_allowed,
            "grants_fingerprint": principal.grants_fingerprint,
            "stop_all": is_stop_all_enabled(db),
            "channel_health": {} if principal.account_scope_restricted else worker_manager.inbox_channel_health(),
            "conversations": [],
        }

    accounts = [a for a in db.query(Account).all() if principal.can_access_account(a.id)]
    accounts_map = {a.id: (a.name or a.id) for a in accounts}
    accounts_obj_map = {a.id: a for a in accounts}
    connections = db.query(ExternalConnection).all()
    allowed_conn_ids = {c.id for c in connections if principal.can_access_account(c.account_id)}
    stop_all_now = is_stop_all_enabled(db)
    safe_limit = min(300, max(1, int(limit)))
    try:
        convs, who_counts, total, next_cursor = inbox_conversation_page(
            db,
            channel=channel,
            peer=peer,
            account_id=account_id,
            q=q,
            handoff=handoff,
            outcome=outcome,
            limit=safe_limit,
            offset=0,
            cursor=cursor,
            stop_all=stop_all_now,
            who=who,
            bucket=bucket,
            viewer_user_id=principal.user_id,
            allowed_account_ids=scoped_allowed,
            tag=tag,
            unread_only=unread_only,
            unread_first=order == "unread" or (not order and cursor.count("|") == 2),
        )
    except (ValueError, OverflowError) as exc:
        raise HTTPException(400, "Con trỏ hoặc bộ lọc danh sách hội thoại không hợp lệ.") from exc
    filter_counts, channel_counts, account_counts = compute_inbox_filter_and_channel_counts(
        db,
        allowed_account_ids=scoped_allowed,
        viewer_user_id=principal.user_id,
        channel=channel,
        account_id=account_id,
        peer=peer,
        q=q,
        handoff=handoff,
        outcome=outcome,
        tag=tag,
    )
    if principal.account_scope_restricted:
        convs = [c for c in convs if principal.can_access_account(c.account_id)]
    conv_ids = [c.id for c in convs]
    (
        contexts,
        inbox_states_map,
        sla_map,
        tags_by_conv,
        yield_map,
        last_msg_by_conv,
        msg_count_by_conv,
        ai_activity_map,
        matched_snippets,
    ) = load_thread_window_context(db, conv_ids, q)
    staff_states(db, principal.user_id, conv_ids, inbox_states_map)
    assignments_map, presence_map = load_assignments_and_presence_map(db, conv_ids)

    raw_health = worker_manager.inbox_channel_health()
    if principal.account_scope_restricted and isinstance(raw_health, dict):
        scoped_health: Any = {k: v for k, v in raw_health.items() if k in allowed_conn_ids}
    else:
        scoped_health = raw_health

    from app.api.routes_desk import _apply_unresolved_send_capabilities, _desk_send_states_batch
    from app.autosale.inbox_media import restricted_text
    from app.core.message_parity import default_message_sender_name, format_thread_last_preview
    from app.core.message_semantics import (
        message_content_map,
        native_group_avatar,
        native_group_count,
        native_group_crm_alias,
        native_group_title,
    )

    send_states = _desk_send_states_batch(db, convs)
    last_meta_by_msg = message_content_map(db, [m.id for m in last_msg_by_conv.values()])
    can_read_attachments = principal.has_permission("read_attachments")
    cw_base = settings.chatwoot_base_url.rstrip("/")
    items: list[dict[str, Any]] = []
    for c in convs:
        last_m = last_msg_by_conv.get(c.id)
        last_mc = last_meta_by_msg.get(last_m.id) if last_m else None
        last_sender_name = (
            default_message_sender_name(
                last_m,
                last_mc,
                conv=c,
                context=contexts.get(c.id),
                account_name=accounts_map.get(c.account_id, ""),
                can_view_phone=can_view_phone,
            )
            if last_m
            else ""
        )
        ist = inbox_states_map.get(c.id) or {}
        ch_short, is_pancake = channel_short_label(c)
        unresolved, previous, reason, _, n_pending = send_states[c.id]
        contract = apply_principal_capabilities_to_contract(
            _apply_unresolved_send_capabilities(
                build_thread_contract(c, accounts_obj_map.get(c.account_id), contexts.get(c.id), connections, stop_all_now),
                has_unresolved_send=unresolved, unresolved_reason=reason,
            ),
            principal,
        )
        cw_url = (
            f"{cw_base}/app/accounts/{settings.chatwoot_account_id}/conversations/{c.chatwoot_conversation_id}"
            if (c.chatwoot_conversation_id and principal.is_master_token)
            else ""
        )
        hmeta = HANDOFF_STATE_LABELS.get(c.handoff_state, {"label": c.handoff_state, "badge": "neutral"})
        who_info = compute_conversation_who_state(
            c,
            account=accounts_obj_map.get(c.account_id),
            is_unread=bool(ist.get("is_unread")),
            ai_draft_text=str(ist.get("ai_draft_text") or "") if can_use_ai else "",
            stop_all=stop_all_now,
            yield_until=yield_map.get(c.id),
        )
        disp_cust = native_group_title(contexts.get(c.id)) or c.customer_name or c.external_thread_id
        disp_crm_alias = native_group_crm_alias(c, contexts.get(c.id))
        disp_last = format_thread_last_preview(
            matched_snippets.get(c.id) or ((last_m.content_text or "").strip() if last_m else ""),
            None if matched_snippets.get(c.id) else last_mc,
        )
        disp_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
        disp_order = c.order_code or ""
        if not can_view_phone:
            disp_cust = mask_phone_numbers(disp_cust)
            disp_crm_alias = mask_phone_numbers(disp_crm_alias)
            disp_last = mask_phone_numbers(disp_last)
            disp_draft = mask_phone_numbers(disp_draft)
            disp_order = mask_phone_numbers(disp_order)
        items.append(
            {
                "id": c.id,
                "customer_name": disp_cust,
                "crm_alias": disp_crm_alias,
                "member_count": native_group_count(contexts.get(c.id)),
                "avatar_url": native_group_avatar(contexts.get(c.id)) if can_read_attachments else "",
                "external_thread_id": c.external_thread_id,
                "channel_type": c.channel_type,
                "channel_short": ch_short,
                "peer_kind": contract["peer_kind"],
                "thread_type": contract["thread_type"],
                "is_pancake": is_pancake,
                "capabilities": contract["capabilities"],
                "source_refs": contract["source_refs"],
                "send_block_reason": contract["send_block_reason"],
                "account_id": c.account_id,
                "account_name": accounts_map.get(c.account_id, c.account_id),
                "handoff_state": c.handoff_state,
                "handoff_version": c.handoff_version,
                "handoff_label": hmeta["label"],
                "handoff_badge": hmeta["badge"],
                "lead_outcome": c.lead_outcome or "",
                "order_code": disp_order,
                "source_tag": c.source_tag or "",
                "chatwoot_conversation_id": c.chatwoot_conversation_id if principal.is_master_token else None,
                "chatwoot_thread_url": cw_url,
                "last_message_text": restricted_text(disp_last, can_read_attachments),
                "last_message_id": last_m.id if last_m else "",
                "unread_version": ist.get("unread_version"),
                "has_unresolved_send": unresolved,
                "previous_send_uncertain": previous,
                "unresolved_send_count": n_pending,
                "last_sender_origin": last_m.sender_origin if last_m else "",
                "last_sender_name": last_sender_name,
                "last_message_at": format_inbox_vn_timestamp(last_m.created_at) if last_m else "",
                "messages_count": msg_count_by_conv.get(c.id, 0),
                "sla": sla_map.get(c.id),
                "tags": (
                    tags_by_conv.get(c.id, [])[:2]
                    if can_view_phone
                    else [
                        {
                            **t,
                            **{
                                k: mask_phone_numbers(t[k])
                                for k in ("tag_label", "tag_key", "label", "key")
                                if isinstance(t.get(k), str)
                            },
                        }
                        for t in tags_by_conv.get(c.id, [])[:2]
                        if isinstance(t, dict)
                    ]
                ),
                "is_unread": bool(ist.get("is_unread")),
                "unread_count": int(ist.get("unread_count") or 0),
                "marked_unread_manually": bool(ist.get("marked_unread_manually")),
                "ai_draft_text": disp_draft,
                "ai_activity": ai_activity_map.get(c.id) if can_use_ai else None,
                "assignment": assignments_map.get(c.id),
                "presence": presence_map.get(c.id, []),
                **who_info,
            }
        )
    return {
        "ok": True,
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
        "total": total,
        "limit": safe_limit,
        "waiting_human_count": sum(1 for row in items if row["handoff_state"] == HandoffState.WAITING_HUMAN.value),
        "unread_total_count": sum(1 for row in items if row["is_unread"]),
        "who_counts": who_counts,
        "filter_counts": filter_counts,
        "channel_counts": channel_counts,
        "account_counts": account_counts,
        "authorized_account_ids": [a.id for a in accounts],
        "ai_visibility_allowed": ai_visibility_allowed,
        "grants_fingerprint": principal.grants_fingerprint,
        "stop_all": stop_all_now,
        "channel_health": scoped_health,
        "conversations": items,
    }


@router.post("/api/inbox/bulk-assign")
async def web_inbox_bulk_assign_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_collab import bulk_assign_conversations

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Dữ liệu giao hàng loạt không hợp lệ.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Dữ liệu giao hàng loạt không hợp lệ.")
    verify_admin_form_csrf(request, str(body.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""))
    ensure_principal_permission(principal, "assign")
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=400, detail="Cần chọn ít nhất một hội thoại.")
    try:
        return bulk_assign_conversations(
            db,
            actor=principal,
            items=[it for it in raw_items if isinstance(it, dict)],
            target_user_id=str(body.get("target_user_id") or ""),
            confirmed=bool(body.get("confirmed")),
        )
    except ValueError as exc:
        if str(exc) == "CONFIRMATION_REQUIRED":
            raise HTTPException(status_code=400, detail="Cần xác nhận trước khi giao hàng loạt.") from exc
        raise HTTPException(status_code=400, detail="Danh sách giao hàng loạt không hợp lệ.") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Không đủ quyền giao cho tài khoản này.") from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản Sale.") from exc


@router.get("/api/inbox/saved-views")
def web_inbox_list_saved_views_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_collab import list_saved_views, normalize_server_origin

    origin = normalize_server_origin(str(request.base_url))
    return {
        "ok": True,
        "user_id": principal.user_id,
        "server_origin": origin,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=origin, principal=principal),
    }


@router.post("/api/inbox/saved-views")
async def web_inbox_create_saved_view_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_collab import create_saved_view, list_saved_views, normalize_server_origin

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Dữ liệu bộ lọc không hợp lệ.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Dữ liệu bộ lọc không hợp lệ.")
    verify_admin_form_csrf(request, str(body.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""))
    origin = normalize_server_origin(str(request.base_url))
    raw_filters = body.get("filters")
    filters_dict: dict[str, Any] = raw_filters if isinstance(raw_filters, dict) else {}
    try:
        view = create_saved_view(
            db,
            user_id=principal.user_id,
            server_origin=origin,
            name=str(body.get("name") or ""),
            filters=filters_dict,
            principal=principal,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "view": view,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=origin, principal=principal),
    }


@router.delete("/api/inbox/saved-views/{view_id}")
def web_inbox_delete_saved_view_endpoint(
    request: Request,
    view_id: str,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_collab import delete_saved_view, list_saved_views, normalize_server_origin

    verify_admin_form_csrf(request, str(request.headers.get("X-CSRF-Token") or request.query_params.get("csrf_token") or ""))
    origin = normalize_server_origin(str(request.base_url))
    if not delete_saved_view(db, user_id=principal.user_id, server_origin=origin, view_id=view_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ lọc đã lưu.")
    return {
        "ok": True,
        "deleted_id": view_id,
        "views": list_saved_views(db, user_id=principal.user_id, server_origin=origin, principal=principal),
    }


@router.delete("/api/inbox/saved-views")
def web_inbox_clear_saved_views_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.desk_collab import clear_saved_views_for_user, normalize_server_origin

    verify_admin_form_csrf(request, str(request.headers.get("X-CSRF-Token") or request.query_params.get("csrf_token") or ""))
    origin = normalize_server_origin(str(request.base_url))
    cleared = clear_saved_views_for_user(db, user_id=principal.user_id, server_origin=origin)
    return {"ok": True, "cleared": cleared, "views": []}


@router.get("/api/inbox/stream")
def inbox_sse_stream_endpoint(
    once: bool = Query(False),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Server-Sent Events (SSE) stream notifying `/inbox` immediately on new messages/webhooks."""
    import asyncio
    from app.core.desk_collab import (
        filter_and_sanitize_sync_event_for_principal,
        revalidate_desk_principal,
    )
    from app.core.realtime_bus import (
        get_latest_inbox_seq,
        subscribe_inbox_events,
        unsubscribe_inbox_events,
    )

    if isinstance(db, Session) and not (db.new or db.dirty or db.deleted):
        db.rollback()

    async def _event_gen():
        sub_id, q = subscribe_inbox_events()
        live_principal = principal
        try:
            init_evt = {
                "type": "connected",
                "seq": get_latest_inbox_seq(),
                "conv_id": "",
                "source": "sse_init",
                "imported": 0,
            }
            yield f"data: {json.dumps(init_evt, ensure_ascii=False)}\n\n"
            if once:
                return
            while True:
                try:
                    async with asyncio.timeout(15):
                        evt = await q.receive()
                except TimeoutError:
                    with SessionLocal() as check_db:
                        refreshed = revalidate_desk_principal(check_db, live_principal)
                    if refreshed is None or not refreshed.has_permission("view"):
                        yield f"data: {json.dumps({'type': 'auth_revoked', 'reason': 'SESSION_REVOKED_OR_DENIED'}, ensure_ascii=False)}\n\n"
                        return
                    live_principal = refreshed
                    yield ": keepalive\n\n"
                else:
                    with SessionLocal() as check_db:
                        refreshed = revalidate_desk_principal(check_db, live_principal)
                        if refreshed is None or not refreshed.has_permission("view"):
                            check_db.close()
                            yield f"data: {json.dumps({'type': 'auth_revoked', 'reason': 'SESSION_REVOKED_OR_DENIED'}, ensure_ascii=False)}\n\n"
                            return
                        live_principal = refreshed
                        if (
                            str(evt.get("source") or "") == "desk_auth_change"
                            or str(evt.get("event_type") or "") == "auth.changed"
                            or str(evt.get("type") or "") == "auth.changed"
                        ):
                            continue
                        raw_sync_ev = evt.get("event") if isinstance(evt.get("event"), dict) else evt.get("sync_event")
                        if isinstance(raw_sync_ev, dict):
                            sanitized_ev = filter_and_sanitize_sync_event_for_principal(check_db, raw_sync_ev, live_principal)
                            if sanitized_ev is None:
                                continue
                            out_evt = dict(evt)
                            out_evt.pop("sync_event", None)
                            out_evt["event"] = sanitized_ev
                            if not live_principal.has_permission("view_phone"):
                                out_evt = {
                                    k: (mask_phone_numbers(v) if isinstance(v, str) else v)
                                    for k, v in out_evt.items()
                                }
                                if isinstance(out_evt.get("data"), dict):
                                    out_evt["data"] = {
                                        k: (mask_phone_numbers(v) if isinstance(v, str) else v)
                                        for k, v in out_evt["data"].items()
                                    }
                        elif live_principal.account_scope_restricted:
                            cid = str(evt.get("conv_id") or "").strip()
                            if not cid:
                                continue
                            conv_acc = check_db.scalar(select(Conversation.account_id).where(Conversation.id == cid))
                            if not conv_acc or not live_principal.can_access_account(str(conv_acc)):
                                continue
                            out_evt = evt
                        else:
                            out_evt = evt
                    yield f"data: {json.dumps(out_evt, ensure_ascii=False)}\n\n"
        finally:
            unsubscribe_inbox_events(sub_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store, private",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/realtime/stream")
def unified_realtime_sse_stream_endpoint(
    once: bool = Query(False),
    _auth: str = Depends(require_admin_read),
) -> StreamingResponse:
    """Unified SSE stream across sync, leads, publish, inbox, worker, and accounts."""
    import asyncio
    from app.core.realtime_bus import (
        get_latest_inbox_seq,
        subscribe_realtime_events,
        unsubscribe_realtime_events,
    )
    from app.core.startup_sync import sync_coordinator

    async def _event_gen():
        sub_id, q = subscribe_realtime_events()
        try:
            init_evt = {
                "topic": "system",
                "type": "connected",
                "seq": get_latest_inbox_seq(),
                "data": {
                    "sync": sync_coordinator.status(db=None),
                    "worker": worker_manager.status(),
                },
            }
            yield f"data: {json.dumps(init_evt, ensure_ascii=False)}\n\n"
            if once:
                return
            while True:
                try:
                    async with asyncio.timeout(15):
                        evt = await q.receive()
                except TimeoutError:
                    yield ": keepalive\n\n"
                else:
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
        finally:
            unsubscribe_realtime_events(sub_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/sync/status")
def get_startup_sync_status_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.startup_sync import sync_coordinator

    return {"ok": True, "sync": sync_coordinator.status(db=db)}


@router.post("/api/sync/trigger")
def trigger_7d_sync_endpoint(
    request: Request,
    lookback_days: int = Form(7),
    sync_now: bool = Form(False),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.startup_sync import sync_coordinator

    verify_admin_form_csrf(request, csrf_token)
    if sync_now and not settings.offline_test_mode:
        res = sync_coordinator.run_7d_sync_once(lookback_days=lookback_days)
        return {"ok": bool(res.get("ok")), "sync": sync_coordinator.status(db=db), "result": res}
    started = sync_coordinator.start_background_7d_sync(force=True)
    return {"ok": True, "started": started, "sync": sync_coordinator.status(db=db)}


@router.get("/api/realtime/state")
def global_realtime_state_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
    scope: Literal["all", "badges", "overview", "accounts", "system", "ai_hub", "publish"] = "all",
) -> dict[str, Any]:
    """Return common badges and only the signatures needed by the visible screen."""
    import hashlib
    from sqlalchemy import func
    from app.core.models import AIAgentDecision, ExternalConnection, KBExample, PublishPlan

    def _sig(raw: str) -> str:
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    stop_all, stop_version = stop_all_state(db)
    w_status = worker_manager.status()
    signatures = {}
    pending = DiscoveredPost.status == DiscoveredPostStatus.SHADOW_LOGGED.value
    uncertain = Task.status.in_([TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value])
    waiting = Conversation.handoff_state == HandoffState.WAITING_HUMAN.value

    if scope in ("all", "overview", "accounts", "publish"):
        accounts = db.query(Account).order_by(Account.id).all()
        personal_cnt = sum(1 for a in accounts if a.channel_type == ChannelType.PERSONAL.value)
        acc_digest_parts = [
            f"{a.id}:{a.status}:{int(bool(a.stop_flag))}:{a.group_mode}:{a.messenger_mode}:{a.comments_sent_today}:{a.posts_sent_today}:{a.chatwoot_inbox_id or 0}"
            for a in accounts
        ]
        for a in accounts:
            if a.channel_type == ChannelType.PERSONAL.value:
                st = supervisor.get_account_session_state(a.id)
                acc_digest_parts.append(f"{a.id}:pw:{st.get('login_state')}:{int(bool(st.get('browser_running')))}")
        groups_cnt = db.query(func.count(FacebookGroup.id)).scalar() or 0
        acc_sig = _sig("|".join(acc_digest_parts) + f"|g:{groups_cnt}|stop:{int(stop_all)}")
        signatures["accounts"] = acc_sig
    else:
        personal_cnt = db.query(func.count(Account.id)).filter(Account.channel_type == ChannelType.PERSONAL.value).scalar()

    if scope in ("all", "overview", "system", "publish"):
        tasks_total, tasks_pending, uncertain_cnt = db.query(
            func.count(Task.id),
            func.count(Task.id).filter(Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value])),
            func.count(Task.id).filter(uncertain),
        ).one()
        latest_task_row = db.query(Task.id, Task.status).order_by(Task.created_at.desc(), Task.id.desc()).first()
        if scope in ("all", "system"):
            signatures["system"] = _sig(f"{tasks_total}:{tasks_pending}:{uncertain_cnt}:{latest_task_row[0] if latest_task_row else ''}:{latest_task_row[1] if latest_task_row else ''}:{int(bool(w_status.get('running')))}:{w_status.get('ticks_completed', 0)}")
    else:
        uncertain_cnt = db.query(func.count(Task.id)).filter(uncertain).scalar()

    if scope in ("all", "overview"):
        total_leads, pending_leads, commented_leads, replied_leads = db.query(
            func.count(DiscoveredPost.id), func.count(DiscoveredPost.id).filter(pending),
            func.count(DiscoveredPost.id).filter(DiscoveredPost.status == DiscoveredPostStatus.COMMENTED.value),
            func.count(DiscoveredPost.id).filter(DiscoveredPost.has_customer_reply.is_(True)),
        ).one()
        newest_lead_row = db.query(DiscoveredPost.id, DiscoveredPost.status).order_by(
            DiscoveredPost.created_at.desc(), DiscoveredPost.id.desc()
        ).first()
        signatures["leads"] = _sig(
            f"{total_leads}:{pending_leads}:{commented_leads}:{replied_leads}:{tasks_pending}:{groups_cnt}:"
            f"{newest_lead_row[0] if newest_lead_row else ''}:{newest_lead_row[1] if newest_lead_row else ''}:"
            f"{latest_task_row[0] if latest_task_row else ''}:{latest_task_row[1] if latest_task_row else ''}:{acc_sig}"
        )

        convs_cnt, waiting_human_cnt = db.query(
            func.count(Conversation.id), func.count(Conversation.id).filter(waiting)
        ).one()
        msgs_cnt = db.query(func.count(Message.id)).scalar() or 0
        latest_msg_row = db.query(Message.id).order_by(Message.created_at.desc()).first()
        latest_msg_id = latest_msg_row[0] if latest_msg_row else ""
        convs_state_rows = db.query(Conversation.id, Conversation.handoff_state, Conversation.lead_outcome, Conversation.chatwoot_conversation_id).order_by(Conversation.created_at.desc()).limit(30).all()
        convs_digest = "|".join(f"{cid}:{hs}:{lo or ''}:{cwid or 0}" for cid, hs, lo, cwid in convs_state_rows)
        signatures["inbox"] = _sig(f"{convs_cnt}:{waiting_human_cnt}:{msgs_cnt}:{latest_msg_id}:{convs_digest}")
    else:
        pending_leads = db.query(func.count(DiscoveredPost.id)).filter(pending).scalar()
        waiting_human_cnt = db.query(func.count(Conversation.id)).filter(waiting).scalar()

    if scope in ("all", "publish"):
        plans = db.query(PublishPlan.id, PublishPlan.status, PublishPlan.external_post_id, PublishPlan.updated_at).order_by(PublishPlan.created_at.desc()).limit(30).all()
        plans_digest = "|".join(f"{pid}:{pst}:{ext or ''}:{upd.isoformat() if upd else ''}" for pid, pst, ext, upd in plans)
        signatures["publish"] = _sig(f"{plans_digest}|{tasks_pending}|{latest_task_row[1] if latest_task_row else ''}|{acc_sig}")

    if scope in ("all", "overview", "ai_hub"):
        kb_cnt = db.query(func.count(KBExample.id)).filter(KBExample.is_approved.is_(True)).scalar() or 0
        ai_decisions_cnt = db.query(func.count(AIAgentDecision.id)).scalar() or 0
        latest_ai_dec = (
            db.query(AIAgentDecision.id, AIAgentDecision.status)
            .order_by(AIAgentDecision.created_at.desc())
            .first()
        )
        signatures["ai_hub"] = _sig(
            f"{ai_decisions_cnt}:{latest_ai_dec[0] if latest_ai_dec else ''}:"
            f"{latest_ai_dec[1] if latest_ai_dec else ''}:{kb_cnt}:{int(stop_all)}"
        )

    if scope == "all":
        conns_rows = db.query(ExternalConnection.id, ExternalConnection.status, ExternalConnection.enabled, ExternalConnection.perm_level, ExternalConnection.last_synced_at).all()
        conns_digest = "|".join(f"{cid}:{cst}:{int(bool(en))}:{pl}:{ls.isoformat() if ls else ''}" for cid, cst, en, pl, ls in conns_rows)
        signatures["connections"] = _sig(f"{conns_digest}|kb:{kb_cnt}")
    if scope in ("all", "overview"):
        signatures["overview"] = _sig(
            f"{acc_sig}|{signatures['leads']}|{signatures['inbox']}|{uncertain_cnt}|{signatures['ai_hub']}"
        )

    return {
        "ok": True,
        "stop_all": stop_all,
        "stop_version": stop_version,
        "worker": {
            "running": bool(w_status.get("running")),
            "interval_seconds": w_status.get("interval_seconds", 30),
            "ticks_completed": w_status.get("ticks_completed", 0),
            "next_tick_in_seconds": w_status.get("next_tick_in_seconds"),
            "last_summary": w_status.get("last_summary"),
        },
        "badges": {
            "nav_pending_leads": int(pending_leads),
            "nav_uncertain_count": int(uncertain_cnt),
            "nav_accounts_count": int(personal_cnt),
            "waiting_human_count": int(waiting_human_cnt),
        },
        "signatures": signatures if scope == "all" else {k: v for k, v in signatures.items() if k == scope},
    }


@router.post("/api/kb/pancake-process")
def process_pancake_kb_endpoint(
    payload: PancakeKBProcessPayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = process_pancake_chat_export_for_kb(
        payload.conversations,
        train_ratio=payload.train_ratio,
    )
    db.add(
        AuditLog(
            actor="owner_ui",
            action="PANCAKE_KB_PIPELINE_RUN",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "total_conversations": res["total_conversations"],
                    "kb_train_count": res["kb_train_count"],
                    "eval_set_count": res["eval_set_count"],
                }
            ),
            created_at=utcnow(),
        )
    )
    db.commit()
    return {"ok": True, **res}


@router.get("/api/kpi")
def get_kpi_report_endpoint(
    baseline_leads_30d: int | None = None,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    rep = compute_business_kpi_report(
        db,
        baseline_sales_qualified_leads_30d=baseline_leads_30d,
    )
    return rep.__dict__


@router.get("/api/poc/readiness")
def get_poc_readiness_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return run_offline_poc_suite(db, catalog_adapter)


def build_system_diagnostics(db: Session) -> dict[str, Any]:
    """Assemble safe non-secret system health diagnostics for UI and API."""
    bind = db.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "unknown")
    snap = catalog_adapter.get_snapshot()
    sellable_cnt = len(catalog_adapter.get_sellable_items(limit=200))
    accounts = db.query(Account).all()
    logged_in_cnt = sum(
        1
        for a in accounts
        if a.channel_type == ChannelType.PERSONAL.value
        and supervisor.get_account_session_state(a.id).get("login_state") == "LOGGED_IN"
    )
    return {
        "database": {
            "dialect": dialect_name,
            "ok": True,
        },
        "catalog": {
            "source_mode": settings.catalog_source_mode,
            "version": snap.snapshot_version,
            "stale": catalog_adapter.is_stale(),
            "sellable_count": sellable_cnt,
            "google_sheet_configured": bool(settings.google_sheets_spreadsheet_id.strip()),
        },
        "ai": {
            "provider_mode": settings.ai_provider_mode,
            "ninerouter_base_url": settings.ninerouter_base_url,
            "classify_model": settings.ninerouter_classify_model,
            "select_model": settings.ninerouter_select_model,
            "fallback_model": settings.ninerouter_fallback_model,
            "senior_model": settings.ninerouter_senior_model,
            "model_pool": settings.ninerouter_model_pool,
            "model_pool_slots_count": max(
                1,
                len({x.strip() for x in settings.ninerouter_model_pool.split(",") if x.strip()}),
            ),
            "sticky_conversation_routing": bool(settings.ai_sticky_conversation_routing),
            "recent_messages_limit": int(settings.ai_recent_messages_limit),
            "parallel_conversations_max": int(settings.ai_parallel_conversations_max),
            "smart_delay_seconds": int(settings.smart_delay_seconds),
            "api_key_configured": bool(settings.ninerouter_api_key.strip()),
        },
        "chatwoot": {
            "base_url": settings.chatwoot_base_url,
            "account_id": settings.chatwoot_account_id,
            "webhook_auth_mode": settings.chatwoot_webhook_auth_mode,
            "api_token_configured": bool(settings.chatwoot_api_access_token.strip()),
            "webhook_secret_configured": bool(settings.chatwoot_webhook_secret.strip()),
        },
        "meta_fanpage": {
            "page_id_configured": bool(settings.meta_page_id.strip()),
            "access_token_configured": bool(settings.meta_page_access_token.strip()),
        },
        "telegram": {
            "configured": bool(settings.telegram_bot_token.strip() and settings.telegram_chat_id.strip()),
        },
        "playwright": {
            "personal_accounts": sum(1 for a in accounts if a.channel_type == ChannelType.PERSONAL.value),
            "logged_in_accounts": logged_in_cnt,
        },
        "worker": worker_manager.status(),
        "stop_all": is_stop_all_enabled(db),
    }


@router.get("/api/system/diagnostics")
def system_diagnostics_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"ok": True, "diagnostics": build_system_diagnostics(db)}


@router.get("/api/worker/live-feed")
def worker_live_feed_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    personal_accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )
    active_browsers_count = sum(
        1
        for a in personal_accounts
        if supervisor.get_account_session_state(a.id).get("browser_running")
    )
    active_groups_count = (
        db.query(FacebookGroup).filter(FacebookGroup.allow_comment.is_(True)).count()
    )
    pending_leads_count = (
        db.query(DiscoveredPost)
        .filter(DiscoveredPost.status == DiscoveredPostStatus.SHADOW_LOGGED.value)
        .count()
    )
    total_posts_count = db.query(DiscoveredPost).count()
    newest_post = (
        db.query(DiscoveredPost)
        .order_by(DiscoveredPost.created_at.desc())
        .first()
    )
    return {
        "ok": True,
        "stop_all": is_stop_all_enabled(db),
        "worker": worker_manager.status(),
        "pending_leads_count": pending_leads_count,
        "total_posts_count": total_posts_count,
        "newest_post_id": newest_post.id if newest_post else None,
        "active_browsers_count": active_browsers_count,
        "active_groups_count": active_groups_count,
    }


@router.get("/api/leads/items")
def list_leads_items_paginated_endpoint(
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
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cursor-paginated, accurate-filter JSON API for 100% Lead loading & SSE delta row patching."""
    from app.core.leads_query import query_leads_page_data, serialize_decorated_lead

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
        cursor=cursor,
        limit=limit,
        post_ids_csv=post_ids_csv,
    )
    items = [serialize_decorated_lead(it) for it in data["decorated_leads"]]
    lanes_json = [
        {
            "account_id": ln["account_id"],
            "account_name": ln["account_name"],
            "group_mode": ln["group_mode"],
            "stop_flag": ln["stop_flag"],
            "status": ln["status"],
            "comments_last_hour": ln["comments_last_hour"],
            "max_comments_per_hour": ln["max_comments_per_hour"],
            "comments_sent_today": ln["comments_sent_today"],
            "max_comments_per_day": ln["max_comments_per_day"],
            "browser_running": ln["browser_running"],
            "groups_count": ln["groups_count"],
            "pending_comments": ln["pending_comments"],
            "gap_remaining_seconds": ln["gap_remaining_seconds"],
        }
        for ln in data["sale_lanes"]
    ]
    return {
        "ok": True,
        "items": items,
        "has_more": data["has_more"],
        "next_cursor": data["next_cursor"],
        "total_matched": data["total_matched"],
        "status_counts": data["status_counts"],
        "kpis": {
            "total_posts_count": data["total_posts_count"],
            "buyer_leads_count": data["buyer_leads_count"],
            "commented_count": data["commented_count"],
            "replied_count": data["replied_count"],
            "queued_tasks_count": data["queued_tasks_count"],
            "reply_rate_pct": data["reply_rate_pct"],
            "active_browsers_count": data["active_browsers_count"],
            "active_groups_count": data["active_groups_count"],
            "newest_post_id": data["newest_post_id"],
        },
        "sale_lanes": lanes_json,
    }


@router.post("/api/system/worker/toggle")
def toggle_background_worker_endpoint(
    request: Request,
    action: str = Form(...),  # start | stop | tick
    interval_seconds: float = Form(30.0),
    max_post_age_hours: float = Form(1.5),
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.realtime_bus import publish_realtime_event

    verify_admin_form_csrf(request, csrf_token)
    act = action.strip().lower()
    effective_age = max_post_age_hours if max_post_age_hours > 0 else None
    if act == "start":
        ok, detail = worker_manager.start(
            interval_seconds=interval_seconds,
            max_post_age_hours=effective_age,
        )
        worker_manager.persist_worker_flags(
            db,
            enabled=True,
            interval_seconds=interval_seconds,
            max_post_age_hours=max_post_age_hours,
        )
        age_txt = f"bài trong {max_post_age_hours:g}h gần đây" if effective_age else "tất cả bài mới"
        msg = f"Đã bật Quét nền Real-Time mỗi {int(max(3, interval_seconds))} giây ({age_txt})."
    elif act == "stop":
        ok, detail = worker_manager.stop()
        worker_manager.persist_worker_flags(db, enabled=False)
        msg = "Đã dừng Quét nền Real-Time." if ok else "Worker hiện đang tắt."
    elif act == "tick":
        res = worker_manager.run_single_cycle(max_post_age_hours=effective_age)
        ok, detail = bool(res.get("ok")), str(res.get("action") or "CYCLE_COMPLETED")
        msg = f"Đã chạy xong 1 lượt quét/xử lý ({detail}, đã xử lý {res.get('processed', 0)} việc)."
    else:
        raise HTTPException(status_code=400, detail=f"Invalid worker action: {action}")

    publish_realtime_event(topic="worker", event_type="worker_toggled", data={"running": worker_manager.status()["running"]})
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": ok, "detail": detail, "worker": worker_manager.status()}
    return _redirect_with_flash(redirect_to, msg, kind="ok" if ok else "info")


@router.post("/api/leads/scan-now")
def scan_leads_now_endpoint(
    request: Request,
    max_age_hours: float = Form(1.5),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    if is_stop_all_enabled(db):
        msg = "Đang bật STOP_ALL toàn hệ thống. Hãy bấm 'Bật chạy lại hệ thống' ở thanh trên trước khi quét Group."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "action": "STOP_ALL_ACTIVE", "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    effective_age = max_age_hours if max_age_hours > 0 else None
    res = worker_manager.run_single_cycle(max_post_age_hours=effective_age)
    acc_results = res.get("results") or []
    discovered_total = sum(int(r.get("discovered_count") or 0) for r in acc_results if isinstance(r, dict))
    scanned_cnt = sum(1 for r in acc_results if isinstance(r, dict) and r.get("action") == "GROUP_SCANNED")
    no_browser_cnt = sum(
        1 for r in acc_results if isinstance(r, dict) and r.get("action") in ("IDLE_NO_TASKS", "SKIPPED_NOT_LOGGED_IN")
    )
    lock_busy_cnt = sum(1 for r in acc_results if isinstance(r, dict) and r.get("action") == "SKIPPED_LOCK_BUSY")
    err_details = [
        str(r.get("detail") or r.get("action"))
        for r in acc_results
        if isinstance(r, dict) and not r.get("ok", True)
    ]

    db.add(
        AuditLog(
            actor="owner_ui",
            action="MANUAL_GROUP_SCAN",
            result="SUCCEEDED" if scanned_cnt > 0 or bool(res.get("processed")) else "NO_SCAN",
            details_json=json.dumps({"max_age_hours": effective_age, "summary": res}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()

    if err_details:
        msg = f"Quét Group gặp lỗi: {', '.join(err_details[:3])}"
        kind = "danger"
    elif lock_busy_cnt > 0:
        msg = "Nick Sale đang bận hoặc giữ khóa phiên cũ (SKIPPED_LOCK_BUSY). Thử bấm lại sau vài giây hoặc khởi động lại Bridge."
        kind = "warn"
    elif scanned_cnt > 0:
        age_txt = f"trong {max_age_hours:g} giờ gần đây" if effective_age else "trên màn hình hiện tại"
        msg = f"Đã quét {scanned_cnt} Group trên Chrome thật ({age_txt}) và đọc về {discovered_total} bài viết."
        kind = "ok"
    elif no_browser_cnt > 0:
        msg = "Chưa có cửa sổ Chrome Sale nào đang mở từ Bridge. Hãy vào 'Tài khoản & Trình duyệt' bấm 'Mở lại cửa sổ Chrome' rồi quét lại."
        kind = "warn"
    else:
        actions_txt = ", ".join(str(r.get("action")) for r in acc_results if isinstance(r, dict)) or str(res.get("action"))
        msg = f"Đã chạy 1 chu kỳ Worker ({actions_txt}, đã xử lý {res.get('processed', 0)} việc)."
        kind = "info"

    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": (scanned_cnt > 0 or bool(res.get("processed"))) and not err_details, "summary": res, "message": msg}
    return _redirect_with_flash(redirect_to, msg, kind=kind)


@router.post("/api/publish/dispatch-now")
def dispatch_publish_plans_now_endpoint(
    request: Request,
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    if is_stop_all_enabled(db):
        return _redirect_with_flash(
            redirect_to,
            "Đang bật STOP_ALL toàn hệ thống. Hãy tắt STOP_ALL trước khi gửi bài đăng.",
            kind="warn",
        )
    res = worker_manager.run_single_cycle()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="publish", event_type="publish_dispatched", data={"action": res.get("action")})
    acc_results = res.get("results") or []
    executed = [
        r for r in acc_results
        if isinstance(r, dict) and str(r.get("action") or "").startswith("EXECUTED_")
    ]
    if executed:
        details = ", ".join(f"{r.get('account_id')}:{r.get('action')}({r.get('detail')})" for r in executed)
        ok_all = all(bool(r.get("ok")) for r in executed)
        return _redirect_with_flash(redirect_to, f"Kết quả chạy đăng bài: {details}", kind="ok" if ok_all else "warn")
    return _redirect_with_flash(
        redirect_to,
        f"Đã chạy 1 chu kỳ ({res.get('action')}) — hãy đảm bảo Chrome Sale đã mở hoặc đủ giãn cách gửi bài.",
        kind="info",
    )


@router.post("/api/fanpage/scan-comments")
def scan_fanpage_comments_now_endpoint(
    request: Request,
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    publisher = MetaPagesPublisher()
    res = publisher.scan_page_comments(
        db,
        account_id="acc_fanpage_main",
        catalog_adapter=catalog_adapter,
    )
    if not res.get("ok"):
        return _redirect_with_flash(
            redirect_to,
            f"Chưa thể quét bình luận Fanpage: {res.get('error') or 'Thiếu META_PAGE_ID / META_PAGE_ACCESS_TOKEN trong .env'}",
            kind="warn",
        )
    return _redirect_with_flash(
        redirect_to,
        f"Đã quét {res.get('posts_checked', 0)} bài Fanpage và phân tích {res.get('comments_discovered', 0)} bình luận mới.",
        kind="ok",
    )


@router.post("/api/inbox/test-chatwoot")
def test_chatwoot_connection_endpoint(
    request: Request,
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    from app.config import REPO_ROOT

    verify_admin_form_csrf(request, csrf_token)
    res = ChatwootClient(dry_run=False).check_connection()

    if res.get("ok") and res.get("account_id_auto_corrected") and res.get("detected_account_id"):
        detected_aid = int(res["detected_account_id"])
        settings.chatwoot_account_id = detected_aid
        try:
            env_path = REPO_ROOT / ".env"
            if env_path.exists():
                _upsert_env_file(env_path, {"CHATWOOT_ACCOUNT_ID": str(detected_aid)})
        except Exception:
            pass

    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    if res.get("ok"):
        inboxes = res.get("inboxes") or []
        acct_id = res.get("account_id", settings.chatwoot_account_id)
        auto_note = (
            f" (đã tự động cập nhật Account ID sang #{acct_id})"
            if res.get("account_id_auto_corrected")
            else f" (Account #{acct_id})"
        )
        if inboxes:
            inbox_preview = ", ".join(
                f"#{ib.get('id')} {ib.get('name') or ''}".strip()
                for ib in inboxes[:5]
                if isinstance(ib, dict)
            )
            msg = f"Kết nối Chatwoot thành công{auto_note}! Tìm thấy {len(inboxes)} Inbox: {inbox_preview}."
        else:
            msg = (
                f"Kết nối Chatwoot thành công{auto_note}! Hiện chưa có Inbox nào trên Chatwoot — "
                "hãy mở Chatwoot → Settings → Inboxes để tạo Inbox cho Fanpage / Sale."
            )
        return _redirect_with_flash(redirect_to, msg, kind="ok")
    return _redirect_with_flash(
        redirect_to,
        str(res.get("error") or "Không thể kết nối Chatwoot."),
        kind="danger",
    )


@router.post("/api/kb/pancake-process-form")
def process_pancake_kb_form_endpoint(
    request: Request,
    pancake_json: str = Form(...),
    train_ratio: float = Form(0.70),
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        parsed = json.loads(pancake_json)
        convs = parsed.get("conversations", []) if isinstance(parsed, dict) else parsed
        if not isinstance(convs, list) or not convs:
            raise ValueError("JSON phải là danh sách hội thoại không rỗng")
    except Exception as exc:
        return _redirect_with_flash(redirect_to, f"Dữ liệu Pancake JSON chưa hợp lệ: {exc}", kind="danger")

    res = process_pancake_chat_export_for_kb(convs, train_ratio=train_ratio)
    db.add(
        AuditLog(
            actor="owner_ui",
            action="PANCAKE_KB_PIPELINE_RUN",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "total_conversations": res["total_conversations"],
                    "kb_train_count": res["kb_train_count"],
                    "eval_set_count": res["eval_set_count"],
                }
            ),
            created_at=utcnow(),
        )
    )
    db.commit()
    return _redirect_with_flash(
        redirect_to,
        (
            f"Đã ẩn danh {res['total_conversations']} hội thoại Pancake: "
            f"{res['kb_train_count']} mẫu tri thức (Train) / {res['eval_set_count']} mẫu kiểm thử (Eval)."
        ),
        kind="ok",
    )


@router.post("/api/inbox/channels/add")
def add_omnichannel_account_endpoint(
    request: Request,
    channel_type: str = Form(...),
    name: str = Form(...),
    chatwoot_inbox_id: int = Form(...),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    ch = channel_type.strip().upper()
    if ch not in (ChannelType.ZALO.value, ChannelType.TIKTOK.value, ChannelType.WEBSITE.value):
        return _redirect_with_flash(
            redirect_to,
            f"Loại kênh '{channel_type}' chưa hợp lệ (chỉ hỗ trợ ZALO, TIKTOK, WEBSITE).",
            kind="danger",
        )
    clean_name = name.strip()
    if not clean_name:
        return _redirect_with_flash(redirect_to, "Tên kênh không được để trống.", kind="danger")
    if chatwoot_inbox_id <= 0:
        return _redirect_with_flash(redirect_to, "Chatwoot Inbox ID phải lớn hơn 0.", kind="danger")

    existing_inbox = (
        db.query(Account).filter(Account.chatwoot_inbox_id == chatwoot_inbox_id).first()
    )
    if existing_inbox is not None:
        return _redirect_with_flash(
            redirect_to,
            f"Chatwoot Inbox #{chatwoot_inbox_id} đã được gắn cho '{existing_inbox.name or existing_inbox.id}'.",
            kind="danger",
        )

    acc_id = f"{ch.lower()}_{chatwoot_inbox_id}_{uuid.uuid4().hex[:6]}"
    acc = Account(
        id=acc_id,
        channel_type=ch,
        name=clean_name,
        status=AccountStatus.ACTIVE.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        chatwoot_inbox_id=chatwoot_inbox_id,
        stop_flag=False,
        created_at=utcnow(),
    )
    db.add(acc)
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=acc_id,
            action="OMNICHANNEL_ACCOUNT_ADDED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "channel_type": ch,
                    "name": clean_name,
                    "chatwoot_inbox_id": chatwoot_inbox_id,
                }
            ),
            created_at=utcnow(),
        )
    )
    db.commit()
    return _redirect_with_flash(
        redirect_to,
        f"Đã gắn kênh {ch} '{clean_name}' (Chatwoot Inbox #{chatwoot_inbox_id}) thành công!",
        kind="ok",
    )


def _upsert_env_file(env_path: Any, updates: dict[str, str]) -> None:
    """Safely update key=value pairs in a .env file while preserving comments and untouched keys."""
    from pathlib import Path

    path = Path(env_path)
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    out_lines: list[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            out_lines.append(raw_line)
            continue
        key_part = raw_line.split("=", 1)[0].strip()
        if key_part in remaining:
            val = remaining.pop(key_part).replace("\r", "").replace("\n", "")
            out_lines.append(f"{key_part}={val}")
        else:
            out_lines.append(raw_line)

    for k, v in remaining.items():
        clean_v = v.replace("\r", "").replace("\n", "")
        out_lines.append(f"{k}={clean_v}")

    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


@router.post("/api/settings/save")
def save_app_settings_endpoint(
    request: Request,
    catalog_source_mode: str = Form("google_sheets"),
    google_sheets_spreadsheet_id: str = Form(""),
    google_sheets_range: str = Form("Kho Laptop T11/26!A1:N500"),
    catalog_import_price_markup_vnd: int = Form(4000000),
    ai_provider_mode: str = Form("direct_9router"),
    ninerouter_base_url: str = Form("http://127.0.0.1:20128/v1"),
    ninerouter_api_key: str = Form(""),
    ninerouter_classify_model: str = Form("citilap-pool"),
    ninerouter_select_model: str = Form("citilap-pool"),
    ninerouter_fallback_model: str = Form("cx/gpt-5.6-sol"),
    ninerouter_model_pool: str | None = Form(None),
    ninerouter_senior_model: str | None = Form(None),
    ai_sticky_conversation_routing: bool | None = Form(None),
    ai_recent_messages_limit: int | None = Form(None),
    ai_parallel_conversations_max: int | None = Form(None),
    smart_delay_seconds: int | None = Form(None),
    chatwoot_base_url: str = Form("http://127.0.0.1:3000"),
    chatwoot_account_id: int = Form(1),
    chatwoot_webhook_auth_mode: str = Form("hmac"),
    chatwoot_api_access_token: str = Form(""),
    chatwoot_webhook_secret: str = Form(""),
    meta_page_id: str = Form(""),
    meta_page_access_token: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    telegram_alert_min_lead_score: int = Form(75),
    default_max_comments_per_hour: int | None = Form(None, ge=1, le=COMMENT_HOURLY_CAP),
    default_max_comments_per_day: int | None = Form(None, ge=1, le=COMMENT_DAILY_CAP),
    default_max_posts_per_day: int = Form(2),
    default_min_action_gap_seconds: int = Form(180),
    author_cooldown_days: int = Form(3),
    multi_sale_comment_mode: bool = Form(False),
    multi_sale_max_sales_per_post: int = Form(3),
    multi_sale_stagger_seconds: int = Form(90),
    vietqr_bank_bin: str = Form(""),
    vietqr_account_no: str = Form(""),
    vietqr_account_name: str = Form(""),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Save unified App Settings, APIs, and Keys into .env and hot-reload runtime settings."""
    from app.config import REPO_ROOT

    verify_admin_form_csrf(request, csrf_token)

    clean_cat_mode = catalog_source_mode.strip() if catalog_source_mode.strip() in ("csv", "google_sheets") else settings.catalog_source_mode
    clean_ai_mode = (
        ai_provider_mode.strip()
        if ai_provider_mode.strip() in ("direct_9router", "cloud_ai", "dify_workflow", "heuristic_fallback")
        else settings.ai_provider_mode
    )
    clean_cw_auth_mode = (
        chatwoot_webhook_auth_mode.strip()
        if chatwoot_webhook_auth_mode.strip() in ("hmac", "v3_14_shared_token")
        else settings.chatwoot_webhook_auth_mode
    )

    env_updates: dict[str, str] = {
        "CATALOG_SOURCE_MODE": clean_cat_mode,
        "GOOGLE_SHEETS_SPREADSHEET_ID": google_sheets_spreadsheet_id.strip() or settings.google_sheets_spreadsheet_id,
        "GOOGLE_SHEETS_RANGE": google_sheets_range.strip() or settings.google_sheets_range,
        "CATALOG_IMPORT_PRICE_MARKUP_VND": str(max(0, int(catalog_import_price_markup_vnd))),
        "AI_PROVIDER_MODE": clean_ai_mode,
        "NINEROUTER_BASE_URL": ninerouter_base_url.strip() or settings.ninerouter_base_url,
        "NINEROUTER_CLASSIFY_MODEL": ninerouter_classify_model.strip() or settings.ninerouter_classify_model,
        "NINEROUTER_SELECT_MODEL": ninerouter_select_model.strip() or settings.ninerouter_select_model,
        "NINEROUTER_FALLBACK_MODEL": ninerouter_fallback_model.strip() or settings.ninerouter_fallback_model,
        "CHATWOOT_BASE_URL": chatwoot_base_url.strip() or settings.chatwoot_base_url,
        "CHATWOOT_ACCOUNT_ID": str(max(1, int(chatwoot_account_id))),
        "CHATWOOT_WEBHOOK_AUTH_MODE": clean_cw_auth_mode,
        "META_PAGE_ID": meta_page_id.strip(),
        "TELEGRAM_CHAT_ID": telegram_chat_id.strip(),
        "TELEGRAM_ALERT_MIN_LEAD_SCORE": str(max(1, min(100, int(telegram_alert_min_lead_score)))),
        "DEFAULT_MAX_COMMENTS_PER_HOUR": str(default_max_comments_per_hour or settings.default_max_comments_per_hour),
        "DEFAULT_MAX_COMMENTS_PER_DAY": str(default_max_comments_per_day or settings.default_max_comments_per_day),
        "DEFAULT_MAX_POSTS_PER_DAY": str(max(0, min(20, int(default_max_posts_per_day)))),
        "DEFAULT_MIN_ACTION_GAP_SECONDS": str(max(30, min(3600, int(default_min_action_gap_seconds)))),
        "AUTHOR_COOLDOWN_DAYS": str(max(1, min(30, int(author_cooldown_days)))),
        "MULTI_SALE_COMMENT_MODE": "true" if multi_sale_comment_mode else "false",
        "MULTI_SALE_MAX_SALES_PER_POST": str(max(1, min(10, int(multi_sale_max_sales_per_post)))),
        "MULTI_SALE_STAGGER_SECONDS": str(max(15, min(600, int(multi_sale_stagger_seconds)))),
    }
    # A complete settings form can clear the pool. Older partial submissions keep omitted fields.
    if ai_sticky_conversation_routing is not None:
        env_updates["AI_STICKY_CONVERSATION_ROUTING"] = str(ai_sticky_conversation_routing).lower()
    aliases = list(dict.fromkeys(x.strip() for x in (ninerouter_model_pool or "").split(",") if x.strip()))
    senior = (ninerouter_senior_model or "").strip()
    if len(aliases) > 128 or any(
        not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,160}", name) or name.startswith(("sk-", "AIza", "Bearer"))
        for name in aliases + ([senior] if senior else [])
    ):
        raise HTTPException(status_code=422, detail="Chỉ nhập tên model hoặc bí danh 9Router. Không nhập khóa API.")
    if ninerouter_model_pool is not None or ai_sticky_conversation_routing is not None:
        env_updates["NINEROUTER_MODEL_POOL"] = ",".join(aliases)
    if ninerouter_senior_model is not None or ai_sticky_conversation_routing is not None:
        env_updates["NINEROUTER_SENIOR_MODEL"] = senior
    if ai_recent_messages_limit is not None:
        clamped_recent = max(2, min(50, int(ai_recent_messages_limit)))
        env_updates["AI_RECENT_MESSAGES_LIMIT"] = str(clamped_recent)
        settings.ai_recent_messages_limit = clamped_recent
    if ai_parallel_conversations_max is not None:
        clamped_par = max(1, min(128, int(ai_parallel_conversations_max)))
        env_updates["AI_PARALLEL_CONVERSATIONS_MAX"] = str(clamped_par)
        settings.ai_parallel_conversations_max = clamped_par
    if smart_delay_seconds is not None:
        clamped_delay = max(0, min(60, int(smart_delay_seconds)))
        env_updates["SMART_DELAY_SECONDS"] = str(clamped_delay)
        settings.smart_delay_seconds = clamped_delay

    # Only overwrite secret keys when the user explicitly enters a new non-empty value
    secret_pairs = [
        ("NINEROUTER_API_KEY", "ninerouter_api_key", ninerouter_api_key.strip()),
        ("CHATWOOT_API_ACCESS_TOKEN", "chatwoot_api_access_token", chatwoot_api_access_token.strip()),
        ("CHATWOOT_WEBHOOK_SECRET", "chatwoot_webhook_secret", chatwoot_webhook_secret.strip()),
        ("META_PAGE_ACCESS_TOKEN", "meta_page_access_token", meta_page_access_token.strip()),
        ("TELEGRAM_BOT_TOKEN", "telegram_bot_token", telegram_bot_token.strip()),
    ]
    updated_secrets: list[str] = []
    for env_key, attr_name, new_val in secret_pairs:
        if new_val:
            env_updates[env_key] = new_val
            setattr(settings, attr_name, new_val)
            updated_secrets.append(env_key)

    # Apply non-secret updates live in memory
    settings.catalog_source_mode = clean_cat_mode
    settings.google_sheets_spreadsheet_id = env_updates["GOOGLE_SHEETS_SPREADSHEET_ID"]
    settings.google_sheets_range = env_updates["GOOGLE_SHEETS_RANGE"]
    settings.catalog_import_price_markup_vnd = int(env_updates["CATALOG_IMPORT_PRICE_MARKUP_VND"])
    settings.ai_provider_mode = clean_ai_mode
    settings.ninerouter_base_url = env_updates["NINEROUTER_BASE_URL"]
    settings.ninerouter_classify_model = env_updates["NINEROUTER_CLASSIFY_MODEL"]
    settings.ninerouter_select_model = env_updates["NINEROUTER_SELECT_MODEL"]
    settings.ninerouter_fallback_model = env_updates["NINEROUTER_FALLBACK_MODEL"]
    settings.chatwoot_base_url = env_updates["CHATWOOT_BASE_URL"]
    settings.chatwoot_account_id = int(env_updates["CHATWOOT_ACCOUNT_ID"])
    settings.chatwoot_webhook_auth_mode = clean_cw_auth_mode
    settings.meta_page_id = env_updates["META_PAGE_ID"]
    settings.telegram_chat_id = env_updates["TELEGRAM_CHAT_ID"]
    settings.telegram_alert_min_lead_score = int(env_updates["TELEGRAM_ALERT_MIN_LEAD_SCORE"])
    settings.default_max_comments_per_hour = int(env_updates["DEFAULT_MAX_COMMENTS_PER_HOUR"])
    settings.default_max_comments_per_day = int(env_updates["DEFAULT_MAX_COMMENTS_PER_DAY"])
    settings.default_max_posts_per_day = int(env_updates["DEFAULT_MAX_POSTS_PER_DAY"])
    settings.default_min_action_gap_seconds = int(env_updates["DEFAULT_MIN_ACTION_GAP_SECONDS"])
    settings.author_cooldown_days = int(env_updates["AUTHOR_COOLDOWN_DAYS"])
    settings.multi_sale_comment_mode = bool(multi_sale_comment_mode)
    settings.multi_sale_max_sales_per_post = int(env_updates["MULTI_SALE_MAX_SALES_PER_POST"])
    settings.multi_sale_stagger_seconds = int(env_updates["MULTI_SALE_STAGGER_SECONDS"])

    _upsert_env_file(REPO_ROOT / ".env", env_updates)
    settings.ninerouter_model_pool = env_updates.get("NINEROUTER_MODEL_POOL", settings.ninerouter_model_pool)
    settings.ninerouter_senior_model = env_updates.get("NINEROUTER_SENIOR_MODEL", settings.ninerouter_senior_model)
    if ai_sticky_conversation_routing is not None:
        settings.ai_sticky_conversation_routing = ai_sticky_conversation_routing
    _reload_all_catalog_adapters()
    if not settings.offline_test_mode:
        try:
            catalog_adapter.prepare_snapshot(force_refresh=True)
        except Exception:
            pass

    if vietqr_account_no.strip():
        from app.autosale.closing_suite import save_vietqr_bank_config

        try:
            save_vietqr_bank_config(
                db,
                bank_bin=vietqr_bank_bin.strip() or "970422",
                account_no=vietqr_account_no.strip(),
                account_name=vietqr_account_name.strip() or "CITI LAP",
            )
        except ValueError as exc:
            return _redirect_with_flash(redirect_to, f"Cài đặt STK VietQR chưa hợp lệ: {exc}", kind="warn")

    db.add(
        AuditLog(
            actor="owner_ui",
            action="APP_SETTINGS_UPDATED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "catalog_source_mode": settings.catalog_source_mode,
                    "ai_provider_mode": settings.ai_provider_mode,
                    "updated_secret_keys": updated_secrets,
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "catalog_source_mode": settings.catalog_source_mode,
            "ai_provider_mode": settings.ai_provider_mode,
            "updated_secret_keys": updated_secrets,
        }
    return _redirect_with_flash(
        redirect_to,
        "Đã lưu toàn bộ cài đặt App, API & Key thành công! Cấu hình mới đã có hiệu lực ngay.",
        kind="ok",
    )


@router.post("/api/leads/set-auto-mode")
def set_leads_auto_mode_endpoint(
    request: Request,
    mode: str = Form(...),  # SHADOW | AI_AUTO
    start_realtime: bool = Form(True),
    interval_seconds: float = Form(30.0),
    max_post_age_hours: float = Form(1.5),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """1-click switch for Shop Owners to toggle between Safe Draft (SHADOW) and Full Auto Scan + Comment (AI_AUTO)."""
    verify_admin_form_csrf(request, csrf_token)
    target_mode = mode.strip().upper()
    if target_mode not in (GroupMode.SHADOW.value, GroupMode.AI_AUTO.value):
        raise HTTPException(status_code=400, detail=f"Invalid auto mode: {mode}")

    personal_accounts = (
        db.query(Account)
        .filter(
            Account.channel_type == ChannelType.PERSONAL.value,
            Account.stop_flag.is_(False),
            Account.status == AccountStatus.ACTIVE.value,
        )
        .all()
    )
    for acc in personal_accounts:
        acc.group_mode = target_mode

    if target_mode == GroupMode.AI_AUTO.value and is_stop_all_enabled(db):
        set_stop_all(db, enabled=False, actor="owner_ui_auto_mode")

    db.add(
        AuditLog(
            actor="owner_ui",
            action="LEADS_AUTO_MODE_CHANGED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "mode": target_mode,
                    "accounts_updated": [a.id for a in personal_accounts],
                    "start_realtime": bool(start_realtime),
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()

    if start_realtime:
        effective_age = max_post_age_hours if max_post_age_hours > 0 else None
        worker_manager.start(
            interval_seconds=interval_seconds,
            max_post_age_hours=effective_age,
        )

    if target_mode == GroupMode.AI_AUTO.value:
        msg = (
            f"Đã bật chế độ TỰ ĐỘNG QUÉT & TỰ ĐỘNG BÌNH LUẬN cho {len(personal_accounts)} nick Sale "
            f"(chu kỳ {int(max(3, interval_seconds))}s/lượt)!"
        )
    else:
        msg = f"Đã chuyển {len(personal_accounts)} nick Sale sang chế độ Chỉ quét & viết nháp chờ bạn duyệt."

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "mode": target_mode,
            "accounts_updated": len(personal_accounts),
            "worker": worker_manager.status(),
        }
    return _redirect_with_flash(redirect_to, msg, kind="ok")


@router.post("/api/discovered-posts/{post_id}/reassign")
def reassign_discovered_post_account_endpoint(
    request: Request,
    post_id: str,
    assigned_account_id: str = Form(...),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    acc = db.get(Account, assigned_account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Assigned account not found")
    from app.hunting.cases import can_transfer
    if not can_transfer(db, post):
        raise HTTPException(status_code=409, detail="HUNT_TRANSFER_BLOCKED")
    post.assigned_account_id = acc.id
    for t in (
        db.query(Task)
        .filter(Task.discovered_post_id == post.id, Task.status == TaskStatus.PENDING.value)
        .all()
    ):
        t.account_id = acc.id
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post.id, "status": post.status})
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "post_id": post.id, "assigned_account_id": acc.id}
    return _redirect_with_flash(redirect_to, f"Đã chuyển bài viết sang nick {acc.name or acc.id}.", kind="ok")


@router.post("/api/discovered-posts/bulk-action")
def bulk_discovered_posts_action_endpoint(
    request: Request,
    action: str = Form(...),  # approve | skip | reassign
    post_ids_csv: str = Form(""),
    target_account_id: str = Form(""),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    act = action.strip().lower()
    if act not in ("approve", "skip", "reassign"):
        raise HTTPException(status_code=400, detail=f"Invalid bulk action: {action}")
    ids = [pid.strip() for pid in post_ids_csv.split(",") if pid.strip()]
    if not ids:
        return _redirect_with_flash(redirect_to, "Chưa chọn bài viết nào để thao tác hàng loạt.", kind="warn")

    target_acc: Account | None = None
    if act == "reassign":
        target_acc = db.get(Account, target_account_id.strip())
        if target_acc is None:
            raise HTTPException(status_code=404, detail="Target account not found")

    affected = 0
    snap = catalog_adapter.prepare_snapshot() if act == "approve" else None
    from app.hunting.cases import can_transfer
    for pid in sorted(set(ids)):
        post = db.get(DiscoveredPost, pid)
        if not post or not can_transfer(db, post, approving=act == "approve"):
            continue
        if act == "reassign" and target_acc is not None:
            post.assigned_account_id = target_acc.id
            for t in (
                db.query(Task)
                .filter(Task.discovered_post_id == post.id, Task.status == TaskStatus.PENDING.value)
                .all()
            ):
                t.account_id = target_acc.id
            affected += 1
        elif act == "skip":
            if post.status not in (DiscoveredPostStatus.SKIPPED.value, DiscoveredPostStatus.COMMENTED.value):
                post.status = DiscoveredPostStatus.SKIPPED.value
                for t in (
                    db.query(Task)
                    .filter(
                        Task.discovered_post_id == post.id,
                        Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
                    )
                    .all()
                ):
                    t.status = TaskStatus.CANCELLED_STALE.value
                affected += 1
        elif act == "approve":
            if not post.fb_post_id or not post.rendered_comment_text or snap is None or catalog_adapter.is_stale():
                continue
            try:
                rec_skus = json.loads(post.recommended_skus_json or "[]")
            except Exception:
                rec_skus = []
            if not isinstance(rec_skus, list) or not rec_skus:
                continue
            snapshot_map: dict[str, dict[str, Any]] = {}
            valid_skus = True
            for sku in rec_skus:
                item = snap.items_by_sku.get(str(sku))
                if item is None or item.status != "CON_HANG":
                    valid_skus = False
                    break
                snapshot_map[item.sku] = item.commercial_fingerprint()
            if not valid_skus:
                continue
            stable_author_id = normalize_stable_author_id(post.author_id) or f"fb_approved_{post.id}"
            post.author_id = stable_author_id
            account_id = post.assigned_account_id or "acc_sale_1"
            idem_key = f"comment:{post.fb_post_id}"
            payload_str = json.dumps(
                {
                    "fb_post_id": post.fb_post_id,
                    "group_id": post.group_id,
                    "author_id": stable_author_id,
                    "post_url": post.post_url,
                    "text": post.rendered_comment_text,
                },
                ensure_ascii=False,
            )
            existing_task = db.query(Task).filter(Task.idempotency_key == idem_key).first()
            if existing_task is None:
                db.add(
                    Task(
                        id=f"tsk_cmt_{uuid.uuid4().hex[:10]}",
                        account_id=account_id,
                        discovered_post_id=post.id,
                        origin=TaskOrigin.AI.value,
                        type=TaskType.GROUP_COMMENT.value,
                        priority=10,
                        idempotency_key=idem_key,
                        status=TaskStatus.PENDING.value,
                        payload_json=payload_str,
                        referenced_skus_json=json.dumps(rec_skus),
                        catalog_snapshot_json=json.dumps(snapshot_map),
                        expected_policy_v=catalog_adapter.policy_version,
                        created_at=utcnow(),
                    )
                )
            elif existing_task.status in ("FAILED", "CANCELLED_STALE", "BLOCKED_CATALOG_CHANGED"):
                _release_same_post_author_retry_reservation(
                    db,
                    account_id=account_id,
                    fb_post_id=post.fb_post_id,
                    stable_author_id=stable_author_id,
                    actor="owner_ui_bulk",
                )
                existing_task.account_id = account_id
                existing_task.status = TaskStatus.PENDING.value
                existing_task.lease_owner = None
                existing_task.error_message = None
                existing_task.completed_at = None
                existing_task.payload_json = payload_str
                existing_task.referenced_skus_json = json.dumps(rec_skus)
                existing_task.catalog_snapshot_json = json.dumps(snapshot_map)
                existing_task.expected_policy_v = catalog_adapter.policy_version
            else:
                continue
            post.status = DiscoveredPostStatus.NEW.value
            affected += 1

    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="leads_bulk_changed", data={"action": act, "affected": affected})
    if act == "approve":
        label = "duyệt & đưa vào hàng đợi gửi"
    elif act == "reassign" and target_acc is not None:
        label = f"chuyển sang nick {target_acc.name or target_acc.id} cho"
    else:
        label = "đánh dấu bỏ qua"
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "action": act, "affected": affected}
    return _redirect_with_flash(redirect_to, f"Đã {label} {affected} bài viết.", kind="ok" if affected else "info")


@router.post("/api/groups/rebalance")
def rebalance_groups_across_sales_endpoint(
    request: Request,
    redirect_to: str = Form("/leads?tab=groups"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Evenly redistribute all active Groups across all active personal Sale accounts."""
    verify_admin_form_csrf(request, csrf_token)
    active_sales = (
        db.query(Account)
        .filter(
            Account.channel_type == ChannelType.PERSONAL.value,
            Account.stop_flag.is_(False),
            Account.status == AccountStatus.ACTIVE.value,
        )
        .order_by(Account.id)
        .all()
    )
    if not active_sales:
        return _redirect_with_flash(redirect_to, "Không có nick Sale nào đang hoạt động để chia Group.", kind="warn")
    active_groups = (
        db.query(FacebookGroup)
        .filter(FacebookGroup.allow_comment.is_(True))
        .order_by(FacebookGroup.id)
        .all()
    )
    for idx, grp in enumerate(active_groups):
        grp.assigned_account_id = active_sales[idx % len(active_sales)].id
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "groups_rebalanced": len(active_groups), "active_sales": len(active_sales)}
    return _redirect_with_flash(
        redirect_to,
        f"Đã chia đều {len(active_groups)} Group đang bật cho {len(active_sales)} nick Sale đang hoạt động.",
        kind="ok",
    )


# ==================== Completed Screen CRUD & Utility Endpoints ====================


@router.post("/api/accounts/{account_id}/delete")
def delete_sale_account_endpoint(
    request: Request,
    account_id: str,
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    if acc.channel_type != ChannelType.PERSONAL.value:
        raise HTTPException(status_code=400, detail="Chỉ cho phép xóa tài khoản Sale cá nhân tại đây.")

    active_sending = (
        db.query(Task)
        .filter(Task.account_id == acc.id, Task.status == TaskStatus.SENDING.value)
        .first()
    )
    if active_sending is not None:
        err = f"Không thể xóa nick '{acc.name or acc.id}' vì đang có tác vụ {active_sending.id} ở trạng thái SENDING."
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=409, detail=err)
        return _redirect_with_flash(redirect_to, err, kind="danger")

    supervisor.close_account_browser(acc.id)
    for grp in db.query(FacebookGroup).filter(FacebookGroup.assigned_account_id == acc.id).all():
        grp.assigned_account_id = None
    for t in (
        db.query(Task)
        .filter(Task.account_id == acc.id, Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]))
        .all()
    ):
        t.status = TaskStatus.CANCELLED_STALE.value

    acc_name = acc.name or acc.id
    db.delete(acc)
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=account_id,
            action="SALE_ACCOUNT_DELETED",
            result="SUCCEEDED",
            details_json=json.dumps({"account_id": account_id, "name": acc_name}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_account_id": account_id}
    return _redirect_with_flash(redirect_to, f"Đã xóa nick Sale '{acc_name}'.", kind="ok")


@router.post("/api/accounts/{account_id}/reset-quota")
def reset_account_quota_endpoint(
    request: Request,
    account_id: str,
    redirect_to: str = Form("/accounts"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    acc.comments_sent_today = 0
    acc.posts_sent_today = 0
    acc.last_action_at = None
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=acc.id,
            action="ACCOUNT_QUOTA_RESET",
            result="SUCCEEDED",
            created_at=utcnow(),
        )
    )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "account_id": acc.id}
    return _redirect_with_flash(redirect_to, f"Đã đặt lại bộ đếm lưu sẵn cho {acc.name or acc.id}. Các lượt gửi trong lịch sử vẫn được tính.", kind="ok")


@router.post("/api/inbox/channels/{account_id}/delete")
def delete_omnichannel_account_endpoint(
    request: Request,
    account_id: str,
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Channel account not found")
    if acc.channel_type not in (ChannelType.ZALO.value, ChannelType.TIKTOK.value, ChannelType.WEBSITE.value):
        raise HTTPException(status_code=400, detail="Chỉ cho phép xóa kênh mở rộng ZALO/TIKTOK/WEBSITE.")
    acc_name = acc.name or acc.id
    db.delete(acc)
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=account_id,
            action="OMNICHANNEL_ACCOUNT_DELETED",
            result="SUCCEEDED",
            details_json=json.dumps({"account_id": account_id, "name": acc_name}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_account_id": account_id}
    return _redirect_with_flash(redirect_to, f"Đã gỡ kênh '{acc_name}' khỏi Chatwoot Hub.", kind="ok")


def _serialize_web_conversation_messages(
    db: Session,
    *,
    conv: Conversation,
    msgs: list[Message],
    msg_delivery_map: dict[str, tuple[str, str | None]],
    principal: DeskPrincipal,
    accounts_map: dict[str, str],
    context: Any,
    can_quote_contract: bool,
    can_react: bool = False,
) -> list[dict[str, Any]]:
    from app.autosale.inbox_pro import format_utc_iso_timestamp
    from app.core.message_parity import (
        build_resolved_reply_to,
        default_message_sender_name,
        extract_reply_preview_from_info,
        extract_reply_ref_from_info,
        resolve_reply_targets_for_messages,
    )
    from app.core.message_semantics import message_content_map

    can_view_phone = principal.has_permission("view_phone")
    can_read_attachments = principal.has_permission("read_attachments")
    conv_acc_name = accounts_map.get(conv.account_id, conv.account_id)
    reactions = zalo_reactions.latest(db, conv, [m.id for m in msgs])
    content_meta = message_content_map(db, [m.id for m in msgs])
    resolved_replies = resolve_reply_targets_for_messages(
        db,
        conversation_id=conv.id,
        account_id=conv.account_id,
        msgs=msgs,
        meta_by_msg=content_meta,
    )

    def _resolve_msg_sender_name(m: Message, meta: MessageContent | None = None) -> str:
        eff_meta = meta if meta is not None else content_meta.get(m.id)
        return default_message_sender_name(
            m,
            eff_meta,
            conv=conv,
            context=context,
            account_name=accounts_map.get(m.account_id) or conv_acc_name,
            can_view_phone=can_view_phone,
        )

    def _resolve_reply_sender_name(pm: Message, pmc: MessageContent | None) -> str:
        return default_message_sender_name(
            pm,
            pmc,
            conv=conv,
            context=context,
            account_name=accounts_map.get(pm.account_id) or conv_acc_name,
            can_view_phone=True,
        )

    is_zalo_conv = conv.channel_type == ChannelType.ZALO.value
    rendered_messages: list[dict[str, Any]] = []
    for m in msgs:
        meta = content_meta.get(m.id)
        projected = project_visible_message_content(
            m,
            meta,
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        )
        raw_meta_dict = projected["raw_meta_dict"]
        if projected["is_recalled"]:
            reply_to_val = None
        else:
            reply_ref = extract_reply_ref_from_info(raw_meta_dict)
            reply_to_val = build_resolved_reply_to(
                reply_ref,
                resolved_replies.get(reply_ref) if reply_ref else None,
                sender_name_resolver=_resolve_reply_sender_name,
                can_view_phone=can_view_phone,
                can_read_attachments=can_read_attachments,
                reply_preview=extract_reply_preview_from_info(raw_meta_dict) if is_zalo_conv else None,
            )
        row_out: dict[str, Any] = {
            "id": m.id,
            "external_msg_id": m.external_msg_id,
            "sender_origin": m.sender_origin,
            "sender_name": _resolve_msg_sender_name(m),
            "can_react": bool(can_react and zalo_reactions.wire_ids(m, meta)
                              and (can_read_attachments or meta.content_kind == "TEXT")),
            "reaction_action": None if projected["is_recalled"] else zalo_reactions.state(reactions.get(m.id)),
            "can_forward_text": bool(
                principal.has_permission("send") and conv.channel_type == ChannelType.ZALO.value
                and conv.external_thread_id.startswith("zalo:")
                and meta and (meta.media_urls_json or "[]").strip() == "[]"
                and forwardable_text(m, projected, msg_delivery_map.get(m.id, (None, None))[0])
            ),
            "can_quote": bool(
                can_quote_contract
                and conv.external_thread_id.startswith("zalo:")
                and m.id in content_meta
                and (
                    content_meta[m.id].content_kind == "TEXT"
                    or (content_meta[m.id].content_kind == "IMAGE" and can_read_attachments)
                )
                and not projected["is_recalled"]
                and m.external_msg_id.isdecimal()
                and settings.ai_provider_mode != "heuristic_fallback"
            ),
            "content_text": projected["content_text"],
            "content_kind": projected["content_kind"],
            "media_urls": projected["media_urls"],
            "attachments": projected["attachments"],
            "call_metadata": projected["call_metadata"],
            "reply_to": reply_to_val,
            "caption_text": projected["caption_text"],
            "sender_id": meta.sender_id if meta else None,
            "created_at": format_utc_iso_timestamp(m.created_at),
            "delivery_status": msg_delivery_map[m.id][0] if m.id in msg_delivery_map else None,
            "delivery_error": msg_delivery_map[m.id][1] if m.id in msg_delivery_map else None,
        }
        cli_mid = raw_meta_dict.get("cli_msg_id")
        if isinstance(cli_mid, str) and cli_mid.strip():
            row_out["cli_msg_id"] = cli_mid.strip()
        row_out.update(projected["p1_fields"])
        rendered_messages.append(row_out)
    return rendered_messages


def _build_web_conversation_history_response(
    db: Session,
    *,
    conv: Conversation,
    conv_acc_obj: Account | None,
    principal: DeskPrincipal,
    stop_all_now: bool,
    msgs: list[Message],
    msg_delivery_map: dict[str, tuple[str, str | None]],
    page: dict[str, Any],
    is_at_latest: bool,
) -> dict[str, Any]:
    from app.api.routes_desk import _apply_unresolved_send_capabilities, _desk_send_state
    from app.autosale.inbox_pro import (
        compute_conversation_who_state,
        format_utc_iso_timestamp,
        get_account_yield_minutes,
        get_conversation_yield_until,
        get_effective_conversation_ai_activity,
        get_inbox_states_map,
    )
    from app.autosale.inbox_projection import build_thread_contract, channel_short_label
    from app.connectors import ctdozlite
    from app.core.desk_collab import ConversationAssignment, serialize_assignment
    from app.core.desk_sync import get_latest_sync_cursor
    from app.core.message_semantics import (
        conversation_context_map,
        native_group_avatar,
        native_group_count,
        native_group_crm_alias,
        native_group_title,
    )
    from app.core.models import ConversationInboxState, ExternalConnection

    can_view_phone = principal.has_permission("view_phone")
    can_read_attachments = principal.has_permission("read_attachments")
    can_use_ai = principal.has_permission("ai")

    acc_ids = {conv.account_id} | {m.account_id for m in msgs if m.account_id}
    accounts_map = {
        a.id: (a.name or a.id)
        for a in db.query(Account).filter(Account.id.in_(list(acc_ids))).all()
    }
    context = conversation_context_map(db, [conv.id]).get(conv.id)
    raw_cust_display = native_group_title(context) or conv.customer_name or conv.external_thread_id or "Khách hàng"
    cust_display = raw_cust_display if can_view_phone else mask_phone_numbers(raw_cust_display)
    raw_crm_alias = native_group_crm_alias(conv, context)
    crm_alias_display = raw_crm_alias if can_view_phone else mask_phone_numbers(raw_crm_alias)
    conv_acc_name = accounts_map.get(conv.account_id, conv.account_id)
    ist = get_inbox_states_map(db, [conv.id]).get(conv.id) or {}

    ist_row = db.get(ConversationInboxState, conv.id)
    last_read_at_iso = format_utc_iso_timestamp(ist_row.last_read_at) if ist_row and ist_row.last_read_at else None
    if not principal.is_master_token:
        staff_states(db, principal.user_id, [conv.id], {conv.id: ist})
        last_read_at_iso = ist["last_read_at"]

    unresolved, previous, reason, _, n_pending = _desk_send_state(db, conv)
    disp_ai_draft = str(ist.get("ai_draft_text") or "") if can_use_ai else ""
    if not can_view_phone:
        disp_ai_draft = mask_phone_numbers(disp_ai_draft)
    who_info = compute_conversation_who_state(
        conv,
        account=conv_acc_obj,
        is_unread=bool(ist.get("is_unread")),
        ai_draft_text=disp_ai_draft,
        stop_all=stop_all_now,
        yield_until=get_conversation_yield_until(db, conv.id),
    )
    latest_msg_row = (
        db.query(Message.sender_origin, Message.created_at)
        .filter(Message.conversation_id == conv.id, Message.account_id == conv.account_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    ai_activity = (
        get_effective_conversation_ai_activity(
            db,
            conv.id,
            latest_msg_origin=str(latest_msg_row[0] or "") if latest_msg_row else "",
            latest_msg_created_at=latest_msg_row[1] if latest_msg_row else None,
        )
        if can_use_ai
        else None
    )

    conv_assignment_row = db.get(ConversationAssignment, conv.id)
    all_conns = db.query(ExternalConnection).all()
    contract = apply_principal_capabilities_to_contract(
        _apply_unresolved_send_capabilities(
            build_thread_contract(conv, conv_acc_obj, context, all_conns, stop_all_now),
            has_unresolved_send=unresolved,
            unresolved_reason=reason,
        ),
        principal,
    )
    ch_short, _is_pancake = channel_short_label(conv)
    native_mode = ""
    native_v2 = False
    if conv.external_thread_id.startswith("zalo:"):
        parts = conv.external_thread_id.split(":", 2)
        linked = db.get(ExternalConnection, parts[1]) if len(parts) > 1 else None
        if linked and linked.connector_type == "zalo_ctdozlite":
            native_v2 = bool(ctdozlite.supports_v2_api(linked))
            native_mode = "text" if linked.enabled else "disabled"

    rendered_messages = _serialize_web_conversation_messages(
        db,
        conv=conv,
        msgs=msgs,
        msg_delivery_map=msg_delivery_map,
        principal=principal,
        accounts_map=accounts_map,
        context=context,
        can_quote_contract=bool(contract["capabilities"]["quote"]),
        can_react=bool(contract["capabilities"].get("reaction")),
    )

    return {
        "ok": True,
        "sync_cursor": get_latest_sync_cursor(db),
        **page,
        "conversation": {
            "id": conv.id,
            "customer_name": cust_display,
            "crm_alias": crm_alias_display,
            "avatar_url": native_group_avatar(context) if can_read_attachments else "",
            "external_thread_id": conv.external_thread_id,
            "channel_type": conv.channel_type,
            "channel_short": ch_short,
            "account_id": conv.account_id,
            "account_name": conv_acc_name,
            "source_refs": contract["source_refs"],
            "send_block_reason": contract["send_block_reason"],
            "capabilities": contract["capabilities"],
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
            "has_unresolved_send": unresolved,
            "previous_send_uncertain": previous,
            "unresolved_send_count": n_pending,
            "last_message_id": msgs[-1].id if (msgs and is_at_latest) else None,
            "context_version": int(conv.context_version or 0),
            "source_tag": conv.source_tag,
            "lead_outcome": conv.lead_outcome,
            "order_code": (
                conv.order_code if can_view_phone else mask_phone_numbers(conv.order_code or "")
            ),
            "is_unread": bool(ist.get("is_unread")),
            "unread_count": int(ist.get("unread_count") or 0),
            "marked_unread_manually": bool(ist.get("marked_unread_manually")),
            "last_read_at": last_read_at_iso,
            "unread_version": ist.get("unread_version"),
            "ai_draft_text": disp_ai_draft,
            "ai_draft_updated_at": str(ist.get("ai_draft_updated_at") or "") if can_use_ai else "",
            "is_fanpage_comment": bool((conv.external_thread_id or "").startswith("meta_cmt:")),
            "ctdozlite_mode": native_mode,
            "ctdozlite_v2": native_v2,
            "peer_kind": context.peer_kind if context is not None else "PERSON",
            "member_count": native_group_count(context),
            "thread_type": context.thread_type if context is not None else None,
            "native_thread_id": context.native_thread_id if context is not None else None,
            "peer_display_name": (
                mask_phone_numbers(context.display_name or "")
                if (context is not None and not can_view_phone)
                else (context.display_name if context is not None else cust_display)
            ),
            "yield_minutes": get_account_yield_minutes(db, conv.account_id),
            "ai_activity": ai_activity,
            "assignment": serialize_assignment(conv_assignment_row),
            **who_info,
        },
        "messages": rendered_messages,
    }


@router.get("/api/chat/{conversation_id}/messages")
def get_conversation_messages_endpoint(
    conversation_id: str,
    response: Response,
    limit: int = Query(default=100, ge=1, le=200),
    before: str | None = Query(default=None),
    after: str | None = Query(default=None),
    overlap: int = Query(default=0, ge=0, le=100),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, private"
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    stop_all_now = is_stop_all_enabled(db)
    conv_acc_obj = db.get(Account, conv.account_id)
    msgs, msg_delivery_map, page = fetch_message_history(
        db, conv, principal=principal, limit=limit, before=before, after=after, overlap=overlap,
        account=conv_acc_obj, stop_all=stop_all_now,
    )
    return _build_web_conversation_history_response(
        db,
        conv=conv,
        conv_acc_obj=conv_acc_obj,
        principal=principal,
        stop_all_now=stop_all_now,
        msgs=msgs,
        msg_delivery_map=msg_delivery_map,
        page=page,
        is_at_latest=bool(before is None and not (after and page["has_more"])),
    )


@router.post("/api/chat/{conversation_id}/messages/search")
def search_conversation_messages_endpoint(
    conversation_id: str,
    payload: ConversationHistorySearchPayload,
    response: Response,
    principal: DeskPrincipal = Depends(require_web_inbox_post_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Bounded, read-only, ACL-scoped in-conversation history search via POST JSON."""
    from app.api.routes_desk import _apply_unresolved_send_capabilities, _desk_send_state
    from app.autosale.inbox_projection import build_thread_contract
    from app.core.message_semantics import conversation_context_map
    from app.core.models import ExternalConnection

    response.headers["Cache-Control"] = "no-store, private"
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    stop_all_now = is_stop_all_enabled(db)
    conv_acc_obj = db.get(Account, conv.account_id)
    matches, msg_delivery_map, page = search_message_history(
        db,
        conv,
        principal=principal,
        query=payload.query,
        cursor=payload.cursor,
        limit=payload.limit,
        scan_limit=payload.scan_limit,
        account=conv_acc_obj,
        stop_all=stop_all_now,
    )

    rendered_messages: list[dict[str, Any]] = []
    if matches:
        acc_ids = {conv.account_id} | {m.account_id for m in matches if m.account_id}
        accounts_map = {
            a.id: (a.name or a.id)
            for a in db.query(Account).filter(Account.id.in_(list(acc_ids))).all()
        }
        context = conversation_context_map(db, [conv.id]).get(conv.id)
        unresolved, _previous, reason, _, _n_pending = _desk_send_state(db, conv)
        all_conns = db.query(ExternalConnection).all()
        contract = apply_principal_capabilities_to_contract(
            _apply_unresolved_send_capabilities(
                build_thread_contract(conv, conv_acc_obj, context, all_conns, stop_all_now),
                has_unresolved_send=unresolved,
                unresolved_reason=reason,
            ),
            principal,
        )
        rendered_messages = _serialize_web_conversation_messages(
            db,
            conv=conv,
            msgs=matches,
            msg_delivery_map=msg_delivery_map,
            principal=principal,
            accounts_map=accounts_map,
            context=context,
            can_quote_contract=bool(contract["capabilities"]["quote"]),
            can_react=bool(contract["capabilities"].get("reaction")),
        )

    return {
        "ok": True,
        "conversation_id": conv.id,
        **page,
        "messages": rendered_messages,
    }


@router.get("/api/chat/{conversation_id}/messages/around/{message_id}")
def get_conversation_messages_around_endpoint(
    conversation_id: str,
    message_id: str,
    response: Response,
    before_limit: int = Query(default=40, ge=0, le=100),
    after_limit: int = Query(default=40, ge=0, le=100),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Read-only bounded context around a verified message ID with history-compatible cursors."""
    response.headers["Cache-Control"] = "no-store, private"
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    stop_all_now = is_stop_all_enabled(db)
    conv_acc_obj = db.get(Account, conv.account_id)
    msgs, msg_delivery_map, page = fetch_message_history_around(
        db,
        conv,
        principal=principal,
        message_id=message_id,
        before_limit=before_limit,
        after_limit=after_limit,
        account=conv_acc_obj,
        stop_all=stop_all_now,
    )
    return _build_web_conversation_history_response(
        db,
        conv=conv,
        conv_acc_obj=conv_acc_obj,
        principal=principal,
        stop_all_now=stop_all_now,
        msgs=msgs,
        msg_delivery_map=msg_delivery_map,
        page=page,
        is_at_latest=not bool(page["has_newer"]),
    )


@router.get("/api/leads/export-csv")
def export_leads_csv_endpoint(
    status: str = "ALL",
    q: str = "",
    group_id: str = "",
    account_id: str = "",
    min_score: int = 0,
    has_phone: int = 0,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    from app.transport.playwright_facebook import extract_vn_phones

    groups_by_id = {g.id: g.name for g in db.query(FacebookGroup).all()}
    query = db.query(DiscoveredPost)
    if status == "REPLIED":
        query = query.filter(DiscoveredPost.has_customer_reply.is_(True))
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

    posts = query.order_by(DiscoveredPost.created_at.desc()).limit(500).all()

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Microsoft Excel compatibility with Vietnamese
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ID",
            "Thời gian",
            "Khách hàng",
            "SĐT phát hiện",
            "Group",
            "Nick Sale",
            "Trạng thái",
            "Ý định",
            "Điểm AI",
            "Ngân sách (VNĐ)",
            "Đã phản hồi",
            "Nội dung bài viết",
            "Bình luận gợi ý",
            "Link bài gốc",
        ]
    )
    for p in posts:
        phones = extract_vn_phones(f"{p.content_text or ''} {p.author_name or ''}")
        if has_phone and not phones:
            continue
        writer.writerow(
            [
                p.id,
                p.created_at.isoformat() if p.created_at else "",
                p.author_name or p.author_id or "",
                ", ".join(phones),
                groups_by_id.get(p.group_id, p.group_id),
                p.assigned_account_id or "",
                p.status,
                p.intent or "",
                p.lead_score if p.lead_score is not None else "",
                p.customer_budget_vnd if p.customer_budget_vnd is not None else "",
                "Có" if p.has_customer_reply else "Chưa",
                p.content_text or "",
                p.rendered_comment_text or "",
                p.post_url or "",
            ]
        )

    buf.seek(0)
    filename = f"citilap_leads_{utcnow().strftime('%Y%m%d_%H%M')}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/discovered-posts/{post_id}/regenerate")
def regenerate_discovered_post_comment_endpoint(
    request: Request,
    post_id: str,
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Re-run stateless AI + Truth Guardrail on a discovered post using current Sale persona & fresh catalog."""
    from app.ai.client import StatelessAIOrchestrator
    from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    from app.hunting.cases import can_transfer
    if not can_transfer(db, post):
        raise HTTPException(status_code=409, detail="HUNT_COMMENT_LOCKED")

    acc = db.get(Account, post.assigned_account_id or "acc_sale_1")
    persona_id = acc.persona_id if acc else "sale_1"
    ai = StatelessAIOrchestrator()
    ok, ai_output, info = ai.execute_stateless_workflow(
        db,
        account_id=acc.id if acc else "acc_sale_1",
        entity_id=post.id,
        task_type="comment",
        persona_id=persona_id,
        customer_text=post.content_text or "",
        catalog_adapter=catalog_adapter,
    )
    if not ok or not ai_output:
        msg = f"AI chưa thể soạn lại bình luận ({info})."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "error": info}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    allowed_tpls = get_allowed_template_ids(db, persona_id=persona_id, task_type="comment")
    render_res = render_and_validate_ai_output(
        ai_output=ai_output,
        allowed_templates=allowed_tpls,
        catalog_adapter=catalog_adapter,
        customer_source_text=post.content_text or "",
    )
    if not render_res.passed or not render_res.rendered_text:
        msg = f"Bình luận mới không vượt qua chốt kiểm giá ({render_res.failure_reason})."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "error": render_res.failure_reason}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    post.rendered_comment_text = render_res.rendered_text
    post.recommended_skus_json = json.dumps(render_res.referenced_skus)
    post.intent = "BUY_LAPTOP"
    if isinstance(ai_output.get("lead_score"), int):
        post.lead_score = int(ai_output["lead_score"])
    if post.status == DiscoveredPostStatus.SKIPPED.value:
        post.status = DiscoveredPostStatus.SHADOW_LOGGED.value
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post.id, "status": post.status})

    if "application/json" in (request.headers.get("Accept") or ""):
        return {
            "ok": True,
            "post_id": post.id,
            "status": post.status,
            "rendered_comment_text": post.rendered_comment_text,
        }
    return _redirect_with_flash(redirect_to, f"Đã tạo lại bình luận AI mới cho bài {post.id} (đã kiểm giá).", kind="ok")


@router.post("/api/publish-plans/{plan_id}/edit")
def edit_publish_plan_text_endpoint(
    request: Request,
    plan_id: str,
    rendered_text: str = Form(...),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.models import PublishPlan

    verify_admin_form_csrf(request, csrf_token)
    plan = db.get(PublishPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="PublishPlan not found")

    ok_edit, edit_res = validate_manual_comment_edit(rendered_text)
    if not ok_edit:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail=edit_res)
        return _redirect_with_flash(redirect_to, f"Nội dung sửa bị chốt an toàn chặn ({edit_res}).", kind="danger")

    plan.rendered_text = edit_res
    plan.updated_at = utcnow()
    for t in (
        db.query(Task)
        .filter(Task.publish_plan_id == plan.id, Task.status == TaskStatus.PENDING.value)
        .all()
    ):
        try:
            pobj = json.loads(t.payload_json or "{}")
        except Exception:
            pobj = {}
        pobj["text"] = edit_res
        t.payload_json = json.dumps(pobj, ensure_ascii=False)
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="publish", event_type="plan_edited", data={"plan_id": plan.id})
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "plan_id": plan.id, "rendered_text": plan.rendered_text}
    return _redirect_with_flash(redirect_to, f"Đã cập nhật nội dung kế hoạch đăng bài {plan.id}.", kind="ok")


@router.post("/api/publish-plans/{plan_id}/delete")
def delete_publish_plan_endpoint(
    request: Request,
    plan_id: str,
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.models import PublishPlan

    verify_admin_form_csrf(request, csrf_token)
    plan = db.get(PublishPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="PublishPlan not found")

    active_sending = (
        db.query(Task)
        .filter(Task.publish_plan_id == plan.id, Task.status == TaskStatus.SENDING.value)
        .first()
    )
    if active_sending is not None:
        err = f"Không thể xóa kế hoạch {plan.id} vì đang gửi lên Facebook."
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=409, detail=err)
        return _redirect_with_flash(redirect_to, err, kind="danger")

    for t in (
        db.query(Task)
        .filter(
            Task.publish_plan_id == plan.id,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .all()
    ):
        t.status = TaskStatus.CANCELLED_STALE.value
    db.delete(plan)
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="publish", event_type="plan_deleted", data={"plan_id": plan_id})
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_plan_id": plan_id}
    return _redirect_with_flash(redirect_to, f"Đã xóa kế hoạch đăng bài {plan_id}.", kind="ok")


@router.post("/api/templates/{template_id}/delete")
def delete_template_endpoint(
    request: Request,
    template_id: str,
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    tpl = db.get(ContentTemplate, template_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    db.delete(tpl)
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_template_id": template_id}
    return _redirect_with_flash(redirect_to, f"Đã xóa mẫu câu '{template_id}'.", kind="ok")


@router.post("/api/tasks/{task_id}/cancel")
def cancel_pending_task_endpoint(
    request: Request,
    task_id: str,
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    cancelled = db.scalar(
        update(Task)
        .where(Task.id == task_id, Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]))
        .values(status=TaskStatus.CANCELLED_STALE.value, completed_at=utcnow(), error_message="CANCELLED_BY_ADMIN_UI")
        .returning(Task.id)
    )
    if not cancelled:
        db.rollback()
        err = f"Chỉ có thể hủy tác vụ đang PENDING/LEASED (hiện tại: {task.status})."
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=409, detail=err)
        return _redirect_with_flash(redirect_to, err, kind="warn")
    db.execute(
        update(OutboundDispatch)
        .where(OutboundDispatch.task_id == task_id, OutboundDispatch.delivery_status == "queued")
        .values(delivery_status="cancelled")
    )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "task_id": task.id, "status": task.status}
    return _redirect_with_flash(redirect_to, f"Đã hủy tác vụ chờ {task.id}.", kind="ok")


@router.post("/api/settings/test-ai")
def test_ai_connection_endpoint(
    request: Request,
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    mode = settings.ai_provider_mode
    if mode == "heuristic_fallback":
        msg = "Đang dùng chế độ lọc nội bộ Offline (heuristic_fallback) — luôn sẵn sàng, không cần kết nối mạng."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": True, "mode": mode, "detail": msg}
        return _redirect_with_flash(redirect_to, msg, kind="ok")

    if mode == "cloud_ai":
        from app.ai.providers import load_cloud_providers, test_cloud_provider

        configured = [p for p in load_cloud_providers(include_secrets=True) if p["enabled"] and p["api_key"]]
        if not configured:
            msg = "Chưa bật hoặc chưa nhập API Key cho Cloud AI provider nào (Gemini / ChatGPT / Claude...)."
            if "application/json" in (request.headers.get("Accept") or ""):
                return {"ok": False, "mode": mode, "error": msg}
            return _redirect_with_flash(redirect_to, msg, kind="warn")
        res = test_cloud_provider(configured[0]["id"])
        msg = str(res.get("detail") or res.get("error") or "Kiểm tra Cloud AI hoàn tất.")
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"mode": mode, **res}
        return _redirect_with_flash(redirect_to, msg, kind="ok" if res.get("ok") else "danger")

    base_url = settings.ninerouter_base_url.rstrip("/")
    api_key = settings.ninerouter_api_key.strip()
    if not api_key:
        msg = "Chưa nhập 9Router API Key trong cài đặt."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    try:
        with httpx.Client(timeout=6.0) as client:
            resp = client.get(
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            models_list = data.get("data") if isinstance(data, dict) else []
            cnt = len(models_list) if isinstance(models_list, list) else 0
            msg = f"Kết nối 9Router AI thành công ({base_url}) — tìm thấy {cnt} model sẵn sàng."
            if "application/json" in (request.headers.get("Accept") or ""):
                return {"ok": True, "models_count": cnt, "detail": msg}
            return _redirect_with_flash(redirect_to, msg, kind="ok")
        msg = f"9Router trả về HTTP {resp.status_code}. Kiểm tra lại URL hoặc API Key."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "status_code": resp.status_code, "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="danger")
    except Exception as exc:
        msg = f"Không thể kết nối tới 9Router ({base_url}): {type(exc).__name__}"
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="danger")


@router.post("/api/settings/cloud-ai/save")
async def save_cloud_ai_settings_endpoint(
    request: Request,
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    """Save Cloud AI providers (Gemini, ChatGPT/OpenAI, Claude, OpenRouter, DeepSeek, Grok, Presets) & fallback order."""
    from app.ai.providers import PROVIDER_CATALOG, save_cloud_providers_config

    verify_admin_form_csrf(request, csrf_token)
    form = await request.form()

    raw_order = str(form.get("ai_provider_order") or "").strip()
    order_list = [x.strip() for x in raw_order.split(",") if x.strip()] if raw_order else None

    updates: dict[str, dict[str, Any]] = {}
    for spec in PROVIDER_CATALOG:
        pid = spec.id
        updates[pid] = {
            "enabled": str(form.get(f"enabled_{pid}") or "").lower() in ("on", "true", "1", "yes"),
            "api_key": str(form.get(f"api_key_{pid}") or "").strip(),
            "base_url": str(form.get(f"base_url_{pid}") or spec.default_base_url).strip(),
            "classify_model": str(form.get(f"classify_model_{pid}") or spec.default_classify_model).strip(),
            "select_model": str(form.get(f"select_model_{pid}") or spec.default_select_model).strip(),
            "clear_key": str(form.get(f"clear_key_{pid}") or "").lower() in ("on", "true", "1", "yes"),
        }

    saved = save_cloud_providers_config(providers_updates=updates, order=order_list)
    if order_list:
        settings.ai_provider_order = ",".join(order_list)

    db.add(
        AuditLog(
            actor="owner_ui",
            action="CLOUD_AI_PROVIDERS_UPDATED",
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "enabled_providers": [p["id"] for p in saved if p["enabled"]],
                    "order": [p["id"] for p in saved],
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()

    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "providers": saved}
    return _redirect_with_flash(
        redirect_to,
        "Đã lưu cấu hình Cloud AI Đa nhà cung cấp (mã hoá API key an toàn).",
        kind="ok",
    )


@router.post("/api/settings/cloud-ai/test")
def test_cloud_ai_provider_endpoint(
    request: Request,
    provider_id: str = Form(...),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    from app.ai.providers import test_cloud_provider

    verify_admin_form_csrf(request, csrf_token)
    res = test_cloud_provider(provider_id.strip())
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    msg = str(res.get("detail") or res.get("error") or "Kiểm tra xong.")
    return _redirect_with_flash(redirect_to, msg, kind="ok" if res.get("ok") else "danger")


@router.post("/api/settings/cloud-ai/reset-breaker")
def reset_cloud_ai_breaker_endpoint(
    request: Request,
    provider_id: str = Form(...),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    from app.ai.providers import reset_provider_breaker

    verify_admin_form_csrf(request, csrf_token)
    reset_provider_breaker(provider_id.strip())
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "provider_id": provider_id.strip()}
    return _redirect_with_flash(
        redirect_to,
        f"Đã mở lại thẻ AI provider `{provider_id.strip()}`.",
        kind="ok",
    )


@router.post("/api/settings/test-telegram")
def test_telegram_connection_endpoint(
    request: Request,
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    from app.notify import notifier

    verify_admin_form_csrf(request, csrf_token)
    if not settings.telegram_bot_token.strip() or not settings.telegram_chat_id.strip():
        msg = "Chưa nhập đủ Telegram Bot Token và Chat ID trong Cài đặt."
        if "application/json" in (request.headers.get("Accept") or ""):
            return {"ok": False, "error": msg}
        return _redirect_with_flash(redirect_to, msg, kind="warn")

    ok = notifier.send_alert(
        title="Kiểm tra kết nối Telegram thành công",
        body="Hệ thống CitiLap Auto đã kết nối Telegram Bot và sẵn sàng báo khách nét / cảnh báo Checkpoint.",
    )
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": ok}
    if ok:
        return _redirect_with_flash(redirect_to, "Đã gửi tin nhắn kiểm tra tới Telegram thành công!", kind="ok")
    return _redirect_with_flash(redirect_to, "Gửi tin nhắn Telegram thất bại — kiểm tra lại Bot Token và Chat ID.", kind="danger")


@router.post("/api/system/canary-check")
def run_selector_canary_endpoint(
    request: Request,
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    ok, detail = supervisor.run_canary_selector_check(db)
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": ok, "status": detail, "detail": detail}
    if ok:
        return _redirect_with_flash(redirect_to, f"Selector Canary đạt chuẩn ({detail}).", kind="ok")
    return _redirect_with_flash(
        redirect_to,
        f"Selector Canary: {detail}",
        kind="warn",
    )


# ==================== Pancake-Pro Inbox, Media Folders, Slash '/' & Publish Preview APIs ====================


@router.post("/api/publish-plans/preview")
def preview_publish_plan_endpoint(
    request: Request,
    account_id: str = Form("acc_sale_1"),
    skus_csv: str = Form(""),
    intro_template_id: str = Form("post_intro_featured"),
    outro_template_id: str = Form("post_outro_standard"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

    verify_admin_form_csrf(request, csrf_token)
    skus = [s.strip() for s in skus_csv.split(",") if s.strip()][:3]
    if not skus:
        return {"ok": False, "error": "Chưa chọn mẫu laptop nào."}

    acc = db.get(Account, account_id)
    persona_id = (acc.persona_id if acc and acc.persona_id else None) or "sale_1"
    allowed_tpls = get_allowed_template_ids(db, persona_id="ALL", task_type="post")
    ai_out = {
        "intent": "PUBLISH_LISTING",
        "lead_score": 100,
        "recommended_skus": skus,
        "intro_template_id": intro_template_id.strip() or "post_intro_featured",
        "outro_template_id": outro_template_id.strip() or "post_outro_standard",
        "customer_budget_vnd": None,
        "need_handoff": False,
        "handoff_reason": None,
    }
    render_res = render_and_validate_ai_output(
        ai_output=ai_out,
        allowed_templates=allowed_tpls,
        catalog_adapter=catalog_adapter,
        customer_source_text="",
        max_length=2000,
    )
    if not render_res.passed or not render_res.rendered_text:
        return {"ok": False, "error": f"Chốt kiểm giá: {render_res.failure_reason}"}

    return {
        "ok": True,
        "rendered_text": render_res.rendered_text,
        "referenced_skus": render_res.referenced_skus,
        "spec_card_url": f"/api/autosale/spec-card/{skus[0]}?persona_id={persona_id}",
    }


@router.post("/api/discovered-posts/{post_id}/mark-noise")
def mark_discovered_post_seller_noise_endpoint(
    request: Request,
    post_id: str,
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    from app.hunting.cases import can_transfer
    if not can_transfer(db, post):
        raise HTTPException(status_code=409, detail="HUNT_COMMENT_LOCKED")

    post.status = DiscoveredPostStatus.SKIPPED.value
    post.intent = "SKIP:SELLER_REPORTED"
    for t in (
        db.query(Task)
        .filter(
            Task.discovered_post_id == post.id,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .all()
    ):
        t.status = TaskStatus.CANCELLED_STALE.value
    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=post.assigned_account_id,
            action="LEAD_MARKED_SELLER_NOISE",
            result="SKIPPED",
            details_json=json.dumps(
                {"post_id": post.id, "author_id": post.author_id, "author_name": post.author_name},
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()
    from app.core.realtime_bus import publish_realtime_event

    publish_realtime_event(topic="leads", event_type="lead_changed", data={"post_id": post.id, "status": post.status})
    if "application/json" in (request.headers.get("Accept") or "").lower():
        return {"ok": True, "post_id": post.id, "status": post.status}
    return _redirect_with_flash(redirect_to, "Đã đánh dấu bài Thợ/Sai tệp và bỏ qua khỏi danh sách.", kind="info")


@router.get("/api/inbox/quick-replies")
def get_inbox_quick_replies_endpoint(
    q: str = "",
    _principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import list_quick_replies_and_catalog_slash

    return list_quick_replies_and_catalog_slash(db, q=q, catalog_adapter=catalog_adapter)


@router.post("/api/inbox/quick-replies")
def save_inbox_quick_reply_endpoint(
    request: Request,
    shortcut: str = Form(...),
    title: str = Form(...),
    body_text: str = Form(...),
    category: str = Form("CHINH_SACH"),
    media_asset_ids_csv: str = Form(""),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.inbox_pro import upsert_quick_reply_shortcut

    verify_admin_form_csrf(request, csrf_token)
    mids = [m.strip() for m in media_asset_ids_csv.split(",") if m.strip()]
    try:
        row = upsert_quick_reply_shortcut(
            db,
            shortcut=shortcut,
            title=title,
            body_text=body_text,
            category=category,
            media_asset_ids=mids,
        )
    except ValueError as exc:
        if "application/json" in (request.headers.get("Accept") or "").lower():
            return {"ok": False, "error": str(exc)}
        return _redirect_with_flash(redirect_to, str(exc), kind="danger")

    if "application/json" in (request.headers.get("Accept") or "").lower():
        return {"ok": True, "id": row.id, "shortcut": row.shortcut, "title": row.title, "body_text": row.body_text}
    return _redirect_with_flash(redirect_to, f"Đã lưu gợi ý nhanh '/{row.shortcut}' thành công!", kind="ok")


@router.post("/api/inbox/quick-replies/{qr_id}/delete")
def delete_inbox_quick_reply_endpoint(
    request: Request,
    qr_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.core.models import QuickReplyShortcut

    verify_admin_form_csrf(request, csrf_token)
    row = db.get(QuickReplyShortcut, qr_id)
    if not row:
        raise HTTPException(status_code=404, detail="QuickReply not found")
    sc = row.shortcut
    db.delete(row)
    db.commit()
    if "application/json" in (request.headers.get("Accept") or "").lower():
        return {"ok": True, "deleted_id": qr_id}
    return _redirect_with_flash("/inbox", f"Đã xóa gợi ý '/{sc}'.", kind="ok")


@router.get("/api/media/library")
def get_media_library_endpoint(
    response: Response,
    folder_id: str = "",
    q: str = "",
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import list_media_library
    from app.core.desk_media import principal_can_access_media_asset

    ensure_principal_permission(principal, "read_attachments")
    response.headers["Cache-Control"] = "no-store, private"
    res = list_media_library(db, folder_id=folder_id, q=q)
    if principal.account_scope_restricted:
        filtered = [
            a for a in (res.get("assets") or [])
            if principal_can_access_media_asset(db, principal, str(a.get("id") or ""))
        ]
        res["assets"] = filtered
        res["total_assets"] = len(filtered)
    return res


@router.post("/api/media/folders")
def create_media_folder_endpoint(
    request: Request,
    name: str = Form(...),
    color: str = Form("#f59e0b"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import create_media_folder

    verify_admin_form_csrf(request, csrf_token)
    try:
        folder = create_media_folder(db, name=name, color=color)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "folder": {"id": folder.id, "name": folder.name, "color": folder.color}}


@router.post("/api/media/folders/{folder_id}/delete")
def delete_media_folder_endpoint(
    request: Request,
    folder_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import resolve_media_asset_path
    from app.core.models import MediaAsset, MediaFolder

    verify_admin_form_csrf(request, csrf_token)
    folder = db.get(MediaFolder, folder_id)
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    for asset in db.query(MediaAsset).filter(MediaAsset.folder_id == folder.id).all():
        try:
            _a, fp = resolve_media_asset_path(db, asset.id)
            fp.unlink(missing_ok=True)
        except Exception:
            pass
    db.delete(folder)
    db.commit()
    return {"ok": True, "deleted_folder_id": folder_id}


@router.post("/api/media/upload")
async def upload_media_assets_endpoint(
    request: Request,
    folder_id: str = Form(...),
    title: str = Form(""),
    sku: str = Form(""),
    files: list[UploadFile] = File(...),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import save_uploaded_media_asset

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    ensure_principal_permission(principal, "read_attachments")
    uploaded: list[dict[str, Any]] = []
    errors: list[str] = []
    for f in files[:10]:
        raw = await f.read()
        orig_bytes_len = len(raw)
        try:
            asset = save_uploaded_media_asset(
                db,
                folder_id=folder_id,
                raw_bytes=raw,
                original_filename=f.filename or "image.png",
                title=title,
                sku=sku,
            )
            saved_pct = (
                max(0, round((1.0 - (asset.size_bytes / orig_bytes_len)) * 100))
                if orig_bytes_len > 0
                else 0
            )
            uploaded.append(
                {
                    "id": asset.id,
                    "folder_id": asset.folder_id,
                    "title": asset.title,
                    "sku": asset.sku or "",
                    "url": f"/api/media/files/{asset.id}",
                    "width": asset.width,
                    "height": asset.height,
                    "size_bytes": asset.size_bytes,
                    "original_size_bytes": orig_bytes_len,
                    "saved_pct": saved_pct,
                }
            )
        except ValueError as exc:
            errors.append(f"{f.filename}: {exc}")
        except OSError:
            errors.append("Không đủ dung lượng hoặc không thể lưu ảnh trên máy chủ.")

    return {"ok": len(uploaded) > 0, "uploaded": uploaded, "errors": errors}


@router.post("/api/media/assets/{asset_id}/delete")
def delete_media_asset_endpoint(
    request: Request,
    asset_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import resolve_media_asset_path
    from app.core.models import MediaAsset

    verify_admin_form_csrf(request, csrf_token)
    asset = db.get(MediaAsset, asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="Media asset not found")
    shared_count = db.query(MediaAsset).filter(MediaAsset.file_name == asset.file_name, MediaAsset.id != asset.id).count()
    if shared_count == 0:
        try:
            _a, fp = resolve_media_asset_path(db, asset.id)
            fp.unlink(missing_ok=True)
        except Exception:
            pass
    db.delete(asset)
    db.commit()
    return {"ok": True, "deleted_asset_id": asset_id}


@router.get("/api/media/files/{asset_id}")
def serve_media_asset_file_endpoint(
    asset_id: str,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> FileResponse:
    from app.core.desk_media import principal_can_access_media_asset, resolve_desk_media_asset

    ensure_principal_permission(principal, "read_attachments")
    if not principal_can_access_media_asset(db, principal, asset_id):
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
    try:
        asset, full_path = resolve_desk_media_asset(db, asset_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Media asset not found") from exc
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    return FileResponse(path=str(full_path), media_type=asset.mime_type, headers=headers)


@router.get("/api/media/inbound/{file_name}")
def serve_cached_inbound_media_file_endpoint(
    file_name: str,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> FileResponse:
    from app.autosale.inbox_pro import resolve_cached_inbound_image_path
    from app.core.desk_media import principal_can_access_inbound_media

    ensure_principal_permission(principal, "read_attachments")
    if not principal_can_access_inbound_media(db, principal, file_name):
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
    try:
        full_path, mime_type = resolve_cached_inbound_image_path(file_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Cached inbound media not found") from exc
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    return FileResponse(path=str(full_path), media_type=mime_type, headers=headers)


@router.post("/api/chat/{conversation_id}/draft-dismiss")
def dismiss_conversation_ai_draft_endpoint(
    request: Request,
    conversation_id: str,
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import clear_conversation_ai_draft

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "ai")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    clear_conversation_ai_draft(db, conv.id, commit=True)
    from app.core.realtime_bus import publish_inbox_event

    publish_inbox_event(conv_id=conv.id, source="web_draft_dismiss", imported=0)
    return {"ok": True, "conversation_id": conv.id}


@router.post("/api/chat/{conversation_id}/yield-policy")
def set_conversation_yield_policy_endpoint(
    request: Request,
    conversation_id: str,
    yield_minutes: int = Form(...),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import (
        clear_conversation_yield_window,
        set_account_yield_minutes,
    )

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "ai")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    try:
        saved = set_account_yield_minutes(db, conv.account_id, int(yield_minutes), commit=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if saved <= 0:
        clear_conversation_yield_window(db, conv.id, commit=False)
    db.commit()
    return {
        "ok": True,
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "yield_minutes": saved,
    }


@router.post("/api/chat/{conversation_id}/customer-profile")
def update_or_refresh_customer_profile_endpoint(
    request: Request,
    conversation_id: str,
    action: str = Form("save"),
    profile_text: str = Form(""),
    summary_text: str = Form(""),
    expected_version: int | None = Form(None),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.identity_links import is_group_conversation
    from app.autosale.inbox_pro import get_customer_profile_for_inbox, visible_crm_text
    from app.brain.customer_profiles import refresh_customer_profile, save_manual_customer_profile

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "ai")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)

    if is_group_conversation(db, conv.id):
        raise HTTPException(status_code=409, detail={"code": "GROUP_NOT_CUSTOMER"})

    def visible_profile() -> dict[str, Any]:
        profile = get_customer_profile_for_inbox(db, conv.id)
        return {
            key: visible_crm_text(value, principal.has_permission("view_phone"), principal.has_permission("read_attachments"))
            if isinstance(value, str) else value
            for key, value in profile.items()
        }

    clean_act = (action or "save").strip().lower()
    if clean_act == "refresh":
        res = refresh_customer_profile(db, conversation_id=conv.id)
        if not res.get("ok"):
            return {"ok": False, "error": str(res.get("error") or "Không thể làm mới hồ sơ khách hàng.")}
        return {"ok": True, "conversation_id": conv.id, "customer_profile": visible_profile()}

    effective_text = profile_text if profile_text.strip() or not summary_text else summary_text
    try:
        res_save = save_manual_customer_profile(
            db,
            conversation_id=conv.id,
            profile_text=effective_text,
            expected_version=expected_version,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not res_save.get("ok"):
        return {
            "ok": True,
            "conflict": True,
            "error": str(res_save.get("error") or "Xung đột phiên bản hồ sơ khách."),
            "customer_profile": visible_profile(),
        }
    return {
        "ok": True,
        "conflict": False,
        "conversation_id": conv.id,
        "customer_profile": visible_profile(),
    }


@router.post("/api/inbox/sync-now")
def sync_all_inbox_channels_now_endpoint(
    request: Request,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    1-click multi-channel pull right from `/inbox`:
    - Flushes due Smart-Delay inbound batches (`flush_due_inbound_batches`).
    - When not in strict offline `heuristic_fallback` mode, pulls fresh messages from enabled
      Meta Pages, Pancake, and Zalo connections immediately.
    """
    from app.autosale.smart_delay import flush_due_inbound_batches
    from app.core.models import ExternalConnection

    verify_admin_form_csrf(request, csrf_token)
    batch_res = flush_due_inbound_batches(db)
    db.commit()

    meta_imported = 0
    pancake_imported = 0
    zalo_imported = 0
    errors: list[str] = []

    if not settings.offline_test_mode:
        conns = db.query(ExternalConnection).filter(ExternalConnection.enabled.is_(True)).all()
        for c_row in conns:
            try:
                if c_row.connector_type == "meta_page":
                    from app.connectors.meta_graph import sync_meta_page_conversations_to_inbox

                    r_m = sync_meta_page_conversations_to_inbox(
                        db,
                        connection_id=c_row.id,
                        limit_conversations=15,
                        limit_messages_per_conv=15,
                    )
                    if r_m.get("ok"):
                        meta_imported += int(r_m.get("imported_messages") or 0)
                    if not r_m.get("ok") or r_m.get("partial_read") or r_m.get("skipped_offline"):
                        errors.append(f"Meta ({c_row.label})")
                elif c_row.connector_type == "pancake_chat":
                    from app.connectors.pancake_chat import sync_pancake_to_inbox_and_kb

                    r_p = sync_pancake_to_inbox_and_kb(
                        db,
                        connection_id=c_row.id,
                        limit_conversations=15,
                        limit_messages_per_conv=25,
                        also_ingest_kb=True,
                        also_learn_brain=False,
                    )
                    if r_p.get("ok"):
                        pancake_imported += int(r_p.get("messages_imported") or 0)
                    if not r_p.get("ok") or r_p.get("partial_read") or r_p.get("skipped_offline"):
                        errors.append(f"Pancake ({c_row.label})")
                elif c_row.connector_type in ("zalo_personal", "zalo_ctdozlite"):
                    from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox

                    r_z = sync_zalo_messages_to_inbox(db, connection_id=c_row.id)
                    if r_z.get("ok"):
                        zalo_imported += int(r_z.get("imported_messages") or 0)
                    if not r_z.get("ok") or r_z.get("partial_read") or r_z.get("skipped_offline"):
                        errors.append(f"Zalo ({c_row.label})")
            except Exception as exc:
                db.rollback()
                errors.append(f"{c_row.connector_type}: {type(exc).__name__}")

    total_new = meta_imported + pancake_imported + zalo_imported
    return {
        "ok": not errors,
        "total_imported": total_new,
        "meta_imported": meta_imported,
        "pancake_imported": pancake_imported,
        "zalo_imported": zalo_imported,
        "batches_flushed": int(batch_res.get("flushed_count") or 0),
        "errors": errors[:5],
    }


@router.get("/api/chat/{conversation_id}/crm-extras")
def get_conversation_crm_extras_endpoint(
    conversation_id: str,
    response: Response,
    tab_id: str = "",
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import get_conversation_crm_extras

    response.headers["Cache-Control"] = "no-store, private"
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    return {
        "ok": True,
        **get_conversation_crm_extras(
            db,
            conversation_id,
            viewer_tab_id=tab_id,
            allowed_account_ids=scoped_allowed,
            can_view_phone=principal.has_permission("view_phone"),
            can_read_attachments=principal.has_permission("read_attachments"),
        ),
    }


@router.post("/api/chat/{conversation_id}/identity-links/propose")
def web_propose_identity_links_endpoint(
    request: Request,
    conversation_id: str,
    target_conversation_id: str = Form(""),
    evidence_note: str = Form(""),
    verified: bool = Form(False),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Web Inbox CSRF-protected identity link proposal / manual confirmation."""
    from app.api.routes_desk import _emit_identity_link_invalidation_events
    from app.autosale.identity_links import (
        StaleIdentityLinkError,
        build_authorized_customer_360,
        create_manual_identity_link,
        propose_evidence_links_for_conversation,
    )

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    eff_actor = (principal.username or "owner").strip()[:64] or "owner"
    target_id = target_conversation_id.strip()
    try:
        if not target_id:
            res = propose_evidence_links_for_conversation(
                db,
                conversation_id,
                actor=eff_actor,
                actor_user_id=principal.user_id,
                allowed_account_ids=scoped_allowed,
                can_view_phone=can_view_phone,
            )
            affected_ids = list(res.get("affected_conversation_ids") or [conversation_id])
        else:
            res = create_manual_identity_link(
                db,
                conversation_id,
                target_id,
                evidence_note=evidence_note,
                actor=eff_actor,
                actor_user_id=principal.user_id,
                verified=bool(verified),
                allowed_account_ids=scoped_allowed,
                can_view_phone=can_view_phone,
            )
            affected_ids = list(res.get("affected_conversation_ids") or [conversation_id, target_id])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleIdentityLinkError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_identity_link_invalidation_events(
        db,
        affected_ids,
        kind="identity_link_updated" if verified else "identity_link_proposed",
        entity_id=str((res.get("link") or {}).get("id") or conversation_id),
    )
    res["customer_360"] = build_authorized_customer_360(
        db,
        conversation_id,
        allowed_account_ids=scoped_allowed,
        can_view_phone=can_view_phone,
        can_read_attachments=principal.has_permission("read_attachments"),
    )
    return res


@router.post("/api/chat/identity-links/{link_id}/status")
def web_update_identity_link_status_endpoint(
    request: Request,
    link_id: str,
    status: str = Form(...),
    note: str = Form(""),
    expected_status: str = Form(""),
    expected_updated_at: str = Form(""),
    conversation_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Web Inbox CSRF-protected identity link confirm/unlink/relink with stale guard."""
    from app.api.routes_desk import _emit_identity_link_invalidation_events
    from app.autosale.identity_links import (
        StaleIdentityLinkError,
        build_authorized_customer_360,
        update_identity_link_status,
    )

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    can_view_phone = principal.has_permission("view_phone")
    eff_actor = (principal.username or "owner").strip()[:64] or "owner"
    try:
        res = update_identity_link_status(
            db,
            link_id,
            status=status,
            actor=eff_actor,
            actor_user_id=principal.user_id,
            note=note,
            expected_status=expected_status.strip() or None,
            expected_updated_at=expected_updated_at.strip() or None,
            allowed_account_ids=scoped_allowed,
            can_view_phone=can_view_phone,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleIdentityLinkError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    affected_ids = list(
        res.get("affected_conversation_ids")
        or [res["link"]["source_conversation_id"], res["link"]["target_conversation_id"]]
    )
    _emit_identity_link_invalidation_events(
        db,
        affected_ids,
        kind="identity_link_updated",
        entity_id=link_id,
    )
    view_cid = conversation_id.strip() or res["link"]["source_conversation_id"]
    res["customer_360"] = build_authorized_customer_360(
        db,
        view_cid,
        allowed_account_ids=scoped_allowed,
        can_view_phone=can_view_phone,
        can_read_attachments=principal.has_permission("read_attachments"),
    )
    return res


@router.post("/api/chat/{conversation_id}/heartbeat")
def post_conversation_presence_heartbeat_endpoint(
    request: Request,
    conversation_id: str,
    tab_id: str = Form(...),
    viewer_label: str = Form("Sale"),
    is_typing: bool = Form(False),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.closing_suite import record_sale_presence
    from app.core.desk_collab import bump_ai_cancel_token, set_conversation_presence

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "view")
    if is_typing:
        ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    eff_label = resolve_effective_sender_name(principal, viewer_label)
    p_state = "typing" if is_typing else "viewing"
    active = set_conversation_presence(
        conv.id,
        user_id=principal.user_id,
        display_name=eff_label,
        state=p_state,
        client_id=f"web:{tab_id[:64]}",
    )
    others = record_sale_presence(
        conversation_id=conv.id, tab_id=tab_id, viewer_label=eff_label, is_typing=is_typing,
    )
    for entry in active:
        if entry["user_id"] == principal.user_id:
            continue
        if not any(v["viewer"] == entry["display_name"] for v in others):
            others.append({"viewer": entry["display_name"], "is_typing": entry["state"] == "typing"})
    if is_typing:
        from app.autosale.inbox_pro import record_human_yield_window

        bump_ai_cancel_token(conv.id)
        record_human_yield_window(db, conv.id, minutes=2, commit=True)
    return {"ok": True, "conversation_id": conv.id, "other_viewers": others}


@router.post("/api/chat/{conversation_id}/vietqr-deposit")
def create_vietqr_deposit_card_endpoint(
    request: Request,
    conversation_id: str,
    sku: str = Form(...),
    deposit_amount_vnd: int = Form(500000),
    bank_bin: str = Form(""),
    account_no: str = Form(""),
    account_name: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.closing_suite import generate_vietqr_deposit_card

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    try:
        res = generate_vietqr_deposit_card(
            db,
            sku=sku,
            deposit_amount_vnd=int(deposit_amount_vnd),
            catalog_adapter=catalog_adapter,
            conversation_id=conversation_id,
            bank_bin_override=bank_bin if principal.is_master_token else "",
            account_no_override=account_no if principal.is_master_token else "",
            account_name_override=account_name if principal.is_master_token else "",
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return res


@router.post("/api/chat/{conversation_id}/hide-comment")
def hide_fanpage_comment_from_inbox_endpoint(
    request: Request,
    conversation_id: str,
    comment_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.connectors.meta_graph import fb_page_hide_comment

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    target_cmt_id = (comment_id or "").strip()
    page_ref: str | None = None
    ext_tid = conv.external_thread_id or ""
    if ext_tid.startswith("meta_cmt:"):
        parts = ext_tid.split(":", 2)
        if len(parts) >= 2:
            page_ref = parts[1]
    if not target_cmt_id:
        last_cust = (
            db.query(Message)
            .filter(
                Message.conversation_id == conv.id,
                Message.sender_origin == SenderOrigin.CUSTOMER.value,
            )
            .order_by(Message.created_at.desc())
            .first()
        )
        if last_cust and last_cust.external_msg_id:
            target_cmt_id = last_cust.external_msg_id
    if not target_cmt_id:
        return {"ok": False, "error": "Không tìm thấy ID bình luận Fanpage để ẩn."}
    return fb_page_hide_comment(db, comment_id=target_cmt_id, is_hidden=True, page_ref=page_ref)


@router.post("/api/discovered-posts/{post_id}/zalo-reachout")
def reachout_lead_via_zalo_endpoint(
    request: Request,
    post_id: str,
    send_now: bool = Form(False),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.closing_suite import reachout_lead_via_zalo

    verify_admin_form_csrf(request, csrf_token)
    post = db.get(DiscoveredPost, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="DiscoveredPost not found")
    res = reachout_lead_via_zalo(db, post=post, catalog_adapter=catalog_adapter, send_now=bool(send_now))
    if "application/json" in (request.headers.get("Accept") or "").lower():
        return res
    if not res.get("ok"):
        return _redirect_with_flash(redirect_to, f"Chưa tạo được cầu nối Zalo: {res.get('error')}", kind="warn")
    msg_flash = (
        f"Đã tìm & gửi lời chào Zalo trực tiếp tới SĐT {res['phone']}!"
        if res.get("sent_live")
        else f"Đã tạo hội thoại Zalo & soạn sẵn lời chào chuẩn giá kho cho SĐT {res['phone']} trong Hộp chat!"
    )
    return _redirect_with_flash("/inbox?channel=ZALO", msg_flash, kind="ok")


@router.get("/api/publish-plans/items")
def list_publish_plans_paginated_endpoint(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=40, ge=1, le=100),
    status_group: str = Query(default="ALL"),
    q: str = Query(default=""),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Paginated & filtered PublishPlan feed for /publish Studio (supports loading beyond initial 40 items)."""
    from sqlalchemy import func, or_
    from app.api.templating import PUBLISH_STATUS_LABELS, humanize_task_error
    from app.autosale.closing_suite import inspect_publish_plans_stock_health
    from app.autosale.inbox_pro import format_inbox_vn_timestamp
    from app.core.models import ExternalConnection, PublishPlan, PublishPlanStatus

    query = db.query(PublishPlan)
    clean_group = (status_group or "ALL").strip().upper()
    if clean_group == "QUEUED":
        query = query.filter(PublishPlan.status == PublishPlanStatus.PLANNED.value)
    elif clean_group == "PENDING_APPROVAL":
        query = query.filter(
            PublishPlan.status.in_([PublishPlanStatus.SUBMITTED.value, PublishPlanStatus.PENDING_APPROVAL.value])
        )
    elif clean_group == "APPROVED":
        query = query.filter(PublishPlan.status == PublishPlanStatus.APPROVED.value)
    elif clean_group == "ATTENTION":
        query = query.filter(
            PublishPlan.status.in_(
                [
                    PublishPlanStatus.REJECTED.value,
                    PublishPlanStatus.UNKNOWN.value,
                    PublishPlanStatus.BLOCKED_CATALOG_CHANGED.value,
                ]
            )
        )

    clean_q = (q or "").strip()
    if clean_q:
        like_pat = f"%{clean_q}%"
        query = query.filter(
            or_(
                PublishPlan.id.ilike(like_pat),
                PublishPlan.account_id.ilike(like_pat),
                PublishPlan.target_id.ilike(like_pat),
                PublishPlan.rendered_text.ilike(like_pat),
                PublishPlan.referenced_skus_json.ilike(like_pat),
            )
        )

    total_matching = int(query.with_entities(func.count(PublishPlan.id)).scalar() or 0)
    rows = query.order_by(PublishPlan.created_at.desc(), PublishPlan.id.desc()).offset(offset).limit(limit + 1).all()
    has_more = len(rows) > limit
    plans = rows[:limit]

    plan_ids = [pp.id for pp in plans]
    plan_tasks_by_id: dict[str, dict[str, Any]] = {}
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
    if plan_ids:
        for t in (
            db.query(Task)
            .filter(Task.publish_plan_id.in_(plan_ids))
            .order_by(Task.created_at.desc())
            .all()
        ):
            if t.publish_plan_id and t.publish_plan_id not in plan_tasks_by_id:
                plan_tasks_by_id[t.publish_plan_id] = {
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

    groups_by_id = {g.id: g.name for g in db.query(FacebookGroup).all()}
    meta_conns = {
        (c.external_id or "").strip(): c.label
        for c in db.query(ExternalConnection).filter(ExternalConnection.connector_type == "meta_page").all()
        if (c.external_id or "").strip()
    }
    stock_health = inspect_publish_plans_stock_health(plans, catalog_adapter)

    items: list[dict[str, Any]] = []
    for pp in plans:
        pst = PUBLISH_STATUS_LABELS.get(pp.status, {"label": pp.status, "badge": "neutral"})
        pt = plan_tasks_by_id.get(pp.id)
        sh = stock_health.get(pp.id) or {}
        tgt_name = (
            groups_by_id.get(pp.target_id)
            if pp.target_type == "GROUP"
            else meta_conns.get(pp.target_id, "Fanpage Chính CitiLap" if pp.target_id == "fanpage_main" else pp.target_id)
        )
        items.append(
            {
                "id": pp.id,
                "account_id": pp.account_id,
                "target_type": pp.target_type,
                "target_id": pp.target_id,
                "target_name": tgt_name or pp.target_id,
                "status": pp.status,
                "status_label": pst["label"],
                "status_badge": pst["badge"],
                "external_post_url": pp.external_post_id if (pp.external_post_id or "").startswith("http") else "",
                "rendered_text": pp.rendered_text or "",
                "task_label": pt["meta"]["label"] if pt else "",
                "task_badge": pt["meta"]["badge"] if pt else "neutral",
                "error_human": pt["error_human"] if pt else "",
                "can_retry": bool(pt and pt["can_retry"]),
                "can_edit": pp.status in (PublishPlanStatus.PLANNED.value, PublishPlanStatus.BLOCKED_CATALOG_CHANGED.value),
                "needs_sold_out_sync": bool(sh.get("needs_sold_out_sync")),
                "sold_out_skus": list(sh.get("sold_out_skus") or []),
                "created_at_vn": format_inbox_vn_timestamp(pp.created_at),
            }
        )

    return {
        "ok": True,
        "items": items,
        "has_more": has_more,
        "next_offset": offset + len(items),
        "total_matching": total_matching,
    }


@router.get("/api/publish-plans/recommend-skus")
def recommend_golden_hour_skus_endpoint(
    limit: int = 3,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.closing_suite import recommend_golden_hour_skus

    return recommend_golden_hour_skus(db, catalog_adapter=catalog_adapter, limit=limit)


@router.post("/api/publish-plans/{plan_id}/sold-out-sync")
def generate_publish_sold_out_sync_endpoint(
    request: Request,
    plan_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.closing_suite import generate_sold_out_update_draft
    from app.core.models import PublishPlan

    verify_admin_form_csrf(request, csrf_token)
    plan = db.get(PublishPlan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="PublishPlan not found")
    try:
        return generate_sold_out_update_draft(db, plan=plan, catalog_adapter=catalog_adapter)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


@router.post("/api/chat/{conversation_id}/tags/toggle")
def toggle_conversation_tag_endpoint(
    request: Request,
    conversation_id: str,
    tag_key: str = Form(""),
    tag_label: str = Form(""),
    tag_color: str = Form(""),
    action: str = Form("toggle"),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import toggle_conversation_tag

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    try:
        tags = toggle_conversation_tag(
            db,
            conversation_id=conversation_id,
            tag_key=tag_key,
            tag_label=tag_label,
            tag_color=tag_color,
            action=action,
            can_view_phone=principal.has_permission("view_phone"),
            can_read_attachments=principal.has_permission("read_attachments"),
        )
    except ValueError as exc:
        status = 404 if str(exc) == "Conversation not found" else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return {"ok": True, "conversation_id": conversation_id, "tags": tags}


@router.post("/api/chat/{conversation_id}/notes")
def add_conversation_note_endpoint(
    request: Request,
    conversation_id: str,
    note_text: str = Form(...),
    author: str = Form("Sale"),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.inbox_pro import add_conversation_internal_note

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    get_authorized_conversation_for_principal(db, principal, conversation_id)
    scoped_allowed = set(principal.allowed_account_ids) if principal.account_scope_restricted else None
    eff_author = resolve_effective_sender_name(principal, author)
    try:
        extras = add_conversation_internal_note(
            db,
            conversation_id=conversation_id,
            note_text=note_text,
            author=eff_author,
            allowed_account_ids=scoped_allowed,
            can_view_phone=principal.has_permission("view_phone"),
            can_read_attachments=principal.has_permission("read_attachments"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "conversation_id": conversation_id, **extras}


# ==================== Multi-Sale CitiLap Desk Admin & Policy Forms ====================


def _redirect_settings_with_minted_ref(
    redirect_to: str,
    message: str,
    *,
    minted_ref: str = "",
    kind: str = "ok",
) -> RedirectResponse:
    from urllib.parse import urlencode

    safe_base = safe_redirect_path(redirect_to, fallback="/settings").split("?", 1)[0]
    params: dict[str, str] = {"flash": message, "kind": kind}
    if minted_ref:
        params["minted_ref"] = minted_ref
    anchor = "#desk-sale-token" if minted_ref else "#desk-team"
    return RedirectResponse(url=f"{safe_base}?{urlencode(params)}{anchor}", status_code=303)


@router.post("/api/settings/desk-users/create")
def settings_create_desk_user_endpoint(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(...),
    role: str = Form("SALE"),
    persona_id: str = Form("sale_1"),
    device_label: str = Form("Desk"),
    allowed_accounts_csv: str = Form(""),
    account_scope_mode: str = Form("LEGACY_UNRESTRICTED"),
    use_explicit_permissions: bool = Form(False),
    perm_view: bool = Form(False),
    perm_send: bool = Form(False),
    perm_view_phone: bool = Form(False),
    perm_lookup_phone: bool = Form(False),
    perm_read_attachments: bool = Form(False),
    perm_assign: bool = Form(False),
    perm_ai: bool = Form(False),
    perm_admin: bool = Form(False),
    perm_export: bool = Form(False),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import create_desk_user, stash_one_time_minted_token

    verify_admin_form_csrf(request, csrf_token)
    allowed = [a.strip() for a in (allowed_accounts_csv or "").split(",") if a.strip()]
    explicit_scope = True if account_scope_mode.strip().upper() == "EXPLICIT" else None
    explicit_perms = (
        {
            "view": bool(perm_view),
            "send": bool(perm_send),
            "view_phone": bool(perm_view_phone),
            "lookup_phone": bool(perm_lookup_phone),
            "read_attachments": bool(perm_read_attachments),
            "assign": bool(perm_assign),
            "ai": bool(perm_ai),
            "admin": bool(perm_admin),
            "export": bool(perm_export),
        }
        if use_explicit_permissions
        else None
    )
    try:
        user, _sess, raw_token = create_desk_user(
            db,
            username=username,
            display_name=display_name,
            role=role,
            persona_id=persona_id,
            allowed_account_ids=allowed,
            permissions=explicit_perms,
            explicit_account_scope=explicit_scope,
            issue_initial_token=True,
            device_label=device_label,
        )
    except ValueError as exc:
        return _redirect_settings_with_minted_ref(redirect_to, str(exc), kind="err")

    minted_ref = ""
    if raw_token:
        minted_ref = stash_one_time_minted_token(
            username=user.username,
            display_name=user.display_name,
            device_label=(device_label or "Desk").strip()[:80] or "Desk",
            raw_token=raw_token,
        )
    return _redirect_settings_with_minted_ref(
        redirect_to,
        f"Đã tạo tài khoản Sale '{user.display_name}' ({user.username}) và cấp Token máy trạm.",
        minted_ref=minted_ref,
        kind="ok",
    )


@router.post("/api/settings/desk-users/{user_id}/policy")
def settings_update_desk_user_policy_endpoint(
    request: Request,
    user_id: str,
    allowed_accounts_csv: str = Form(""),
    account_scope_mode: str = Form("EXPLICIT"),
    perm_view: bool = Form(False),
    perm_send: bool = Form(False),
    perm_view_phone: bool = Form(False),
    perm_lookup_phone: bool = Form(False),
    perm_read_attachments: bool = Form(False),
    perm_assign: bool = Form(False),
    perm_ai: bool = Form(False),
    perm_admin: bool = Form(False),
    perm_export: bool = Form(False),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import update_desk_user_policy

    verify_admin_form_csrf(request, csrf_token)
    allowed = [a.strip() for a in (allowed_accounts_csv or "").split(",") if a.strip()]
    explicit_scope = account_scope_mode.strip().upper() == "EXPLICIT"
    perms = {
        "view": bool(perm_view),
        "send": bool(perm_send),
        "view_phone": bool(perm_view_phone),
        "lookup_phone": bool(perm_lookup_phone),
        "read_attachments": bool(perm_read_attachments),
        "assign": bool(perm_assign),
        "ai": bool(perm_ai),
        "admin": bool(perm_admin),
        "export": bool(perm_export),
    }
    try:
        user, _policy = update_desk_user_policy(
            db,
            user_id,
            allowed_account_ids=allowed,
            explicit_account_scope=explicit_scope,
            permissions=perms,
        )
    except ValueError as exc:
        return _redirect_settings_with_minted_ref(redirect_to, str(exc), kind="err")
    return _redirect_settings_with_minted_ref(
        redirect_to,
        f"Đã cập nhật phân quyền cho '{user.display_name}'. Phiên đang mở sẽ tự kiểm tra lại quyền.",
        kind="ok",
    )


@router.post("/api/settings/desk-users/{user_id}/issue-token")
def settings_issue_desk_user_token_endpoint(
    request: Request,
    user_id: str,
    device_label: str = Form("Desk"),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import DeskUser, issue_desk_session_token, stash_one_time_minted_token

    verify_admin_form_csrf(request, csrf_token)
    user = db.get(DeskUser, user_id)
    if user is None:
        return _redirect_settings_with_minted_ref(redirect_to, "Không tìm thấy tài khoản Sale.", kind="err")
    try:
        _sess, raw_token = issue_desk_session_token(
            db,
            user_id=user_id,
            device_label=(device_label or "Desk").strip()[:80] or "Desk",
        )
    except ValueError as exc:
        return _redirect_settings_with_minted_ref(redirect_to, str(exc), kind="err")
    minted_ref = stash_one_time_minted_token(
        username=user.username,
        display_name=user.display_name,
        device_label=(device_label or "Desk").strip()[:80] or "Desk",
        raw_token=raw_token,
    )
    return _redirect_settings_with_minted_ref(
        redirect_to,
        f"Đã cấp thêm Token máy trạm mới cho '{user.display_name}'.",
        minted_ref=minted_ref,
        kind="ok",
    )


@router.post("/api/settings/desk-sessions/{session_id}/reveal")
def settings_reveal_sale_token(
    request: Request,
    session_id: str,
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> JSONResponse:
    from app.core.desk_collab import reveal_sale_token

    verify_admin_form_csrf(request, csrf_token)
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
    token = reveal_sale_token(db, session_id)
    if not token:
        return JSONResponse({"ok": False}, status_code=404, headers=headers)
    db.add(AuditLog(actor="web_admin", action="desk.sale_token.reveal", result="OK",
                    details_json=json.dumps({"session_id": session_id})))
    db.commit()
    return JSONResponse({"ok": True, "token": token}, headers=headers)


@router.post("/api/settings/desk-sessions/{session_id}/revoke")
def settings_revoke_desk_session_endpoint(
    request: Request,
    session_id: str,
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import revoke_desk_session

    verify_admin_form_csrf(request, csrf_token)
    sess = revoke_desk_session(db, session_id)
    if sess is None:
        return _redirect_settings_with_minted_ref(redirect_to, "Không tìm thấy phiên Token.", kind="err")
    return _redirect_settings_with_minted_ref(
        redirect_to,
        f"Đã thu hồi Token phiên '{sess.device_label}'. Máy trạm đó đã mất quyền truy cập.",
        kind="ok",
    )


@router.post("/api/settings/desk-users/{user_id}/revoke-all")
def settings_revoke_all_desk_user_endpoint(
    request: Request,
    user_id: str,
    deactivate_user: bool = Form(True),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import revoke_all_user_sessions

    verify_admin_form_csrf(request, csrf_token)
    try:
        cnt = revoke_all_user_sessions(db, user_id, deactivate_user=bool(deactivate_user))
    except ValueError as exc:
        return _redirect_settings_with_minted_ref(redirect_to, str(exc), kind="err")
    msg = (
        f"Đã thu hồi {cnt} Token và khóa tài khoản Sale."
        if deactivate_user
        else f"Đã thu hồi {cnt} Token của tài khoản Sale."
    )
    return _redirect_settings_with_minted_ref(redirect_to, msg, kind="ok")


@router.post("/api/settings/multisale-policy/save")
def settings_save_multisale_policy_endpoint(
    request: Request,
    night_shift_autopilot_enabled: bool = Form(False),
    shop_work_start_hour_vn: int = Form(8),
    shop_work_end_hour_vn: int = Form(22),
    sale_handoff_sla_seconds: int = Form(180),
    redirect_to: str = Form("/settings"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.desk_collab import save_multisale_runtime_policy

    verify_admin_form_csrf(request, csrf_token)
    policy = save_multisale_runtime_policy(
        db,
        night_shift_enabled=bool(night_shift_autopilot_enabled),
        start_hour_vn=shop_work_start_hour_vn,
        end_hour_vn=shop_work_end_hour_vn,
        sla_seconds=sale_handoff_sla_seconds,
    )
    return _redirect_settings_with_minted_ref(
        redirect_to,
        (
            f"Đã lưu chính sách điều phối Đa Sale: trực đêm={'BẬT' if policy['night_shift_autopilot_enabled'] else 'TẮT'}, "
            f"giờ trực VN {policy['shop_work_start_hour_vn']:02d}h–{policy['shop_work_end_hour_vn']:02d}h, "
            f"SLA xoay ca {policy['sale_handoff_sla_seconds']}s."
        ),
        kind="ok",
    )


# ==================== Phase 15: Web Inbox In-Context Sales Tools (CSRF-Protected) ====================


@router.get("/api/chat/catalog/search")
def web_inbox_catalog_search_endpoint(
    q: str = "",
    only_in_stock: bool = True,
    limit: int = 12,
    _principal: DeskPrincipal = Depends(require_web_inbox_read),
) -> dict[str, Any]:
    from app.autosale.sales_tools import search_verified_catalog

    return search_verified_catalog(
        catalog_adapter,
        q=q,
        only_in_stock=bool(only_in_stock),
        limit=limit,
    )


@router.get("/api/chat/{conversation_id}/sales-context")
def web_inbox_sales_context_endpoint(
    conversation_id: str,
    response: Response,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import get_authorized_sales_context

    response.headers["Cache-Control"] = "no-store, private"
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    ctx = get_authorized_sales_context(
        db,
        conv=conv,
        principal=principal,
        catalog_adapter=catalog_adapter,
    )
    return {"ok": True, **ctx}


@router.post("/api/chat/{conversation_id}/order-drafts")
def web_inbox_create_order_draft_endpoint(
    request: Request,
    conversation_id: str,
    sku: str = Form(...),
    quantity: int = Form(1),
    deposit_vnd: int = Form(0),
    payment_method: str = Form("COD"),
    installment_down_payment_pct: str = Form(""),
    installment_months: str = Form(""),
    delivery_mode: str = Form("SHOWROOM"),
    delivery_address: str = Form(""),
    customer_name: str = Form(""),
    customer_phone: str = Form(""),
    note: str = Form(""),
    expected_price_vnd: str = Form(""),
    expected_item_version: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, create_sales_order_draft

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        down_pct = int(installment_down_payment_pct) if installment_down_payment_pct.strip() else None
        months = int(installment_months) if installment_months.strip() else None
        exp_price = int(expected_price_vnd) if expected_price_vnd.strip() else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Giá trị số không hợp lệ.") from exc
    try:
        draft = create_sales_order_draft(
            db,
            conv=conv,
            principal=principal,
            catalog_adapter=catalog_adapter,
            sku=sku,
            quantity=quantity,
            deposit_vnd=deposit_vnd,
            payment_method=payment_method,
            installment_down_payment_pct=down_pct,
            installment_months=months,
            delivery_mode=delivery_mode,
            delivery_address=delivery_address,
            customer_name=customer_name,
            customer_phone=customer_phone,
            note=note,
            expected_price_vnd=exp_price,
            expected_item_version=expected_item_version.strip() or None,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


@router.post("/api/chat/{conversation_id}/order-drafts/{draft_id}/edit")
def web_inbox_edit_order_draft_endpoint(
    request: Request,
    conversation_id: str,
    draft_id: str,
    expected_version: int = Form(...),
    sku: str = Form(""),
    quantity: str = Form(""),
    deposit_vnd: str = Form(""),
    payment_method: str = Form(""),
    installment_down_payment_pct: str = Form(""),
    installment_months: str = Form(""),
    delivery_mode: str = Form(""),
    delivery_address: str = Form(""),
    note: str = Form(""),
    accept_updated_quote: bool = Form(False),
    expected_price_vnd: int | None = Form(None, ge=1),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, update_sales_order_draft

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        qty_val = int(quantity) if quantity.strip() else None
        dep_val = int(deposit_vnd) if deposit_vnd.strip() else None
        down_val = int(installment_down_payment_pct) if installment_down_payment_pct.strip() else None
        months_val = int(installment_months) if installment_months.strip() else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Giá trị số không hợp lệ.") from exc
    try:
        draft = update_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            catalog_adapter=catalog_adapter,
            expected_version=expected_version,
            sku=sku.strip() or None,
            quantity=qty_val,
            deposit_vnd=dep_val,
            payment_method=payment_method.strip() or None,
            installment_down_payment_pct=down_val,
            installment_months=months_val,
            delivery_mode=delivery_mode.strip() or None,
            delivery_address=delivery_address if delivery_address != "" else None,
            note=note if note != "" else None,
            accept_updated_quote=bool(accept_updated_quote),
            expected_price_vnd=expected_price_vnd,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


@router.post("/api/chat/{conversation_id}/order-drafts/{draft_id}/confirm")
def web_inbox_confirm_order_draft_endpoint(
    request: Request,
    conversation_id: str,
    draft_id: str,
    confirm_explicit: bool = Form(False),
    idempotency_key: str = Form(...),
    expected_version: int = Form(...),
    expected_price_vnd: int = Form(...),
    expected_item_version: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, confirm_sales_order_draft

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        draft, replayed = confirm_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            catalog_adapter=catalog_adapter,
            confirm_explicit=bool(confirm_explicit),
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            expected_price_vnd=expected_price_vnd,
            expected_item_version=expected_item_version.strip() or None,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "draft": draft}


@router.post("/api/chat/{conversation_id}/order-drafts/{draft_id}/cancel")
def web_inbox_cancel_order_draft_endpoint(
    request: Request,
    conversation_id: str,
    draft_id: str,
    expected_version: int = Form(...),
    reason: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, cancel_sales_order_draft

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        draft = cancel_sales_order_draft(
            db,
            conv=conv,
            draft_id=draft_id,
            principal=principal,
            expected_version=expected_version,
            reason=reason,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "draft": draft}


@router.post("/api/chat/{conversation_id}/serial-reservations")
def web_inbox_reserve_serial_endpoint(
    request: Request,
    conversation_id: str,
    serial_no: str = Form(...),
    sku: str = Form(...),
    order_draft_id: str = Form(""),
    ttl_minutes: int = Form(30),
    note: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, reserve_serial_for_conversation

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        res = reserve_serial_for_conversation(
            db,
            conv=conv,
            principal=principal,
            catalog_adapter=catalog_adapter,
            serial_no=serial_no,
            sku=sku,
            order_draft_id=order_draft_id.strip() or None,
            ttl_minutes=ttl_minutes,
            note=note,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "reservation": res}


@router.post("/api/chat/{conversation_id}/serial-reservations/{reservation_id}/release")
def web_inbox_release_serial_endpoint(
    request: Request,
    conversation_id: str,
    reservation_id: str,
    reason: str = Form("MANUAL_RELEASE"),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, release_serial_reservation

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        res = release_serial_reservation(
            db,
            conv=conv,
            reservation_id=reservation_id,
            principal=principal,
            reason=reason,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "reservation": res}


@router.post("/api/chat/{conversation_id}/shipments")
def web_inbox_create_shipment_endpoint(
    request: Request,
    conversation_id: str,
    order_draft_id: str = Form(...),
    carrier: str = Form("GHTK"),
    tracking_code: str = Form(""),
    shipping_fee_vnd: int = Form(0),
    note: str = Form(""),
    idempotency_key: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, create_sales_shipment

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        shipment, replayed = create_sales_shipment(
            db,
            conv=conv,
            principal=principal,
            order_draft_id=order_draft_id,
            carrier=carrier,
            tracking_code=tracking_code,
            shipping_fee_vnd=shipping_fee_vnd,
            note=note,
            idempotency_key=idempotency_key,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "shipment": shipment}


@router.post("/api/chat/{conversation_id}/comment-draft-simulate")
def web_inbox_simulate_comment_draft_endpoint(
    request: Request,
    conversation_id: str,
    event_id: str = Form(...),
    post_ref: str = Form(...),
    comment_text: str = Form(...),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Dry-run simulate a comment reply draft for an authorized conversation (never auto-sends)."""
    from app.autosale.comment_tools import simulate_comment_rule_event
    from app.autosale.sales_tools import SalesToolError

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        ev, replayed = simulate_comment_rule_event(
            db,
            event_id=event_id,
            account_id=conv.account_id,
            post_ref=post_ref,
            comment_text=comment_text,
            catalog_adapter=catalog_adapter,
            conversation_id=conv.id,
            actor=principal.username,
            can_view_phone=principal.has_permission("view_phone"),
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "simulation": ev}


@router.post("/api/chat/{conversation_id}/appointments")
def web_inbox_create_appointment_endpoint(
    request: Request,
    conversation_id: str,
    scheduled_at: str = Form(...),
    location: str = Form(...),
    purpose: str = Form("TEST_MACHINE"),
    sku: str = Form(""),
    note: str = Form(""),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, create_internal_appointment

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        appt = create_internal_appointment(
            db,
            conv=conv,
            principal=principal,
            scheduled_at=scheduled_at,
            location=location,
            purpose=purpose,
            sku=sku.strip() or None,
            note=note,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "appointment": appt}


@router.post("/api/chat/{conversation_id}/appointments/{appointment_id}/status")
def web_inbox_update_appointment_endpoint(
    request: Request,
    conversation_id: str,
    appointment_id: str,
    expected_version: int = Form(...),
    status: str = Form(...),
    expected_account_id: str = Form(""),
    csrf_token: str | None = Form(None),
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.autosale.sales_tools import SalesToolError, update_internal_appointment

    verify_admin_form_csrf(request, csrf_token)
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id, populate_existing=True)
    try:
        appt = update_internal_appointment(
            db,
            conv=conv,
            appointment_id=appointment_id,
            principal=principal,
            expected_version=expected_version,
            status=status,
            expected_account_id=expected_account_id.strip() or None,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "appointment": appt}


# ==================== Phase 16 · Observability & Rollout ====================


async def _read_rollout_body(request: Request) -> tuple[dict[str, Any], bool]:
    ctype = (request.headers.get("content-type") or "").lower()
    wants_json = "application/json" in (request.headers.get("accept") or "").lower() or "application/json" in ctype
    if "application/json" in ctype:
        try:
            raw = await request.json()
            data = dict(raw) if isinstance(raw, dict) else {}
        except Exception:
            data = {}
        return data, True
    form = await request.form()
    return {k: v for k, v in form.items()}, wants_json


@router.get("/api/system/observability")
def system_observability_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.core.observability_rollout import build_observability_snapshot

    return build_observability_snapshot(db)


@router.get("/api/system/connectors/status")
def system_connectors_status_endpoint(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Admin-only read-only connector operational status (P0.5B)."""
    from app.core.connector_status import build_admin_connector_status

    return build_admin_connector_status(db)


@router.get("/api/system/canary-17b-preflight")
def system_canary_17b_preflight_endpoint(
    marker: str = "",
    expected_channels: str = "",
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only read-only preflight and marker receipt audit for Phase 17B."""
    from app.core.observability_rollout import (
        build_canary_17b_preflight,
        verify_canary_17b_marker_receipt,
    )

    preflight = build_canary_17b_preflight(db)
    out: dict[str, Any] = {"ok": True, "preflight": preflight}
    clean_marker = (marker or "").strip()
    if clean_marker:
        channels = [c.strip() for c in (expected_channels or "").split(",") if c.strip()]
        try:
            out["marker_receipt"] = verify_canary_17b_marker_receipt(
                db, clean_marker, expected_channels=channels
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return out


@router.get("/api/system/deposits")
def system_list_deposits_endpoint(
    status: str = "",
    limit: int = 100,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only list of VietQR bank deposit reconciliation records (P1.2)."""
    from app.autosale.sales_tools import SalesToolError, list_deposit_reconciliations

    try:
        items = list_deposit_reconciliations(db, status=status or None, limit=limit)
    except SalesToolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "items": items}


@router.post("/api/system/deposits/{reconciliation_id}/review", response_model=None)
async def system_review_deposit_endpoint(
    request: Request,
    reconciliation_id: str,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    """Master-only accounting review decision (`CONFIRMED` or `REJECTED`) with CSRF check."""
    from app.autosale.sales_tools import SalesToolError, review_deposit_reconciliation

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    decision = str(data.get("decision") or "")
    note = str(data.get("note") or "")
    redirect_to = str(data.get("redirect_to") or "/system")
    try:
        rec = review_deposit_reconciliation(
            db,
            reconciliation_id=reconciliation_id,
            decision=decision,
            actor="owner_admin",
            note=note,
        )
    except SalesToolError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
        return _redirect_with_flash(redirect_to, exc.detail, kind="danger")
    if wants_json:
        return {"ok": True, "reconciliation": rec}
    return _redirect_with_flash(
        redirect_to,
        f"Đã cập nhật đối soát cọc {rec['external_tx_id']} → {rec['status']}.",
        kind="ok" if rec["status"] == "CONFIRMED" else "warn",
    )


@router.get("/api/system/shipments")
def system_list_shipments_endpoint(
    status: str = "",
    cod_status: str = "",
    limit: int = 100,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only list of local shipments & COD reconciliation states (P1.3)."""
    from app.autosale.sales_tools import SalesToolError, list_sales_shipments

    try:
        items = list_sales_shipments(db, status=status or None, cod_status=cod_status or None, limit=limit)
    except SalesToolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "items": items}


@router.post("/api/system/shipments/{shipment_id}/reconcile-cod", response_model=None)
async def system_reconcile_shipment_cod_endpoint(
    request: Request,
    shipment_id: str,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    """Master-only explicit COD reconciliation (`COLLECTED_PENDING_RECONCILE` -> `RECONCILED`)."""
    from app.autosale.sales_tools import SalesToolError, reconcile_shipment_cod

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    note = str(data.get("note") or "")
    redirect_to = str(data.get("redirect_to") or "/system")
    try:
        shipment = reconcile_shipment_cod(
            db,
            shipment_id=shipment_id,
            actor="owner_admin",
            note=note,
        )
    except SalesToolError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
        return _redirect_with_flash(redirect_to, exc.detail, kind="danger")
    if wants_json:
        return {"ok": True, "shipment": shipment}
    return _redirect_with_flash(
        redirect_to,
        f"Đã đối soát COD vận đơn {shipment['tracking_code'] or shipment['id']} ({shipment['cod_amount_vnd']:,}đ).",
        kind="ok",
    )


@router.get("/api/system/comment-rules")
def system_list_comment_rules_endpoint(
    account_id: str = "",
    post_ref: str = "",
    limit: int = 100,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only list of per-post dry-run comment rules (P2.2)."""
    from app.autosale.comment_tools import list_comment_post_rules

    items = list_comment_post_rules(
        db,
        account_id=account_id or None,
        post_ref=post_ref or None,
        limit=limit,
    )
    return {"ok": True, "items": items}


@router.post("/api/system/comment-rules")
async def system_upsert_comment_rule_endpoint(
    request: Request,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only upsert of a per-post comment rule locked strictly to DRY_RUN_DRAFT."""
    from app.autosale.comment_tools import upsert_comment_post_rule
    from app.autosale.sales_tools import SalesToolError

    data, _wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    raw_kw = data.get("keywords", [])
    if isinstance(raw_kw, str):
        keywords = [k.strip() for k in raw_kw.split(",") if k.strip()]
    elif isinstance(raw_kw, list):
        keywords = [str(k).strip() for k in raw_kw if str(k).strip()]
    else:
        keywords = []
    enabled_raw = data.get("enabled", True)
    enabled = enabled_raw if isinstance(enabled_raw, bool) else str(enabled_raw).strip().lower() not in ("0", "false", "no", "off")
    try:
        rule = upsert_comment_post_rule(
            db,
            account_id=str(data.get("account_id") or ""),
            post_ref=str(data.get("post_ref") or ""),
            sku=str(data.get("sku") or ""),
            keywords=keywords,
            reply_template=str(data.get("reply_template") or ""),
            catalog_adapter=catalog_adapter,
            post_title=str(data.get("post_title") or ""),
            post_url=str(data.get("post_url") or ""),
            enabled=enabled,
            actor="owner_admin",
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "rule": rule}


@router.post("/api/system/comment-rules/simulate")
async def system_simulate_comment_rule_endpoint(
    request: Request,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only dry-run simulation of a comment rule event (never auto-sends)."""
    from app.autosale.comment_tools import simulate_comment_rule_event
    from app.autosale.sales_tools import SalesToolError

    data, _wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    try:
        ev, replayed = simulate_comment_rule_event(
            db,
            event_id=str(data.get("event_id") or ""),
            account_id=str(data.get("account_id") or ""),
            post_ref=str(data.get("post_ref") or ""),
            comment_text=str(data.get("comment_text") or ""),
            catalog_adapter=catalog_adapter,
            conversation_id=str(data.get("conversation_id") or "") or None,
            actor="owner_admin",
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "simulation": ev}


@router.get("/api/system/capi/events")
def system_list_capi_events_endpoint(
    account_id: str = "",
    limit: int = 100,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only list of staged test-mode CAPI Purchase events (P2.3)."""
    from app.autosale.ads_capi import list_capi_purchase_events

    items = list_capi_purchase_events(db, account_id=account_id or None, limit=limit)
    return {"ok": True, "items": items}


@router.post("/api/system/capi/test-purchase")
async def system_stage_capi_test_purchase_endpoint(
    request: Request,
    _auth: str = Depends(verify_admin_auth),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Master-only staging of test-mode CAPI Purchase backed by real settled revenue (P2.3)."""
    from app.autosale.ads_capi import stage_capi_test_purchase_event
    from app.autosale.sales_tools import SalesToolError

    data, _wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    raw_approved = data.get("policy_approved", False)
    policy_approved = (
        raw_approved is True
        if isinstance(raw_approved, bool)
        else str(raw_approved).strip().lower() in ("1", "true", "yes", "on")
    )
    try:
        ev, replayed = stage_capi_test_purchase_event(
            db,
            conversation_id=str(data.get("conversation_id") or ""),
            source_type=str(data.get("source_type") or ""),
            source_id=str(data.get("source_id") or ""),
            policy_approved=policy_approved,
            test_event_code=str(data.get("test_event_code") or ""),
            event_id=str(data.get("event_id") or ""),
            actor="owner_admin",
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "idempotent_replay": replayed, "capi_event": ev}


@router.get("/manifest.webmanifest")
def pwa_manifest_endpoint() -> JSONResponse:
    """P3.2: Minimal installable PWA manifest targeting /inbox."""
    return JSONResponse(
        content={
            "name": "CitiLap Auto Inbox",
            "short_name": "CitiLap",
            "start_url": "/inbox",
            "display": "standalone",
            "background_color": "#0f172a",
            "theme_color": "#0f172a",
        },
        media_type="application/manifest+json",
    )


@router.post("/api/inbox/push/subscribe")
async def inbox_push_subscribe_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """P3.2: Explicit opt-in HTTPS Web Push subscription bound to current user/session."""
    from app.autosale.pwa_push import register_push_subscription
    from app.autosale.sales_tools import SalesToolError

    data, _wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    raw_opt_in = data.get("opt_in", False)
    opt_in = (
        raw_opt_in is True
        if isinstance(raw_opt_in, bool)
        else str(raw_opt_in).strip().lower() in ("1", "true", "yes", "on")
    )
    try:
        sub = register_push_subscription(
            db,
            principal=principal,
            endpoint=str(data.get("endpoint") or ""),
            p256dh=str(data.get("p256dh") or ""),
            auth_secret=str(data.get("auth_secret") or ""),
            opt_in=opt_in,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "subscription": sub}


@router.post("/api/inbox/push/revoke")
async def inbox_push_revoke_endpoint(
    request: Request,
    principal: DeskPrincipal = Depends(require_web_inbox_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """P3.2: Revoke active Web Push subscriptions for the current user immediately."""
    from app.autosale.pwa_push import revoke_push_subscriptions

    data, _wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    revoked = revoke_push_subscriptions(
        db,
        user_id=principal.user_id,
        endpoint=str(data.get("endpoint") or "") or None,
        actor=principal.username,
    )
    return {"ok": True, "revoked_count": revoked}


@router.post("/api/system/rollout/stage", response_model=None)
async def system_rollout_stage_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    from app.core.observability_rollout import RolloutGateError, change_rollout_stage

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    target_stage = data.get("target_stage") or data.get("stage") or ""
    reason = str(data.get("reason") or "")
    redirect_to = str(data.get("redirect_to") or "/system")

    try:
        res = change_rollout_stage(db, target_stage, actor="admin_ui", reason=reason)
    except ValueError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_with_flash(redirect_to, str(exc), kind="danger")
    except RolloutGateError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message, "blockers": exc.blockers},
            ) from exc
        blocker_text = "; ".join(b["label"] for b in exc.blockers)
        return _redirect_with_flash(redirect_to, f"{exc.message} ({blocker_text})", kind="danger")

    if wants_json:
        return res
    msg = f"Đã chuyển mốc rollout từ {res['previous_stage']} sang {res['current_stage']} (trần {res['current_cap']} nick)."
    return _redirect_with_flash(redirect_to, msg, kind="ok")


@router.post("/api/system/rollout/soak-log", response_model=None)
async def system_rollout_soak_log_endpoint(
    request: Request,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    from app.core.observability_rollout import RolloutGateError, record_soak_log

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    redirect_to = str(data.get("redirect_to") or "/system")

    def _int_opt(val: Any) -> int | None:
        s = str(val if val is not None else "").strip()
        return int(s) if s else None

    def _float_opt(val: Any) -> float | None:
        s = str(val if val is not None else "").strip()
        return float(s) if s else None

    def _bool_val(val: Any, default: bool = False) -> bool:
        if val is None:
            return default
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    try:
        res = record_soak_log(
            db,
            stage=data.get("stage") or None,
            soak_hours=float(data.get("soak_hours", 0)),
            active_nicks=int(data.get("active_nicks", 0)),
            active_desks=int(data.get("active_desks", 0)),
            expected_msgs=int(data.get("expected_msgs", 0)),
            received_msgs=int(data.get("received_msgs", 0)),
            duplicate_msgs=int(data.get("duplicate_msgs", 0)),
            wrong_source_msgs=int(data.get("wrong_source_msgs", 0)),
            p95_ms=_int_opt(data.get("p95_ms")),
            peak_ram_mb=_float_opt(data.get("peak_ram_mb")),
            notes=str(data.get("notes") or ""),
            verified=_bool_val(data.get("verified"), default=False),
            actor="admin_ui",
        )
    except (TypeError, ValueError) as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_with_flash(redirect_to, f"Dữ liệu nhật ký soak không hợp lệ: {exc}", kind="danger")
    except RolloutGateError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message, "blockers": exc.blockers},
            ) from exc
        return _redirect_with_flash(redirect_to, exc.message, kind="danger")

    if wants_json:
        return res
    sl = res["soak_log"]
    status_label = "ĐẠT cổng 72h" if sl["passes_gate"] else "chưa đủ điều kiện mở mốc"
    return _redirect_with_flash(
        redirect_to,
        f"Đã lưu nhật ký soak cho {sl['stage']} ({sl['soak_hours']}h · {status_label}).",
        kind="ok" if sl["passes_gate"] else "warn",
    )


@router.post("/api/system/rollout/connections/{conn_id}/rollback", response_model=None)
async def system_rollout_connection_rollback_endpoint(
    request: Request,
    conn_id: str,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    from app.core.observability_rollout import rollback_connection

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    reason = str(data.get("reason") or "")
    redirect_to = str(data.get("redirect_to") or "/system")

    try:
        res = rollback_connection(db, conn_id, actor="admin_ui", reason=reason)
    except KeyError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect_with_flash(redirect_to, str(exc), kind="danger")

    if wants_json:
        return res
    return _redirect_with_flash(
        redirect_to,
        f"Đã cô lập & rollback riêng kết nối {conn_id} (lịch sử & tác vụ UNCERTAIN được giữ nguyên).",
        kind="warn",
    )


@router.post("/api/system/rollout/connections/{conn_id}/restore", response_model=None)
async def system_rollout_connection_restore_endpoint(
    request: Request,
    conn_id: str,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> Response | dict[str, Any]:
    from app.core.observability_rollout import RolloutGateError, restore_connection

    data, wants_json = await _read_rollout_body(request)
    verify_admin_form_csrf(request, str(data.get("csrf_token") or "") or None)
    reason = str(data.get("reason") or "")
    redirect_to = str(data.get("redirect_to") or "/system")

    try:
        res = restore_connection(db, conn_id, actor="admin_ui", reason=reason)
    except KeyError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect_with_flash(redirect_to, str(exc), kind="danger")
    except RolloutGateError as exc:
        db.rollback()
        if wants_json:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message, "blockers": exc.blockers},
            ) from exc
        return _redirect_with_flash(redirect_to, exc.message, kind="danger")

    if wants_json:
        return res
    return _redirect_with_flash(
        redirect_to,
        f"Đã mở lại kết nối {conn_id} sau khi xác minh an toàn.",
        kind="ok",
    )
