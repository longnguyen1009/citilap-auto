"""Offline tests for CatalogAdapter hot-reload and truth-safe conversational AI replies when stock is empty."""

from __future__ import annotations

import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.api.auth import CSRF_COOKIE_NAME
from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import build_out_of_stock_sales_reply, seed_default_templates
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import get_db


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", "test_oos_tok")
    return {"Authorization": "Bearer test_oos_tok"}


@pytest.fixture
def api_client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def _write_empty_csv(tmp_path: Path) -> Path:
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "empty_catalog.csv"
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n"
        f"SKU_OLD_1,ThinkPad X1 Carbon,i5/16/256,12000000,HET_HANG,{now_iso}\n",
        encoding="utf-8",
    )
    return csv_path


def test_catalog_adapter_reload_from_settings_picks_up_new_range_without_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_csv = _write_empty_csv(tmp_path)
    monkeypatch.setattr(settings, "catalog_source_mode", "csv")
    monkeypatch.setattr(settings, "catalog_local_csv_path", str(old_csv))
    monkeypatch.setattr(settings, "google_sheets_range", "Kho Laptop T11/26!A1:N500")

    adapter = CatalogAdapter()
    assert adapter.sheets_range == "Kho Laptop T11/26!A1:N500"
    assert len(adapter.get_sellable_items(limit=50)) == 0

    # Simulate user updating /settings to December tab / populated CSV
    new_csv = tmp_path / "december_catalog.csv"
    now_iso = datetime.now(UTC).isoformat()
    new_csv.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n"
        f"SKU_DEC_1,ThinkPad T14 Gen 3,i5-1245U/16/512,13900000,CON_HANG,{now_iso}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "catalog_local_csv_path", str(new_csv))
    monkeypatch.setattr(settings, "google_sheets_range", "Bản sao của Kho Laptop T12/26")

    adapter.reload_from_settings()
    assert adapter.sheets_range == "Bản sao của Kho Laptop T12/26"
    items = adapter.get_sellable_items(limit=50)
    assert len(items) == 1
    assert items[0].sku == "SKU_DEC_1"


def test_out_of_stock_conversational_replies_are_polite_truthful_and_zero_hallucination() -> None:
    ack = build_out_of_stock_sales_reply("vâng ạ")
    assert "Dạ vâng" in ack
    assert "0899.188.186" in ack

    addr = build_out_of_stock_sales_reply("Shop địa chỉ ở đâu vậy em?")
    assert "Tạ Quang Bửu" in addr
    assert "Bắc Ninh" in addr
    assert "tạm hết" in addr.lower()

    warranty = build_out_of_stock_sales_reply("Bên mình bảo hành và ship cod thế nào?")
    assert "Ship COD" in warranty
    assert "1 đổi 1" in warranty

    ask_laptop = build_out_of_stock_sales_reply("Còn mã laptop gaming 15tr nào không em?")
    assert "tạm hết" in ask_laptop.lower()
    assert "ngân sách" in ask_laptop.lower()
    # Must never quote made-up laptop prices or models
    assert "15tr" not in ask_laptop
    assert "Nitro" not in ask_laptop


def test_ai_auto_ai_draft_and_ai_suggest_reply_politely_when_catalog_empty(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    empty_csv = _write_empty_csv(tmp_path)
    empty_adapter = CatalogAdapter(source_mode="csv", csv_path=empty_csv)
    assert len(empty_adapter.get_sellable_items()) == 0
    monkeypatch.setattr(settings, "catalog_source_mode", "csv")
    monkeypatch.setattr(settings, "catalog_local_csv_path", str(empty_csv))

    from app.api.routes_ops import catalog_adapter as global_cat

    global_cat.reload_from_settings()

    now = utcnow()
    page_id = "pg_oos_1"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap Test",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_oos_mp",
        connector_type="meta_page",
        label="CitiLap Test",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv_auto = Conversation(
        id="conv_oos_auto",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_auto",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=2),
    )
    conv_draft = Conversation(
        id="conv_oos_draft",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_draft",
        customer_name="Khach Nhap",
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=1),
    )
    db_session.add_all([acc, conn, conv_auto, conv_draft])
    db_session.add(
        Message(
            id="m_oos_draft_1",
            conversation_id=conv_draft.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_oos_d1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Shop mở cửa đến mấy giờ ạ?",
            created_at=now,
        )
    )
    db_session.commit()

    # 1. AI_DRAFT generates polite verified draft instead of failing with NO_SELLABLE_CATALOG_ITEMS
    draft_res = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=conv_draft.id,
        customer_text="Shop mở cửa đến mấy giờ ạ?",
        catalog_adapter=empty_adapter,
        commit=True,
    )
    assert draft_res["ok"] is True
    assert draft_res["action"] == "AI_DRAFT_GENERATED_OUT_OF_STOCK"
    assert "Tạ Quang Bửu" in draft_res["draft_text"]
    st = db_session.get(ConversationInboxState, conv_draft.id)
    assert st is not None and "Tạ Quang Bửu" in st.ai_draft_text

    # 2. Manual `✨ AI soạn` (`/api/chat/{id}/ai-suggest`) works too!
    r_inbox = api_client.get("/inbox", headers=admin_headers)
    assert r_inbox.status_code == 200
    csrf = api_client.cookies.get(CSRF_COOKIE_NAME) or ""
    r_sug = api_client.post(
        f"/api/chat/{conv_draft.id}/ai-suggest",
        data={"csrf_token": csrf, "persist_draft": "true"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_sug.status_code == 200
    assert r_sug.json()["ok"] is True
    assert r_sug.json()["out_of_stock_fallback"] is True

    # 3. AI_AUTO worker dispatches a polite out-of-stock reply without cancelling!
    sent_texts: list[str] = []

    def _fake_meta_send(
        db: Session,
        *,
        recipient_psid: str,
        message: str,
        page_ref: str | None = None,
        account_id: str | None = None,
        client: Any = None,
    ) -> dict[str, Any]:
        sent_texts.append(message)
        return {"ok": True, "message_id": "mid_oos_sent_1"}

    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", _fake_meta_send)

    task = Task(
        id="tsk_oos_auto_1",
        account_id=acc.id,
        conversation_id=conv_auto.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_oos_auto_1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv_auto.handoff_version,
        expected_context_v=conv_auto.context_version,
        expected_policy_v=empty_adapter.policy_version,
        payload_json=json.dumps({"customer_text": "vâng ạ"}, ensure_ascii=False),
        created_at=now,
    )
    db_session.add(task)
    db_session.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=empty_adapter)
    tick_res = orch.run_account_tick(db_session, account_id=acc.id)
    assert tick_res["ok"] is True
    assert tick_res["action"] == "EXECUTED_CONNECTOR_REPLY"
    assert len(sent_texts) == 1
    assert "Dạ vâng" in sent_texts[0]

    db_session.expire_all()
    done_task = db_session.get(Task, task.id)
    assert done_task is not None
    assert done_task.status == TaskStatus.SUCCEEDED.value
    assert done_task.referenced_skus_json == "[]"
