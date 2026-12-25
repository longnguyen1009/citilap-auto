"""Offline tests for P1.3 (Shipments, COD reconciliation, /system Accounting Queue) & P2.1 (Channel reply policy)."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.autosale.sales_tools import (
    DepositReconciliation,
    SalesOrderDraft,
    SalesShipment,
    SalesToolError,
    compute_channel_reply_policy,
    create_sales_shipment,
    serialize_shipment,
)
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
    AuditLog,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    utcnow,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def _sign_carrier(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _login_master(client: TestClient) -> str:
    resp = client.post(
        "/login",
        data={"username": settings.admin_username, "password": settings.admin_api_token, "next": "/system"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert SESSION_COOKIE_NAME in client.cookies
    return client.cookies.get(CSRF_COOKIE_NAME, "")


def _seed_env(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    acc_a = Account(
        id="acc_p13_a",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_b = Account(
        id="acc_p13_b",
        name="Fanpage Shop B",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    acc_t = Account(
        id="acc_p21_t",
        name="TikTok Shop",
        channel_type=ChannelType.TIKTOK.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conv_a = Conversation(
        id="conv_p13_a",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="ext_p13_a",
        customer_name="Khách A",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    conv_b = Conversation(
        id="conv_p13_b",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_b.id,
        external_thread_id="ext_p13_b",
        customer_name="Khách B",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    conv_t = Conversation(
        id="conv_p21_t",
        channel_type=ChannelType.TIKTOK.value,
        account_id=acc_t.id,
        external_thread_id="ext_p21_t",
        customer_name="Khách TikTok",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc_a, acc_b, acc_t, conv_a, conv_b, conv_t])
    db.commit()

    sale_a, _sa, tok_a = create_desk_user(
        db, username="sale_p13_a", display_name="Sale A", role="SALE", allowed_account_ids=[acc_a.id]
    )
    update_desk_user_policy(
        db,
        sale_a.id,
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "ai": False, "assign": False},
    )
    principal_a = build_principal_from_user(sale_a, db.get(DeskUserPolicy, sale_a.id), auth_kind="desk_token")

    return {
        "acc_a": acc_a,
        "acc_b": acc_b,
        "conv_a": conv_a,
        "conv_b": conv_b,
        "conv_t": conv_t,
        "principal_a": principal_a,
        "tok_a": tok_a,
    }


def test_p1_3_shipment_cod_idempotency_rbac_and_masking(db_session: Session) -> None:
    seeded = _seed_env(db_session)
    conv_a: Conversation = seeded["conv_a"]
    conv_b: Conversation = seeded["conv_b"]
    principal_a = seeded["principal_a"]

    draft = SalesOrderDraft(
        id="draft_ship_1",
        conversation_id=conv_a.id,
        account_id=conv_a.account_id,
        customer_name="Nguyễn Văn A",
        customer_phone="0912345678",
        sku="DL-7430",
        model_name="Dell Latitude 7430",
        specs_summary="i7 16GB 512GB",
        quoted_price_vnd=12_500_000,
        quantity=1,
        deposit_vnd=1_000_000,
        delivery_address="23/40 Tạ Quang Bửu, Hà Nội - gọi 0912345678",
        status="CONFIRMED_LOCAL",
        version=1,
    )
    draft_cancelled = SalesOrderDraft(
        id="draft_ship_cancel",
        conversation_id=conv_a.id,
        account_id=conv_a.account_id,
        sku="DL-7430",
        quoted_price_vnd=12_500_000,
        quantity=1,
        delivery_address="HN",
        status="CANCELLED",
        version=1,
    )
    # One CONFIRMED deposit (1M) + one unconfirmed deposit (500k) -> only 1M must count!
    dep_ok = DepositReconciliation(
        id="dep_conf_1",
        external_tx_id="TX-C-1",
        amount_vnd=1_000_000,
        matched_order_draft_id=draft.id,
        conversation_id=conv_a.id,
        account_id=conv_a.account_id,
        status="CONFIRMED",
    )
    dep_unconf = DepositReconciliation(
        id="dep_pend_1",
        external_tx_id="TX-P-1",
        amount_vnd=500_000,
        matched_order_draft_id=draft.id,
        conversation_id=conv_a.id,
        account_id=conv_a.account_id,
        status="ACCOUNTING_QUEUE",
    )
    db_session.add_all([draft, draft_cancelled, dep_ok, dep_unconf])
    db_session.commit()

    sh, replayed = create_sales_shipment(
        db_session,
        conv=conv_a,
        principal=principal_a,
        order_draft_id=draft.id,
        carrier="GHTK",
        tracking_code="GHTK-001",
        shipping_fee_vnd=35_000,
        note="Khách hẹn giao sau 17h 0912345678",
        idempotency_key="idem_ship_001",
    )
    assert replayed is False
    assert sh["declared_value_vnd"] == 12_500_000
    assert sh["confirmed_deposit_vnd"] == 1_000_000
    assert sh["cod_amount_vnd"] == 11_500_000
    assert sh["cod_status"] == "UNCOLLECTED"
    assert sh["auto_notified_customer"] is False
    # Sale A has view_phone=False -> phone numbers masked
    assert "0912345678" not in (sh["recipient_phone"] or "")
    assert "0912345678" not in sh["delivery_address"]
    assert "0912345678" not in sh["note"]

    # Idempotent replay returns exact same shipment
    sh2, replayed2 = create_sales_shipment(
        db_session,
        conv=conv_a,
        principal=principal_a,
        order_draft_id=draft.id,
        carrier="GHTK",
        tracking_code="GHTK-001",
        idempotency_key="idem_ship_001",
    )
    assert replayed2 is True
    assert sh2["id"] == sh["id"]

    # Rejects CANCELLED draft
    try:
        create_sales_shipment(
            db_session,
            conv=conv_a,
            principal=principal_a,
            order_draft_id=draft_cancelled.id,
            carrier="GHTK",
        )
        raise AssertionError("Expected DRAFT_CANCELLED")
    except SalesToolError as exc:
        assert exc.status_code == 409
        assert exc.code == "DRAFT_CANCELLED"

    # Out-of-scope account -> 403 ACCOUNT_FORBIDDEN
    try:
        create_sales_shipment(
            db_session,
            conv=conv_b,
            principal=principal_a,
            order_draft_id=draft.id,
            carrier="GHTK",
        )
        raise AssertionError("Expected ACCOUNT_FORBIDDEN")
    except SalesToolError as exc:
        assert exc.status_code == 403
        assert exc.code == "ACCOUNT_FORBIDDEN"

    # Unmasked serialization for admin/owner
    raw_row = db_session.get(SalesShipment, sh["id"])
    assert raw_row is not None
    assert serialize_shipment(raw_row, can_view_phone=True)["recipient_phone"] == "0912345678"


def test_p1_3_carrier_webhook_no_blacklist_and_system_accounting_queue(
    db_session: Session, monkeypatch
) -> None:
    seeded = _seed_env(db_session)
    conv_a: Conversation = seeded["conv_a"]
    principal_a = seeded["principal_a"]

    draft = SalesOrderDraft(
        id="draft_wh_1",
        conversation_id=conv_a.id,
        account_id=conv_a.account_id,
        sku="TP-X1C",
        quoted_price_vnd=15_000_000,
        quantity=1,
        delivery_address="Quận 1, TP.HCM",
        status="CONFIRMED_LOCAL",
        version=1,
    )
    db_session.add(draft)
    # Deposit waiting for accounting queue on /system
    db_session.add(
        DepositReconciliation(
            id="dep_q_sys_1",
            external_tx_id="TX-SYS-001",
            amount_vnd=500_000,
            memo_raw="chuyen tien",
            status="ACCOUNTING_QUEUE",
            queue_reason="MISSING_MEMO_CODE",
        )
    )
    db_session.commit()

    sh, _ = create_sales_shipment(
        db_session,
        conv=conv_a,
        principal=principal_a,
        order_draft_id=draft.id,
        carrier="GHN",
        tracking_code="GHN-TRACK-99",
    )

    monkeypatch.setattr(settings, "admin_api_token", "master_p13_tok")
    client = _make_client(db_session)
    try:
        # Fail-closed 503 when carrier secret is empty
        monkeypatch.setattr(settings, "carrier_webhook_secret", "")
        raw = json.dumps({"tracking_code": "GHN-TRACK-99", "status": "FAILED_DELIVERY"}).encode()
        assert client.post("/api/webhooks/carrier-shipment", content=raw).status_code == 503

        # Fail-closed 401 when signature invalid
        secret = "carrier_secret_p13"
        monkeypatch.setattr(settings, "carrier_webhook_secret", secret)
        assert client.post("/api/webhooks/carrier-shipment", content=raw).status_code == 401
        assert (
            client.post(
                "/api/webhooks/carrier-shipment",
                content=raw,
                headers={"X-Carrier-Signature": "bad"},
            ).status_code
            == 401
        )

        msg_before = db_session.query(Message).count()
        task_before = db_session.query(Task).count()

        def _post_carrier(payload: dict[str, Any]) -> Any:
            body = json.dumps(payload).encode("utf-8")
            sig = _sign_carrier(secret, body)
            return client.post(
                "/api/webhooks/carrier-shipment",
                content=body,
                headers={"X-Carrier-Signature": f"sha256={sig}", "Content-Type": "application/json"},
            )

        # FAILED_DELIVERY increments delivery_attempts WITHOUT tagging/blacklisting customer
        r_fail = _post_carrier(
            {"tracking_code": "GHN-TRACK-99", "status": "FAILED_DELIVERY", "carrier_event": "Khách không nghe máy"}
        )
        assert r_fail.status_code == 200
        assert r_fail.json()["shipment"]["delivery_attempts"] == 1
        assert r_fail.json()["shipment"]["auto_notified_customer"] is False
        db_session.refresh(conv_a)
        assert conv_a.lead_outcome is None

        # DELIVERED + cod_collected=True -> COLLECTED_PENDING_RECONCILE
        r_deliv = _post_carrier(
            {
                "tracking_code": "GHN-TRACK-99",
                "status": "DELIVERED",
                "carrier_event": "Giao thành công",
                "cod_collected": True,
            }
        )
        assert r_deliv.status_code == 200
        assert r_deliv.json()["shipment"]["cod_status"] == "COLLECTED_PENDING_RECONCILE"
        assert db_session.query(Message).count() == msg_before
        assert db_session.query(Task).count() == task_before

        # Sale session gets redirected away from /system to /inbox
        r_sale = client.post(
            "/login",
            data={"username": "sale_p13_a", "password": seeded["tok_a"], "next": "/system"},
            follow_redirects=False,
        )
        assert r_sale.status_code == 303
        assert r_sale.headers["location"] == "/inbox"

        # Master sees Accounting Queue card on /system and reconciles COD
        client.cookies.clear()
        csrf = _login_master(client)
        r_sys = client.get("/system")
        assert r_sys.status_code == 200
        assert "TX-SYS-001" in r_sys.text
        assert "GHN-TRACK-99" in r_sys.text

        r_rec = client.post(
            f"/api/system/shipments/{sh['id']}/reconcile-cod",
            json={"note": "Đã nhận đối soát GHN", "csrf_token": csrf},
        )
        assert r_rec.status_code == 200
        assert r_rec.json()["shipment"]["cod_status"] == "RECONCILED"
        assert (
            db_session.query(AuditLog).filter(AuditLog.action == "SHIPMENT_COD_RECONCILED").count() == 1
        )
    finally:
        app.dependency_overrides.clear()


def test_p2_1_channel_reply_policy_window_and_capabilities(db_session: Session) -> None:
    seeded = _seed_env(db_session)
    conv_a: Conversation = seeded["conv_a"]  # ZALO
    conv_b: Conversation = seeded["conv_b"]  # FANPAGE
    conv_t: Conversation = seeded["conv_t"]  # TIKTOK
    now = utcnow()

    # TikTok is strictly read-only until approved
    pol_t = compute_channel_reply_policy(db_session, conv_t, now=now)
    assert pol_t["can_send_outbound"] is False
    assert pol_t["reply_window_status"] == "READ_ONLY_UNTIL_APPROVED"
    assert pol_t["capabilities"]["send_text"] is False

    # Zalo open session with honest unverified capabilities false
    pol_z = compute_channel_reply_policy(db_session, conv_a, now=now)
    assert pol_z["can_send_outbound"] is True
    assert pol_z["reply_window_status"] == "OPEN_SESSION"
    assert pol_z["capabilities"]["quote_reply"] is False
    assert pol_z["capabilities"]["reaction"] is False
    assert pol_z["capabilities"]["recall"] is False

    # Fanpage with no inbound message yet
    pol_f0 = compute_channel_reply_policy(db_session, conv_b, now=now)
    assert pol_f0["can_send_outbound"] is False
    assert pol_f0["reply_window_status"] == "NO_INBOUND_YET"

    # Fanpage with inbound 2h ago -> OPEN_24H
    m1 = Message(
        id="msg_fp_1",
        conversation_id=conv_b.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=conv_b.account_id,
        external_msg_id="ext_fp_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Shop ơi tư vấn máy",
        created_at=now - timedelta(hours=2),
    )
    db_session.add(m1)
    db_session.commit()
    pol_f1 = compute_channel_reply_policy(db_session, conv_b, now=now)
    assert pol_f1["can_send_outbound"] is True
    assert pol_f1["reply_window_status"] == "OPEN_24H"
    assert pol_f1["capabilities"]["send_video"] is True

    # Fanpage with inbound 23h ago -> CLOSING_SOON
    m1.created_at = now - timedelta(hours=23)
    db_session.commit()
    pol_f2 = compute_channel_reply_policy(db_session, conv_b, now=now)
    assert pol_f2["can_send_outbound"] is True
    assert pol_f2["reply_window_status"] == "CLOSING_SOON"

    # Fanpage with inbound 25h ago -> EXPIRED_24H_WINDOW
    m1.created_at = now - timedelta(hours=25)
    db_session.commit()
    pol_f3 = compute_channel_reply_policy(db_session, conv_b, now=now)
    assert pol_f3["can_send_outbound"] is False
    assert pol_f3["reply_window_status"] == "EXPIRED_24H_WINDOW"
