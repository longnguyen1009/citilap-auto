"""Offline tests for P2.2: Original post comment cards, draft replies & dry-run per-post rules."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.autosale.comment_tools import (
    CommentRuleSimulationEvent,
    DRY_RUN_MODE,
    build_comment_origin_card,
    simulate_comment_rule_event,
    upsert_comment_post_rule,
)
from app.autosale.sales_tools import SalesToolError, get_authorized_sales_context
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    DeskUserPolicy,
    build_principal_from_user,
    create_desk_user,
    update_desk_user_policy,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    HandoffState,
    Message,
    MessengerMode,
    SyncState,
    Task,
    utcnow,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def _write_catalog(tmp_path: Path, sku: str, status: str, price_vnd: int) -> CatalogAdapter:
    csv_path = tmp_path / "p22_catalog.csv"
    fields = [
        "sku",
        "model_name",
        "specs_summary",
        "price_vnd",
        "status",
        "image_urls",
        "warranty_note",
        "battery_test",
        "source_updated_at",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerow(
            {
                "sku": sku,
                "model_name": "ThinkPad T14 Gen 3",
                "specs_summary": "i5-1245U 16GB 512GB",
                "price_vnd": str(price_vnd),
                "status": status,
                "image_urls": "",
                "warranty_note": "6 tháng",
                "battery_test": "4h",
                "source_updated_at": utcnow().isoformat(),
            }
        )
    adapter = CatalogAdapter(csv_path=csv_path, source_mode="csv", stale_seconds=600)
    adapter.prepare_snapshot(force_refresh=True)
    return adapter


def _seed(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    acc_a = Account(
        id="acc_p22_a",
        name="Fanpage A",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_b = Account(
        id="acc_p22_b",
        name="Fanpage B",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conv_a = Conversation(
        id="conv_p22_a",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_a.id,
        external_thread_id="comment:post_99:user_1",
        customer_name="Khách Bình Luận",
        source_tag="src:post:post_99",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    ctx_a = ConversationContext(
        conversation_id=conv_a.id,
        peer_kind="COMMENT",
        native_thread_id="comment:post_99:user_1",
        display_name="Khách Bình Luận",
        provider="meta_page",
        evidence_json=json.dumps(
            {
                "post_ref": "post_99",
                "post_url": "https://facebook.com/citilap/posts/99",
                "post_excerpt": "Xả kho ThinkPad T14 liên hệ 0912345678",
            },
            ensure_ascii=False,
        ),
    )
    conv_b = Conversation(
        id="conv_p22_b",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_b.id,
        external_thread_id="dm:user_2",
        customer_name="Khách DM",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc_a, acc_b, conv_a, ctx_a, conv_b])
    db.commit()

    sale_a, _sa, tok_a = create_desk_user(
        db, username="sale_p22_a", display_name="Sale A", role="SALE", allowed_account_ids=[acc_a.id]
    )
    update_desk_user_policy(
        db,
        sale_a.id,
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "ai": False, "assign": False},
    )
    principal_a = build_principal_from_user(sale_a, db.get(DeskUserPolicy, sale_a.id), auth_kind="desk_token")

    return {"acc_a": acc_a, "acc_b": acc_b, "conv_a": conv_a, "conv_b": conv_b, "principal_a": principal_a, "tok_a": tok_a}


def test_p2_2_rule_requires_in_stock_sku_and_dry_run_dedup(db_session: Session, tmp_path: Path) -> None:
    seeded = _seed(db_session)
    acc_a: Account = seeded["acc_a"]
    acc_b: Account = seeded["acc_b"]
    conv_a: Conversation = seeded["conv_a"]
    principal_a = seeded["principal_a"]

    # Out-of-stock SKU rejected on rule creation
    cat_oos = _write_catalog(tmp_path, sku="T14-G3", status="HET_HANG", price_vnd=13_900_000)
    try:
        upsert_comment_post_rule(
            db_session,
            account_id=acc_a.id,
            post_ref="post_99",
            sku="T14-G3",
            keywords=["giá", "ib"],
            reply_template="Chào bạn, {model_name} ({sku}) giá {price_display}",
            catalog_adapter=cat_oos,
        )
        raise AssertionError("Expected SKU_NOT_SELLABLE")
    except SalesToolError as exc:
        assert exc.status_code == 409
        assert exc.code == "SKU_NOT_SELLABLE"

    # In-stock SKU creates rule locked to DRY_RUN_DRAFT
    cat_ok = _write_catalog(tmp_path, sku="T14-G3", status="CON_HANG", price_vnd=13_900_000)
    rule = upsert_comment_post_rule(
        db_session,
        account_id=acc_a.id,
        post_ref="post_99",
        sku="T14-G3",
        keywords=["giá", "ib"],
        reply_template="Chào bạn, {model_name} ({sku}) giá {price_display}",
        catalog_adapter=cat_ok,
    )
    assert rule["mode"] == DRY_RUN_MODE

    msg_before = db_session.query(Message).count()
    task_before = db_session.query(Task).count()

    # Exact match -> DRAFT_REPLY, executed_externally=False, 0 Tasks/Messages
    ev1, rep1 = simulate_comment_rule_event(
        db_session,
        event_id="evt_c_001",
        account_id=acc_a.id,
        post_ref="post_99",
        comment_text="Shop cho xin giá máy này ạ 0912345678",
        catalog_adapter=cat_ok,
        conversation_id=conv_a.id,
        can_view_phone=False,
    )
    assert rep1 is False
    assert ev1["proposed_action"] == "DRAFT_REPLY"
    assert "13.900.000đ" in ev1["draft_reply_text"]
    assert ev1["executed_externally"] is False
    assert "0912345678" not in ev1["comment_excerpt"]
    assert db_session.query(Message).count() == msg_before
    assert db_session.query(Task).count() == task_before

    # Replay same event_id -> strictly 1 action per event
    ev1_dup, rep2 = simulate_comment_rule_event(
        db_session,
        event_id="evt_c_001",
        account_id=acc_a.id,
        post_ref="post_99",
        comment_text="Shop cho xin giá máy này ạ",
        catalog_adapter=cat_ok,
    )
    assert rep2 is True
    assert ev1_dup["id"] == ev1["id"]
    assert db_session.query(CommentRuleSimulationEvent).filter_by(event_id="evt_c_001").count() == 1

    # Wrong account / wrong post -> SKIPPED_NO_RULE
    ev_wrong, _ = simulate_comment_rule_event(
        db_session,
        event_id="evt_c_wrong",
        account_id=acc_b.id,
        post_ref="post_99",
        comment_text="cho xin giá",
        catalog_adapter=cat_ok,
    )
    assert ev_wrong["proposed_action"] == "SKIPPED_NO_RULE"

    # Non-matching keyword -> SKIPPED_NO_KEYWORD
    ev_nokw, _ = simulate_comment_rule_event(
        db_session,
        event_id="evt_c_nokw",
        account_id=acc_a.id,
        post_ref="post_99",
        comment_text="máy đẹp quá",
        catalog_adapter=cat_ok,
    )
    assert ev_nokw["proposed_action"] == "SKIPPED_NO_KEYWORD"

    # SKU goes out of stock later -> SKIPPED_OUT_OF_STOCK (never quotes stale/OOS machine)
    ev_oos, _ = simulate_comment_rule_event(
        db_session,
        event_id="evt_c_oos",
        account_id=acc_a.id,
        post_ref="post_99",
        comment_text="cho xin giá",
        catalog_adapter=cat_oos,
    )
    assert ev_oos["proposed_action"] == "SKIPPED_OUT_OF_STOCK"
    assert ev_oos["draft_reply_text"] == ""

    # Origin card masks phone for view_phone=False and is exposed in sales context
    card_masked = build_comment_origin_card(db_session, conv_a, can_view_phone=False)
    assert card_masked is not None
    assert card_masked["post_ref"] == "post_99"
    assert "0912345678" not in card_masked["post_excerpt"]
    assert len(card_masked["matched_rules"]) == 1

    sales_ctx = get_authorized_sales_context(db_session, conv=conv_a, principal=principal_a, catalog_adapter=cat_ok)
    assert sales_ctx["comment_origin_card"]["post_ref"] == "post_99"


def test_p2_2_routes_rbac_and_csrf(db_session: Session, tmp_path: Path, monkeypatch) -> None:
    seeded = _seed(db_session)
    acc_a: Account = seeded["acc_a"]
    conv_a: Conversation = seeded["conv_a"]
    conv_b: Conversation = seeded["conv_b"]
    cat_ok = _write_catalog(tmp_path, sku="T14-G3", status="CON_HANG", price_vnd=14_000_000)

    monkeypatch.setattr("app.api.routes_ops.catalog_adapter", cat_ok)
    monkeypatch.setattr(settings, "admin_api_token", "master_p22_tok")
    client = _make_client(db_session)
    try:
        # Unauthenticated rejected on Master-only rule endpoints
        assert client.get("/api/system/comment-rules").status_code == 401

        # Master creates rule with CSRF
        r_login = client.post(
            "/login",
            data={"username": settings.admin_username, "password": settings.admin_api_token, "next": "/"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        assert SESSION_COOKIE_NAME in client.cookies
        master_csrf = client.cookies.get(CSRF_COOKIE_NAME, "")

        r_save = client.post(
            "/api/system/comment-rules",
            json={
                "account_id": acc_a.id,
                "post_ref": "post_99",
                "sku": "T14-G3",
                "keywords": ["giá", "còn không"],
                "reply_template": "Dạ {model_name} hiện có sẵn giá {price_display}",
                "csrf_token": master_csrf,
            },
        )
        assert r_save.status_code == 200
        assert r_save.json()["rule"]["mode"] == DRY_RUN_MODE

        # Sale logs in -> can simulate dry-run draft ONLY for authorized conv_a, blocked on conv_b and /api/system/*
        client.cookies.clear()
        r_sale = client.post(
            "/login",
            data={"username": "sale_p22_a", "password": seeded["tok_a"], "next": "/inbox"},
            follow_redirects=False,
        )
        assert r_sale.status_code == 303
        sale_csrf = client.cookies.get(CSRF_COOKIE_NAME, "")

        assert client.get("/api/system/comment-rules").status_code in (401, 403)
        r_sim_ok = client.post(
            f"/api/chat/{conv_a.id}/comment-draft-simulate",
            data={
                "event_id": "evt_sale_sim_1",
                "post_ref": "post_99",
                "comment_text": "còn không shop",
                "csrf_token": sale_csrf,
            },
        )
        assert r_sim_ok.status_code == 200
        assert r_sim_ok.json()["simulation"]["proposed_action"] == "DRAFT_REPLY"
        assert "14.000.000đ" in r_sim_ok.json()["simulation"]["draft_reply_text"]
        assert r_sim_ok.json()["simulation"]["executed_externally"] is False

        r_sim_b = client.post(
            f"/api/chat/{conv_b.id}/comment-draft-simulate",
            data={
                "event_id": "evt_sale_sim_2",
                "post_ref": "post_99",
                "comment_text": "còn không shop",
                "csrf_token": sale_csrf,
            },
        )
        assert r_sim_b.status_code == 403
    finally:
        app.dependency_overrides.clear()
