"""Offline tests for P2.3: Verified Ads Context & Test-Mode CAPI Purchase Attribution."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.autosale.ads_capi import (
    CAPI_TEST_MODE,
    CapiPurchaseEvent,
    extract_verified_ad_context,
    stage_capi_test_purchase_event,
)
from app.autosale.sales_tools import (
    DepositReconciliation,
    SalesOrderDraft,
    SalesShipment,
    SalesToolError,
)
from app.config import settings
from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationContext,
    HandoffState,
    MessengerMode,
    SyncState,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def _seed(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    acc = Account(
        id="acc_p23_fp",
        name="Fanpage Ads",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conv_ad = Conversation(
        id="conv_p23_ad",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="ext_p23_ad",
        customer_name="Khách Từ Ads",
        lead_outcome="WON",
        source_tag="src:ad:AD_999111",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    ctx_ad = ConversationContext(
        conversation_id=conv_ad.id,
        peer_kind="PERSON",
        native_thread_id="ext_p23_ad",
        display_name="Khách Từ Ads",
        provider="meta_page",
        evidence_json=json.dumps(
            {
                "ad_id": "AD_999111",
                "campaign_id": "CAMP_2026_Q4",
                "ctwa_clid": "CTWA_XYZ_123",
                "ad_title": "ThinkPad X1 Carbon Sale",
            }
        ),
    )
    conv_org = Conversation(
        id="conv_p23_org",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="ext_p23_org",
        customer_name="Khách Tự Nhiên",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    draft = SalesOrderDraft(
        id="draft_p23_1",
        conversation_id=conv_ad.id,
        account_id=acc.id,
        customer_name="Khách Từ Ads",
        customer_phone="0912345678",
        sku="TP-X1C",
        quoted_price_vnd=15_000_000,
        quantity=1,
        deposit_vnd=1_000_000,
        status="CONFIRMED_LOCAL",
        version=1,
    )
    dep_pending = DepositReconciliation(
        id="dep_p23_pend",
        external_tx_id="TX-P23-P",
        amount_vnd=1_000_000,
        matched_order_draft_id=draft.id,
        conversation_id=conv_ad.id,
        account_id=acc.id,
        status="ACCOUNTING_QUEUE",
    )
    dep_ok = DepositReconciliation(
        id="dep_p23_ok",
        external_tx_id="TX-P23-OK",
        amount_vnd=1_000_000,
        matched_order_draft_id=draft.id,
        conversation_id=conv_ad.id,
        account_id=acc.id,
        status="CONFIRMED",
    )
    shp_unrec = SalesShipment(
        id="shp_p23_unrec",
        conversation_id=conv_ad.id,
        account_id=acc.id,
        order_draft_id=draft.id,
        sku="TP-X1C",
        recipient_phone="0912345678",
        declared_value_vnd=15_000_000,
        confirmed_deposit_vnd=1_000_000,
        cod_amount_vnd=14_000_000,
        status="DELIVERED",
        cod_status="COLLECTED_PENDING_RECONCILE",
    )
    shp_rec = SalesShipment(
        id="shp_p23_rec",
        conversation_id=conv_ad.id,
        account_id=acc.id,
        order_draft_id=draft.id,
        sku="TP-X1C",
        recipient_phone="0912345678",
        declared_value_vnd=15_000_000,
        confirmed_deposit_vnd=1_000_000,
        cod_amount_vnd=14_000_000,
        status="DELIVERED",
        cod_status="RECONCILED",
    )
    db.add_all([acc, conv_ad, ctx_ad, conv_org, draft, dep_pending, dep_ok, shp_unrec, shp_rec])
    db.commit()

    sale, _s, sale_tok = create_desk_user(
        db, username="sale_p23", display_name="Sale P23", role="SALE", allowed_account_ids=[acc.id]
    )
    update_desk_user_policy(
        db,
        sale.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True},
    )
    return {
        "conv_ad": conv_ad,
        "conv_org": conv_org,
        "draft": draft,
        "dep_pending": dep_pending,
        "dep_ok": dep_ok,
        "shp_unrec": shp_unrec,
        "shp_rec": shp_rec,
        "sale_tok": sale_tok,
    }


def test_p2_3_verified_ad_context_and_real_revenue_invariants(db_session: Session) -> None:
    seeded = _seed(db_session)
    conv_ad: Conversation = seeded["conv_ad"]
    conv_org: Conversation = seeded["conv_org"]

    # Organic conversation has NO fabricated ad context
    assert extract_verified_ad_context(db_session, conv_org) is None

    ad_ctx = extract_verified_ad_context(db_session, conv_ad)
    assert ad_ctx is not None
    assert ad_ctx["verified"] is True
    assert ad_ctx["ad_id"] == "AD_999111"
    assert ad_ctx["ctwa_clid"] == "CTWA_XYZ_123"

    # Rejects ORDER_DRAFT and CONVERSATION_WON as revenue
    for bad_src in ("ORDER_DRAFT", "CONVERSATION_WON", "WON"):
        try:
            stage_capi_test_purchase_event(
                db_session,
                conversation_id=conv_ad.id,
                source_type=bad_src,
                source_id=seeded["draft"].id,
                policy_approved=True,
                test_event_code="TEST1234",
            )
            raise AssertionError(f"Expected INVALID_REVENUE_SOURCE for {bad_src}")
        except SalesToolError as exc:
            assert exc.status_code == 422
            assert exc.code == "INVALID_REVENUE_SOURCE"

    # Rejects unconfirmed deposit and unreconciled shipment
    try:
        stage_capi_test_purchase_event(
            db_session,
            conversation_id=conv_ad.id,
            source_type="CONFIRMED_DEPOSIT",
            source_id=seeded["dep_pending"].id,
            policy_approved=True,
            test_event_code="TEST1234",
        )
        raise AssertionError("Expected DEPOSIT_NOT_CONFIRMED")
    except SalesToolError as exc:
        assert exc.status_code == 409
        assert exc.code == "DEPOSIT_NOT_CONFIRMED"

    try:
        stage_capi_test_purchase_event(
            db_session,
            conversation_id=conv_ad.id,
            source_type="RECONCILED_COD_SHIPMENT",
            source_id=seeded["shp_unrec"].id,
            policy_approved=True,
            test_event_code="TEST1234",
        )
        raise AssertionError("Expected SHIPMENT_NOT_RECONCILED")
    except SalesToolError as exc:
        assert exc.status_code == 409
        assert exc.code == "SHIPMENT_NOT_RECONCILED"

    # Rejects missing consent / test_event_code
    try:
        stage_capi_test_purchase_event(
            db_session,
            conversation_id=conv_ad.id,
            source_type="CONFIRMED_DEPOSIT",
            source_id=seeded["dep_ok"].id,
            policy_approved=False,
            test_event_code="TEST1234",
        )
        raise AssertionError("Expected POLICY_CONSENT_REQUIRED")
    except SalesToolError as exc:
        assert exc.status_code == 422
        assert exc.code == "POLICY_CONSENT_REQUIRED"

    try:
        stage_capi_test_purchase_event(
            db_session,
            conversation_id=conv_ad.id,
            source_type="CONFIRMED_DEPOSIT",
            source_id=seeded["dep_ok"].id,
            policy_approved=True,
            test_event_code="",
        )
        raise AssertionError("Expected TEST_EVENT_CODE_REQUIRED")
    except SalesToolError as exc:
        assert exc.status_code == 422
        assert exc.code == "TEST_EVENT_CODE_REQUIRED"

    # Succeeds for CONFIRMED_DEPOSIT with SHA-256 hashed phone (zero raw PII) and test mode
    ev_dep, rep1 = stage_capi_test_purchase_event(
        db_session,
        conversation_id=conv_ad.id,
        source_type="CONFIRMED_DEPOSIT",
        source_id=seeded["dep_ok"].id,
        policy_approved=True,
        test_event_code="TEST1234",
    )
    assert rep1 is False
    assert ev_dep["value_vnd"] == 1_000_000
    assert ev_dep["mode"] == CAPI_TEST_MODE
    assert ev_dep["sent_to_live_capi"] is False
    expected_hash = hashlib.sha256(b"84912345678").hexdigest()
    assert ev_dep["hashed_phone_sha256"] == expected_hash
    assert "0912345678" not in json.dumps(ev_dep["payload"])
    assert ev_dep["payload"]["user_data"]["ph"] == [expected_hash]
    assert ev_dep["payload"]["user_data"]["ctwa_clid"] == "CTWA_XYZ_123"

    # Deduplication replay returns exact same event row
    ev_dep2, rep2 = stage_capi_test_purchase_event(
        db_session,
        conversation_id=conv_ad.id,
        source_type="CONFIRMED_DEPOSIT",
        source_id=seeded["dep_ok"].id,
        policy_approved=True,
        test_event_code="TEST1234",
    )
    assert rep2 is True
    assert ev_dep2["id"] == ev_dep["id"]
    assert db_session.query(CapiPurchaseEvent).filter_by(source_id=seeded["dep_ok"].id).count() == 1

    # Succeeds for RECONCILED_COD_SHIPMENT with total real settled revenue (1M deposit + 14M COD)
    ev_shp, rep3 = stage_capi_test_purchase_event(
        db_session,
        conversation_id=conv_ad.id,
        source_type="RECONCILED_COD_SHIPMENT",
        source_id=seeded["shp_rec"].id,
        policy_approved=True,
        test_event_code="TEST1234",
    )
    assert rep3 is False
    assert ev_shp["value_vnd"] == 15_000_000
    assert ev_shp["sent_to_live_capi"] is False
    assert db_session.query(AuditLog).filter(AuditLog.action == "CAPI_TEST_PURCHASE_STAGED").count() == 2


def test_p2_3_routes_master_only_and_csrf(db_session: Session, monkeypatch) -> None:
    seeded = _seed(db_session)
    monkeypatch.setattr(settings, "admin_api_token", "master_p23_tok")
    client = _make_client(db_session)
    try:
        assert client.get("/api/system/capi/events").status_code == 401

        # Sale session rejected on Master-only CAPI routes
        r_sale = client.post(
            "/login",
            data={"username": "sale_p23", "password": seeded["sale_tok"], "next": "/inbox"},
            follow_redirects=False,
        )
        assert r_sale.status_code == 303
        assert client.get("/api/system/capi/events").status_code in (401, 403)

        # Master can stage & list with CSRF
        client.cookies.clear()
        r_login = client.post(
            "/login",
            data={"username": settings.admin_username, "password": settings.admin_api_token, "next": "/"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        assert SESSION_COOKIE_NAME in client.cookies
        csrf = client.cookies.get(CSRF_COOKIE_NAME, "")

        r_stage = client.post(
            "/api/system/capi/test-purchase",
            json={
                "conversation_id": seeded["conv_ad"].id,
                "source_type": "CONFIRMED_DEPOSIT",
                "source_id": seeded["dep_ok"].id,
                "policy_approved": True,
                "test_event_code": "TEST_UI_01",
                "csrf_token": csrf,
            },
        )
        assert r_stage.status_code == 200
        assert r_stage.json()["capi_event"]["sent_to_live_capi"] is False

        r_list = client.get("/api/system/capi/events")
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 1
    finally:
        app.dependency_overrides.clear()
