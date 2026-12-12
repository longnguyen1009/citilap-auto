"""Offline regression for visible handoff when automatic reply cannot be prepared."""
import json

from app.core.engine import set_stop_all
from app.core.models import (
    Account, AccountStatus, ChannelType, Conversation, HandoffState,
    MessengerMode, SyncState, Task, TaskOrigin, TaskStatus, TaskType, utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.config import settings


def test_empty_catalog_hands_auto_conversation_to_sale(db_session, catalog_fixture, monkeypatch):
    import app.connectors.meta_graph as meta

    monkeypatch.setattr(catalog_fixture, "get_sellable_items", lambda **kw: [])
    sent_texts: list[str] = []
    monkeypatch.setattr(
        meta,
        "fb_page_send_messenger_reply",
        lambda *a, **kw: (sent_texts.append(str(kw.get("message") or "")) or {"ok": True, "message_id": "mid_oos_qa_1"}),
    )
    set_stop_all(db_session, enabled=False, actor="test")
    account = Account(
        id="acc_meta_qa_ai", name="QA", channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value, stop_flag=False, persona_id="sale_1",
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    db_session.add(account)
    db_session.flush()
    conv = Conversation(
        id="qa_ai_error", account_id=account.id, channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:qa:qa_customer", handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1, context_version=1, sync_state=SyncState.READY.value, created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    task = Task(
        id="qa_ai_error_task", account_id=account.id, conversation_id=conv.id,
        origin=TaskOrigin.AI.value, type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value, priority=5, idempotency_key="qa_ai_error_task",
        expected_handoff_v=1, expected_context_v=1, expected_policy_v=settings.current_policy_version,
        payload_json=json.dumps({"customer_text": "Mình cần laptop văn phòng"}), created_at=utcnow(),
    )
    db_session.add(task)
    db_session.commit()
    res = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=account.id)
    assert res["ok"] is True
    db_session.refresh(conv)
    db_session.refresh(task)
    assert task.status == TaskStatus.SUCCEEDED.value
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert len(sent_texts) == 1
    assert "tạm hết" in sent_texts[0].lower()


def _seed_ai_auto_task(db_session, *, suffix: str, customer_text: str = "Mình cần laptop văn phòng"):
    set_stop_all(db_session, enabled=False, actor="test")
    acc = Account(
        id=f"acc_meta_r3_{suffix}",
        name=f"QA {suffix}",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        persona_id="sale_1",
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    db_session.add(acc)
    db_session.flush()
    conv = Conversation(
        id=f"conv_r3_{suffix}",
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id=f"meta_msg:pg_{suffix}:cust_{suffix}",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add(conv)
    db_session.flush()
    task = Task(
        id=f"tsk_r3_{suffix}",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value,
        priority=5,
        idempotency_key=f"tsk_r3_{suffix}",
        expected_handoff_v=1,
        expected_context_v=1,
        expected_policy_v=settings.current_policy_version,
        payload_json=json.dumps({"customer_text": customer_text}),
        created_at=utcnow(),
    )
    db_session.add(task)
    db_session.commit()
    return acc, conv, task


def test_ai_provider_fail_and_guardrail_fail_handoff_to_waiting_human_and_unread(
    db_session, catalog_fixture, monkeypatch
):
    from app.ai.client import StatelessAIOrchestrator
    from app.autosale.inbox_pro import get_inbox_states_map

    # 1. Provider failure -> CANCELLED_STALE + WAITING_HUMAN + unread
    acc1, conv1, t1 = _seed_ai_auto_task(db_session, suffix="prov")
    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "execute_stateless_workflow",
        lambda self, *a, **kw: (False, None, "PROVIDER_HTTP_503"),
    )
    res1 = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc1.id)
    assert res1["ok"] is False
    db_session.refresh(conv1)
    db_session.refresh(t1)
    assert conv1.handoff_state == HandoffState.WAITING_HUMAN.value
    assert t1.status == TaskStatus.CANCELLED_STALE.value
    assert "PROVIDER_HTTP_503" in (t1.error_message or "")
    ist1 = get_inbox_states_map(db_session, [conv1.id]).get(conv1.id) or {}
    assert ist1.get("is_unread") is True

    # 2. Guardrail rejection (unknown SKU / forbidden output) -> CANCELLED_STALE + WAITING_HUMAN + unread
    acc2, conv2, t2 = _seed_ai_auto_task(db_session, suffix="guard")
    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "execute_stateless_workflow",
        lambda self, *a, **kw: (
            True,
            {
                "need_handoff": False,
                "intro_template_id": "tpl_s1_chat_intro_1",
                "outro_template_id": "tpl_s1_chat_outro_1",
                "recommended_skus": ["SKU-HALLUCINATED-999"],
            },
            "mock_ok",
        ),
    )
    res2 = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc2.id)
    assert res2["ok"] is False
    db_session.refresh(conv2)
    db_session.refresh(t2)
    assert conv2.handoff_state == HandoffState.WAITING_HUMAN.value
    assert t2.status == TaskStatus.CANCELLED_STALE.value
    assert "GUARDRAIL_BLOCKED" in (t2.error_message or "")
    ist2 = get_inbox_states_map(db_session, [conv2.id]).get(conv2.id) or {}
    assert ist2.get("is_unread") is True


