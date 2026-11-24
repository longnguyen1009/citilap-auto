"""Offline UI/API & JS behavior regression tests for R7: Inbox Copilot, Copy Safety & Modal Race."""
from __future__ import annotations

import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.api.routes_autosale as routes_autosale_mod
import app.api.routes_ui as routes_ui_mod
import app.db as db_mod
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import (
    Account,
    Base,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import make_engine
from app.supervisor import supervisor

BRIDGE_DIR = Path(__file__).resolve().parents[1]


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def r7_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r7_inbox.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(
        bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or test_engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")

    def _override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(
        [
            {
                "sku": "SKU-TP-T14",
                "model_name": "ThinkPad T14 Gen 2",
                "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe",
                "price_vnd": 11500000,
                "status": "CON_HANG",
                "battery_test": "Pin 92%",
                "source_updated_at": "2026-11-24T00:00:00Z",
            },
            {
                "sku": "SKU-DL-5420",
                "model_name": "Dell Latitude 5420",
                "specs_summary": "i5-1135G7 / 16GB / 256GB NVMe",
                "price_vnd": 9800000,
                "status": "CON_HANG",
                "battery_test": "",
                "source_updated_at": "2026-11-24T00:00:00Z",
            },
            {
                "sku": "SKU-HOLD-01",
                "model_name": "MacBook Pro Hold",
                "specs_summary": "M1 / 16GB / 512GB",
                "price_vnd": 18900000,
                "status": "DAT_COC",
                "source_updated_at": "2026-11-24T00:00:00Z",
            },
        ]
    )

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(routes_ui_mod, "catalog_adapter", adapter)
    monkeypatch.setattr(routes_autosale_mod, "catalog_adapter", adapter)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "r7_secret_token")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login = client.post(
                "/login",
                data={"username": "admin", "password": "r7_secret_token", "next": "/inbox"},
                follow_redirects=False,
            )
            assert login.status_code == 303
            yield client, adapter, TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_r7_inbox_copilot_fresh_stale_and_empty_catalog_states(r7_env) -> None:
    client, adapter, _session_factory = r7_env

    # 1. Fresh catalog: lists only CON_HANG SKUs, excludes DAT_COC, copy buttons initially disabled
    html_fresh = client.get("/inbox").text
    assert 'id="copilot-root"' in html_fresh
    assert 'id="inbox-copilot-catalog-status"' in html_fresh
    assert "CatalogAdapter (kho tươi · 2 máy" in html_fresh
    assert 'value="SKU-TP-T14"' in html_fresh
    assert 'value="SKU-DL-5420"' in html_fresh
    assert 'value="SKU-HOLD-01"' not in html_fresh
    assert 'data-draft-state="idle"' in html_fresh
    assert 'data-copy-target="#copilot-compare-out" disabled' in html_fresh
    assert 'data-copy-target="#copilot-installment-out" disabled' in html_fresh
    assert 'data-copy-target="#copilot-tradein-out" disabled' in html_fresh
    assert 'id="conv-modal-submit-btn" class="btn btn-primary btn-sm" disabled' in html_fresh
    assert "định giá thủ công" in html_fresh
    assert "Không tự gửi" in html_fresh

    csrf = _extract_csrf(html_fresh)

    # Copilot APIs from /inbox match CatalogAdapter truth and keep trade-in manual
    cmp_res = client.post(
        "/api/autosale/copilot/compare",
        data={"sku_a": "SKU-TP-T14", "sku_b": "SKU-DL-5420", "csrf_token": csrf},
    )
    assert cmp_res.status_code == 200
    cmp_body = cmp_res.json()
    assert cmp_body["ok"] is True
    assert cmp_body["price_diff_vnd"] == 1700000
    assert "11.500.000đ" in cmp_body["copy_text"]
    assert "9.800.000đ" in cmp_body["copy_text"]

    # Rejects DAT_COC
    cmp_bad = client.post(
        "/api/autosale/copilot/compare",
        data={"sku_a": "SKU-TP-T14", "sku_b": "SKU-HOLD-01", "csrf_token": csrf},
    ).json()
    assert cmp_bad["ok"] is False
    assert "SKU_NOT_SELLABLE" in cmp_bad["error"]

    # Installment math matches CatalogAdapter price deterministically
    ins_body = client.post(
        "/api/autosale/copilot/installment",
        data={"sku": "SKU-TP-T14", "down_payment_pct": 20, "csrf_token": csrf},
    ).json()
    assert ins_body["ok"] is True
    assert ins_body["price_vnd"] == 11500000
    assert ins_body["down_payment_vnd"] == 2300000

    # Trade-in stays manual valuation (null estimates)
    ti_body = client.post(
        "/api/autosale/copilot/tradein",
        data={"model_name": "Dell Inspiron 3501", "target_sku": "SKU-TP-T14", "csrf_token": csrf},
    ).json()
    assert ti_body["ok"] is True
    assert ti_body["manual_valuation_required"] is True
    assert ti_body["estimated_min_vnd"] is None
    assert ti_body["estimated_max_vnd"] is None
    assert ti_body["topup_min_vnd"] is None
    assert ti_body["topup_max_vnd"] is None

    # 2. Empty sellable stock (fresh snapshot, 0 CON_HANG)
    adapter.set_snapshot_from_rows(
        [
            {
                "sku": "SKU-ONLY-SOLD",
                "model_name": "ThinkPad X1",
                "specs_summary": "i7 / 16GB / 512GB",
                "price_vnd": 15000000,
                "status": "HET_HANG",
                "source_updated_at": "2026-11-24T00:00:00Z",
            }
        ]
    )
    html_empty = client.get("/inbox").text
    assert "CON_HANG = 0" in html_empty
    assert "CATALOG_STALE" not in html_empty
    assert 'id="inbox-cmp-a" name="sku_a" disabled' in html_empty
    assert 'id="inbox-ins-sku" name="sku" disabled' in html_empty
    assert 'value="SKU-ONLY-SOLD"' not in html_empty

    # Trade-in manual intake without target_sku still works when stock is empty
    ti_empty = client.post(
        "/api/autosale/copilot/tradein",
        data={"model_name": "Dell Inspiron 3501", "target_sku": "", "csrf_token": csrf},
    ).json()
    assert ti_empty["ok"] is True
    assert ti_empty["manual_valuation_required"] is True
    assert ti_empty["estimated_min_vnd"] is None

    # 3. Stale catalog (fetched_at expired & refresh fails on missing CSV)
    adapter.set_snapshot_from_rows(
        [
            {
                "sku": "SKU-OLD-01",
                "model_name": "Old Laptop",
                "specs_summary": "i5 / 8GB / 256GB",
                "price_vnd": 8000000,
                "status": "CON_HANG",
                "source_updated_at": "2026-11-20T00:00:00Z",
            }
        ],
        fetched_at=utcnow() - timedelta(hours=3),
    )
    html_stale = client.get("/inbox").text
    assert "CATALOG_STALE" in html_stale
    assert 'id="inbox-cmp-a" name="sku_a" disabled' in html_stale
    assert 'id="inbox-ins-sku" name="sku" disabled' in html_stale
    assert 'value="SKU-OLD-01"' not in html_stale

    cmp_stale = client.post(
        "/api/autosale/copilot/compare",
        data={"sku_a": "SKU-OLD-01", "sku_b": "SKU-OLD-01", "csrf_token": csrf},
    ).json()
    assert cmp_stale["ok"] is False
    assert cmp_stale["error"].startswith("CATALOG_STALE")


def test_r7_conversation_messages_endpoint_and_404(r7_env) -> None:
    client, _adapter, SessionFactory = r7_env
    with SessionFactory() as db:
        acc = db.get(Account, "acc_sale_1")
        if acc is None:
            acc = Account(
                id="acc_sale_1",
                name="Sale 1",
                channel_type=ChannelType.PERSONAL.value,
                status="ACTIVE",
            )
            db.add(acc)
        conv = Conversation(
            id="conv_r7_a",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="ext_r7_a",
            customer_name="Khách R7 A",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        db.add(conv)
        db.add(
            Message(
                id="msg_r7_1",
                conversation_id="conv_r7_a",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_msg_id="ext_m_r7_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tư vấn giúp em ThinkPad T14",
                created_at=utcnow(),
            )
        )
        db.commit()

    ok_resp = client.get("/api/chat/conv_r7_a/messages")
    assert ok_resp.status_code == 200
    payload = ok_resp.json()
    assert payload["ok"] is True
    assert payload["conversation"]["id"] == "conv_r7_a"
    assert payload["conversation"]["customer_name"] == "Khách R7 A"
    assert len(payload["messages"]) == 1
    assert payload["messages"][0]["content_text"] == "Tư vấn giúp em ThinkPad T14"

    missing_resp = client.get("/api/chat/conv_missing_r7/messages")
    assert missing_resp.status_code == 404


def test_r7_js_behavior_check_via_node_stdlib() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not available on PATH")
    script = BRIDGE_DIR / "tests" / "check_r7_inbox_js.mjs"
    proc = subprocess.run(
        [node_bin, str(script)],
        cwd=str(BRIDGE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node R7 JS check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "R7 JS behavior checks PASS" in proc.stdout


def test_r8_inbox_no_chatwoot_iframe_external_link_and_honest_status(
    r7_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _adapter, _session_factory = r7_env

    # 1. Missing Chatwoot API token -> no iframe, external tab link with rel, honest unconfigured guidance
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "")
    resp_unconfigured = client.get("/inbox")
    assert resp_unconfigured.status_code == 200
    html_unconfigured = resp_unconfigured.text

    assert "<iframe" not in html_unconfigured.lower()
    assert "embedded-chat-workspace" not in html_unconfigured
    expected_cw_url = settings.chatwoot_base_url.rstrip("/")
    assert (
        f'id="open-chatwoot-link" href="{expected_cw_url}" target="_blank" rel="noopener noreferrer"'
        in html_unconfigured
    )
    assert "Chưa cấu hình Chatwoot" in html_unconfigured
    assert 'href="/settings"' in html_unconfigured
    assert 'action="/api/inbox/test-chatwoot"' in html_unconfigured
    assert "5 Inbox (#101" not in html_unconfigured
    assert "ID mẫu #101–#105 (chưa xác minh)" in html_unconfigured
    assert "ID mẫu #100 (chưa xác minh)" in html_unconfigured
    assert 'class="step-card done"' not in html_unconfigured
    # Keeps Copilot drawer and Bridge conversation modal
    assert 'id="copilot-root"' in html_unconfigured
    assert 'id="conv-messages-dialog"' in html_unconfigured

    # 2. Configured API token -> only states "Đã cấu hình", never claims verified/connected (no GET network)
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "dummy_r8_token_not_verified")
    resp_configured = client.get("/inbox")
    assert resp_configured.status_code == 200
    html_configured = resp_configured.text

    assert "<iframe" not in html_configured.lower()
    assert (
        f'id="open-chatwoot-link" href="{expected_cw_url}" target="_blank" rel="noopener noreferrer"'
        in html_configured
    )
    assert "Đã cấu hình" in html_configured
    assert "Chưa cấu hình Chatwoot" not in html_configured
    assert "chưa xác minh tự động" in html_configured.lower()
    assert "Đã kết nối" not in html_configured
    assert "5 Inbox (#101" not in html_configured
    assert 'id="copilot-root"' in html_configured
    assert 'id="conv-messages-dialog"' in html_configured
