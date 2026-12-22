"""Tests for expanded CustomerProfile AI thoughts/pause tracking and incoming SAP_VE stock consultation."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.autosale.inbox_pro import get_customer_profile_for_inbox
from app.brain.customer_profiles import (
    AI_PAUSE_PREFIX,
    AI_THOUGHT_HEADER,
    extract_paused_reason_from_profile,
    get_customer_profile_context,
    refresh_customer_profile,
)
from app.catalog.adapter import CatalogAdapter, CatalogStatus
from app.config import settings
from app.content.guardrail import seed_default_templates
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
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


def _build_mixed_catalog(tmp_path: Path) -> CatalogAdapter:
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "mixed_stock.csv"
    rows = [
        f"2360,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,28160000,CON_HANG,{now_iso}",
        f"3100,Lenovo ThinkPad X1 Carbon Gen 11,i7-1365U/16/512/14 FHD+,21500000,SAP_VE,{now_iso}",
        f"3101,Asus ROG Zephyrus G14 2024,R9-8945HS/16/1T/4060/3K 120Hz,29900000,SAP_VE,{now_iso}",
        f"9999,Old Sold Model,i5-10210U/8/256,8500000,HET_HANG,{now_iso}",
    ]
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )
    return CatalogAdapter(source_mode="csv", csv_path=csv_path)


@pytest.mark.parametrize("handoff", [False, True])
def test_consultation_catalog_includes_incoming_sap_ve_without_unverified_price(
    handoff: bool,
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_mixed_catalog(tmp_path)

    consult_items = adapter.get_all_distinct_consultation_items()
    assert [it.sku for it in consult_items] == ["2360", "3100", "3101"]
    assert consult_items[0].status == CatalogStatus.CON_HANG.value
    assert consult_items[1].status == CatalogStatus.SAP_VE.value

    captured_payloads: list[dict[str, Any]] = []

    captured_requests: list[dict[str, Any]] = []

    def _mock_9router(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_requests.append(body)
        user_json = json.loads(body["messages"][1]["content"])
        captured_payloads.append(user_json)
        return httpx.Response(
            200,
            json={
                "id": "chat_sapve_1",
                "usage": {"prompt_tokens": 220, "completion_tokens": 95},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "handoff" if handoff else "reply",
                                    "reply_text": (
                                        "Dạ mẫu ThinkPad X1 Carbon Gen 11 (i7-1365U/16/512) bên em ĐANG VỀ lô mới, "
                                        "chưa về kho. Anh muốn em báo ngay "
                                        "khi máy cập bến không ạ?"
                                    ),
                                    "referenced_skus": ["3100"],
                                    "claims": [{"text": "ThinkPad X1 Carbon Gen 11 (i7-1365U/16/512) bên em ĐANG VỀ",
                                                "sku": "3100", "version": adapter.get_snapshot().items_by_sku["3100"].version,
                                                "fields": ["model", "specs", "status"], "status": "SAP_VE"}],
                                    "ai_thought_summary": "Khách hỏi X1 Carbon Gen 11 đang về kho; hỏi khách có muốn nhận tin khi hàng về.",
                                    "need_handoff": handoff,
                                    "handoff_reason": "Cần Sale xác nhận khi hàng về" if handoff else None,
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_test_key")
    monkeypatch.setattr(settings, "ninerouter_select_model", "citilap-pool")
    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_9router)),
    )

    sent_texts: list[str] = []
    monkeypatch.setattr(
        "app.connectors.meta_graph.fb_page_send_messenger_reply",
        lambda db, *, recipient_psid, message, page_ref=None, account_id=None, client=None: (
            sent_texts.append(message) or {"ok": True, "message_id": "mid_sapve_1"}
        ),
    )

    now = utcnow()
    page_id = "pg_sapve"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_sapve",
        connector_type="meta_page",
        label="CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv = Conversation(
        id="conv_sapve",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_sv",
        customer_name="Minh Tran",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=2),
    )
    db_session.add_all([acc, conn, conv])
    db_session.add(
        Message(
            id="m_sv_1",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_sv_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Có X1 Carbon Gen 11 sắp về không shop?",
            created_at=now,
        )
    )
    task = Task(
        id="tsk_sapve_1",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_sv_1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "Có X1 Carbon Gen 11 sắp về không shop?"}, ensure_ascii=False),
        created_at=now,
    )
    db_session.add(task)
    db_session.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    res = orch.run_account_tick(db_session, account_id=acc.id)
    from app.ai.chat_tools import execute_chat_consultant_tool

    tool_search = execute_chat_consultant_tool(
        db_session,
        tool_name="search_catalog",
        arguments={"query": "X1 Carbon Gen 11", "include_incoming": True},
        catalog_adapter=adapter,
    )
    sap_ve_hits = [it for it in tool_search["items"] if it["status"] == "SAP_VE"]
    assert sap_ve_hits and all(item["price_vnd"] is None for item in sap_ve_hits)
    if handoff:
        assert not res["ok"] and "AI_EXPLICIT_HANDOFF" in res["detail"]
        assert not sent_texts and conv.handoff_state == HandoffState.WAITING_HUMAN.value
        return
    assert res["ok"] is True, str(res)
    assert res["action"] == "EXECUTED_CONNECTOR_REPLY"
    assert len(sent_texts) == 1
    assert "ĐANG VỀ" in sent_texts[0] and "21.500.000" not in sent_texts[0]

    # Prompt stays compact while exposing search_catalog / get_product_details tools for CON_HANG + SAP_VE
    assert {it["sku"]: it["price_vnd"] for it in captured_payloads[0]["catalog"]} == {
        "2360": 28160000, "3100": None, "3101": None,
    }
    tool_names = {t["function"]["name"] for t in captured_requests[0]["tools"]}
    assert {"search_catalog", "get_product_details"} <= tool_names

    # Task persisted empty CON_HANG referenced_skus so authorize_dispatch does not block SAP_VE
    db_session.expire_all()
    done_task = db_session.get(Task, task.id)
    assert done_task is not None and done_task.status == TaskStatus.SUCCEEDED.value
    assert json.loads(done_task.referenced_skus_json) == []

    # AI thought & consulted SAP_VE SKU recorded directly in CustomerProfile
    prof_ctx = get_customer_profile_context(db_session, conv.id)
    assert AI_THOUGHT_HEADER in prof_ctx
    assert "X1 Carbon Gen 11 đang về kho" in prof_ctx
    assert "3100" in prof_ctx
    assert extract_paused_reason_from_profile(prof_ctx) == ""


@pytest.mark.parametrize("explicit_request", [True, False])
def test_ai_pause_reason_persisted_across_profile_refresh_and_cleared_on_resume(
    explicit_request: bool,
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_mixed_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_test_key")
    monkeypatch.setattr(settings, "ninerouter_select_model", "citilap-pool")

    now = utcnow()
    question = "Cho anh gặp quản lý bảo hành" if explicit_request else "Màn hình bị sọc có bảo hành không em?"
    page_id = "pg_pause_trace"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_pause_trace",
        connector_type="meta_page",
        label="CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv = Conversation(
        id="conv_pause_trace",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_p",
        customer_name="Khanh Pham",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=3),
    )
    db_session.add_all([acc, conn, conv])
    db_session.add(
        Message(
            id="m_pt_1",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_pt_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text=question,
            created_at=now,
        )
    )

    def _handoff_mock(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chat_handoff_1",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "handoff",
                                    "reply_text": "Dạ em chuyển bộ phận kỹ thuật & quản lý hỗ trợ anh ngay ạ!",
                                    "referenced_skus": [],
                                    "ai_thought_summary": "Khách hỏi lỗi màn hình sọc sau mua và yêu cầu gặp quản lý.",
                                    "need_handoff": True,
                                    "handoff_reason": "Khách yêu cầu gặp quản lý kiểm tra ca bảo hành màn hình bị sọc.",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_handoff_mock)),
    )
    t_handoff = Task(
        id="tsk_pt_handoff",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_pt_1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": question}, ensure_ascii=False),
        created_at=now,
    )
    db_session.add(t_handoff)
    db_session.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    res_ho = orch.run_account_tick(db_session, account_id=acc.id)
    assert res_ho["ok"] is False

    prof_info = get_customer_profile_for_inbox(db_session, conv.id)
    assert conv.handoff_state == HandoffState.WAITING_HUMAN.value
    from app.autosale.inbox_pro import get_effective_conversation_ai_activity

    assert get_effective_conversation_ai_activity(db_session, conv.id) is None
    assert "Khách yêu cầu gặp quản lý kiểm tra ca bảo hành màn hình bị sọc." in prof_info["paused_reason"]
    assert AI_PAUSE_PREFIX in prof_info["profile_text"]
    assert "Khách hỏi lỗi màn hình sọc sau mua" in prof_info["profile_text"]

    # Deterministic profile refresh (without 9Router key / heuristic mode) MUST preserve AI thought section
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    db_session.add(
        Message(
            id="m_pt_2",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_pt_2",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Anh gửi số máy qua Tạ Quang Bửu nhé",
            created_at=now + timedelta(seconds=10),
        )
    )
    db_session.commit()
    ref = refresh_customer_profile(db_session, conversation_id=conv.id)
    assert ref["ok"] is True
    assert AI_THOUGHT_HEADER in ref["profile_text"]
    assert "Khách yêu cầu gặp quản lý" in ref["profile_text"]

    # When AI replies successfully in a later turn, top entry clears active pause callout
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "id": "chat_resume_ok",
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "decision": "reply",
                                            "reply_text": "Dạ anh mang qua 23 ngõ 40 Tạ Quang Bửu em đón tiếp ạ!",
                                            "claims": [{"kind": "non_claim", "text": "23 ngõ 40 Tạ Quang Bửu"}],
                                            "referenced_skus": [],
                                            "ai_thought_summary": "Khách chốt lịch mang máy qua Tạ Quang Bửu.",
                                            "need_handoff": False,
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        ],
                    },
                )
            )
        ),
    )
    monkeypatch.setattr(
        "app.connectors.meta_graph.fb_page_send_messenger_reply",
        lambda db, *, recipient_psid, message, page_ref=None, account_id=None, client=None: {"ok": True, "message_id": "mid_resumed"},
    )
    conv.handoff_state = HandoffState.AI_AUTO.value
    conv.handoff_version = (conv.handoff_version or 1) + 1
    t_resume = Task(
        id="tsk_pt_resume",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_pt_2",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "Anh qua Tạ Quang Bửu nhé"}, ensure_ascii=False),
        created_at=now + timedelta(seconds=20),
    )
    db_session.add(t_resume)
    db_session.commit()

    res_ok = orch.run_account_tick(db_session, account_id=acc.id)
    assert res_ok["ok"] is True, str(res_ok)
    prof_after = get_customer_profile_for_inbox(db_session, conv.id)
    assert prof_after["paused_reason"] == ""
    assert "Khách chốt lịch mang máy qua Tạ Quang Bửu." in prof_after["profile_text"]
    assert "✓ Đã qua lượt:" in prof_after["profile_text"]


def test_inbox_renders_expanded_ai_profile_and_pause_callout(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Generator

    import app.api as api_mod
    from app.db import get_db

    monkeypatch.setattr(settings, "admin_api_token", "tok_profile_ui_test")

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            resp = client.get("/inbox", headers={"Authorization": "Bearer tok_profile_ui_test"})
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    html = resp.text
    assert "Hồ sơ &amp; nhận định tư vấn" in html
    assert 'id="pk-ai-pause-reason-box"' in html
    assert 'id="pk-expand-profile-btn"' in html
    assert 'id="pk-customer-profile-input"' in html
    assert 'rows="12"' in html