def test_ai_error_during_slow_llm_does_not_overwrite_human_takeover_or_newer_context(
    db_session, catalog_fixture, monkeypatch
):
    from app.ai.client import StatelessAIOrchestrator
    from app.core.engine import commit_takeover

    # Case A: Sale takes over to HUMAN_ACTIVE while slow LLM is running, then LLM fails -> MUST stay HUMAN_ACTIVE!
    acc1, conv1, t1 = _seed_ai_auto_task(db_session, suffix="takeover")

    def _slow_fail_after_takeover(self, session, *a, **kw):
        commit_takeover(session, conversation_id=conv1.id, actor="sale_human")
        return False, None, "PROVIDER_TIMEOUT"

    monkeypatch.setattr(StatelessAIOrchestrator, "execute_stateless_workflow", _slow_fail_after_takeover)
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc1.id)
    db_session.refresh(conv1)
    db_session.refresh(t1)
    assert conv1.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert t1.status == TaskStatus.CANCELLED_STALE.value

    # Case B: Customer sends newer message (context_version increments) while slow LLM runs, then LLM fails -> MUST NOT clobber AI_AUTO!
    acc2, conv2, t2 = _seed_ai_auto_task(db_session, suffix="stale_ctx")

    def _slow_fail_after_new_msg(self, session, *a, **kw):
        c_row = session.get(Conversation, conv2.id)
        assert c_row is not None
        c_row.context_version += 1
        session.commit()
        return False, None, "PROVIDER_TIMEOUT"

    monkeypatch.setattr(StatelessAIOrchestrator, "execute_stateless_workflow", _slow_fail_after_new_msg)
    AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc2.id)
    db_session.refresh(conv2)
    db_session.refresh(t2)
    assert conv2.handoff_state == HandoffState.AI_AUTO.value
    assert conv2.context_version == 2
    assert t2.status == TaskStatus.CANCELLED_STALE.value


def test_ai_auto_success_branch_still_sends_and_ai_draft_error_clears_stale_draft(
    db_session, catalog_fixture, monkeypatch
):
    import app.connectors.meta_graph as meta
    from app.autosale.inbox_pro import (
        get_inbox_states_map,
        save_conversation_ai_draft,
        trigger_ai_for_inbound_conversation,
    )

    # 1. AI_AUTO success path remains intact
    acc, conv, task = _seed_ai_auto_task(db_session, suffix="ok", customer_text="Mình tìm Dell Latitude 5420")
    monkeypatch.setattr(meta, "fb_page_send_messenger_reply", lambda *a, **kw: {"ok": True, "message_id": "mid_ai_ok_1"})
    res = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture).run_account_tick(db_session, account_id=acc.id)
    assert res["ok"] is True
    db_session.refresh(conv)
    db_session.refresh(task)
    assert task.status == TaskStatus.SUCCEEDED.value
    assert conv.handoff_state == HandoffState.AI_AUTO.value

    # 2. AI_DRAFT failure clears any old stale draft instead of leaving it shown as fresh
    conv.handoff_state = HandoffState.AI_DRAFT.value
    conv.handoff_version += 1
    db_session.commit()
    save_conversation_ai_draft(db_session, conv.id, draft_text="Nháp cũ không còn đúng", context_version=1, commit=True)

    monkeypatch.setattr(catalog_fixture, "is_stale", lambda *a, **kw: True)
    res_draft = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=conv.id,
        customer_text="Hỏi mẫu khác",
        catalog_adapter=catalog_fixture,
        commit=True,
    )
    assert res_draft["ok"] is False
    assert res_draft.get("error")
    ist = get_inbox_states_map(db_session, [conv.id]).get(conv.id) or {}
    assert ist.get("ai_draft_text") == ""


