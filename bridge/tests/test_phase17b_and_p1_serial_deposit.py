"""Offline tests for Phase 17B preflight/marker audit + P1.1 serial reservations + P1.2 VietQR deposit reconciliation."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.autosale.sales_tools import (
    DepositReconciliation,
    SalesOrderDraft,
    SalesSerialReservation,
    SalesToolError,
    cancel_sales_order_draft,
    expire_stale_serial_reservations,
    get_authorized_sales_context,
    reserve_serial_for_conversation,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    build_principal_from_user,
    create_desk_user,
    update_desk_user_policy,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.observability_rollout import (
    build_canary_17b_preflight,
    verify_canary_17b_marker_receipt,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _write_test_catalog_csv(tmp_path: Path, sku: str = "DL-7430", price_vnd: int = 12_500_000) -> CatalogAdapter:
    import csv

    csv_path = tmp_path / "catalog_p1.csv"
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
                "model_name": "Dell Latitude 7430",
                "specs_summary": "i7-1265U 16GB 512GB FHD",
                "price_vnd": str(price_vnd),
                "status": "CON_HANG",
                "image_urls": "",
                "warranty_note": "6 tháng",
                "battery_test": "4.5h",
                "source_updated_at": utcnow().isoformat(),
            }
        )
    adapter = CatalogAdapter(csv_path=csv_path, source_mode="csv", stale_seconds=600)
    adapter.prepare_snapshot(force_refresh=True)
    return adapter


def _seed_accounts_and_convs(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    acc_a = Account(
        id="acc_p1_a",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_b = Account(
        id="acc_p1_b",
        name="Fanpage Shop B",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conn_zalo = ExternalConnection(
        id="conn_p1_zalo",
        connector_type="zalo_ctdozlite",
        label="Zalo Canary",
        account_id=acc_a.id,
        enabled=True,
        status="CONNECTED",
    )
    conv_a1 = Conversation(
        id="conv_p1_a1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="ext_p1_a1",
        customer_name="Khách A1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    conv_b1 = Conversation(
        id="conv_p1_b1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_b.id,
        external_thread_id="ext_p1_b1",
        customer_name="Khách B1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc_a, acc_b, conn_zalo, conv_a1, conv_b1])
    db.commit()

    sale_a_user, _sess_a, tok_a = create_desk_user(
        db,
        username="sale_p1_a",
        display_name="Sale A",
        role="SALE",
        allowed_account_ids=[acc_a.id],
    )
    update_desk_user_policy(
        db,
        sale_a_user.id,
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True, "ai": False, "assign": False},
    )
    from app.core.desk_collab import DeskUserPolicy

    sale_a_policy = db.get(DeskUserPolicy, sale_a_user.id)
    principal_a = build_principal_from_user(sale_a_user, sale_a_policy, auth_kind="desk_token")

    admin_user, _sess_admin, _tok_admin = create_desk_user(
        db,
        username="owner_p1",
        display_name="Owner P1",
        role="ADMIN",
        allowed_account_ids=[],
    )
    update_desk_user_policy(
        db,
        admin_user.id,
        allowed_account_ids=[],
        explicit_account_scope=False,
        permissions={"view": True, "send": True, "view_phone": True, "ai": True, "assign": True, "admin": True},
    )
    admin_policy = db.get(DeskUserPolicy, admin_user.id)
    principal_admin = build_principal_from_user(admin_user, admin_policy, auth_kind="master_token")

    return {
        "acc_a": acc_a,
        "acc_b": acc_b,
        "conv_a1": conv_a1,
        "conv_b1": conv_b1,
        "sale_a_user": sale_a_user,
        "sale_a_token": tok_a,
        "principal_a": principal_a,
        "principal_admin": principal_admin,
    }


def _sign_vietqr(secret: str, body_bytes: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()


def _login_master(client: TestClient) -> str:
    resp = client.post(
        "/login",
        data={"username": settings.admin_username, "password": settings.admin_api_token, "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert SESSION_COOKIE_NAME in client.cookies
    return client.cookies.get(CSRF_COOKIE_NAME, "")


def test_phase17b_preflight_and_marker_receipt_audit(db_session: Session, monkeypatch) -> None:
    seeded = _seed_accounts_and_convs(db_session)
    conv_a1: Conversation = seeded["conv_a1"]
    acc_a: Account = seeded["acc_a"]

    # STOP_ALL blocks live canary
    set_stop_all(db_session, enabled=True, actor="test")
    pre_blocked = build_canary_17b_preflight(db_session)
    assert pre_blocked["ready_for_live_canary"] is False
    assert any(b["code"] == "STOP_ALL_ACTIVE" for b in pre_blocked["blockers"])
    assert "KHÔNG chứng minh" in pre_blocked["honesty_notice"]

    # Clear STOP_ALL -> ready when connection healthy and no UNCERTAIN tasks
    set_stop_all(db_session, enabled=False, actor="test")
    pre_ok = build_canary_17b_preflight(db_session)
    assert pre_ok["ready_for_live_canary"] is True
    assert pre_ok["channels_summary"]["zalo_ready_count"] == 1
    assert pre_ok["suggested_marker"].startswith("CANARY17B-")

    # Clean marker receipt (1 inbound + 1 outbound, 0 duplicates, 0 uncertain)
    marker = "CANARY17B-OK01"
    db_session.add_all(
        [
            Message(
                id="m_in_1",
                conversation_id=conv_a1.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_a.id,
                external_msg_id="ext_in_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=f"Khach gui {marker}",
                created_at=utcnow(),
            ),
            Message(
                id="m_out_1",
                conversation_id=conv_a1.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_a.id,
                external_msg_id="ext_out_1",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text=f"Shop tra loi {marker}",
                created_at=utcnow(),
            ),
        ]
    )
    db_session.commit()
    rec_ok = verify_canary_17b_marker_receipt(db_session, marker, expected_channels=["ZALO"])
    assert rec_ok["passed"] is True
    assert rec_ok["inbound_count"] == 1
    assert rec_ok["outbound_count"] == 1
    assert rec_ok["duplicate_outbound_count"] == 0
    assert rec_ok["uncertain_task_count"] == 0

    # Duplicate outbound + UNCERTAIN task fails verification without creating any rows
    db_session.add_all(
        [
            Message(
                id="m_out_2",
                conversation_id=conv_a1.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_a.id,
                external_msg_id="ext_out_2",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text=f"Shop gui trung {marker}",
                created_at=utcnow(),
            ),
            Task(
                id="task_unc_1",
                type=TaskType.MESSENGER_SEND.value,
                account_id=acc_a.id,
                conversation_id=conv_a1.id,
                status=TaskStatus.UNCERTAIN.value,
                payload_json=json.dumps({"conversation_id": conv_a1.id, "text": marker}),
                idempotency_key="idem_unc_1",
                created_at=utcnow(),
            ),
        ]
    )
    db_session.commit()
    before_task_count = db_session.query(Task).count()
    rec_fail = verify_canary_17b_marker_receipt(db_session, marker, expected_channels=["ZALO", "FANPAGE_NATIVE"])
    assert rec_fail["passed"] is False
    assert "DUPLICATE_OUTBOUND_DETECTED" in rec_fail["failure_reasons"]
    assert "UNCERTAIN_TASK_DETECTED" in rec_fail["failure_reasons"]
    assert "MISSING_EXPECTED_CHANNELS" in rec_fail["failure_reasons"]
    assert db_session.query(Task).count() == before_task_count

    # API route is Master-only
    monkeypatch.setattr(settings, "admin_api_token", "master_tok_17b")
    client = _make_client(db_session)
    try:
        assert client.get("/api/system/canary-17b-preflight").status_code == 401
        resp_sale_login = client.post(
            "/login",
            data={"username": "sale_p1_a", "password": seeded["sale_a_token"], "next": "/inbox"},
            follow_redirects=False,
        )
        assert resp_sale_login.status_code == 303
        assert client.get("/api/system/canary-17b-preflight").status_code in (401, 403)

        client.cookies.clear()
        _login_master(client)
        ok_resp = client.get(f"/api/system/canary-17b-preflight?marker={marker}")
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["ok"] is True
        assert body["marker_receipt"]["marker"] == marker
    finally:
        app.dependency_overrides.clear()


def test_p1_serial_reservation_exclusivity_expiry_and_cancel_release(db_session: Session, tmp_path: Path) -> None:
    seeded = _seed_accounts_and_convs(db_session)
    cat = _write_test_catalog_csv(tmp_path, sku="DL-7430", price_vnd=12_500_000)
    conv_a1: Conversation = seeded["conv_a1"]
    conv_b1: Conversation = seeded["conv_b1"]
    principal_a = seeded["principal_a"]
    principal_admin = seeded["principal_admin"]

    draft = SalesOrderDraft(
        id="draft_p1_1",
        conversation_id=conv_a1.id,
        account_id=conv_a1.account_id,
        customer_name="Khách A1",
        sku="DL-7430",
        model_name="Dell Latitude 7430",
        specs_summary="i7-1265U 16GB 512GB FHD",
        quoted_price_vnd=12_500_000,
        quantity=1,
        deposit_vnd=1_000_000,
        status="DRAFT",
        version=1,
    )
    db_session.add(draft)
    db_session.commit()

    # Reserve serial on conv_a1 succeeds
    res1 = reserve_serial_for_conversation(
        db_session,
        conv=conv_a1,
        principal=principal_a,
        catalog_adapter=cat,
        serial_no="sn-dell-001",
        sku="DL-7430",
        order_draft_id=draft.id,
        ttl_minutes=30,
    )
    assert res1["serial_no"] == "SN-DELL-001"
    assert res1["status"] == "ACTIVE"

    # Second reservation on the SAME serial from another conversation MUST fail 409
    try:
        reserve_serial_for_conversation(
            db_session,
            conv=conv_b1,
            principal=principal_admin,
            catalog_adapter=cat,
            serial_no="SN-DELL-001",
            sku="DL-7430",
            ttl_minutes=30,
        )
        raise AssertionError("Expected SERIAL_ALREADY_RESERVED")
    except SalesToolError as exc:
        assert exc.status_code == 409
        assert exc.code == "SERIAL_ALREADY_RESERVED"

    # Sale A cannot reserve on Account B (out of scope -> 403)
    try:
        reserve_serial_for_conversation(
            db_session,
            conv=conv_b1,
            principal=principal_a,
            catalog_adapter=cat,
            serial_no="SN-DELL-002",
            sku="DL-7430",
            ttl_minutes=30,
        )
        raise AssertionError("Expected ACCOUNT_FORBIDDEN")
    except SalesToolError as exc:
        assert exc.status_code == 403

    # Force expiry -> auto-expire allows another conversation to reserve the serial
    row = db_session.get(SalesSerialReservation, res1["id"])
    assert row is not None
    row.expires_at = utcnow() - timedelta(minutes=2)
    db_session.commit()
    assert expire_stale_serial_reservations(db_session, serial_no="SN-DELL-001") == 1

    res2 = reserve_serial_for_conversation(
        db_session,
        conv=conv_a1,
        principal=principal_a,
        catalog_adapter=cat,
        serial_no="SN-DELL-001",
        sku="DL-7430",
        order_draft_id=draft.id,
        ttl_minutes=30,
    )
    assert res2["id"] != res1["id"]
    assert res2["status"] == "ACTIVE"

    # Cancelling the linked draft cleanly releases the active serial reservation
    cancel_sales_order_draft(
        db_session,
        conv=conv_a1,
        draft_id=draft.id,
        principal=principal_a,
        expected_version=1,
        reason="Khách đổi ý",
    )
    row2 = db_session.get(SalesSerialReservation, res2["id"])
    assert row2 is not None
    assert row2.status == "RELEASED"
    assert row2.release_reason == "ORDER_DRAFT_CANCELLED"

    # Context includes serial reservations
    ctx = get_authorized_sales_context(db_session, conv=conv_a1, principal=principal_a, catalog_adapter=cat)
    assert len(ctx["serial_reservations"]) == 2


def test_p1_vietqr_deposit_webhook_fail_closed_and_accounting_queue(
    db_session: Session, monkeypatch
) -> None:
    seeded = _seed_accounts_and_convs(db_session)
    conv_a1: Conversation = seeded["conv_a1"]
    conv_b1: Conversation = seeded["conv_b1"]

    draft_exact = SalesOrderDraft(
        id="draft_dep_1",
        conversation_id=conv_a1.id,
        account_id=conv_a1.account_id,
        customer_name="Khách Cọc 1",
        sku="TP-X1C",
        model_name="ThinkPad X1 Carbon",
        specs_summary="i7 16GB 512GB",
        quoted_price_vnd=15_000_000,
        quantity=1,
        deposit_vnd=1_000_000,
        status="DRAFT",
        version=1,
    )
    db_session.add(draft_exact)
    db_session.commit()

    monkeypatch.setattr(settings, "admin_api_token", "master_tok_p1")
    client = _make_client(db_session)
    try:
        # 1. Fail-closed 503 when secret is empty
        monkeypatch.setattr(settings, "vietqr_bank_webhook_secret", "")
        raw = json.dumps({"external_tx_id": "TX001", "amount_vnd": 1_000_000, "memo": "COC TP-X1C"}).encode()
        assert client.post("/api/webhooks/vietqr-bank", content=raw).status_code == 503

        # 2. Fail-closed 401 when signature missing/invalid
        secret = "vietqr_test_secret_123"
        monkeypatch.setattr(settings, "vietqr_bank_webhook_secret", secret)
        assert client.post("/api/webhooks/vietqr-bank", content=raw).status_code == 401
        assert (
            client.post(
                "/api/webhooks/vietqr-bank",
                content=raw,
                headers={"X-VietQR-Signature": "bad_sig"},
            ).status_code
            == 401
        )

        def _post_signed(payload: dict[str, Any]) -> Any:
            body = json.dumps(payload).encode("utf-8")
            sig = _sign_vietqr(secret, body)
            return client.post(
                "/api/webhooks/vietqr-bank",
                content=body,
                headers={"X-VietQR-Signature": f"sha256={sig}", "Content-Type": "application/json"},
            )

        msg_before = db_session.query(Message).count()
        task_before = db_session.query(Task).count()

        # 3. Exact match -> MATCHED_PENDING_REVIEW, NEVER auto-notifies customer
        r_exact = _post_signed(
            {
                "external_tx_id": "TX-EXACT-1",
                "amount_vnd": 1_000_000,
                "memo": "Nguyen Van A COC TP-X1C",
                "bank_code": "VCB",
            }
        )
        assert r_exact.status_code == 200
        rec_exact = r_exact.json()["reconciliation"]
        assert rec_exact["status"] == "MATCHED_PENDING_REVIEW"
        assert rec_exact["parsed_sku"] == "TP-X1C"
        assert rec_exact["matched_order_draft_id"] == draft_exact.id
        assert rec_exact["auto_notified_customer"] is False

        # 4. Duplicate external_tx_id -> ACCOUNTING_QUEUE (DUPLICATE_TX)
        r_dup = _post_signed(
            {"external_tx_id": "TX-EXACT-1", "amount_vnd": 1_000_000, "memo": "COC TP-X1C"}
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["reconciliation"]["status"] == "ACCOUNTING_QUEUE"
        assert r_dup.json()["reconciliation"]["queue_reason"] == "DUPLICATE_TX"

        # 5. Wrong amount -> ACCOUNTING_QUEUE (WRONG_AMOUNT)
        r_wrong = _post_signed(
            {"external_tx_id": "TX-WRONG-1", "amount_vnd": 500_000, "memo": "COC TP-X1C"}
        )
        assert r_wrong.status_code == 200
        assert r_wrong.json()["reconciliation"]["status"] == "ACCOUNTING_QUEUE"
        assert r_wrong.json()["reconciliation"]["queue_reason"] == "WRONG_AMOUNT"

        # 6. Missing COC <SKU> memo -> ACCOUNTING_QUEUE (MISSING_MEMO_CODE)
        r_nomemo = _post_signed(
            {"external_tx_id": "TX-NOMEMO-1", "amount_vnd": 1_000_000, "memo": "chuyen tien laptop"}
        )
        assert r_nomemo.status_code == 200
        assert r_nomemo.json()["reconciliation"]["status"] == "ACCOUNTING_QUEUE"
        assert r_nomemo.json()["reconciliation"]["queue_reason"] == "MISSING_MEMO_CODE"

        # 7. Multiple candidate drafts with same SKU -> ACCOUNTING_QUEUE (MULTIPLE_CANDIDATES)
        draft_amb = SalesOrderDraft(
            id="draft_dep_2",
            conversation_id=conv_b1.id,
            account_id=conv_b1.account_id,
            customer_name="Khách Cọc 2",
            sku="TP-X1C",
            model_name="ThinkPad X1 Carbon",
            specs_summary="i7 16GB 512GB",
            quoted_price_vnd=15_000_000,
            quantity=1,
            deposit_vnd=1_000_000,
            status="DRAFT",
            version=1,
        )
        db_session.add(draft_amb)
        db_session.commit()
        r_amb = _post_signed(
            {"external_tx_id": "TX-AMB-1", "amount_vnd": 1_000_000, "memo": "COC TP-X1C"}
        )
        assert r_amb.status_code == 200
        rec_amb = r_amb.json()["reconciliation"]
        assert rec_amb["status"] == "ACCOUNTING_QUEUE"
        assert rec_amb["queue_reason"] == "MULTIPLE_CANDIDATES"
        assert set(rec_amb["candidate_draft_ids"]) == {draft_exact.id, draft_amb.id}

        # Zero outbound messages or tasks created across ALL deposit webhook events
        assert db_session.query(Message).count() == msg_before
        assert db_session.query(Task).count() == task_before

        # 8. Owner-only review endpoint with CSRF check
        rec_id = rec_exact["id"]
        assert client.post(f"/api/system/deposits/{rec_id}/review", json={"decision": "CONFIRMED"}).status_code == 401

        csrf = _login_master(client)
        r_list = client.get("/api/system/deposits?status=ACCOUNTING_QUEUE")
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 4

        r_review = client.post(
            f"/api/system/deposits/{rec_id}/review",
            json={"decision": "CONFIRMED", "note": "Kế toán đã khớp sao kê VCB", "csrf_token": csrf},
        )
        assert r_review.status_code == 200
        assert r_review.json()["reconciliation"]["status"] == "CONFIRMED"
        assert r_review.json()["reconciliation"]["auto_notified_customer"] is False

        row_checked = db_session.get(DepositReconciliation, rec_id)
        assert row_checked is not None and row_checked.status == "CONFIRMED"
        assert (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "DEPOSIT_REVIEWED")
            .count()
            == 1
        )
    finally:
        app.dependency_overrides.clear()
