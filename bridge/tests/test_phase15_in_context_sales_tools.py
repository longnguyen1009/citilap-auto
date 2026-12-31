"""Phase 15 offline & isolated local browser proofs: In-context sales tools (doc 67 §9)."""
from __future__ import annotations

import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.api import app as bridge_app
from app.autosale.identity_links import create_manual_identity_link
from app.autosale.sales_tools import LOCAL_ONLY_REMOTE_STATUS
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    create_desk_user,
    revoke_all_user_sessions,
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
    DealPipelineItem,
    ExternalConnection,
    HandoffState,
    Message,
    PostPurchaseCareSchedule,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
)
from app.db import get_db


def _make_client(db_session) -> TestClient:
    bridge_app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(bridge_app)


def _auth_hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def _write_catalog_csv(path: Path, rows: list[dict[str, str]]) -> None:
    import csv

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
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _install_temp_catalog(monkeypatch, tmp_path: Path, rows: list[dict[str, str]]) -> Path:
    csv_path = tmp_path / "phase15_catalog.csv"
    _write_catalog_csv(csv_path, rows)
    adapter = CatalogAdapter(source_mode="csv", csv_path=str(csv_path), stale_seconds=600)
    adapter.prepare_snapshot(force_refresh=True)
    monkeypatch.setattr("app.api.state.catalog_adapter", adapter)
    monkeypatch.setattr("app.api.routes_desk.catalog_adapter", adapter)
    monkeypatch.setattr("app.api.routes_ops.catalog_adapter", adapter)
    monkeypatch.setattr("app.api.routes_autosale.catalog_adapter", adapter)
    monkeypatch.setattr("app.api.routes_ui.catalog_adapter", adapter)
    return csv_path


def _seed_phase15_world(db):
    ensure_desk_sync_tables(db)
    set_stop_all(db, False, actor="test")
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)

    acc_a = Account(
        id="acc_p15_a",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    acc_b = Account(
        id="acc_p15_b",
        name="Fanpage Shop B",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
    )
    acc_c = Account(
        id="acc_p15_c",
        name="Zalo Shop C",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    db.add_all([acc_a, acc_b, acc_c])
    db.flush()

    db.add_all(
        [
            ExternalConnection(
                id="conn_p15_a",
                connector_type="zalo_ctdozlite",
                label="Zalo Shop A",
                account_id=acc_a.id,
                external_id="915001",
                perm_level="full",
                enabled=True,
                status="CONNECTED",
                meta_json=json.dumps({"api_port": 17895, "relay_mode": True}),
            ),
            ExternalConnection(
                id="conn_p15_b",
                connector_type="meta_page",
                label="Fanpage Shop B",
                account_id=acc_b.id,
                external_id="page_p15_b",
                perm_level="full",
                enabled=True,
                status="CONNECTED",
                credentials_encrypted="meta_tok_p15_b",
            ),
            ExternalConnection(
                id="conn_p15_c",
                connector_type="zalo_ctdozlite",
                label="Zalo Shop C",
                account_id=acc_c.id,
                external_id="915003",
                perm_level="safe",
                enabled=True,
                status="CONNECTED",
            ),
        ]
    )

    conv_a = Conversation(
        id="conv_p15_a",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="ctdozlite:915001:0:cust_alpha",
        customer_name="Khach Alpha 0912345678",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=2,
        created_at=now,
    )
    conv_b = Conversation(
        id="conv_p15_b",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_b.id,
        external_thread_id="meta_msg:conn_p15_b:psid_alpha",
        customer_name="Khach Alpha FP",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="WON",
        order_code="CL-ORD-9001",
        created_at=now,
    )
    conv_c = Conversation(
        id="conv_p15_c",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_c.id,
        external_thread_id="zalo:915003:cust_secret",
        customer_name="Khach Secret C",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="WON",
        order_code="CL-ORD-SECRET-C",
        created_at=now,
    )
    db.add_all([conv_a, conv_b, conv_c])
    db.flush()

    db.add(
        Message(
            id="msg_p15_a1",
            conversation_id=conv_a.id,
            channel_type=conv_a.channel_type,
            account_id=conv_a.account_id,
            external_msg_id="ext_p15_a1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Em muon xem ThinkPad T14 Gen 3",
            created_at=now,
        )
    )

    u_sale_a, _, tok_sale_a = create_desk_user(
        db,
        username="sale_p15_a",
        display_name="Sale P15 A",
        role="SALE",
        allowed_account_ids=[acc_a.id, acc_b.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True, "assign": True, "ai": True},
        device_label="p15_a",
    )
    u_sale_b, _, tok_sale_b = create_desk_user(
        db,
        username="sale_p15_b",
        display_name="Sale P15 B",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "assign": True, "ai": False},
        device_label="p15_b",
    )
    u_readonly, _, tok_readonly = create_desk_user(
        db,
        username="sale_p15_ro",
        display_name="Sale P15 ReadOnly",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "view_phone": False, "assign": False, "ai": False},
        device_label="p15_ro",
    )
    assert tok_sale_a and tok_sale_b and tok_readonly
    db.commit()
    return {
        "convs": {"a": conv_a, "b": conv_b, "c": conv_c},
        "users": {
            "sale_a": (u_sale_a, tok_sale_a),
            "sale_b": (u_sale_b, tok_sale_b),
            "readonly": (u_readonly, tok_readonly),
        },
    }


def _default_catalog_rows() -> list[dict[str, str]]:
    return [
        {
            "sku": "CL-T14-G3",
            "model_name": "ThinkPad T14 Gen 3",
            "specs_summary": "i5-1245U / 16GB / 512GB NVMe / 14 FHD+",
            "price_vnd": "14500000",
            "status": "CON_HANG",
            "image_urls": (
                "https://cdn.citilap.vn/t14g3-front.jpg,"
                "http://insecure.example.com/bad.jpg,"
                "https://127.0.0.1/ssrf.jpg,"
                "https://169.254.169.254/latest/meta-data,"
                "https://10.0.0.5/internal.png"
            ),
            "warranty_note": "Bao hanh 6 thang phan cung, 1 doi 1 7 ngay",
            "battery_test": "Pin 91% - 4h30",
            "source_updated_at": "2026-12-24T09:00:00Z",
        },
        {
            "sku": "CL-X1-G9",
            "model_name": "ThinkPad X1 Carbon Gen 9",
            "specs_summary": "i7-1185G7 / 16GB / 512GB NVMe / 14 FHD+",
            "price_vnd": "18500000",
            "status": "CON_HANG",
            "image_urls": "https://cdn.citilap.vn/x1g9.jpg",
            "warranty_note": "Bao hanh 6 thang",
            "battery_test": "Pin 88%",
            "source_updated_at": "2026-12-24T09:00:00Z",
        },
        {
            "sku": "CL-SOLD-01",
            "model_name": "Dell XPS 13 9310",
            "specs_summary": "i5-1135G7 / 16GB / 512GB",
            "price_vnd": "15900000",
            "status": "HET_HANG",
            "image_urls": "https://cdn.citilap.vn/xps.jpg",
            "warranty_note": "Bao hanh 6 thang",
            "battery_test": "",
            "source_updated_at": "2026-12-24T09:00:00Z",
        },
    ]


