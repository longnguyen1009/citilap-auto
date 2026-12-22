"""Offline tests for the deep cognitive Second Brain, full AI autonomy, and self-updating conversation context."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.brain.customer_profiles import (
    AI_THOUGHT_HEADER,
    OWNER_NOTE_HEADER,
    get_customer_profile_context,
    refresh_customer_profile,
    save_manual_customer_profile,
)
from app.brain.skills import list_skills, validate_description
from app.brain.vault import build_compact_wiki_map, build_deep_autonomous_brain_context, get_brain_root
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import seed_default_templates
from app.core.kpi import MessengerAIConsultant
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
from app.transport.chatwoot import ChatwootClient

DEEP_SKILL_SLUGS = (
    "tu-duy-sau-tam-ly-khach-mua",
    "phan-tich-phan-cung-chuyen-sau",
    "nghe-thuat-tu-van-kho-va-hang-sap-ve",
    "hoa-giai-ban-khoan-va-tai-chinh",
    "tu-quan-tri-ngu-canh-va-nhip-chot",
)


def _build_catalog(tmp_path: Path) -> CatalogAdapter:
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "deep_stock.csv"
    rows = [
        f"2360,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,28160000,CON_HANG,{now_iso}",
        f"2136,Legion 5 2022 Y7000P,i5-12500H/16/512/RTX 3050/2.5K 165Hz,20510000,CON_HANG,{now_iso}",
        f"3100,ThinkPad X1 Carbon Gen 11,i7-1365U/16/512/14 FHD+,21500000,SAP_VE,{now_iso}",
    ]
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )
    return CatalogAdapter(source_mode="csv", csv_path=csv_path)


def test_deep_cognitive_skills_wiki_integrity_and_unfiltered_recall() -> None:
    root = get_brain_root(None, auto_init=True)
    skills = list_skills(root)
    by_slug = {s["slug"]: s for s in skills}

    for slug in DEEP_SKILL_SLUGS:
        assert slug in by_slug, f"Missing deep cognitive skill: {slug}"
        assert by_slug[slug]["enabled"] is True
        assert by_slug[slug]["group"] == "Tư duy Sâu"
        assert len(by_slug[slug]["body"]) > 800

    for sk in skills:
        assert validate_description(sk["description"]) is None, f"Skill {sk['slug']} failed description guard"

    wiki_map = build_compact_wiki_map(root)
    assert wiki_map["broken_links"] == []
    assert (root / "wiki" / "Kien-truc-Tu-duy-Sale-Sau.md").is_file()

    # Even on short/ambiguous replies like "vâng ạ", deep cognitive skills remain visible in brain context
    ctx = build_deep_autonomous_brain_context(
        conversation_context="vâng ạ",
        persona_id="sale_3",
        max_chars=16000,
    )
    assert len(ctx) > 5000
    for slug in DEEP_SKILL_SLUGS:
        assert slug in ctx


def test_multi_turn_autonomous_thinking_and_self_updating_living_context(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_catalog(tmp_path)
    captured_payloads: list[dict[str, Any]] = []

    turn1_ctx = (
        "Khách tên Long Nguyễn, xưng anh - em.\n"
        "Nhu cầu thực tế: làm đồ họa kỹ thuật nặng, dựng CAD/SolidWorks và chơi game AAA buổi tối, cần màn hình tần số quét cao 144Hz và card RTX khỏe.\n"
        "Ngân sách mong muốn: tầm 25 triệu nhưng có thiện chí cân đối nếu đúng máy Legion Y7000 2024 ưng ý và được xem video máy thực tế.\n"
        "Mã đã trao đổi: Phương án 1 Legion 5 2024 Y7000 (SKU 2360, RTX 4060, 28.160.000đ) và Phương án 2 Y7000P 2022 (SKU 2136, 20.510.000đ).\n"
        "Tâm lý hiện tại: Khách đã thích form Y7000 2024, chỉ đang cân nhắc giữa mức giá nhỉnh hơn nhẹ và phương án ship COD về Hải Phòng.\n"
        "Hướng mở lượt sau: Nhấn mạnh mở hộp đồng kiểm Hải Phòng & hỗ trợ trả góp 0% nhẹ nhàng nếu khách chốt phương án 1."
    )
    assert len(turn1_ctx) > 650

    turn2_ctx = (
        "Khách tên Long Nguyễn, đang hỏi ship phương án 1: Legion 5 2024 Y7000 (SKU 2360, 28.160.000đ).\n"
        "Hình thức nhận: Ship COD đồng kiểm về Hải Phòng, cần quay video test ngoại hình & pin thực tế trước khi đóng gói."
    )

    turn_counter = 0

    def _mock_9router(req: httpx.Request) -> httpx.Response:
        nonlocal turn_counter
        turn_counter += 1
        body = json.loads(req.content.decode("utf-8"))
        user_json = json.loads(body["messages"][1]["content"])
        captured_payloads.append(user_json)
        if turn_counter == 1:
            payload = {
                "deep_thinking": "Khách nhắm Y7000 2024 dù tầm tiền ban đầu 25tr -> giải thích lợi ích RTX 4060 kèm phương án 2 trong tầm tiền.",
                "updated_customer_context": turn1_ctx,
                "decision": "reply",
                "reply_text": "Dạ em gửi anh Long cả hai lựa chọn, Legion 5 2024 Y7000 (28.160.000đ) cao hơn ngân sách, trong khi Legion 5 2022 Y7000P (20.510.000đ) phù hợp hơn ạ!",
                "claims": [{"sku": sku, "version": adapter.get_snapshot().items_by_sku[sku].version,
                            "text": text, "fields": ["model", "price_vnd"]} for sku, text in (
                                ("2360", "Legion 5 2024 Y7000 (28.160.000đ)"), ("2136", "Legion 5 2022 Y7000P (20.510.000đ)"))],
                "referenced_skus": ["2360", "2136"],
                "need_handoff": False,
                "handoff_reason": None,
            }
        else:
            payload = {
                "deep_thinking": "Khách quay lại nhắn rất ngắn nhưng nhờ ngữ cảnh sống mình hiểu ngay phương án 1 là SKU 2360 ship Hải Phòng.",
                "updated_customer_context": turn2_ctx,
                "claims": [{"sku": "2360", "version": adapter.get_snapshot().items_by_sku["2360"].version,
                            "text": "Legion 5 2024 Y7000", "fields": ["model"]}, {"kind": "non_claim", "text": "phương án 1"}],
                "decision": "reply",
                "reply_text": "Dạ vâng anh Long! Em kiểm tra lại chiếc Legion 5 2024 Y7000 (phương án 1) cho anh giá cao hơn mức anh dự tính. Em sẽ quay video test kỹ trước khi ship COD đồng kiểm về Hải Phòng nhé ạ!",
                "referenced_skus": ["2360"],
                "need_handoff": False,
                "handoff_reason": None,
            }
        return httpx.Response(200, json={"id": f"chat_deep_{turn_counter}", "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]})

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
            sent_texts.append(message) or {"ok": True, "message_id": f"mid_deep_{len(sent_texts) + 1}"}
        ),
    )

    now = utcnow()
    page_id = "pg_deep_brain"
    acc = Account(
        id=f"acc_meta_{page_id}",
        name="Fanpage CitiLap",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conn = ExternalConnection(
        id="conn_deep_brain",
        connector_type="meta_page",
        label="CitiLap",
        external_id=page_id,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conv = Conversation(
        id="conv_deep_brain",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=f"meta_msg:{page_id}:cust_long",
        customer_name="Long Nguyễn",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=10),
    )
    db_session.add_all([acc, conn, conv])
    db_session.add(
        Message(
            id="m_deep_1",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_deep_1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Tầm 25tr anh thích Y7000 2024, so sánh với Y7000P 2022 giúp anh để làm CAD và chơi game.",
            created_at=now,
        )
    )
    db_session.commit()

    # Pre-seed an owner-pinned note so we prove AI living context NEVER overwrites it
    save_manual_customer_profile(
        db_session,
        conversation_id=conv.id,
        profile_text=f"{OWNER_NOTE_HEADER}\nKhách VIP giới thiệu từ anh Minh Hà Nội.",
    )

    t1 = Task(
        id="tsk_deep_1",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_deep_1",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "Tầm 25tr anh thích Y7000 2024, so sánh với Y7000P 2022 giúp anh để làm CAD và chơi game."}, ensure_ascii=False),
        created_at=now,
    )
    db_session.add(t1)
    db_session.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    r1 = orch.run_account_tick(db_session, account_id=acc.id)
    assert r1["ok"] is True, str(r1)

    # Turn 1 uses lean per-customer payload (no bloated second_brain_context or regex steering field)
    assert "detected_customer_budget_vnd" not in captured_payloads[0]
    assert "second_brain_context" not in captured_payloads[0]
    assert "catalog_con_hang" not in captured_payloads[0]

    # CustomerProfile holds owner note + full self-authored AI living context (>650 chars) + deep_thinking
    prof_after_t1 = get_customer_profile_context(db_session, conv.id)
    assert "Khách VIP giới thiệu từ anh Minh Hà Nội." in prof_after_t1
    assert "Hướng mở lượt sau: Nhấn mạnh mở hộp đồng kiểm Hải Phòng" in prof_after_t1
    assert AI_THOUGHT_HEADER in prof_after_t1
    assert "lợi ích RTX 4060" in prof_after_t1

    # Deterministic refresh sweep sees last_message_id synced -> NEVER clobbers deep AI context
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    ref_res = refresh_customer_profile(db_session, conversation_id=conv.id)
    assert ref_res["status"] == "unchanged"
    assert "Hướng mở lượt sau: Nhấn mạnh mở hộp đồng kiểm Hải Phòng" in get_customer_profile_context(db_session, conv.id)

    # Turn 2: customer comes back later with a brief reply
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    db_session.add(
        Message(
            id="m_deep_2",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_deep_2",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="phương án 1 ship về Hải Phòng được không em",
            created_at=now + timedelta(hours=2),
        )
    )
    t2 = Task(
        id="tsk_deep_2",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="idem_deep_2",
        status=TaskStatus.PENDING.value,
        expected_handoff_v=conv.handoff_version,
        expected_context_v=conv.context_version,
        expected_policy_v=adapter.policy_version,
        payload_json=json.dumps({"customer_text": "phương án 1 ship về Hải Phòng được không em"}, ensure_ascii=False),
        created_at=now + timedelta(hours=2),
    )
    db_session.add(t2)
    db_session.commit()

    r2 = orch.run_account_tick(db_session, account_id=acc.id)
    assert r2["ok"] is True, str(r2)

    # Turn 2 received the FULL living_conversation_context (not clipped at 600 chars) WITHOUT duplicating it inside chronological_transcript
    living_ctx_in_t2 = captured_payloads[1]["customer_memory"]["living_conversation_context"]
    assert "Hướng mở lượt sau: Nhấn mạnh mở hộp đồng kiểm Hải Phòng" in living_ctx_in_t2
    transcript_str_t2 = "\n".join(captured_payloads[1]["chronological_transcript"])
    assert "Hướng mở lượt sau: Nhấn mạnh mở hộp đồng kiểm Hải Phòng" not in transcript_str_t2

    # Turn 2 evolved living context into Turn 2's updated_customer_context while still keeping owner note
    prof_after_t2 = get_customer_profile_context(db_session, conv.id)
    assert "Khách VIP giới thiệu từ anh Minh Hà Nội." in prof_after_t2
    assert "đang hỏi ship phương án 1" in prof_after_t2


def test_messenger_ai_consultant_uses_autonomous_brain_and_updates_context(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_default_templates(db_session)
    adapter = _build_catalog(tmp_path)

    def _mock_9r(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chat_kpi_auto_1",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "deep_thinking": "Khách hỏi ThinkPad X1 sắp về nên báo đúng thông số SAP_VE để giữ khách.",
                                    "updated_customer_context": "Khách quan tâm ThinkPad X1 Carbon Gen 11 (SAP_VE SKU 3100).",
                                    "decision": "reply",
                                    "reply_text": "Dạ mẫu ThinkPad X1 Carbon Gen 11 bên em đang về lô mới, em sẽ xác nhận lại giá khi có hàng ạ!",
                                    "claims": [{"sku": "3100", "version": adapter.get_snapshot().items_by_sku["3100"].version,
                                                "text": "ThinkPad X1 Carbon Gen 11 bên em đang về", "fields": ["model", "status"],
                                                "status": "SAP_VE"}],
                                    "referenced_skus": ["3100"],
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
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_9r)),
    )

    acc = Account(
        id="acc_kpi_auto",
        name="Personal Sale",
        persona_id="sale_2",
        channel_type=ChannelType.PERSONAL.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conv = Conversation(
        id="conv_kpi_auto",
        channel_type=ChannelType.PERSONAL.value,
        account_id=acc.id,
        external_thread_id="th_kpi_auto",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv])
    db_session.commit()

    consultant = MessengerAIConsultant(catalog_adapter=adapter, chatwoot_client=ChatwootClient(dry_run=True))
    res = consultant.handle_customer_turn(
        db_session,
        conversation_id=conv.id,
        customer_text="Shop có X1 Carbon Gen 11 sắp về ko?",
    )
    assert res["action"] == "AI_AUTO_TASK_QUEUED"
    assert "ThinkPad X1 Carbon Gen 11 bên em đang về" in res["rendered_text"]

    prof_txt = get_customer_profile_context(db_session, conv.id)
    assert "Chưa gửi" in prof_txt
    assert not get_customer_profile_context(db_session, conv.id, include_activity=False)
    assert "Khách quan tâm ThinkPad X1 Carbon Gen 11 (SAP_VE SKU 3100)." in prof_txt
    assert "báo đúng thông số SAP_VE để giữ khách" in prof_txt

@pytest.mark.parametrize(
    ("request_text", "reply", "skus", "route"),
    [
        ("Y7000 2024", "Anh muốn so Legion 5 2024 Y7000 với Legion 5 2022 Y7000P không?", ["2360", "2136"], "auto"),
        ("Chốt phương án 1", "", [], "handoff"),
        ("Shop có X1 Carbon Gen 11 sắp về ko?", "Em xác nhận khi hàng về nhé", ["3100"], "auto"),
        ("Tầm 25tr thích Y7000 2024", "Y7000 2024 giá 28.160.000đ", ["2360"], "draft"),
        ("Tầm 25tr", "Anh dùng máy cho công việc gì?", [], "auto"),
        ("Còn không?", "Để em kiểm tra", ["unknown"], "blocked"),
    ],
)
def test_v35_provider_routing(db_session, tmp_path, monkeypatch, request_text, reply, skus, route):
    """The model chooses the route. References must come from the supplied catalog."""
    adapter = _build_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_test_key")
    monkeypatch.setattr(settings, "ninerouter_select_model", "citilap-pool")
    items = adapter.get_snapshot().items_by_sku
    claims = [{"sku": s, "version": items[s].version, "text": items[s].model_name if len(skus) > 1 else reply,
               "fields": ["model", "price_vnd"] if "đ" in reply else ["model"]} for s in skus if s in items]
    data = json.dumps({"decision": route if route in ("draft", "handoff") else "reply", "reply_text": reply, "claims": claims, "referenced_skus": skus, "draft_only": route == "draft",
                       "need_handoff": route == "handoff"})

    def provider(req):
        return httpx.Response(200, json={"id": "qa", "choices": [{"message": {"content": data}}]})

    monkeypatch.setattr(StatelessAIOrchestrator, "_make_http_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(provider)))
    ok, output, reason = StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db_session, account_id="acc_sale_1", entity_id="qa", persona_id="sale_1",
        customer_text=request_text, catalog_adapter=adapter,
    )
    if route == "blocked":
        assert not ok and output is None and reason == "BLOCKED_UNKNOWN_SKU"
    else:
        assert ok and output["quality"]["route"] == route
        assert output["draft_only"] is (route == "draft")
        assert output["reply_text"] == reply
        assert set(output["referenced_skus"] + output["sap_ve_skus"]) == set(skus)
        for sku, fingerprint in output["catalog_snapshot_map"].items():
            assert fingerprint == adapter.get_snapshot().items_by_sku[sku].commercial_fingerprint()
