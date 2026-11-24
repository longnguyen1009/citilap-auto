"""Operational, Browser Login Control, Group Management, Publish & KPI API Routes."""
from __future__ import annotations

import csv
import io
import json
import re
import uuid
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import process_pancake_chat_export_for_kb
from app.api.auth import (
    require_admin_json_mutation,
    require_admin_read,
    safe_redirect_path,
    verify_admin_form_csrf,
)
from app.api.state import catalog_adapter
from app.config import settings
from app.content.guardrail import validate_manual_comment_edit
from app.core.engine import (
    commit_takeover,
    is_stop_all_enabled,
    mark_account_checkpoint,
    normalize_stable_author_id,
    post_restore_quarantine,
    record_group_negative_feedback,
    set_account_stop_flag,
    set_stop_all,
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
    MessengerMode,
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
from app.core.sync import handle_chatwoot_message_webhook, observe_personal_messenger_event
from app.core.worker import worker_manager
from app.db import SessionLocal, get_db
from app.supervisor import supervisor
from app.transport import FacebookGroupPipeline, MetaPagesPublisher
from app.transport.chatwoot import ChatwootClient
from app.transport.playwright_facebook import GroupPlaywrightDriver

router = APIRouter()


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
    snap = catalog_adapter.get_snapshot()
    return {
        "status": "ok",
        "stop_all": is_stop_all_enabled(db),
        "catalog_version": snap.snapshot_version,
        "catalog_stale": catalog_adapter.is_stale(),
        "sellable_skus_count": len(catalog_adapter.get_sellable_items(limit=100)),
        "policy_version": catalog_adapter.policy_version,
    }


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
    redirect_to: str = Form("/"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    set_stop_all(db, enabled=enabled, actor="admin_ui")
    msg = (
        "Đã bật chế độ Tạm dừng toàn hệ thống."
        if enabled
        else "Đã tắt chế độ Tạm dừng — hệ thống được phép chạy theo cấu hình từng tài khoản."
    )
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
    return _redirect_with_flash(redirect_to, f"Đã cập nhật chế độ hoạt động cho {acc.name or acc.id}.", kind="ok")


@router.post("/api/accounts/{account_id}/settings")
def update_account_settings_endpoint(
    request: Request,
    account_id: str,
    name: str = Form(...),
    persona_id: str = Form("sale_1"),
    chatwoot_inbox_id: str = Form(""),
    max_comments_per_hour: int = Form(3),
    max_comments_per_day: int = Form(8),
    max_posts_per_day: int = Form(2),
    min_action_gap_seconds: int = Form(180),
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
    acc.max_comments_per_hour = max(1, min(10, int(max_comments_per_hour)))
    acc.max_comments_per_day = max(1, min(30, int(max_comments_per_day)))
    acc.max_posts_per_day = max(0, min(10, int(max_posts_per_day)))
    acc.min_action_gap_seconds = max(30, min(3600, int(min_action_gap_seconds)))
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
    max_comments_per_hour: int = Form(3),
    max_comments_per_day: int = Form(8),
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
        max_comments_per_hour=max(1, min(10, int(max_comments_per_hour))),
        max_comments_per_day=max(1, min(30, int(max_comments_per_day))),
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


@router.post("/api/catalog/refresh")
def refresh_catalog_endpoint(
    request: Request,
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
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
    task.status = resolution
    task.completed_at = utcnow()
    db.commit()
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
        TaskStatus.UNCERTAIN.value,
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
        task = existing_task
        task.payload_json = payload_str

    post.status = DiscoveredPostStatus.NEW.value
    db.commit()

    dispatch_summary: dict[str, Any] | None = None
    if dispatch_now and not is_stop_all_enabled(db):
        dispatch_summary = worker_manager.run_single_cycle()
        db.refresh(task)
        db.refresh(post)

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
    dispatch_now: bool = Form(False),
    redirect_to: str = Form("/publish"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    skus = [s.strip() for s in skus_csv.split(",") if s.strip()]
    if not skus:
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail="At least 1 SKU is required")
        return _redirect_with_flash(redirect_to, "Hãy tìm và chọn ít nhất 1 mẫu máy còn hàng trước khi tạo bài.", kind="warn")

    publisher = MetaPagesPublisher()
    try:
        plan, task = publisher.create_publish_plan(
            db,
            account_id=account_id,
            target_type=target_type,
            target_id=target_id,
            skus=skus,
            catalog_adapter=catalog_adapter,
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


@router.post("/api/chat/{conversation_id}/set-handoff")
def set_conversation_handoff_state_endpoint(
    request: Request,
    conversation_id: str,
    handoff_state: str = Form(...),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if handoff_state == HandoffState.HUMAN_ACTIVE.value:
        commit_takeover(db, conversation_id=conv.id, actor="chat_ui_operator")
    elif handoff_state in (
        HandoffState.AI_DRAFT.value,
        HandoffState.AI_AUTO.value,
        HandoffState.WAITING_HUMAN.value,
    ):
        conv.handoff_state = handoff_state
        conv.handoff_version = (conv.handoff_version or 0) + 1
        db.commit()
    return _redirect_with_flash(redirect_to, f"Đã chuyển quyền hội thoại sang {handoff_state}.", kind="ok")


@router.post("/api/chat/{conversation_id}/outcome-form")
def set_conversation_outcome_form_endpoint(
    request: Request,
    conversation_id: str,
    outcome: str = Form(...),
    order_code: str | None = Form(None),
    redirect_to: str = Form("/inbox"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    tag_conversation_sales_outcome(
        db,
        conversation_id=conversation_id,
        outcome=outcome,
        order_code=order_code,
    )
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


@router.post("/api/chat/{conversation_id}/human-reply")
def send_human_reply_from_chat_ui_endpoint(
    request: Request,
    conversation_id: str,
    reply_text: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    inbox_type = (
        "PERSONAL_API_CHANNEL"
        if conv.channel_type == ChannelType.PERSONAL.value
        else "FANPAGE_NATIVE"
    )
    handle_chatwoot_message_webhook(
        db,
        inbox_type=inbox_type,
        account_id=conv.account_id,
        external_thread_id=conv.external_thread_id,
        external_msg_id=f"m_hum_ui_{uuid.uuid4().hex[:8]}",
        message_type="outgoing",
        private=False,
        source_id=f"cw:human_ui:{uuid.uuid4().hex[:8]}",
        content_text=reply_text,
        chatwoot_conversation_id=conv.chatwoot_conversation_id,
        customer_name=conv.customer_name,
    )
    return RedirectResponse(url="/inbox", status_code=303)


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


@router.post("/api/system/worker/toggle")
def toggle_background_worker_endpoint(
    request: Request,
    action: str = Form(...),  # start | stop | tick
    interval_seconds: float = Form(30.0),
    max_post_age_hours: float = Form(1.5),
    redirect_to: str = Form("/system"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    act = action.strip().lower()
    effective_age = max_post_age_hours if max_post_age_hours > 0 else None
    if act == "start":
        ok, detail = worker_manager.start(
            interval_seconds=interval_seconds,
            max_post_age_hours=effective_age,
        )
        age_txt = f"bài trong {max_post_age_hours:g}h gần đây" if effective_age else "tất cả bài mới"
        msg = f"Đã bật Quét nền Real-Time mỗi {int(max(3, interval_seconds))} giây ({age_txt})."
    elif act == "stop":
        ok, detail = worker_manager.stop()
        msg = "Đã dừng Quét nền Real-Time." if ok else "Worker hiện đang tắt."
    elif act == "tick":
        res = worker_manager.run_single_cycle(max_post_age_hours=effective_age)
        ok, detail = bool(res.get("ok")), str(res.get("action") or "CYCLE_COMPLETED")
        msg = f"Đã chạy xong 1 lượt quét/xử lý ({detail}, đã xử lý {res.get('processed', 0)} việc)."
    else:
        raise HTTPException(status_code=400, detail=f"Invalid worker action: {action}")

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
    default_max_comments_per_hour: int = Form(3),
    default_max_comments_per_day: int = Form(8),
    default_max_posts_per_day: int = Form(2),
    default_min_action_gap_seconds: int = Form(180),
    author_cooldown_days: int = Form(3),
    multi_sale_comment_mode: bool = Form(False),
    multi_sale_max_sales_per_post: int = Form(3),
    multi_sale_stagger_seconds: int = Form(90),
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
        if ai_provider_mode.strip() in ("direct_9router", "dify_workflow", "heuristic_fallback")
        else settings.ai_provider_mode
    )
    clean_cw_auth_mode = (
        chatwoot_webhook_auth_mode.strip()
        if chatwoot_webhook_auth_mode.strip() in ("hmac", "v3_14_shared_token")
        else settings.chatwoot_webhook_auth_mode
    )

    env_updates: dict[str, str] = {
        "CATALOG_SOURCE_MODE": clean_cat_mode,
        "GOOGLE_SHEETS_SPREADSHEET_ID": google_sheets_spreadsheet_id.strip(),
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
        "DEFAULT_MAX_COMMENTS_PER_HOUR": str(max(1, min(15, int(default_max_comments_per_hour)))),
        "DEFAULT_MAX_COMMENTS_PER_DAY": str(max(1, min(50, int(default_max_comments_per_day)))),
        "DEFAULT_MAX_POSTS_PER_DAY": str(max(0, min(20, int(default_max_posts_per_day)))),
        "DEFAULT_MIN_ACTION_GAP_SECONDS": str(max(30, min(3600, int(default_min_action_gap_seconds)))),
        "AUTHOR_COOLDOWN_DAYS": str(max(1, min(30, int(author_cooldown_days)))),
        "MULTI_SALE_COMMENT_MODE": "true" if multi_sale_comment_mode else "false",
        "MULTI_SALE_MAX_SALES_PER_POST": str(max(1, min(10, int(multi_sale_max_sales_per_post)))),
        "MULTI_SALE_STAGGER_SECONDS": str(max(15, min(600, int(multi_sale_stagger_seconds)))),
    }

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
    post.assigned_account_id = acc.id
    for t in (
        db.query(Task)
        .filter(Task.discovered_post_id == post.id, Task.status == TaskStatus.PENDING.value)
        .all()
    ):
        t.account_id = acc.id
    db.commit()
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
    for pid in ids:
        post = db.get(DiscoveredPost, pid)
        if not post:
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
            elif existing_task.status != TaskStatus.SUCCEEDED.value:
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
            post.status = DiscoveredPostStatus.NEW.value
            affected += 1

    db.commit()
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
    return _redirect_with_flash(redirect_to, f"Đã đặt lại hạn mức hôm nay cho {acc.name or acc.id}.", kind="ok")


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


@router.get("/api/chat/{conversation_id}/messages")
def get_conversation_messages_endpoint(
    conversation_id: str,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at.asc())
        .limit(100)
        .all()
    )
    return {
        "ok": True,
        "conversation": {
            "id": conv.id,
            "customer_name": conv.customer_name or conv.external_thread_id,
            "channel_type": conv.channel_type,
            "account_id": conv.account_id,
            "handoff_state": conv.handoff_state,
            "source_tag": conv.source_tag,
            "lead_outcome": conv.lead_outcome,
            "order_code": conv.order_code,
        },
        "messages": [
            {
                "id": m.id,
                "sender_origin": m.sender_origin,
                "content_text": m.content_text,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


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
    if task.status not in (TaskStatus.PENDING.value, TaskStatus.LEASED.value):
        err = f"Chỉ có thể hủy tác vụ đang PENDING/LEASED (hiện tại: {task.status})."
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=409, detail=err)
        return _redirect_with_flash(redirect_to, err, kind="warn")
    task.status = TaskStatus.CANCELLED_STALE.value
    task.completed_at = utcnow()
    task.error_message = "CANCELLED_BY_ADMIN_UI"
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