def test_phase15_catalog_media_safety_compare_installment_and_changed_inventory(db_session, tmp_path, monkeypatch):
    """Media SSRF filter, deterministic installment math, bad offers, and changed inventory 409 QUOTE_CHANGED."""
    world = _seed_phase15_world(db_session)
    csv_path = _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    _, tok_a = world["users"]["sale_a"]

    client = _make_client(db_session)
    try:
        # 1. Media safety: unsafe HTTP / loopback / metadata / private IPs stripped out
        r_cat = client.get("/api/desk/v1/catalog/search?q=T14", headers=_auth_hdr(tok_a))
        assert r_cat.status_code == 200
        items = r_cat.json()["items"]
        assert len(items) == 1
        assert items[0]["sku"] == "CL-T14-G3"
        assert items[0]["image_urls"] == ["https://cdn.citilap.vn/t14g3-front.jpg"]
        t14_version = items[0]["item_version"]
        assert t14_version

        # 2. Deterministic Python installment arithmetic (exact formula, zero LLM arithmetic)
        r_ins = client.post(
            "/api/desk/v1/sales/installment",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-T14-G3", "down_payment_pct": 20, "terms": [3, 6, 12], "expected_price_vnd": 14500000},
        )
        assert r_ins.status_code == 200
        ins = r_ins.json()
        assert ins["price_vnd"] == 14_500_000
        assert ins["down_payment_vnd"] == 2_900_000
        assert ins["principal_vnd"] == 11_600_000
        rate = float(settings.installment_monthly_fee_rate)
        for plan in ins["plans"]:
            m = plan["months"]
            exp_total = int(round(11_600_000 * (1.0 + rate * m)))
            exp_monthly = int(round(exp_total / m))
            assert plan["total_payable_vnd"] == exp_total
            assert plan["monthly_vnd"] == exp_monthly

        # 3. Bad offers rejected cleanly (422)
        for bad_payload in (
            {"sku": "CL-T14-G3", "down_payment_pct": -5},
            {"sku": "CL-T14-G3", "down_payment_pct": 95},
            {"sku": "CL-T14-G3", "down_payment_pct": 20, "terms": [5]},
        ):
            r_bad = client.post("/api/desk/v1/sales/installment", headers=_auth_hdr(tok_a), json=bad_payload)
            assert r_bad.status_code == 422

        # 4. Non-CON_HANG SKU rejected (409)
        r_sold_cmp = client.post(
            "/api/desk/v1/sales/compare",
            headers=_auth_hdr(tok_a),
            json={"sku_a": "CL-T14-G3", "sku_b": "CL-SOLD-01"},
        )
        assert r_sold_cmp.status_code == 409
        assert r_sold_cmp.json()["detail"]["code"] == "SKU_NOT_SELLABLE"

        # 5. Live inventory price change -> quote, installment, and send-spec-card MUST require reconfirmation (409)
        updated_rows = _default_catalog_rows()
        updated_rows[0]["price_vnd"] = "15200000"
        _write_catalog_csv(csv_path, updated_rows)
        from app.api import routes_desk as rd

        rd.catalog_adapter.prepare_snapshot(force_refresh=True)

        r_ins_changed = client.post(
            "/api/desk/v1/sales/installment",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-T14-G3", "down_payment_pct": 20, "expected_price_vnd": 14500000},
        )
        assert r_ins_changed.status_code == 409
        detail = r_ins_changed.json()["detail"]
        assert detail["code"] == "QUOTE_CHANGED"
        assert detail["requires_reconfirmation"] is True
        assert detail["old_price_vnd"] == 14500000
        assert detail["current_price_vnd"] == 15200000

        r_spec_changed = client.post(
            f"/api/desk/v1/threads/{world['convs']['b'].id}/send-spec-card",
            headers=_auth_hdr(tok_a),
            json={
                "sku": "CL-T14-G3",
                "expected_price_vnd": 14500000,
                "expected_item_version": t14_version,
                "client_request_id": "p15_spec_stale_1",
            },
        )
        assert r_spec_changed.status_code == 409, r_spec_changed.text
        assert r_spec_changed.json()["detail"]["code"] == "QUOTE_CHANGED"
        assert db_session.query(Task).count() == 0
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase15_order_draft_lifecycle_revalidation_idempotency_and_locks(db_session, tmp_path, monkeypatch):
    """Order draft create/edit/confirm, changed quote reconfirm, double confirm, same-key conflict, locked customer, STOP_ALL."""
    world = _seed_phase15_world(db_session)
    csv_path = _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    u_a, tok_a = world["users"]["sale_a"]
    u_b, tok_b = world["users"]["sale_b"]
    _, tok_ro = world["users"]["readonly"]
    conv_a = world["convs"]["a"]
    conv_b = world["convs"]["b"]

    # Assign conv_a to Sale A (so Sale B is locked out of mutating this customer)
    db_session.add(
        ConversationAssignment(
            conversation_id=conv_a.id,
            assigned_user_id=u_a.id,
            assigned_display_name=u_a.display_name,
            assignment_reason="MANUAL",
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 1. Read-only Sale cannot create draft (403)
        r_ro = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_ro),
            json={"sku": "CL-T14-G3", "quantity": 1},
        )
        assert r_ro.status_code == 403

        # 2. Locked customer: Sale B cannot create draft on conv_a assigned to Sale A (409)
        r_locked = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_b),
            json={"sku": "CL-T14-G3", "quantity": 1},
        )
        assert r_locked.status_code == 409
        assert r_locked.json()["detail"]["code"] == "CONVERSATION_LOCKED_BY_OTHER_SALE"

        # 3. Wrong source account rejected (409)
        r_wrong_src = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-T14-G3", "quantity": 1, "expected_account_id": "acc_p15_b"},
        )
        assert r_wrong_src.status_code == 409
        assert r_wrong_src.json()["detail"]["code"] == "WRONG_SOURCE_ACCOUNT"

        # 4. Missing fields & bad offers rejected (422)
        r_bad_cod = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-T14-G3", "quantity": 1, "delivery_mode": "COD", "delivery_address": ""},
        )
        assert r_bad_cod.status_code == 422
        assert r_bad_cod.json()["detail"]["code"] == "MISSING_DELIVERY_ADDRESS"

        r_bad_dep = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-T14-G3", "quantity": 1, "deposit_vnd": 99_000_000},
        )
        assert r_bad_dep.status_code == 422
        assert r_bad_dep.json()["detail"]["code"] == "INVALID_DEPOSIT"

        # 5. Create local draft (explicitly local-only, zero outbound tasks)
        r_create = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_a),
            json={
                "sku": "CL-T14-G3",
                "quantity": 1,
                "deposit_vnd": 1_000_000,
                "payment_method": "INSTALLMENT",
                "installment_down_payment_pct": 20,
                "installment_months": 6,
                "delivery_mode": "SHOWROOM",
                "customer_phone": "0912345678",
                "note": "Cai san Office",
                "expected_account_id": "acc_p15_a",
            },
        )
        assert r_create.status_code == 200, r_create.text
        draft = r_create.json()["draft"]
        assert draft["status"] == "DRAFT"
        assert draft["remote_sync_status"] == LOCAL_ONLY_REMOTE_STATUS
        assert draft["remote_confirmed"] is False
        assert draft["quoted_price_vnd"] == 14_500_000
        assert draft["installment_plan"]["months"] == 6
        assert db_session.query(Task).count() == 0

        # 6. Wrong source thread on edit/confirm rejected (409)
        r_wrong_thr = client.patch(
            f"/api/desk/v1/threads/{conv_b.id}/order-drafts/{draft['id']}",
            headers=_auth_hdr(tok_a),
            json={"expected_version": draft["version"], "note": "hack"},
        )
        assert r_wrong_thr.status_code == 409
        assert r_wrong_thr.json()["detail"]["code"] == "WRONG_SOURCE_THREAD"

        # 7. Price changes in CatalogAdapter before confirmation -> MUST block confirm with 409 QUOTE_CHANGED
        changed_rows = _default_catalog_rows()
        changed_rows[0]["price_vnd"] = "14900000"
        _write_catalog_csv(csv_path, changed_rows)
        from app.api import routes_desk as rd

        rd.catalog_adapter.prepare_snapshot(force_refresh=True)

        r_conf_stale = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft["version"],
                "expected_price_vnd": 14_500_000,
                "expected_item_version": draft["catalog_item_version"],
            },
        )
        assert r_conf_stale.status_code == 409
        assert r_conf_stale.json()["detail"]["code"] == "QUOTE_CHANGED"
        assert r_conf_stale.json()["detail"]["requires_reconfirmation"] is True

        # 8. A stale display (or a client missing the displayed price) cannot
        # silently accept a newer price. Both failures preserve the draft version.
        for stale in ({}, {"expected_price_vnd": 14_800_000}):
            rejected = client.patch(
                f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}",
                headers=_auth_hdr(tok_a),
                json={"expected_version": draft["version"], "accept_updated_quote": True, **stale},
            )
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["code"] == "QUOTE_CHANGED"
        r_upd = client.patch(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}",
            headers=_auth_hdr(tok_a),
            json={"expected_version": draft["version"], "accept_updated_quote": True, "expected_price_vnd": 14_900_000},
        )
        assert r_upd.status_code == 200
        draft_v2 = r_upd.json()["draft"]
        assert draft_v2["quoted_price_vnd"] == 14_900_000
        assert draft_v2["version"] == 2

        # 9. STOP_ALL blocks confirmation (423)
        set_stop_all(db_session, True, actor="test")
        r_stop = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_900_000,
            },
        )
        assert r_stop.status_code == 423
        assert r_stop.json()["detail"]["code"] == "STOP_ALL_ENABLED"
        set_stop_all(db_session, False, actor="test")

        # 10. QUARANTINED_RESTORE blocks confirmation (423)
        q_task = Task(
            id="task_p15_quar",
            type=TaskType.MESSENGER_SEND.value,
            origin=TaskOrigin.HUMAN.value,
            account_id=conv_a.account_id,
            conversation_id=conv_a.id,
            status=TaskStatus.QUARANTINED_RESTORE.value,
            idempotency_key="quar_p15_1",
        )
        db_session.add(q_task)
        db_session.commit()
        r_quar = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_900_000,
            },
        )
        assert r_quar.status_code == 423
        assert r_quar.json()["detail"]["code"] == "QUARANTINED_RESTORE"
        db_session.delete(q_task)
        db_session.commit()

        # 11. Confirm without confirm_explicit=True rejected (422)
        r_no_exp = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": False,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_900_000,
            },
        )
        assert r_no_exp.status_code == 422

        # 12. Explicit confirmation succeeds locally (never remote)
        r_conf1 = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_900_000,
            },
        )
        assert r_conf1.status_code == 200, r_conf1.text
        c1 = r_conf1.json()
        assert c1["idempotent_replay"] is False
        assert c1["draft"]["status"] == "CONFIRMED_LOCAL"
        assert c1["draft"]["remote_sync_status"] == LOCAL_ONLY_REMOTE_STATUS
        assert c1["draft"]["remote_confirmed"] is False
        assert c1["draft"]["version"] == 3

        # 13. Double confirmation with same key + same contents -> idempotent replay (200), no version bump
        r_conf2 = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_900_000,
            },
        )
        assert r_conf2.status_code == 200
        assert r_conf2.json()["idempotent_replay"] is True
        assert r_conf2.json()["draft"]["version"] == 3

        # 14. Same key with different contents (different price or different draft) -> 409 IDEMPOTENCY_CONFLICT
        r_diff_price = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": draft_v2["version"],
                "expected_price_vnd": 14_500_000,
            },
        )
        assert r_diff_price.status_code == 409
        assert r_diff_price.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"

        # Second draft trying to reuse the same idempotency_key -> 409 IDEMPOTENCY_CONFLICT
        r_d2 = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts",
            headers=_auth_hdr(tok_a),
            json={"sku": "CL-X1-G9", "quantity": 1},
        )
        assert r_d2.status_code == 200
        d2 = r_d2.json()["draft"]
        r_same_key_other = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{d2['id']}/confirm",
            headers=_auth_hdr(tok_a),
            json={
                "confirm_explicit": True,
                "idempotency_key": "idem_p15_confirm_1",
                "expected_version": d2["version"],
                "expected_price_vnd": 18_500_000,
            },
        )
        assert r_same_key_other.status_code == 409
        assert r_same_key_other.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"

        # 15. Editing confirmed draft rejected (409)
        r_edit_done = client.patch(
            f"/api/desk/v1/threads/{conv_a.id}/order-drafts/{draft['id']}",
            headers=_auth_hdr(tok_a),
            json={"expected_version": 3, "note": "late edit"},
        )
        assert r_edit_done.status_code == 409
        assert r_edit_done.json()["detail"]["code"] == "DRAFT_NOT_EDITABLE"

        # 16. Verify actor audit & zero outbound tasks created
        audits = [
            a
            for a in db_session.query(AuditLog).order_by(AuditLog.id.asc()).all()
            if draft["id"] in (a.details_json or "")
        ]
        assert [a.action for a in audits] == [
            "SALES_ORDER_DRAFT_CREATED",
            "SALES_ORDER_DRAFT_UPDATED",
            "SALES_ORDER_DRAFT_CONFIRMED_LOCAL",
        ]
        assert all(a.actor == u_a.username for a in audits)
        assert db_session.query(Task).count() == 0
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase15_warranty_appointment_authorization_masking_and_permission_change(db_session, tmp_path, monkeypatch):
    """Warranty & appointment scoping (VERIFIED links + account scope), phone masking, and live permission revocation."""
    world = _seed_phase15_world(db_session)
    _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    u_a, tok_a = world["users"]["sale_a"]  # allowed: acc_a, acc_b; view_phone=True
    u_b, tok_b = world["users"]["sale_b"]  # allowed: acc_a ONLY; view_phone=False
    conv_a = world["convs"]["a"]
    conv_b = world["convs"]["b"]
    conv_c = world["convs"]["c"]

    # Seed verified WON deal & care schedule on conv_b (acc_b) and conv_c (acc_c)
    now = datetime(2026, 12, 24, 11, 0, tzinfo=UTC)
    db_session.add_all(
        [
            DealPipelineItem(
                id="deal_p15_won_b",
                conversation_id=conv_b.id,
                account_id=conv_b.account_id,
                customer_name="Khach Alpha FP",
                stage_key="WON",
                sku="CL-X1-G9",
                deal_value_vnd=18_500_000,
                closed_at=now,
            ),
            PostPurchaseCareSchedule(
                id="care_p15_b",
                conversation_id=conv_b.id,
                account_id=conv_b.account_id,
                customer_name="Khach Alpha FP",
                order_code="CL-ORD-9001",
                sku="CL-X1-G9",
                milestone_type="DAY_3_CHECKIN",
                due_at=now + timedelta(days=3),
                status="SCHEDULED",
            ),
            DealPipelineItem(
                id="deal_p15_won_c",
                conversation_id=conv_c.id,
                account_id=conv_c.account_id,
                customer_name="Khach Secret C",
                stage_key="WON",
                sku="CL-T14-G3",
                deal_value_vnd=14_500_000,
                closed_at=now,
            ),
        ]
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 1. Before linking conv_a <-> conv_b: conv_a has NO verified warranty records (no fabrication!)
        r0 = client.get(f"/api/desk/v1/threads/{conv_a.id}/sales-context", headers=_auth_hdr(tok_a))
        assert r0.status_code == 200
        assert r0.json()["has_verified_warranty_records"] is False
        assert r0.json()["warranty_records"] == []

        # 2. Verify link conv_a <-> conv_b AND conv_a <-> conv_c
        create_manual_identity_link(
            db_session, conv_a.id, conv_b.id, evidence_note="Verified same buyer", actor="owner", verified=True
        )
        create_manual_identity_link(
            db_session, conv_a.id, conv_c.id, evidence_note="Verified same buyer C", actor="owner", verified=True
        )

        # Sale A (allowed acc_a, acc_b — NOT acc_c) sees conv_b warranty ONLY, NEVER conv_c!
        r_a = client.get(f"/api/desk/v1/threads/{conv_a.id}/sales-context", headers=_auth_hdr(tok_a))
        assert r_a.status_code == 200
        ctx_a = r_a.json()
        assert ctx_a["has_verified_warranty_records"] is True
        order_codes_a = {w["order_code"] for w in ctx_a["warranty_records"]}
        assert "CL-ORD-9001" in order_codes_a
        assert "CL-ORD-SECRET-C" not in order_codes_a
        assert "CL-ORD-SECRET-C" not in json.dumps(ctx_a)

        # Sale B (allowed acc_a ONLY, view_phone=False) sees ZERO records from acc_b or acc_c!
        r_b = client.get(f"/api/desk/v1/threads/{conv_a.id}/sales-context", headers=_auth_hdr(tok_b))
        assert r_b.status_code == 200
        ctx_b = r_b.json()
        assert ctx_b["has_verified_warranty_records"] is False
        assert ctx_b["warranty_records"] == []

        # 3. Schedule internal appointment on conv_a (Sale A) with phone in note -> masked for Sale B
        r_appt = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/appointments",
            headers=_auth_hdr(tok_a),
            json={
                "scheduled_at": "2026-12-26T10:30:00+07:00",
                "location": "Showroom HN: 23/40 Ta Quang Buu",
                "purpose": "TEST_MACHINE",
                "sku": "CL-T14-G3",
                "note": "Goi 0912345678 truoc khi qua",
                "expected_account_id": "acc_p15_a",
            },
        )
        assert r_appt.status_code == 200, r_appt.text
        appt = r_appt.json()["appointment"]
        assert appt["internal_only"] is True
        assert db_session.query(Task).count() == 0  # zero outbound messages!

        # Sale B sees appointment on acc_a with phone masked
        r_b2 = client.get(f"/api/desk/v1/threads/{conv_a.id}/sales-context", headers=_auth_hdr(tok_b))
        assert r_b2.status_code == 200
        assert len(r_b2.json()["appointments"]) == 1
        assert "0912345678" not in json.dumps(r_b2.json())

        # Sale B cannot access conv_b appointments (403)
        r_b_forbid = client.post(
            f"/api/desk/v1/threads/{conv_b.id}/appointments",
            headers=_auth_hdr(tok_b),
            json={"scheduled_at": "2026-12-26T10:30:00+07:00", "location": "HN"},
        )
        assert r_b_forbid.status_code == 403

        # 4. Live permission change: remove `send` from Sale A -> immediately blocked on draft/appointment mutation
        update_desk_user_policy(
            db_session,
            u_a.id,
            permissions={"view": True, "send": False, "view_phone": True, "assign": False, "ai": False},
            allowed_account_ids=["acc_p15_a", "acc_p15_b"],
            explicit_account_scope=True,
        )
        db_session.commit()

        r_after_revoke_send = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/appointments",
            headers=_auth_hdr(tok_a),
            json={"scheduled_at": "2026-12-27T10:00:00+07:00", "location": "HN"},
        )
        assert r_after_revoke_send.status_code == 403

        # Revoke all sessions -> 401
        revoke_all_user_sessions(db_session, u_a.id)
        db_session.commit()
        r_revoked = client.get(f"/api/desk/v1/threads/{conv_a.id}/sales-context", headers=_auth_hdr(tok_a))
        assert r_revoked.status_code == 401
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def _check_device_panel_exits(page, conv_id):
    panel = page.locator("#pk-device-check")
    page.evaluate("""() => {
        window.mockDevices = {tracks: [], audio: [], pending: null};
        const m = window.mockDevices;
        navigator.mediaDevices.getUserMedia = opts => new Promise(resolve => {
            m.pending = () => {
                const stream = document.createElement("canvas").captureStream();
                m.tracks.push(...stream.getTracks());
                m.pending = null;
                resolve(stream);
            };
        });
        window.AudioContext = class {
            constructor() { m.audio.push(this); this.closed = false; }
            async resume() {}
            async close() { this.closed = true; }
            createMediaStreamSource() { return {connect() {}}; }
            createAnalyser() { return {fftSize: 8, getFloatTimeDomainData() {}}; }
        };
    }""")

    def begin(kind):
        panel.locator(f'[data-device="{kind}"]').click()
        assert page.evaluate("!!mockDevices.pending")

    def stopped():
        page.wait_for_function("""() => {
            const p = document.querySelector('#pk-device-check');
            return p.open && p.querySelector('[data-stop-device]').disabled
                && !p.querySelector('video').srcObject && p.querySelector('video').hidden
                && p.querySelector('meter').hidden && mockDevices.audio.every(a => a.closed)
                && mockDevices.tracks.every(t => t.readyState === 'ended');
        }""", timeout=1500)

    def exercise(exit_button):
        for kind in ("video", "audio"):
            begin(kind)
            page.evaluate("mockDevices.pending()")
            panel.locator("video" if kind == "video" else "meter").wait_for(state="visible", timeout=2000)
            assert page.evaluate("mockDevices.tracks.at(-1).readyState === 'live'")
            page.click(exit_button)
            assert panel.is_hidden()
            stopped()
            page.click("#pk-toggle-crm-btn")
            assert panel.is_visible()
            stopped()
        begin("video")
        page.click(exit_button)
        assert panel.is_hidden()
        stopped()
        page.click("#pk-toggle-crm-btn")
        page.evaluate("mockDevices.pending()")
        stopped()

    exercise("#pk-toggle-crm-btn")
    begin("video")
    page.evaluate("mockDevices.pending()")
    panel.locator("video").wait_for(state="visible")
    page.set_viewport_size({"width": 390, "height": 844})
    panel.wait_for(state="hidden", timeout=2000)
    stopped()
    if not page.locator("#pk-toggle-crm-btn").is_visible():
        page.click(f'button[data-select-conv="{conv_id}"]')
    page.click("#pk-toggle-crm-btn")
    exercise("#pk-back-chat")
    page.set_viewport_size({"width": 1440, "height": 900})
    panel.locator("summary").click()


