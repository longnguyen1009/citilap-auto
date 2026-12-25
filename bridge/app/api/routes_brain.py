"""Second Brain Web UI & API Routes (/brain & /api/brain/*) — adapted from Javis OS (MIT)."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import func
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
from app.brain import (
    ask_brain_with_reasoning,
    build_compact_wiki_map,
    create_brain,
    delete_brain,
    delete_vault_file,
    get_brain_root,
    get_brain_stats,
    get_learn_config,
    get_reasoning_state,
    graph_with_etag,
    ingest_document,
    list_brains,
    list_learn_commits,
    list_reasoning_episodes,
    list_skills,
    list_vault_files,
    mine_golden_sales_exemplars,
    query_wiki_sections,
    read_learn_logs,
    read_vault_file,
    refresh_all_recent_customer_profiles,
    refresh_customer_profile,
    revert_last_learn,
    run_chat_reasoning_cycle,
    run_curator,
    run_learning_cycle,
    save_learn_config,
    save_manual_customer_profile,
    save_skill,
    search_brain,
    toggle_skill,
    write_vault_file,
)
from app.core.models import Account, Conversation, CustomerProfile
from app.db import get_db

router = APIRouter()


def _redirect_flash(target: str, msg: str, kind: str = "ok") -> RedirectResponse:
    safe = safe_redirect_path(target, fallback="/brain")
    sep = "&" if "?" in safe else "?"
    return RedirectResponse(url=f"{safe}{sep}msg={quote(msg)}&kind={quote(kind)}", status_code=303)


def _wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("Accept") or "").lower()


# ==================== HTML Page: /brain ====================


@router.get("/brain", response_model=None)
def second_brain_page(
    request: Request,
    tab: str = "graph",
    brain: str = "",
    q: str = "",
    file: str = "",
    folder: str = "",
    db: Session = Depends(get_db),
) -> Response:
    redir = _authorize_html_or_redirect(request, db=db)
    if redir is not None:
        return redir

    if db.query(Account).count() == 0:
        seed_initial_demo_data(db)

    from app.autosale.inbox_control import panel
    from app.autosale.sales_coach import dashboard

    valid_tabs = ("graph", "files", "learn", "reason", "skills", "profiles", "sales")
    active_tab = tab if tab in valid_tabs else "graph"

    brains = list_brains()
    brain_root = get_brain_root(brain or None, auto_init=True)
    active_brain = brain_root.name

    stats = get_brain_stats(brain_root)
    learn_cfg = get_learn_config(brain_root)
    learn_commits = list_learn_commits(brain_root, limit=12)
    learn_logs = read_learn_logs(brain_root, limit=12)
    vault_files = list_vault_files(brain_root, folder=folder or None)
    skills = list_skills(brain_root)
    search_hits = search_brain(brain_root, q.strip(), limit=15) if q.strip() else []

    selected_file: dict[str, Any] | None = None
    if file.strip():
        try:
            selected_file = read_vault_file(brain_root, file.strip())
        except Exception:
            selected_file = None
    elif active_tab == "files" and vault_files:
        try:
            selected_file = read_vault_file(brain_root, "memory/MEMORY.md")
        except Exception:
            try:
                selected_file = read_vault_file(brain_root, vault_files[0]["rel_path"])
            except Exception:
                selected_file = None

    conversations = db.query(Conversation).order_by(Conversation.created_at.desc()).limit(30).all()
    profiles_total_count = int(db.query(func.count(CustomerProfile.conversation_id)).scalar() or 0)
    conv_ids = [c.id for c in conversations]
    profiles_map = (
        {
            p.conversation_id: p
            for p in db.query(CustomerProfile).filter(CustomerProfile.conversation_id.in_(conv_ids)).all()
        }
        if conv_ids
        else {}
    )
    reasoning_state = get_reasoning_state(brain_root)
    reasoning_episodes = list_reasoning_episodes(db, brain_name=active_brain, limit=15)

    return render_html(
        request,
        "brain.html",
        {
            "active_tab": active_tab,
            "controls": panel(db) if active_tab == "sales" else {},
            "sales": dashboard(db) if active_tab == "sales" else {},
            "active_brain": active_brain,
            "brains": brains,
            "stats": stats,
            "learn_cfg": learn_cfg,
            "learn_commits": learn_commits,
            "learn_logs": learn_logs,
            "vault_files": vault_files,
            "selected_folder": folder.strip(),
            "selected_file": selected_file,
            "skills": skills,
            "search_query": q.strip(),
            "search_hits": search_hits,
            "conversations": conversations,
            "profiles_map": profiles_map,
            "profiles_total_count": profiles_total_count,
            "reasoning_state": reasoning_state,
            "reasoning_episodes": reasoning_episodes,
        },
        db=db,
        active_nav="brain",
    )


# ==================== Knowledge Graph & Search JSON APIs ====================


@router.get("/api/brain/graph")
def brain_graph_api(
    request: Request,
    brain: str = Query("", description="Brain name"),
    orphans: int = Query(1, description="1 = include orphan notes"),
    _auth: str = Depends(require_admin_read),
) -> Response:
    brain_root = get_brain_root(brain or None, auto_init=True)
    etag, data = graph_with_etag([str(brain_root)], include_orphans=bool(orphans))
    tag = f'"g-{etag}"'
    headers = {"ETag": tag, "Cache-Control": "no-cache"}
    if tag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/api/brain/search")
def brain_search_api(
    q: str = Query(""),
    brain: str = Query(""),
    limit: int = Query(10, ge=1, le=30),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    brain_root = get_brain_root(brain or None, auto_init=True)
    hits = search_brain(brain_root, q.strip(), limit=limit)
    return {"ok": True, "brain": brain_root.name, "query": q.strip(), "hits": hits}


@router.get("/api/brain/file")
def brain_read_file_api(
    path: str = Query(...),
    brain: str = Query(""),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    brain_root = get_brain_root(brain or None, auto_init=True)
    try:
        return read_vault_file(brain_root, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/brain/file/json")
async def brain_write_file_json_api(
    request: Request,
    _auth: str = Depends(require_admin_json_mutation),
) -> dict[str, Any]:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_JSON_BODY")
    brain_name = str(payload.get("brain") or "").strip()
    rel_path = str(payload.get("path") or "").strip()
    content = str(payload.get("content") or "")
    if not rel_path:
        raise HTTPException(status_code=400, detail="MISSING_PATH")
    brain_root = get_brain_root(brain_name or None, auto_init=True)
    try:
        return write_vault_file(brain_root, rel_path, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ==================== Multi-Brain Management ====================


@router.get("/api/brain/sales/card/{conversation_id}")
def sales_card_endpoint(
    conversation_id: str,
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.api.state import catalog_adapter
    from app.autosale.sales_coach import coach_card

    return {"card": coach_card(db, conversation_id, catalog_adapter)}


@router.post("/api/brain/sales/memory/{conversation_id}")
def change_sales_memory(
    request: Request, conversation_id: str, version: int = Form(...), action: str = Form(...),
    correction: str = Form(""), source: str = Form(""), confirmed: bool = Form(False),
    csrf_token: str | None = Form(None), _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.advisor_memory import replace

    verify_admin_form_csrf(request, csrf_token)
    try:
        replace(db, conversation_id, version, action, correction, source, confirmed)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/brain/sales/stock")
def stock_alerts(_auth: str = Depends(require_admin_read), db: Session = Depends(get_db)):
    from app.api.state import catalog_adapter
    from app.autosale.stock_watch import alerts

    return alerts(db, catalog_adapter)


@router.post("/api/brain/sales/stock/{conversation_id}")
def stock_action(
    request: Request, conversation_id: str, version: int = Form(...), action: str = Form(...),
    signature: str = Form(""), csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read), db: Session = Depends(get_db),
):
    from app.api.state import catalog_adapter
    from app.autosale.stock_watch import update_watch

    verify_admin_form_csrf(request, csrf_token)
    try:
        update_watch(db, catalog_adapter, conversation_id, version, action, signature)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/api/brain/sales/control")
def sales_control(
    request: Request,
    account_id: str = Form(...),
    mode: str = Form(...),
    expected: str = Form(...),
    profile: str | None = Form(None),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.inbox_control import configure

    verify_admin_form_csrf(request, csrf_token)
    target = "/brain?tab=sales"
    actor = f"admin:{_auth}" if _auth else "admin"
    try:
        changed = configure(db, account_id, mode, expected, profile=profile, actor=actor)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect_flash(target, str(exc), kind="danger")
    return _redirect_flash(target, "Đã cập nhật chính sách AI." if changed else "Chính sách AI không đổi.")


@router.post("/api/brain/sales/connector-control")
def sales_connector_control(
    request: Request,
    connection_id: str = Form(...),
    mode: str = Form("inherit"),
    profile: str = Form("inherit"),
    expected: str = Form("default"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.inbox_control import configure_connector_policy

    verify_admin_form_csrf(request, csrf_token)
    target = "/brain?tab=sales"
    actor = f"admin:{_auth}" if _auth else "admin"
    try:
        out = configure_connector_policy(
            db,
            connection_id,
            mode=mode,
            profile=profile,
            expected=expected,
            actor=actor,
        )
        db.commit()
    except (ValueError, LookupError) as exc:
        db.rollback()
        return _redirect_flash(target, str(exc), kind="danger")
    return _redirect_flash(
        target,
        "Đã cập nhật chính sách AI cho kết nối kênh." if out["changed"] else "Chính sách kết nối kênh không đổi.",
    )


@router.post("/api/brain/sales/examples")
def review_winning_example(
    request: Request, key: str = Form(...), action: str = Form(...),
    csrf_token: str | None = Form(None), _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from sqlalchemy.exc import IntegrityError
    from app.autosale.sales_report import moderate

    verify_admin_form_csrf(request, csrf_token)
    try:
        ok = moderate(db, key, action)
    except IntegrityError:
        db.rollback()
        ok = False
    if not ok:
        return _redirect_flash("/brain?tab=sales", "Mẫu đã thay đổi hoặc đã được xử lý.", kind="danger")
    return _redirect_flash("/brain?tab=sales", "Đã cập nhật kho mẫu tư vấn.")


@router.post("/api/brain/sales/review")
def review_sales_example(
    request: Request,
    key: str = Form(...),
    action: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    from app.autosale.sales_coach import review

    verify_admin_form_csrf(request, csrf_token)
    target = "/brain?tab=sales"
    if action not in ("approve", "revoke") or not review(db, key, action == "approve"):
        return _redirect_flash(target, "Mẫu chưa đủ dữ liệu để duyệt.", kind="danger")
    return _redirect_flash(target, "Đã duyệt mẫu." if action == "approve" else "Đã ngừng dùng mẫu.")


@router.post("/api/brain/create")
def brain_create_endpoint(
    request: Request,
    name: str = Form(...),
    seed_citilap: str = Form("false"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        res = create_brain(name, seed_citilap=(seed_citilap.lower() in ("1", "true", "on", "yes")))
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash("/brain", str(exc), kind="danger")
    if _wants_json(request):
        return res
    return _redirect_flash(
        f"/brain?brain={quote(res['name'])}&tab=graph",
        f"Đã tạo Second Brain mới '{res['name']}'.",
        kind="ok",
    )


@router.post("/api/brain/delete")
def brain_delete_endpoint(
    request: Request,
    name: str = Form(...),
    confirm_name: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    try:
        res = delete_brain(name, confirm_name=confirm_name)
    except (ValueError, FileNotFoundError) as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(f"/brain?brain={quote(name)}", str(exc), kind="danger")
    if _wants_json(request):
        return res
    return _redirect_flash(
        "/brain",
        f"Đã chuyển brain '{res['name']}' vào thùng rác an toàn (.brain-trash).",
        kind="ok",
    )


# ==================== Vault File CRUD & INGEST ====================


@router.post("/api/brain/file/save")
def brain_save_file_endpoint(
    request: Request,
    brain: str = Form(""),
    path: str = Form(...),
    content: str = Form(...),
    redirect_to: str = Form("/brain?tab=files"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    try:
        res = write_vault_file(brain_root, path, content)
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(redirect_to, str(exc), kind="danger")
    if _wants_json(request):
        return res
    target = f"/brain?brain={quote(brain_root.name)}&tab=files&file={quote(res['rel_path'])}"
    return _redirect_flash(target, f"Đã lưu ghi chú {res['rel_path']}.", kind="ok")


@router.post("/api/brain/file/delete")
def brain_delete_file_endpoint(
    request: Request,
    brain: str = Form(""),
    path: str = Form(...),
    redirect_to: str = Form("/brain?tab=files"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    try:
        res = delete_vault_file(brain_root, path)
    except (ValueError, FileNotFoundError) as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(redirect_to, str(exc), kind="danger")
    if _wants_json(request):
        return res
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=files",
        f"Đã xóa ghi chú {res['deleted']}.",
        kind="ok",
    )


@router.post("/api/brain/ingest")
def brain_ingest_endpoint(
    request: Request,
    brain: str = Form(""),
    title: str = Form(...),
    content: str = Form(...),
    source_type: str = Form("note"),
    distill_to_wiki: str = Form("true"),
    redirect_to: str = Form("/brain?tab=files"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    try:
        res = ingest_document(
            brain_root,
            title=title,
            content=content,
            source_type=source_type,
            distill_to_wiki=(distill_to_wiki.lower() in ("1", "true", "on", "yes")),
        )
    except (ValueError, RuntimeError) as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(redirect_to, str(exc), kind="danger")
    if _wants_json(request):
        return res
    wiki_added = (res.get("distilled") or {}).get("wiki") or []
    extra = f" và chưng cất Wiki {wiki_added}" if wiki_added else ""
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=files&file={quote(res['source_path'])}",
        f"Đã INGEST tài liệu vào {res['source_path']}{extra}.",
        kind="ok",
    )


# ==================== Self-Learning, Curator & 1-Tap Git Undo ====================


@router.post("/api/brain/learn/config")
def brain_learn_config_endpoint(
    request: Request,
    brain: str = Form(""),
    enabled: str = Form("true"),
    mode: str = Form("auto"),
    cap_memory: str = Form("false"),
    cap_wiki: str = Form("false"),
    cap_skill: str = Form("false"),
    curator_enabled: str = Form("false"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    cfg = save_learn_config(
        brain_root,
        {
            "enabled": enabled.lower() in ("1", "true", "on", "yes"),
            "mode": mode,
            "curator_enabled": curator_enabled.lower() in ("1", "true", "on", "yes"),
            "capabilities": {
                "memory": cap_memory.lower() in ("1", "true", "on", "yes"),
                "wiki": cap_wiki.lower() in ("1", "true", "on", "yes"),
                "skill": cap_skill.lower() in ("1", "true", "on", "yes"),
            },
        },
    )
    if _wants_json(request):
        return {"ok": True, "config": cfg}
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=learn",
        f"Đã lưu cấu hình Tự học (chế độ: {cfg['mode']}).",
        kind="ok",
    )


@router.post("/api/brain/learn/run")
def brain_learn_run_endpoint(
    request: Request,
    brain: str = Form(""),
    source_text: str = Form(""),
    mode: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = run_learning_cycle(
        db,
        brain_root,
        source_text=source_text.strip() or None,
        mode=mode.strip() or None,
        reason="manual",
    )
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            f"/brain?brain={quote(brain_root.name)}&tab=learn",
            res.get("notes") or "Không thể chạy lượt tự học.",
            kind="danger",
        )
    summary = (
        f"Tự học ({res['mode']}): +{len(res['facts'])} ký ức, +{len(res['wiki'])} Wiki, +{len(res['skills'])} Skill."
    )
    if res.get("blocked"):
        summary += f" (Chặn {len(res['blocked'])} mục không an toàn/trùng)."
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=learn",
        summary,
        kind="ok" if not res.get("blocked") else "warn",
    )


@router.post("/api/brain/learn/mine-golden")
def brain_mine_golden_endpoint(
    request: Request,
    brain: str = Form(""),
    limit_conversations: int = Form(50),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = mine_golden_sales_exemplars(
        db,
        brain_root,
        limit_conversations=max(1, min(200, int(limit_conversations))),
        distill_to_brain=True,
    )
    if _wants_json(request):
        return res
    msg = (
        f"Khai thác Sale thực chiến: quét {res['conversations_scanned']} hội thoại "
        f"(đơn WON: {res['won_conversations']}), rút ra {res['pairs_mined']} cặp Q&A "
        f"và nạp +{res['kb_examples_added']} mẫu mới vào Semantic KB."
    )
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=learn",
        msg,
        kind="ok",
    )


@router.post("/api/brain/curator/run")
def brain_curator_run_endpoint(
    request: Request,
    brain: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = run_curator(brain_root)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            f"/brain?brain={quote(brain_root.name)}&tab=learn",
            str(res.get("error") or "Curator thất bại."),
            kind="danger",
        )
    lint = res["lint"]
    msg = (
        f"Curator hoàn tất: MEMORY.md (+{len(res['added_to_index'])} / -{len(res['pruned_from_index'])}), "
        f"Wiki LINT phát hiện {lint['issues_total']} đề xuất (chưa tự sửa)."
    )
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=learn",
        msg,
        kind="ok" if lint["issues_total"] == 0 else "warn",
    )


@router.post("/api/brain/learn/undo")
def brain_learn_undo_endpoint(
    request: Request,
    brain: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = revert_last_learn(brain_root)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            f"/brain?brain={quote(brain_root.name)}&tab=learn",
            str(res.get("error") or "Không thể hoàn tác."),
            kind="danger",
        )
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=learn",
        f"Đã hoàn tác (git revert) commit {res['reverted']}: {res['subject']}.",
        kind="ok",
    )


# ==================== Skills Management ====================


@router.post("/api/brain/skills/toggle")
def brain_skill_toggle_endpoint(
    request: Request,
    brain: str = Form(""),
    slug: str = Form(...),
    enabled: str = Form("true"),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    want_on = enabled.lower() in ("1", "true", "on", "yes")
    try:
        res = toggle_skill(brain_root, slug, enabled=want_on)
    except (ValueError, FileNotFoundError) as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(f"/brain?brain={quote(brain_root.name)}&tab=skills", str(exc), kind="danger")
    if _wants_json(request):
        return res
    state_label = "bật" if want_on else "tắt"
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=skills",
        f"Đã {state_label} kỹ năng '{slug}'.",
        kind="ok",
    )


@router.post("/api/brain/skills/save")
def brain_skill_save_endpoint(
    request: Request,
    brain: str = Form(""),
    slug: str = Form(...),
    name: str = Form(...),
    description: str = Form(...),
    group: str = Form("Bán hàng"),
    body: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    try:
        fp = save_skill(brain_root, slug=slug, name=name, description=description, group=group, body=body)
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(f"/brain?brain={quote(brain_root.name)}&tab=skills", str(exc), kind="danger")
    if _wants_json(request):
        return {"ok": True, "slug": slug, "path": str(fp)}
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=skills",
        f"Đã lưu kỹ năng '{name}' ({slug}).",
        kind="ok",
    )


# ==================== Customer Profiles (Distilled Memory) ====================


@router.post("/api/brain/profiles/refresh")
def brain_profiles_refresh_endpoint(
    request: Request,
    brain: str = Form(""),
    conversation_id: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    if conversation_id.strip():
        res = refresh_customer_profile(db, conversation_id=conversation_id.strip())
    else:
        res = refresh_all_recent_customer_profiles(db, limit=20)
    if _wants_json(request):
        return res
    return _redirect_flash(
        f"/brain?brain={quote(brain or '')}&tab=profiles",
        f"Đã cập nhật hồ sơ khách hàng ({res.get('updated', 1 if res.get('status') == 'updated' else 0)} hồ sơ mới/cập nhật).",
        kind="ok",
    )


@router.post("/api/brain/profiles/save")
def brain_profiles_save_endpoint(
    request: Request,
    brain: str = Form(""),
    conversation_id: str = Form(...),
    profile_text: str = Form(...),
    expected_version: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    exp_v = int(expected_version) if expected_version.strip().isdigit() else None
    try:
        res = save_manual_customer_profile(
            db,
            conversation_id=conversation_id.strip(),
            profile_text=profile_text,
            expected_version=exp_v,
        )
    except ValueError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _redirect_flash(f"/brain?brain={quote(brain or '')}&tab=profiles", str(exc), kind="danger")
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            f"/brain?brain={quote(brain or '')}&tab=profiles",
            f"Không thể lưu do xung đột phiên bản ({res.get('error')}). Vui lòng tải lại trang.",
            kind="warn",
        )
    return _redirect_flash(
        f"/brain?brain={quote(brain or '')}&tab=profiles",
        f"Đã lưu hồ sơ khách hàng cho hội thoại {conversation_id}.",
        kind="ok",
    )


# ==================== Self-Reasoning & Chat-Reading Agent ====================


@router.get("/api/brain/reason/episodes")
def brain_reason_episodes_endpoint(
    brain: str = Query(""),
    limit: int = Query(15, ge=1, le=50),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    brain_root = get_brain_root(brain or None, auto_init=True)
    return {
        "ok": True,
        "brain": brain_root.name,
        "state": get_reasoning_state(brain_root),
        "episodes": list_reasoning_episodes(db, brain_name=brain_root.name, limit=limit),
    }


@router.post("/api/brain/reason/run")
def brain_reason_run_endpoint(
    request: Request,
    brain: str = Form(""),
    limit_conversations: int = Form(20),
    rescan_all: bool = Form(False),
    mode: str = Form(""),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = run_chat_reasoning_cycle(
        db,
        brain_root,
        limit_conversations=max(1, min(100, int(limit_conversations))),
        rescan_all=bool(rescan_all),
        mode=mode.strip() or None,
        reason="manual_ui",
    )
    if _wants_json(request):
        return res
    kind = "ok" if res.get("ok") else "danger"
    if res.get("status") == "NO_NEW_DATA":
        kind = "warn"
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=reason",
        f"[{res.get('status')}] {res.get('summary') or 'Hoàn tất chu kỳ suy luận.'}",
        kind=kind,
    )


@router.post("/api/brain/reason/ask")
def brain_reason_ask_endpoint(
    request: Request,
    brain: str = Form(""),
    question: str = Form(...),
    csrf_token: str | None = Form(None),
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
):
    verify_admin_form_csrf(request, csrf_token)
    brain_root = get_brain_root(brain or None, auto_init=True)
    res = ask_brain_with_reasoning(db, brain_root, question=question)
    if _wants_json(request):
        return res
    if not res.get("ok"):
        return _redirect_flash(
            f"/brain?brain={quote(brain_root.name)}&tab=reason",
            str(res.get("error") or "Không thể trả lời câu hỏi."),
            kind="danger",
        )
    return _redirect_flash(
        f"/brain?brain={quote(brain_root.name)}&tab=reason",
        str(res.get("answer") or "")[:600],
        kind="ok",
    )


@router.get("/api/brain/wiki-recall")
def brain_wiki_recall_endpoint(
    q: str = Query(..., min_length=1),
    brain: str = Query(""),
    max_chars: int = Query(2400, ge=300, le=8000),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    brain_root = get_brain_root(brain or None, auto_init=True)
    return query_wiki_sections(brain_root, q, max_chars=max_chars)


@router.get("/api/brain/wiki-map")
def brain_wiki_map_endpoint(
    brain: str = Query(""),
    _auth: str = Depends(require_admin_read),
) -> dict[str, Any]:
    brain_root = get_brain_root(brain or None, auto_init=True)
    return build_compact_wiki_map(brain_root)
