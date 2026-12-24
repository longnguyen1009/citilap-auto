"""Offline tests for full-autonomy 9Router chat with unfiltered catalog & post-LLM Truth Guardrail."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import seed_default_templates, validate_autonomous_chat_reply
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


def _build_full_catalog(tmp_path: Path) -> CatalogAdapter:
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "full_stock.csv"
    rows = [
        f"1972,Dell Latitude 7320 Detachable,i7 1180G7/16/512/13 FHD Touch,12000000,CON_HANG,{now_iso}",
        f"2332,Legion 5 2021 R7000P,R5-5600H/16/512/3050Ti/165Hz,17470000,CON_HANG,{now_iso}",
        f"2360,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,28160000,CON_HANG,{now_iso}",
        f"2275,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,29160000,CON_HANG,{now_iso}",
    ]
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )
    return CatalogAdapter(source_mode="csv", csv_path=csv_path)


@pytest.mark.parametrize("mode", ["inherit", "pilot", "review"])
def test_autonomous_chat_sends_unfiltered_catalog_and_dispatches_natural_reply(
    mode: str,
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_full_catalog(tmp_path)
    captured_payloads: list[dict[str, Any]] = []

    def _mock_9router_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_json = json.loads(body["messages"][1]["content"])
        captured_payloads.append(user_json)
        return httpx.Response(
            200,
            json={
                "id": "chat_9r_auto_1",
                "usage": {"prompt_tokens": 350, "completion_tokens": 90},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": (
                                        "Dạ sẵn hàng anh ơi! Em còn Legion 5 2024 Y7000 "
                                        "(i7-13650HX / RAM 24GB / SSD 512GB / RTX 4060 / 144Hz) "
                                        "giá 28.160.000đ cực mượt ạ. Anh nhắn em gửi video máy thật "
                                        "hoặc ghé showroom test trực tiếp nhé!"
                                    ),
                                    "referenced_skus": ["2360"],
                                    "claims": [{"text": "Legion 5 2024 Y7000 (i7-13650HX / RAM 24GB / SSD 512GB / RTX 4060 / 144Hz) giá 28.160.000đ",
                                                "sku": "2360", "version": adapter.get_snapshot().items_by_sku["2360"].version,
                                                "fields": ["model", "specs", "price_vnd", "status"], "status": "CON_HANG"}],
                                    "need_handoff": False,
                                    "handoff_reason": None,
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
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_9router_handler)),
    )

    sent_texts: list[str] = []
    monkeypatch.setattr(
        "app.connectors.meta_graph.fb_page_send_messenger_reply",
        lambda db, *, recipient_psid, message, page_ref=None, account_id=None, client=None: (
            sent_texts.append(message) or {"ok": True, "message_id": "mid_auto_y7000"}
        ),
    )

    now = utcnow()
    page_id = "pg_auto_9r"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap Ultrabook",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_auto_9r",
        connector_type="meta_page",
        label="CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv = Conversation(
        id="conv_auto_9r",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_9r",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=5),
    )
    db_session.add_all([acc, conn, conv])
    db_session.add(
        Message(
            id="m_auto_cust_1",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_auto_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Y7000 2024 còn ko ạ",
            created_at=now,
        )
    )
    from app.autosale.inbox_control import configure
    from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation

    db_session.flush()
    configure(db_session, acc.id, mode, "default")
    monkeypatch.setattr(settings, "current_policy_version", adapter.policy_version)
    queued = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=conv.id,
        customer_text="Y7000 2024 còn ko ạ",
        catalog_adapter=adapter,
        commit=True,
    )
    if mode == "review":
        from app.core.models import ConversationInboxState

        assert not sent_texts
        assert queued["ok"] is True
        assert db_session.query(Task).filter_by(conversation_id=conv.id, origin=TaskOrigin.AI.value).count() == 0
        assert conv.handoff_state == HandoffState.AI_AUTO.value
        draft = db_session.query(ConversationInboxState).filter_by(conversation_id=conv.id).one()
        assert "28.160.000đ" in draft.ai_draft_text
        return
    assert queued["action"] == "AI_AUTO_TASK_QUEUED"
    task = db_session.get(Task, queued["task_id"])

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    res = orch.run_account_tick(db_session, account_id=acc.id)
    assert res["ok"] is True, (res, task.error_message)
    assert res["action"] == "EXECUTED_CONNECTOR_REPLY"

    # Small local catalogs fit inline. All sellable SKUs remain visible without keyword filtering.
    assert len(captured_payloads) == 1
    inline = captured_payloads[0]["catalog"]
    assert {item["sku"] for item in inline} == {"1972", "2332", "2360", "2275"}
    assert all(item["catalog_image_count"] == 0 for item in inline)
    assert "second_brain_context" not in captured_payloads[0]

    # Natural 9Router reply went directly to customer without rigid template wrapping
    assert len(sent_texts) == 1
    assert "Dạ sẵn hàng anh ơi!" in sent_texts[0]
    assert "28.160.000đ" in sent_texts[0]

    db_session.expire_all()
    done_task = db_session.get(Task, task.id)
    assert done_task is not None and done_task.status == TaskStatus.SUCCEEDED.value
    assert json.loads(done_task.referenced_skus_json) == ["2360"]

    if mode == "pilot":
        from app.autosale.followups import process_due_followups, schedule_followups_for_conversation
        from app.core.kpi import tag_conversation_sales_outcome

        first, second = sorted(schedule_followups_for_conversation(
            db_session, conversation_id=conv.id), key=lambda row: row.step_number)
        first.due_at = utcnow() - timedelta(minutes=1)
        db_session.commit()
        result = process_due_followups(db_session, catalog_adapter=adapter, autonomous_send=True)
        db_session.refresh(first)
        assert first.status == "DRAFT_CREATED", result
        tag_conversation_sales_outcome(db_session, conversation_id=conv.id, outcome="WON", order_code="TEST-V5")
        db_session.refresh(second)
        assert second.status.startswith("CANCELLED")
        assert len(sent_texts) == 1



def test_autonomous_truth_guardrail_blocks_hallucinated_price_and_allows_no_sku_chat(
    tmp_path: Path,
) -> None:
    adapter = _build_full_catalog(tmp_path)

    # 1. Valid reply referencing SKU 2360 with real price 28.160.000đ -> PASS
    ok_res = validate_autonomous_chat_reply(
        reply_text="Dạ em gửi mẫu Legion 5 2024 Y7000 giá 28.160.000đ đang sẵn hàng ạ!",
        referenced_skus=["2360"],
        catalog_adapter=adapter,
    )
    assert ok_res.passed is True
    assert ok_res.referenced_skus == ["2360"]
    assert "2360" in ok_res.catalog_snapshot_map

    # 2. LLM invents fake price 19.990.000đ for SKU 2360 -> BLOCKED
    bad_price = validate_autonomous_chat_reply(
        reply_text="Dạ mẫu Legion 5 2024 Y7000 giá ưu đãi chỉ 19.990.000đ ạ!",
        referenced_skus=["2360"],
        catalog_adapter=adapter,
    )
    assert bad_price.passed is False
    assert "BLOCKED_HALLUCINATED_PRICE" in (bad_price.failure_reason or "")

    # 3. Greeting / out-of-stock chat with no SKUs and no invented price -> PASS
    greeting_res = validate_autonomous_chat_reply(
        reply_text="Dạ vâng ạ, anh cần xem máy lúc nào cứ nhắn em chuẩn bị sẵn nhé!",
        referenced_skus=[],
        catalog_adapter=adapter,
    )
    assert greeting_res.passed is True
    assert greeting_res.referenced_skus == []

    # 4. No SKU cited yet AI invents a price 25tr -> BLOCKED
    sneaky_res = validate_autonomous_chat_reply(
        reply_text="Dạ bên em có mẫu tầm 25tr dùng rất ngon ạ!",
        referenced_skus=[],
        catalog_adapter=adapter,
    )
    assert sneaky_res.passed is False
    assert "BLOCKED_HALLUCINATED_PRICE" in (sneaky_res.failure_reason or "")

    # 5. Real-world budget gap case: customer stated `25tr`, AI quotes Y7000 2024 (28.160.000đ),
    # calculates the exact 3.160.000đ gap, AND recommends Y7000P 2022 at 20.510.000đ -> PASS!
    csv_text = (tmp_path / "full_stock.csv").read_text(encoding="utf-8")
    now_iso = datetime.now(UTC).isoformat()
    (tmp_path / "full_stock.csv").write_text(
        csv_text + f"2136,Legion 5 2022 Y7000P,i5-12500H/16/512/RTX 3050/2.5K 165Hz,20510000,CON_HANG,{now_iso}\n",
        encoding="utf-8",
    )
    adapter.prepare_snapshot(force_refresh=True)
    gap_res = validate_autonomous_chat_reply(
        reply_text=(
            "Dạ với tầm 25tr của anh, chiếc Legion 5 2024 Y7000 anh thích đang có giá chuẩn 28.160.000đ "
            "(nhỉnh hơn tầm 3.160.000đ nhưng có trả góp 0% rất nhẹ). Hoặc gọn trong tầm 25tr em có "
            "Legion 5 2022 Y7000P giá 20.510.000đ ạ!"
        ),
        referenced_skus=["2360", "2136"],
        catalog_adapter=adapter,
        customer_context_text="tầm 25tr nhé, m thích mã Y7000 2024",
    )
    assert gap_res.passed is True, gap_res.failure_reason

    # A valid budget gap cannot be relabelled as the laptop price.
    for quote in ("Giá bán 3.160.000đ", "Giá máy là 25tr"):
        blocked = validate_autonomous_chat_reply(
            reply_text=quote,
            referenced_skus=["2360"],
            catalog_adapter=adapter,
            customer_context_text="tầm 25tr nhé, m thích mã Y7000 2024",
        )
        assert not blocked.passed
        assert "BLOCKED_HALLUCINATED_PRICE" in (blocked.failure_reason or "")
    assert set(gap_res.referenced_skus) == {"2360", "2136"}


def test_autonomous_self_correction_retry_and_ai_auto_retention_on_error(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_full_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_test_key")
    monkeypatch.setattr(settings, "ninerouter_select_model", "citilap-pool")

    calls = 0

    def _retry_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            # First turn returns empty reply_text -> triggers 1 automatic self-correction turn
            content = json.dumps(
                {
                    "decision": "reply",
                    "reply_text": "",
                    "referenced_skus": ["2360"],
                    "need_handoff": False,
                },
                ensure_ascii=False,
            )
        else:
            content = json.dumps(
                {
                    "decision": "reply",
                    "reply_text": "Dạ em gửi lại thông tin mẫu Legion 5 2024 Y7000 giá 28.160.000đ, cao hơn mức anh dự tính ạ!",
                    "claims": [{"text": "Legion 5 2024 Y7000 giá 28.160.000đ", "sku": "2360",
                                "version": adapter.get_snapshot().items_by_sku["2360"].version, "fields": ["model", "price_vnd"]}],
                    "referenced_skus": ["2360"],
                    "ai_thought_summary": "Khách thích Y7000 2024 tầm 25tr, báo giá chuẩn + giữ suất.",
                    "need_handoff": False,
                },
                ensure_ascii=False,
            )
        return httpx.Response(200, json={"id": f"chat_retry_{calls}", "choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_retry_handler)),
    )
    sent_texts: list[str] = []
    monkeypatch.setattr(
        "app.connectors.meta_graph.fb_page_send_messenger_reply",
        lambda db, *, recipient_psid, message, page_ref=None, account_id=None, client=None: (
            sent_texts.append(message) or {"ok": True, "message_id": "mid_retry_ok"}
        ),
    )

    now = utcnow()
    page_id = "pg_retry_9r"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_retry_9r",
        connector_type="meta_page",
        label="CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv = Conversation(
        id="conv_retry_9r",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_r",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=2),
    )
    t1 = Task(
        id="tsk_retry_1",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_retry_1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "tầm 25tr nhé, m thích mã Y7000 2024"}, ensure_ascii=False),
        created_at=now,
    )
    db_session.add_all([acc, conn, conv, t1])
    db_session.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    r1 = orch.run_account_tick(db_session, account_id=acc.id)
    assert r1["ok"] is True, str(r1)
    assert calls == 2
    assert "28.160.000đ" in sent_texts[0]

    # Now simulate transient 503 error: conversation MUST remain AI_AUTO (not dumped to WAITING_HUMAN)
    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503, text="busy"))),
    )
    t2 = Task(
        id="tsk_retry_503",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_retry_503",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "còn cấu hình nào nữa ko"}, ensure_ascii=False),
        created_at=now + timedelta(seconds=5),
    )
    db_session.add(t2)
    db_session.commit()
    orch.run_account_tick(db_session, account_id=acc.id)
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