def test_phase15_web_inbox_csrf_and_isolated_browser_harness(db_session, tmp_path, monkeypatch):
    """Web Inbox CSRF enforcement + isolated Playwright Chromium verification across 360/390/1024/1440px."""
    world = _seed_phase15_world(db_session)
    csv_path = _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    conv_a = world["convs"]["a"]
    monkeypatch.setattr(settings, "admin_api_token", "p15_admin_tok_secret")
    monkeypatch.setattr(settings, "admin_username", "owner_p15")

    client = _make_client(db_session)
    try:
        # 1. CSRF check on Web Inbox POST endpoint (cookie session without CSRF token -> 403)
        r_login = client.post(
            "/login",
            data={"username": "owner_p15", "password": "p15_admin_tok_secret"},
            follow_redirects=False,
        )
        assert r_login.status_code in (302, 303)
        r_no_csrf = client.post(
            f"/api/chat/{conv_a.id}/order-drafts",
            data={"sku": "CL-T14-G3", "quantity": "1"},
            headers={"Accept": "application/json"},
        )
        assert r_no_csrf.status_code == 403
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)

    # 2. Isolated local browser harness (Playwright Chromium, synthetic file-backed SQLite DB, per-request Session, zero real profiles)
    playwright_sync = pytest.importorskip("playwright.sync_api")

    from sqlalchemy.orm import sessionmaker

    from app.db import init_db, make_engine

    browser_db_path = tmp_path / "phase15_browser.db"
    browser_engine = make_engine(f"sqlite:///{browser_db_path.as_posix()}")
    init_db(browser_engine)
    BrowserSessionLocal = sessionmaker(bind=browser_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with BrowserSessionLocal() as b_seed:
        b_world = _seed_phase15_world(b_seed)
        conv_a_id = b_world["convs"]["a"].id
        conv_b_id = b_world["convs"]["b"].id

    def _override_browser_db():
        s = BrowserSessionLocal()
        try:
            yield s
        finally:
            s.close()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    bridge_app.dependency_overrides[get_db] = _override_browser_db
    config = uvicorn.Config(bridge_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "Isolated test server did not start"

        base_url = f"http://127.0.0.1:{port}"
        with playwright_sync.sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True, args=[
                "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--mute-audio",
            ])
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))

            # Sign in to synthetic Web Inbox
            page.goto(f"{base_url}/login", wait_until="networkidle")
            page.fill('input[name="username"]', "owner_p15")
            page.fill('input[name="password"]', "p15_admin_tok_secret")
            page.click('button[type="submit"]')
            page.wait_for_url(f"{base_url}/**", timeout=10000)

            page.goto(f"{base_url}/inbox", wait_until="networkidle")

            # D01. Chromium synthetic tracks only. No call, recording or physical device.
            panel = page.locator("#pk-device-check")
            panel.locator("summary").click()
            page.evaluate("""() => {
                const acquire = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
                window.testTracks = [];
                navigator.mediaDevices.getUserMedia = async opts => {
                    const stream = await acquire(opts);
                    window.testTracks.push(...stream.getTracks());
                    return stream;
                };
            }""")
            panel.get_by_text("Thử mic", exact=True).click()
            panel.locator("meter").wait_for(state="visible", timeout=5000)
            assert page.evaluate("testTracks.map(t => t.kind)") == ["audio"]
            panel.get_by_text("Thử camera", exact=True).click()
            page.wait_for_function("document.querySelector('#pk-device-check video').videoWidth > 0", timeout=5000)
            assert page.evaluate("testTracks.map(t => t.readyState)") == ["ended", "live"]
            panel.get_by_text("Dừng", exact=True).click()
            assert page.evaluate("testTracks.every(t => t.readyState === 'ended')")
            panel.get_by_text("Thử camera", exact=True).click()
            page.wait_for_function("testTracks.length === 3 && testTracks[2].readyState === 'live'")
            page.click("#pk-tab-stock")
            page.wait_for_function("testTracks[2].readyState === 'ended'", timeout=3000)
            page.click("#pk-tab-overview")
            panel.get_by_text("Thử camera", exact=True).click()
            page.wait_for_function("testTracks.length === 4 && testTracks[3].readyState === 'live'")
            page.wait_for_function("testTracks[3].readyState === 'ended'", timeout=12500)
            assert panel.locator("[data-stop-device]").is_disabled()
            panel.get_by_text("Thử loa", exact=True).click()
            panel.get_by_text("Bạn có nghe thấy tiếng bíp không?").wait_for(timeout=5000)
            page.evaluate("""() => {
                navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException("", "NotAllowedError"));
            }""")
            panel.get_by_text("Thử mic", exact=True).click()
            panel.get_by_text("Chưa được phép sử dụng thiết bị.").wait_for(timeout=5000)
            # Permission arriving after cancellation must not reactivate a stream.
            page.evaluate("""() => {
                navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {
                    window.grantLate = () => {
                        const stream = document.createElement("canvas").captureStream();
                        window.lateTrack = stream.getTracks()[0];
                        resolve(stream);
                    };
                });
            }""")
            panel.get_by_text("Thử camera", exact=True).click()
            panel.locator("summary").click()
            page.evaluate("grantLate()")
            page.wait_for_function("lateTrack.readyState === 'ended'", timeout=3000)
            assert page.evaluate("document.querySelector('#pk-device-check video').srcObject === null")
            panel.locator("summary").click()
            _check_device_panel_exits(page, conv_a_id)

            # Check responsive widths (1440, 1024, 390, 360) — no horizontal overflow
            for vw, vh in ((1440, 900), (1024, 768), (390, 844), (360, 800)):
                page.set_viewport_size({"width": vw, "height": vh})
                page.wait_for_timeout(120)
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow <= 2, f"Horizontal overflow {overflow}px at {vw}x{vh}"

            # Exercise interactive workflow at desktop 1440x900 on conv_a explicitly
            page.set_viewport_size({"width": 1440, "height": 900})
            page.click(f'button[data-select-conv="{conv_a_id}"]')
            page.wait_for_timeout(150)
            page.click("#pk-tab-stock")
            page.fill("#pk-sales-catalog-q", "T14")
            page.click("#pk-sales-catalog-btn")
            page.wait_for_selector("#pk-sales-catalog-results .pk-sales-item", timeout=5000)
            assert "CL-T14-G3" in page.inner_text("#pk-sales-catalog-results")

            # Click "Chọn lập đơn nháp" -> switches to Chốt đơn tab & creates local draft
            page.click('#pk-sales-catalog-results button:has-text("Chọn lập đơn nháp")')
            page.wait_for_selector("#pk-pane-deal:not([hidden])", timeout=5000)
            page.click("#pk-draft-create-btn")
            page.wait_for_selector("#pk-order-drafts-list .pk-sales-item", timeout=5000)
            assert "Đơn nháp cục bộ" in page.inner_text("#pk-order-drafts-list")

            # Change catalog price behind the scenes -> reload sales context -> warning & update button appear
            rows_changed = _default_catalog_rows()
            rows_changed[0]["price_vnd"] = "15100000"
            _write_catalog_csv(csv_path, rows_changed)
            from app.api import routes_ops as ro

            ro.catalog_adapter.prepare_snapshot(force_refresh=True)

            # Try confirming with stale price -> triggers warning & refresh button
            page.check('#pk-order-drafts-list [data-confirm-draft-chk]')
            with page.expect_response(lambda r: r.url.endswith("/confirm"), timeout=5000) as confirmation:
                page.click('#pk-order-drafts-list [data-confirm-draft-btn]')
            assert confirmation.value.status == 409, confirmation.value.text()
            page.wait_for_selector('#pk-order-drafts-list button:has-text("Cập nhật giá mới từ kho")', timeout=5000)
            # A second change after the warning must refresh the price and
            # require a separate click, never accept the unseen quote.
            # Change only after Chrome has submitted the displayed price.
            # Background context polling cannot update the button before the click.
            def change_during_edit(route):
                rows_changed[0]["price_vnd"] = "15200000"
                _write_catalog_csv(csv_path, rows_changed)
                ro.catalog_adapter.prepare_snapshot(force_refresh=True)
                route.continue_()

            page.route(f"**/api/chat/{conv_a_id}/order-drafts/*/edit", change_during_edit, times=1)
            refresh = page.locator('#pk-order-drafts-list button:has-text("Cập nhật giá mới từ kho")')
            with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
                refresh.click()
            assert stale.value.status == 409
            assert stale.value.json()["detail"]["old_price_vnd"] == 15_100_000
            assert stale.value.json()["detail"]["code"] == "QUOTE_CHANGED"
            page.locator("#pk-order-drafts-list").get_by_text("15.200.000đ", exact=False).first.wait_for()
            with page.expect_response(lambda r: r.url.endswith("/edit")) as accepted:
                refresh.click()
            assert accepted.value.status == 200
            refresh.wait_for(state="detached")
            assert "15.200.000đ" in page.inner_text("#pk-order-drafts-list")

            # Now explicitly confirm updated local draft
            page.check('#pk-order-drafts-list input[type="checkbox"]')
            page.click('#pk-order-drafts-list button:has-text("Xác nhận cục bộ")')
            page.wait_for_selector('#pk-order-drafts-list [data-sales-draft-status="CONFIRMED_LOCAL"]', timeout=5000)
            assert "Đã xác nhận cục bộ" in page.inner_text("#pk-order-drafts-list")

            # Schedule internal appointment
            vn = datetime.now(UTC) + timedelta(hours=7, minutes=20)
            page.fill("#pk-appt-time", vn.strftime("%Y-%m-%dT%H:%M"))
            page.fill("#pk-appt-location", "Showroom HN: 23/40 Ta Quang Buu")
            page.fill("#pk-appt-note", "Khach hen test T14")
            page.click("#pk-appt-create-btn")
            page.wait_for_selector("#pk-appointments-list .pk-sales-item", timeout=5000)
            assert "Showroom HN" in page.inner_text("#pk-appointments-list")
            reminder = page.locator("#pk-appointments-list [data-appt-due]")
            reminder.wait_for(state="visible", timeout=5000)
            assert reminder.inner_text() in {"Còn 19 phút", "Còn 20 phút"}
            assert vn.strftime("%d/%m/%Y %H:%M (VN)") in page.inner_text("#pk-appointments-list")
            # Capture only the isolated document, never open a real print dialog.
            page.evaluate("""() => {
                window.slips = [];
                const append = document.body.appendChild.bind(document.body);
                document.body.appendChild = node => {
                    const result = append(node);
                    if (node.tagName === "IFRAME") {
                        node.contentWindow.print = () => window.slips.push(node.contentDocument.body.textContent);
                    }
                    return result;
                };
            }""")
            print_button = page.locator("#pk-appointments-list").get_by_role("button", name="In phiếu hẹn")
            # Simulate a live repaint replacing the clicked DOM node while
            # authorization is in flight, without changing identity or version.
            print_button.evaluate("""btn => {
                btn.click();
                const replacement = btn.cloneNode(true);
                btn.replaceWith(replacement);
                window.restorePrintButton = () => replacement.replaceWith(btn);
            }""")
            page.wait_for_function("slips.length === 1", timeout=5000)
            page.evaluate("restorePrintButton()")
            slip = page.evaluate("slips[0]")
            assert "Showroom HN" in slip and "Khach hen test T14" not in slip
            assert vn.strftime("%H:%M") in slip
            def deny_print(route):
                response = route.fetch()
                route.fulfill(response=response, json={**response.json(), "can_print_appointments": False})

            page.route(f"**/api/chat/{conv_a_id}/sales-context", deny_print)
            print_button.click()
            print_button.wait_for(state="detached", timeout=5000)
            assert page.evaluate("slips.length") == 1
            page.unroute(f"**/api/chat/{conv_a_id}/sales-context", deny_print)
            with page.expect_response(lambda r: r.url.endswith("/status") and "/appointments/" in r.url) as done:
                page.locator("#pk-appointments-list").get_by_role("button", name="Hoàn tất").click()
            assert done.value.status == 200
            reminder.wait_for(state="detached", timeout=5000)
            assert "Đã hoàn tất" in page.inner_text("#pk-appointments-list")

            # Delayed switch guard: intercept conv_a sales-context slowly, switch to conv_b -> conv_a data must NOT overwrite conv_b
            def _slow_conv_a(route):
                time.sleep(0.35)
                route.continue_()

            page.route(f"**/api/chat/{conv_a_id}/sales-context", _slow_conv_a)
            page.click(f'button[data-select-conv="{conv_a_id}"]')
            page.wait_for_timeout(40)
            page.click(f'button[data-select-conv="{conv_b_id}"]')
            page.wait_for_timeout(600)
            # conv_b has NO order drafts; conv_a's confirmed draft must NOT leak into conv_b's list!
            assert "CL-T14-G3" not in page.inner_text("#pk-order-drafts-list")

            # Stale DOM guard on fetch error (HTTP 403): load conv_a (with draft & appointment),
            # then intercept conv_b sales-context with 403 and switch to conv_b -> conv_a DOM MUST be cleared immediately.
            page.unroute(f"**/api/chat/{conv_a_id}/sales-context", _slow_conv_a)
            with page.expect_response(f"**/api/chat/{conv_a_id}/sales-context") as resp_info:
                page.click(f'button[data-select-conv="{conv_a_id}"]')
            assert resp_info.value.status == 200
            page.click("#pk-tab-deal")
            page.wait_for_timeout(300)
            drafts_txt = page.inner_text("#pk-order-drafts-list")
            banner_txt = page.inner_text("#pk-sales-status-banner")
            assert "CL-T14-G3" in drafts_txt, f"drafts={drafts_txt!r} banner={banner_txt!r}"
            assert "Showroom HN" in page.inner_text("#pk-appointments-list")

            page.route(
                f"**/api/chat/{conv_b_id}/sales-context",
                lambda route: route.fulfill(
                    status=403,
                    content_type="application/json",
                    body='{"detail":"Forbidden"}',
                ),
            )
            page.click(f'button[data-select-conv="{conv_b_id}"]')
            page.click("#pk-tab-deal")
            page.wait_for_timeout(300)
            assert "CL-T14-G3" not in page.inner_text("#pk-order-drafts-list")
            assert "Showroom HN" not in page.inner_text("#pk-appointments-list")
            assert "Không có quyền" in page.inner_text("#pk-sales-status-banner")
            assert page.locator("#pk-order-drafts-list button").count() == 0

            assert page_errors == [], f"Unexpected browser page errors: {page_errors}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        bridge_app.dependency_overrides.pop(get_db, None)
        browser_engine.dispose()


