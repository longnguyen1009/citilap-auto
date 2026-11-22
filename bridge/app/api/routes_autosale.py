"""AUTO Sale v2.0 & AI Autonomous Sales Director Web UI + API Routes (/ai-hub & /api/autosale/*)."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.api.auth import (
    require_admin_read,
    safe_redirect_path,
    verify_admin_form_csrf,
)
from app.api.routes_ui import _authorize_html_or_redirect
from app.api.state import catalog_adapter, seed_initial_demo_data
from app.api.templating import render_html
from app.autosale.ai_director import AISalesDirector, VALID_AUTONOMY_LEVELS
from app.autosale.brand_policy import CITILAP_BRAND, CITILAP_LOGO_PNG_PATH
from app.autosale.copilot import calculate_installment, compare_skus, estimate_tradein
from app.autosale.followups import (
    process_due_followups,
    schedule_followups_for_conversation,
)
from app.autosale.market_radar import compute_market_demand_report
from app.autosale.multi_sale import fan_out_post_to_multiple_sales
from app.autosale.reverse_matching import find_reverse_demand_matches
from app.autosale.semantic_memory import (
    ingest_pancake_conversations_to_kb,
    retrieve_similar_kb_examples,
)
from app.autosale.spec_card import generate_spec_card_png
from app.config import settings
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountSchedule,
    AttributionCode,
    ChannelType,
    Conversation,
    FacebookGroup,
    FollowUpSchedule,
    KBExample,
    utcnow,
)
from app.db import get_db

router = APIRouter()


def _redirect_flash(target: str, msg: str, kind: str = "ok") -> RedirectResponse:
    safe = safe_redirect_path(target, fallback="/ai-hub")
    sep = "&" if "?" in safe else "?"
    return RedirectResponse(url=f"{safe}{sep}msg={quote(msg)}&kind={quote(kind)}", status_code=303)


@router.get("/ai-hub", response_model=None)
def ai_hub_page(
    request: Request,
    tab: str = "director",
    sku: str = "",
    kb_q: str = "",
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    valid_tabs = ("director", "reverse", "radar", "speccard", "copilot", "followup", "memory", "schedules")
    active_tab = tab if tab in valid_tabs else "director"

    sellable_items = catalog_adapter.get_sellable_items(limit=200)
    personal_accounts = (
        db.query(Account)
        .filter(Account.channel_type == ChannelType.PERSONAL.value)
        .order_by(Account.id)
        .all()
    )
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    decisions = db.query(AIAgentDecision).order_by(AIAgentDecision.created_at.desc()).limit(40).all()
    reverse_matches = find_reverse_demand_matches(
        db, catalog_adapter=catalog_adapter, sku_filter=sku or None, min_score=50, limit=25
    )
    market_radar = compute_market_demand_report(db, catalog_adapter=catalog_adapter, days=30)
    followups = db.query(FollowUpSchedule).order_by(FollowUpSchedule.due_at.asc()).limit(50).all()
    open_conversations = (
        db.query(Conversation)
        .filter((Conversation.lead_outcome.is_(None)) | (~Conversation.lead_outcome.in_(["WON", "LOST"])))
        .order_by(Conversation.created_at.desc())
        .limit(40)
        .all()
    )
    conv_map = {c.id: c for c in db.query(Conversation).all()}
    kb_examples = db.query(KBExample).order_by(KBExample.created_at.desc()).limit(40).all()
    kb_search_hits = (
        retrieve_similar_kb_examples(db, query_text=kb_q.strip(), top_k=5) if kb_q.strip() else []
    )
    schedules_map = {s.account_id: s for s in db.query(AccountSchedule).all()}
    attribution_codes = db.query(AttributionCode).order_by(AttributionCode.created_at.desc()).all()

    return render_html(
        request,
        "ai_hub.html",
        {
            "active_tab": active_tab,
            "autonomy_level": settings.ai_autonomy_level,
            "sellable_items": sellable_items,
            "personal_accounts": personal_accounts,
            "groups": groups,
            "decisions": decisions,
            "proposed_decisions_count": sum(1 for d in decisions if d.status == "PROPOSED"),
            "reverse_matches": reverse_matches,
            "sku_filter": sku,
            "market_radar": market_radar,
            "followups": followups,
            "open_conversations": open_conversations,
            "conv_map": conv_map,
            "kb_examples": kb_examples,
            "kb_query": kb_q.strip(),
            "kb_search_hits": kb_search_hits,
            "schedules_map": schedules_map,
            "attribution_codes": attribution_codes,
        },
        db=db,
        active_nav="ai_hub",
    )


# ==================== AI Autonomous Sales Director ====================


@router.post("/api/ai-director/run")
def run_ai_director_endpoint(
    request: Request,
    goal: str = Form("Phân tích kho máy, tìm khách cũ khớp kho để hỏi thăm, cập nhật lịch follow-up và báo cáo chủ shop"),
    autonomy_level: str = Form("SEMI_AUTO"),
    redirect_to: str = Form("/ai-hub?tab=director"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    clean_level = autonomy_level.strip().upper()
    if clean_level in VALID_AUTONOMY_LEVELS:
        settings.ai_autonomy_level = clean_level

    director = AISalesDirector(catalog_adapter=catalog_adapter)
    res = director.run_autonomous_cycle(db, goal=goal.strip(), autonomy_level=clean_level)
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    return _redirect_flash(
        redirect_to,
        f"AI Giám đốc Kinh doanh đã hoàn tất chu kỳ {res['cycle_id']} ({res['decisions_count']} quyết định ở chế độ {res['autonomy_level']}).",
        kind="ok",
    )


@router.post("/api/ai-director/decisions/{decision_id}/approve")
def approve_ai_decision_endpoint(
    request: Request,
    decision_id: str,
    redirect_to: str = Form("/ai-hub?tab=director"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    director = AISalesDirector(catalog_adapter=catalog_adapter)
    try:
        res = director.approve_and_execute_decision(db, decision_id=decision_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    return _redirect_flash(redirect_to, f"Đã duyệt và thực thi quyết định AI {decision_id}.", kind="ok")


@router.post("/api/ai-director/decisions/{decision_id}/reject")
def reject_ai_decision_endpoint(
    request: Request,
    decision_id: str,
    redirect_to: str = Form("/ai-hub?tab=director"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    director = AISalesDirector(catalog_adapter=catalog_adapter)
    try:
        res = director.reject_decision(db, decision_id=decision_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    return _redirect_flash(redirect_to, f"Đã từ chối đề xuất AI {decision_id}.", kind="info")


# ==================== Feature #1: Reverse Demand Matching ====================


@router.post("/api/autosale/reverse-match/outreach")
def reverse_match_outreach_endpoint(
    request: Request,
    sku: str = Form(...),
    customer_name: str = Form(...),
    source_id: str = Form(...),
    account_id: str = Form("acc_sale_1"),
    message_text: str = Form(...),
    redirect_to: str = Form("/ai-hub?tab=reverse"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    director = AISalesDirector(catalog_adapter=catalog_adapter)
    res = director.execute_tool(
        db,
        tool_name="draft_proactive_outreach",
        arguments={
            "sku": sku,
            "customer_name": customer_name,
            "source_id": source_id,
            "account_id": account_id,
            "message_text": message_text,
        },
        autonomy_level=settings.ai_autonomy_level,
    )
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    if not res.get("ok"):
        return _redirect_flash(redirect_to, f"Không tạo được nháp hỏi thăm: {res.get('error')}", kind="danger")
    return _redirect_flash(
        redirect_to,
        f"Đã tạo hồ sơ hỏi thăm chủ động cho '{customer_name}' (SKU {sku}) trong Hộp chat!",
        kind="ok",
    )


# ==================== Feature #2: Auto Spec-Card PNG ====================


@router.get("/api/autosale/spec-card/{sku}")
def get_spec_card_png_endpoint(
    sku: str,
    persona_id: str = "sale_1",
    promo_code: str = "",
    download: int = 0,
    _auth: str = Depends(require_admin_read),
) -> FileResponse:
    snap = catalog_adapter.get_snapshot()
    item = snap.items_by_sku.get(sku.strip())
    if item is None:
        raise HTTPException(status_code=404, detail=f"SKU '{sku}' not found in catalog")
    png_path = generate_spec_card_png(
        item,
        persona_id=persona_id.strip() or "sale_1",
        promo_code=promo_code.strip() or None,
    )
    headers = (
        {"Content-Disposition": f'attachment; filename="{png_path.name}"'}
        if download
        else {"Cache-Control": "no-store"}
    )
    return FileResponse(path=str(png_path), media_type="image/png", headers=headers)


# ==================== Feature #3: Follow-up Cadence ====================


@router.post("/api/autosale/followups/schedule")
def schedule_followup_endpoint(
    request: Request,
    conversation_id: str = Form(...),
    step1_hours: int = Form(24),
    step2_hours: int = Form(72),
    redirect_to: str = Form("/ai-hub?tab=followup"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        created = schedule_followups_for_conversation(
            db,
            conversation_id=conversation_id,
            step1_hours=max(1, int(step1_hours)),
            step2_hours=max(2, int(step2_hours)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "created_count": len(created), "ids": [c.id for c in created]}
    return _redirect_flash(
        redirect_to,
        f"Đã lên lịch {len(created)} mốc Follow-up cho hội thoại {conversation_id}.",
        kind="ok",
    )


@router.post("/api/autosale/followups/run-due")
def run_due_followups_endpoint(
    request: Request,
    autonomous_send: bool = Form(False),
    redirect_to: str = Form("/ai-hub?tab=followup"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    res = process_due_followups(
        db,
        catalog_adapter=catalog_adapter,
        autonomous_send=bool(autonomous_send),
    )
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    return _redirect_flash(
        redirect_to,
        f"Đã xử lý {res['processed_count']} lịch Follow-up đến hạn.",
        kind="ok" if res["processed_count"] else "info",
    )


@router.post("/api/autosale/followups/{followup_id}/cancel")
def cancel_single_followup_endpoint(
    request: Request,
    followup_id: str,
    redirect_to: str = Form("/ai-hub?tab=followup"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    row = db.get(FollowUpSchedule, followup_id)
    if row is None:
        raise HTTPException(status_code=404, detail="FollowUpSchedule not found")
    row.status = "CANCELLED_MANUAL"
    row.cancel_reason = "OWNER_CANCELLED"
    row.updated_at = utcnow()
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "id": row.id, "status": row.status}
    return _redirect_flash(redirect_to, f"Đã hủy lịch Follow-up {row.id}.", kind="ok")


# ==================== Feature #4 & #8: Market Radar & Attribution Codes ====================


@router.get("/api/autosale/market-radar")
def get_market_radar_json(
    days: int = 30,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"ok": True, **compute_market_demand_report(db, catalog_adapter=catalog_adapter, days=days)}


@router.post("/api/autosale/attribution/add")
def add_attribution_code_endpoint(
    request: Request,
    code: str = Form(...),
    group_id: str = Form(""),
    account_id: str = Form(""),
    perk_text: str = Form("tặng kèm chuột không dây + túi chống sốc"),
    redirect_to: str = Form("/ai-hub?tab=radar"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    clean_code = code.strip().upper()[:32]
    if not clean_code:
        return _redirect_flash(redirect_to, "Mã ưu đãi không được để trống.", kind="danger")
    existing = db.get(AttributionCode, clean_code)
    gid = group_id.strip() or None
    aid = account_id.strip() or None
    if existing is not None:
        existing.group_id = gid
        existing.account_id = aid
        existing.perk_text = perk_text.strip()[:250] or existing.perk_text
        existing.is_active = True
    else:
        db.add(
            AttributionCode(
                code=clean_code,
                group_id=gid,
                account_id=aid,
                perk_text=perk_text.strip()[:250] or "tặng kèm chuột không dây + túi chống sốc",
                created_at=utcnow(),
            )
        )
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "code": clean_code}
    return _redirect_flash(redirect_to, f"Đã lưu mã nguồn ưu đãi [{clean_code}].", kind="ok")


@router.post("/api/autosale/attribution/{code}/delete")
def delete_attribution_code_endpoint(
    request: Request,
    code: str,
    redirect_to: str = Form("/ai-hub?tab=radar"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    row = db.get(AttributionCode, code.strip().upper())
    if row is None:
        raise HTTPException(status_code=404, detail="AttributionCode not found")
    db.delete(row)
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_code": code}
    return _redirect_flash(redirect_to, f"Đã xóa mã ưu đãi [{code}].", kind="ok")


# ==================== Feature #5: Sale Copilot (/compare, /installment, /tradein) ====================


@router.post("/api/autosale/copilot/compare")
def copilot_compare_endpoint(
    request: Request,
    sku_a: str = Form(...),
    sku_b: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    verify_admin_form_csrf(request, csrf_token)
    return compare_skus(catalog_adapter, sku_a=sku_a, sku_b=sku_b)


@router.post("/api/autosale/copilot/installment")
def copilot_installment_endpoint(
    request: Request,
    sku: str = Form(...),
    down_payment_pct: int = Form(20),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    verify_admin_form_csrf(request, csrf_token)
    return calculate_installment(catalog_adapter, sku=sku, down_payment_pct=down_payment_pct)


@router.post("/api/autosale/copilot/tradein")
def copilot_tradein_endpoint(
    request: Request,
    model_name: str = Form(...),
    cpu_tier: str = Form("i5_gen10"),
    ram_gb: int = Form(8),
    ssd_gb: int = Form(256),
    condition: str = Form("GOOD"),
    target_sku: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    verify_admin_form_csrf(request, csrf_token)
    return estimate_tradein(
        model_name=model_name,
        cpu_tier=cpu_tier,
        ram_gb=ram_gb,
        ssd_gb=ssd_gb,
        condition=condition,
        target_sku=target_sku.strip() or None,
        catalog_adapter=catalog_adapter,
    )


# ==================== Feature #6: Semantic Memory (Pancake KB) ====================


@router.post("/api/autosale/kb/ingest")
def ingest_kb_endpoint(
    request: Request,
    pancake_json: str = Form(...),
    persona_id: str = Form("ALL"),
    redirect_to: str = Form("/ai-hub?tab=memory"),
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
        if "application/json" in (request.headers.get("Accept") or ""):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(redirect_to, f"JSON Pancake không hợp lệ: {exc}", kind="danger")

    res = ingest_pancake_conversations_to_kb(db, conversations=convs, persona_id=persona_id)
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    return _redirect_flash(
        redirect_to,
        f"Đã nạp {res['kb_examples_added']} cặp hỏi-đáp đã ẩn danh PII vào Bộ nhớ Semantic KB!",
        kind="ok",
    )


@router.get("/api/autosale/kb/search")
def search_kb_endpoint(
    q: str,
    category: str = "",
    top_k: int = 3,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    hits = retrieve_similar_kb_examples(
        db,
        query_text=q,
        category=category or None,
        top_k=max(1, min(10, int(top_k))),
    )
    return {"ok": True, "query": q, "hits": hits}


@router.post("/api/autosale/kb/{kb_id}/delete")
def delete_kb_example_endpoint(
    request: Request,
    kb_id: str,
    redirect_to: str = Form("/ai-hub?tab=memory"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    row = db.get(KBExample, kb_id)
    if row is None:
        raise HTTPException(status_code=404, detail="KBExample not found")
    db.delete(row)
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "deleted_id": kb_id}
    return _redirect_flash(redirect_to, f"Đã xóa mẫu tri thức {kb_id}.", kind="ok")


# ==================== Feature #7: Active Working Hours Schedule ====================


@router.post("/api/autosale/schedules/save")
def save_account_schedule_endpoint(
    request: Request,
    account_id: str = Form(...),
    enabled: bool = Form(False),
    work_start_hour: int = Form(8),
    work_end_hour: int = Form(22),
    break_start_hour: int = Form(12),
    break_end_hour: int = Form(13),
    golden_hours_csv: str = Form("11,12,20,21,22"),
    redirect_to: str = Form("/ai-hub?tab=schedules"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    acc = db.get(Account, account_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="Account not found")
    sched = db.get(AccountSchedule, acc.id)
    if sched is None:
        sched = AccountSchedule(account_id=acc.id)
        db.add(sched)
    sched.enabled = bool(enabled)
    sched.work_start_hour = max(0, min(23, int(work_start_hour)))
    sched.work_end_hour = max(0, min(23, int(work_end_hour)))
    sched.break_start_hour = max(0, min(23, int(break_start_hour)))
    sched.break_end_hour = max(0, min(23, int(break_end_hour)))
    sched.golden_hours_csv = golden_hours_csv.strip()[:64]
    sched.updated_at = utcnow()
    db.commit()
    if "application/json" in (request.headers.get("Accept") or ""):
        return {"ok": True, "account_id": acc.id, "enabled": sched.enabled}
    return _redirect_flash(
        redirect_to,
        f"Đã lưu lịch làm việc cho {acc.name or acc.id} ({sched.work_start_hour:02d}h–{sched.work_end_hour:02d}h).",
        kind="ok",
    )


# ==================== Brand Policy & Multi-Sale Concurrent Post Fan-Out ====================


@router.get("/api/autosale/brand-policy")
def get_brand_policy_endpoint(
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    return {
        "ok": True,
        "logo_exists": CITILAP_LOGO_PNG_PATH.exists(),
        "brand": CITILAP_BRAND,
        "multi_sale_comment_mode": settings.multi_sale_comment_mode,
        "multi_sale_max_sales_per_post": settings.multi_sale_max_sales_per_post,
        "multi_sale_stagger_seconds": settings.multi_sale_stagger_seconds,
    }


@router.post("/api/autosale/posts/{post_id}/fan-out-multi-sale")
def fan_out_post_multi_sale_endpoint(
    request: Request,
    post_id: str,
    max_sales: int = Form(0),
    promo_code: str = Form(""),
    redirect_to: str = Form("/leads"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        res = fan_out_post_to_multiple_sales(
            db,
            post_id=post_id,
            catalog_adapter=catalog_adapter,
            max_sales=max_sales if max_sales > 0 else None,
            promo_code=promo_code.strip() or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if "application/json" in (request.headers.get("Accept") or ""):
        return res
    if not res.get("ok"):
        return _redirect_flash(redirect_to, f"Chưa thể phân phối Đa Sale: {res.get('error')}", kind="warn")
    return _redirect_flash(
        redirect_to,
        f"Đã tạo {res['tasks_created_count']} bình luận Đa Sale (câu văn + ảnh Spec-Card riêng từng nick) vào hàng đợi!",
        kind="ok",
    )