def test_guardrail_warranty_copy_preserves_note_and_never_leaks_policy_version(db_session):
    from app.catalog.adapter import CatalogAdapter
    from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

    adapter = CatalogAdapter(policy_version="policy_v1.0")
    adapter.set_snapshot_from_rows(
        [
            {
                "sku": "SKU-NO-WARRANTY",
                "model_name": "Honor MagicBook X14",
                "specs_summary": "i5 / 16GB / 512GB",
                "price_vnd": "18850000",
                "status": "CON_HANG",
                "image_urls": "",
                "warranty_note": "",
                "battery_test": None,
                "source_updated_at": "2026-11-29T08:00:00+07:00",
            },
            {
                "sku": "SKU-WITH-WARRANTY",
                "model_name": "Dell Latitude 5420",
                "specs_summary": "i5-1135G7 / 16GB / 256GB",
                "price_vnd": "10500000",
                "status": "CON_HANG",
                "image_urls": "",
                "warranty_note": "BH 6 tháng",
                "battery_test": None,
                "source_updated_at": "2026-11-29T08:00:00+07:00",
            },
        ],
        policy_version="policy_v1.0",
    )
    allowed = get_allowed_template_ids(db_session, persona_id="sale_1", task_type="chat")
    intro_id = next(k for k, v in allowed.items() if v.slot_type == "INTRO" and "{customer_budget_str}" not in v.text_template)
    outro_id = next(k for k, v in allowed.items() if v.slot_type == "OUTRO" and v.need_tag != "battery_tested")

    def _ai_payload(skus: list[str]) -> dict:
        return {
            "intent": "BUY_CONSULT",
            "lead_score": 85,
            "recommended_skus": skus,
            "intro_template_id": intro_id,
            "outro_template_id": outro_id,
            "customer_budget_vnd": None,
            "need_handoff": False,
            "handoff_reason": None,
        }

    # Empty warranty_note: must NOT leak policy_v1.0 or invent warranty months/claims
    res_empty = render_and_validate_ai_output(
        ai_output=_ai_payload(["SKU-NO-WARRANTY"]),
        allowed_templates=allowed,
        catalog_adapter=adapter,
        customer_source_text="Em xem Honor MagicBook X14",
    )
    assert res_empty.passed is True
    assert res_empty.rendered_text is not None
    assert "policy_v1.0" not in res_empty.rendered_text
    assert "BH theo" not in res_empty.rendered_text
    assert "BH chuẩn" not in res_empty.rendered_text
    assert "Honor MagicBook X14" in res_empty.rendered_text
    assert "18.850.000đ" in res_empty.rendered_text
    # Internal policy_version remains intact on CatalogSnapshot
    assert adapter.get_snapshot().policy_version == "policy_v1.0"
    assert "SKU-NO-WARRANTY" in res_empty.catalog_snapshot_map

    # Compact length path with empty warranty_note must also not invent "BH chuẩn"
    res_compact = render_and_validate_ai_output(
        ai_output=_ai_payload(["SKU-NO-WARRANTY"]),
        allowed_templates=allowed,
        catalog_adapter=adapter,
        customer_source_text="Em xem Honor MagicBook X14",
        max_length=20,
    )
    assert res_compact.passed is True
    assert res_compact.rendered_text is not None
    assert "policy_v1.0" not in res_compact.rendered_text
    assert "BH chuẩn" not in res_compact.rendered_text

    # Present warranty_note: preserved verbatim
    res_present = render_and_validate_ai_output(
        ai_output=_ai_payload(["SKU-WITH-WARRANTY"]),
        allowed_templates=allowed,
        catalog_adapter=adapter,
        customer_source_text="Em xem Dell 5420",
    )
    assert res_present.passed is True
    assert res_present.rendered_text is not None
    assert "BH 6 tháng" in res_present.rendered_text
    assert "policy_v1.0" not in res_present.rendered_text