def test_create_draft_replay_is_local_and_rejects_changed_payload(db_session, monkeypatch, tmp_path):
    from app.autosale.sales_tools import SalesOrderDraft

    world = _seed_phase15_world(db_session)
    _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    _, token = world["users"]["sale_a"]
    conv = world["convs"]["a"]
    client = _make_client(db_session)
    url = f"/api/desk/v1/threads/{conv.id}/order-drafts"
    body = {
        "idempotency_key": "desk_order_test_1",
        "sku": "CL-T14-G3",
        "expected_price_vnd": 14_500_000,
        "deposit_vnd": 100_000,
    }
    try:
        first = client.post(url, headers=_auth_hdr(token), json=body)
        again = client.post(url, headers=_auth_hdr(token), json=body)
        assert first.status_code == again.status_code == 200
        assert first.json()["draft"]["id"] == again.json()["draft"]["id"]
        changed = client.post(url, headers=_auth_hdr(token), json={**body, "deposit_vnd": 0})
        assert changed.status_code == 409
        assert changed.json()["detail"]["code"] == "DRAFT_CREATE_CONFLICT"
        assert db_session.query(SalesOrderDraft).one().deposit_vnd == 100_000
        assert db_session.query(Task).count() == 0
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_warranty_care_mask_and_reject_wrong_source_even_when_both_allowed(db_session, tmp_path, monkeypatch):
    world = _seed_phase15_world(db_session)
    _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    a, b = world["convs"]["a"], world["convs"]["b"]
    phone = "0912345678"
    a.order_code = f"CL {phone}"
    a.lead_outcome = "WON"
    deal = DealPipelineItem(
        id="won_mask", conversation_id=a.id, account_id=a.account_id,
        customer_name="Test", stage_key="WON", sku=f"SKU {phone}",
    )
    care = PostPurchaseCareSchedule(
        id="care_mask", conversation_id=a.id, account_id=a.account_id,
        order_code=a.order_code, sku=deal.sku, milestone_type="DAY_3_CHECKIN",
        due_at=datetime(2026, 12, 24, tzinfo=UTC),
    )
    db_session.add_all([deal, care])
    db_session.commit()
    client = _make_client(db_session)
    url = f"/api/desk/v1/threads/{a.id}/sales-context"

    def context(role):
        response = client.get(url, headers=_auth_hdr(world["users"][role][1]))
        assert response.status_code == 200
        return response.json()

    try:
        masked = context("sale_b")
        assert len(masked["warranty_records"]) >= 2 and masked["post_purchase_care"]
        assert phone not in json.dumps(masked["warranty_records"] + masked["post_purchase_care"])
        full = context("sale_a")
        assert phone in full["post_purchase_care"][0]["order_code"]
        assert any(phone in row["sku"] for row in full["warranty_records"])
        deal.account_id = care.account_id = b.account_id
        db_session.commit()
        scoped = context("sale_a")
        assert not scoped["post_purchase_care"]
        assert all(row["record_id"] != deal.id for row in scoped["warranty_records"])
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_p3_open_search_save_offline_five_times_and_revoke(db_session, monkeypatch, tmp_path):
    from statistics import median

    from app.autosale.sales_tools import SalesOrderDraft

    assert settings.offline_test_mode
    world = _seed_phase15_world(db_session)
    _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    user, token = world["users"]["sale_a"]
    conv = world["convs"]["a"]
    client = _make_client(db_session)
    url = f"/api/desk/v1/threads/{conv.id}"
    headers = _auth_hdr(token)
    durations = []
    try:
        for run in range(5):
            start = time.perf_counter()
            opened = client.get(f"{url}/messages?mark_read=false", headers=headers)
            assert opened.status_code == 200
            source = opened.json()["conversation"]
            assert source["id"] == conv.id
            search = client.get("/api/desk/v1/catalog/search?q=T14", headers=headers)
            assert search.status_code == 200
            item, = search.json()["items"]
            assert item["status"] == "CON_HANG"
            payload = {
                "idempotency_key": f"offline_p3_{run}",
                "sku": item["sku"],
                "expected_item_version": item["item_version"],
                "expected_price_vnd": item["price_vnd"],
                "expected_account_id": source["account_id"],
                "expected_assignment_version": source["handoff_version"],
            }
            created = client.post(f"{url}/order-drafts", headers=headers, json=payload)
            durations.append(round((time.perf_counter() - start) * 1000, 2))
            assert created.status_code == 200, created.text
            draft = created.json()["draft"]
            assert draft["status"] == "DRAFT" and draft["remote_sync_status"] == LOCAL_ONLY_REMOTE_STATUS
            assert draft["sku"] == item["sku"] and draft["conversation_id"] == conv.id
        print(f"P3 TestClient milliseconds {durations}, median {median(durations)}")
        assert revoke_all_user_sessions(db_session, user.id) >= 1
        assert client.get(f"{url}/messages", headers=headers).status_code == 401
        assert client.post(f"{url}/claim", headers=headers, json={"expected_handoff_version": 2}).status_code == 401
        payload["idempotency_key"] = "revoked_p3"
        assert client.post(f"{url}/order-drafts", headers=headers, json=payload).status_code == 401
        assert db_session.query(SalesOrderDraft).count() == 5
        assert db_session.query(Task).count() == 0
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def _group82(db):
    from app.core.models import ConversationContext

    world = _seed_phase15_world(db)
    conv = world["convs"]["a"]
    conv.customer_name = "CitiGroup 82"
    db.add(ConversationContext(conversation_id=conv.id, peer_kind="GROUP", thread_type="1"))
    db.get(Message, "msg_p15_a1").content_text = "Liên hệ 0912345678"
    db.commit()
    return world, conv


def test_group82_no_phone_or_identity_from_members(db_session):
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.identity_links import build_authorized_customer_360, propose_evidence_links_for_conversation
    from app.core.models import CustomerPhoneIdentity

    world, conv = _group82(db_session)
    assert build_authorized_customer_360(db_session, conv.id)["phones"] == []
    assert not capture_customer_phones_from_text(
        db_session, conversation_id=conv.id, text="Liên hệ 0912345678", account_id=conv.account_id,
    )
    assert not db_session.query(CustomerPhoneIdentity).filter_by(conversation_id=conv.id).count()
    peer = world["convs"]["b"]
    conv.order_code = peer.order_code
    db_session.commit()
    for row in [conv, peer]:
        assert propose_evidence_links_for_conversation(db_session, row.id)["created_count"] == 0


def test_group82_no_group_order_or_outcome(db_session, monkeypatch, tmp_path):
    from app.autosale.sales_tools import SalesOrderDraft, SalesSerialReservation

    world, conv = _group82(db_session)
    _install_temp_catalog(monkeypatch, tmp_path, _default_catalog_rows())
    client = _make_client(db_session)
    headers = _auth_hdr(world["users"]["sale_a"][1])
    from app.core.models import CustomerProfile

    db_session.add(CustomerProfile(conversation_id=conv.id, account_id=conv.account_id, profile_text="Legacy group"))
    db_session.commit()
    base = f"/api/desk/v1/threads/{conv.id}"
    try:
        detail = client.get(f"{base}/messages?mark_read=false", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["customer_profile"] is None
        assert client.get(f"{base}/sales-context", headers=headers).json()["order_drafts"] == []
        draft = client.post(f"{base}/order-drafts", headers=headers, json={
            "idempotency_key": "desk_group_test_82", "sku": "CL-T14-G3", "expected_price_vnd": 14_500_000,
        })
        assert draft.status_code == 409
        assert draft.json()["detail"]["code"] == "GROUP_NOT_CUSTOMER"
        outcome = client.post(f"{base}/outcome", headers=headers, json={"outcome": "WON", "order_code": "TEST82"})
        assert outcome.status_code == 409
        reservation = client.post(f"{base}/serial-reservations", headers=headers, json={
            "sku": "CL-T14-G3", "serial_no": "TEST82SERIAL",
        })
        assert reservation.status_code == 409
        assert reservation.json()["detail"]["code"] == "GROUP_NOT_CUSTOMER"
        assert not db_session.query(SalesSerialReservation).count()
        assert not db_session.query(SalesOrderDraft).count()
        assert not db_session.query(Task).count()
        assert not db_session.get(Conversation, conv.id).order_code
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_group82_pending_context_and_legacy_link(db_session):
    from app.autosale.closing_suite import capture_customer_phones_from_text
    from app.autosale.identity_links import build_authorized_customer_360
    from app.core.models import ConversationContext

    world = _seed_phase15_world(db_session)
    conv, peer = world["convs"]["a"], world["convs"]["b"]
    create_manual_identity_link(db_session, conv.id, peer.id, actor="test", evidence_note="fixture", verified=True)
    assert build_authorized_customer_360(db_session, peer.id)["is_combined"]
    db_session.add(ConversationContext(conversation_id=conv.id, peer_kind="GROUP"))
    assert not capture_customer_phones_from_text(
        db_session, text="0912345678", conversation_id=conv.id, account_id=conv.account_id, auto_create_deal=False,
    )
    db_session.commit()
    for row in [conv, peer]:
        profile = build_authorized_customer_360(db_session, row.id)
        assert not profile["is_combined"] and not profile["links"]
    with pytest.raises(ValueError, match="GROUP_NOT_CUSTOMER"):
        create_manual_identity_link(db_session, conv.id, peer.id, actor="test", evidence_note="fixture", verified=True)
