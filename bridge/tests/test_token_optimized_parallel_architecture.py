"""Offline contracts for AI tools, cache telemetry, model routing and parallel Inbox delivery."""
from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.ai.chat_tools import build_shared_autonomous_system_prompt
from app.ai.client import StatelessAIOrchestrator, resolve_9router_models_for_conversation
from app.autosale.inbox_pro import (
    build_conversation_history_with_profile,
    build_living_customer_memory,
    trigger_ai_for_inbound_conversation,
)
from app.brain.customer_profiles import get_customer_profile_context
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.kpi import compute_business_kpi_report
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    SystemFlag,
    Task,
    TaskSchedule,
    TaskStatus,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import make_engine


def _build_119_sku_catalog(tmp_path: Path) -> CatalogAdapter:
    """Create a realistic 119-configuration catalog matching production scale."""
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "prod_119_catalog.csv"
    rows = [
        f"DL-7320,Dell Latitude 7320 Carbon,i7-1185G7 / RAM 16GB / SSD 512GB / 13.3 FHD,14500000,CON_HANG,https://images.citilap.vn/dl7320.jpg,BH 12 tháng,Pin ~5.5h,{now_iso}",
        f"HW-14S,Huawei MateBook 14s,i5-12500H / RAM 16GB / SSD 512GB / 14.2 2.5K 90Hz,15200000,CON_HANG,https://images.citilap.vn/hw14s.jpg,BH 12 tháng,Pin ~6h,{now_iso}",
        f"TP-X1G10,Lenovo ThinkPad X1 Carbon Gen 10,i7-1260P / RAM 16GB / SSD 512GB / 14 FHD+,16800000,SAP_VE,,BH 12 tháng,,{now_iso}",
    ]
    brands = [
        ("Dell Latitude", "i5-1145G7 / RAM 16GB / SSD 256GB / 14 FHD"),
        ("Lenovo ThinkPad", "i7-1165G7 / RAM 16GB / SSD 512GB / 14 FHD"),
        ("Asus ZenBook", "Ryzen 7 5800U / RAM 16GB / SSD 512GB / 14 OLED"),
        ("HP EliteBook", "i5-1235U / RAM 16GB / SSD 512GB / 14 FHD+"),
        ("Lenovo Legion", "i7-13650HX / RAM 24GB / SSD 512GB / RTX 4060"),
    ]
    for idx in range(4, 120):
        b_name, spec = brands[idx % len(brands)]
        price = 10_500_000 + (idx * 150_000)
        st = "SAP_VE" if idx % 9 == 0 else "CON_HANG"
        rows.append(
            f"SKU-{idx:03d},{b_name} Series {2021 + (idx % 4)} #{idx},{spec},{price},{st},https://images.citilap.vn/{idx}.jpg,BH 6 tháng,Pin tốt,{now_iso}"
        )
    header = "sku,model_name,specs_summary,price_vnd,status,image_urls,warranty_note,battery_test,source_updated_at\n"
    csv_path.write_text(header + "\n".join(rows) + "\n", encoding="utf-8")
    return CatalogAdapter(source_mode="csv", csv_path=csv_path)


def test_prompt_caching_prefix_invariance_token_savings_and_cached_tokens_kpi(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Proves:
    1) Shared `system` prefix (`messages[0]`) is 100% byte-identical across different customers.
    2) Even with 119 SKUs in stock and 30 past messages, an 'oke' turn sends <= 8 recent messages,
       zero duplicate profile and no full catalog.
    3) `cached_tokens` from 9Router `prompt_tokens_details.cached_tokens` flows into `AuditLog` & KPI report.
    """
    adapter = _build_119_sku_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_cache_test")
    monkeypatch.setattr(settings, "ninerouter_select_model", "gpt-4o-mini")

    captured_bodies: list[dict[str, Any]] = []

    def _mock_9r(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "id": f"cache_run_{len(captured_bodies)}",
                "usage": {
                    "prompt_tokens": 2400,
                    "completion_tokens": 90,
                    "prompt_tokens_details": {"cached_tokens": 1800},
                },
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": "Dạ vâng anh, ngày mai em gửi ảnh chi tiết chiếc Dell 7320 cho anh xem nhé!",
                                    "claims": [{"kind": "non_claim", "text": "Dell 7320"}],
                                    "referenced_skus": [],
                                    "updated_customer_context": "Khách cần laptop mỏng nhẹ 15tr. Đã tư vấn Dell 7320 và Huawei 14s. Hẹn mai gửi ảnh Dell.",
                                    "ai_thought_summary": "Khách xác nhận 'oke', giữ hẹn gửi ảnh Dell.",
                                    "draft_only": False,
                                    "need_handoff": False,
                                    "handoff_reason": None,
                                    "opt_out": False,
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
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_9r)),
    )

    acc = Account(
        id="acc_meta_cache",
        name="Fanpage CitiLap",
        persona_id="sale_1",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    c1 = Conversation(
        id="conv_long_nguyen",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:pg1:long",
        customer_name="Long Nguyễn",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    c2 = Conversation(
        id="conv_other_customer",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:pg1:other",
        customer_name="Trần Bình",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([acc, c1, c2])
    base_ts = utcnow() - timedelta(hours=1)
    # Insert 30 historical messages for Long Nguyễn
    for i in range(30):
        db_session.add(
            Message(
                id=f"m_hist_{i:02d}",
                conversation_id=c1.id,
                account_id=acc.id,
                channel_type=ChannelType.FANPAGE.value,
                external_msg_id=f"ext_h_{i:02d}",
                sender_origin=SenderOrigin.CUSTOMER.value if i % 2 == 0 else SenderOrigin.AI.value,
                content_text=f"Tin nhắn trao đổi thứ {i} về laptop văn phòng mỏng nhẹ.",
                created_at=base_ts + timedelta(minutes=i),
            )
        )
    db_session.commit()

    ai = StatelessAIOrchestrator()
    for conv_obj, msg_txt in ((c1, "oke"), (c2, "shop mở cửa tới mấy giờ ạ?")):
        recent = (
            db_session.query(Message)
            .filter(Message.conversation_id == conv_obj.id)
            .order_by(Message.created_at.desc())
            .limit(settings.ai_recent_messages_limit)
            .all()
        )
        hist = build_conversation_history_with_profile(db_session, conv_obj.id, recent, include_profile=False)
        mem = build_living_customer_memory(db_session, conv_obj)
        ok, out, _info = ai.execute_autonomous_chat_reply(
            db_session,
            account_id=acc.id,
            entity_id=conv_obj.id,
            persona_id="sale_1",
            customer_text=msg_txt,
            catalog_adapter=adapter,
            conversation_history=hist,
            customer_memory=mem,
        )
        assert ok is True and out is not None

    # 1. Shared static system prefix & tool schemas are 100% identical across both customers
    assert captured_bodies[0]["messages"][0]["content"] == captured_bodies[1]["messages"][0]["content"]
    assert captured_bodies[0]["tools"] == captured_bodies[1]["tools"]
    assert build_shared_autonomous_system_prompt("sale_1") == captured_bodies[0]["messages"][0]["content"]

    # 2. Per-customer payload for Long Nguyễn has <= 8 recent messages and NO catalog/second_brain bloat
    u1_raw = captured_bodies[0]["messages"][1]["content"]
    u1 = json.loads(u1_raw)
    assert len(u1["chronological_transcript"]) == 8
    assert "catalog_con_hang" not in u1
    assert "second_brain_context" not in u1
    total_prompt_chars = len(captured_bodies[0]["messages"][0]["content"]) + len(u1_raw)
    assert total_prompt_chars + len(json.dumps(captured_bodies[0]["tools"], ensure_ascii=False)) < 11_000

    # 3. KPI report aggregates cached_tokens and prompt_cache_hit_rate_pct
    kpi = compute_business_kpi_report(db_session)
    assert kpi.tokens_in_total == 4800
    assert kpi.cached_tokens_total == 3600
    assert kpi.prompt_cache_hit_rate_pct == 75.0


def test_autonomous_six_tools_end_to_end_consultation(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies the AI autonomously invokes all 6 tools:
    `search_catalog`, `get_product_details`, `get_product_images`,
    `search_knowledge`, `get_chat_history`, and `update_customer_memory`.
    """
    adapter = _build_119_sku_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_tools_test")
    monkeypatch.setattr(settings, "ninerouter_select_model", "gpt-4o-mini")

    fld = MediaFolder(id="fld_hw", name="Huawei MateBook", slug="huawei", color="#22c55e", sort_order=1, created_at=utcnow())
    asset = MediaAsset(
        id="med_hw14s_real",
        folder_id=fld.id,
        sku="HW-14S",
        title="Huawei MateBook 14s ảnh thật tại quầy",
        file_name="hw14s.jpg",
        mime_type="image/jpeg",
        size_bytes=12345,
        sha256_hex="a" * 64,
        created_at=utcnow(),
    )
    acc = Account(
        id="acc_meta_tools",
        name="Fanpage CitiLap",
        persona_id="sale_2",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conv = Conversation(
        id="conv_tools_long",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:pg_t:long",
        customer_name="Long Nguyễn",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow() - timedelta(days=1),
    )
    db_session.add(fld)
    db_session.flush()
    db_session.add_all([asset, acc, conv])
    db_session.flush()
    for idx in range(12):
        db_session.add(
            Message(
                id=f"mt_{idx:02d}",
                conversation_id=conv.id,
                account_id=acc.id,
                channel_type=ChannelType.FANPAGE.value,
                external_msg_id=f"ext_mt_{idx:02d}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=(
                    "Hôm qua anh có nhắc cần màn hình 2.5K 90Hz cho đỡ mỏi mắt."
                    if idx == 0
                    else f"Tin gần đây số {idx}"
                ),
                created_at=utcnow() - timedelta(minutes=30 - idx),
            )
        )
    db_session.commit()

    round_num = 0
    observed_tool_outputs: dict[str, Any] = {}

    def _mock_tool_calling_9r(req: httpx.Request) -> httpx.Response:
        nonlocal round_num
        round_num += 1
        body = json.loads(req.content.decode("utf-8"))
        for m in body["messages"]:
            if m.get("role") == "tool":
                observed_tool_outputs[m["tool_call_id"]] = json.loads(m["content"])

        if round_num == 1:
            return httpx.Response(
                200,
                json={
                    "id": "tc_r1",
                    "usage": {"prompt_tokens": 2100, "completion_tokens": 110},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c_search",
                                        "type": "function",
                                        "function": {
                                            "name": "search_catalog",
                                            "arguments": json.dumps(
                                                {"brand": "Huawei", "max_price_vnd": 16000000}
                                            ),
                                        },
                                    },
                                    {
                                        "id": "c_hist",
                                        "type": "function",
                                        "function": {
                                            "name": "get_chat_history",
                                            "arguments": json.dumps({"before_offset": 8, "limit": 10}),
                                        },
                                    },
                                    {
                                        "id": "c_know",
                                        "type": "function",
                                        "function": {
                                            "name": "search_knowledge",
                                            "arguments": json.dumps({"query": "ship COD đồng kiểm"}),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                },
            )
        if round_num == 2:
            return httpx.Response(
                200,
                json={
                    "id": "tc_r2",
                    "usage": {"prompt_tokens": 2650, "completion_tokens": 95, "cached_tokens": 1900},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c_detail",
                                        "type": "function",
                                        "function": {
                                            "name": "get_product_details",
                                            "arguments": json.dumps({"skus": ["HW-14S"]}),
                                        },
                                    },
                                    {
                                        "id": "c_img",
                                        "type": "function",
                                        "function": {
                                            "name": "get_product_images",
                                            "arguments": json.dumps({"sku": "HW-14S"}),
                                        },
                                    },
                                    {
                                        "id": "c_mem",
                                        "type": "function",
                                        "function": {
                                            "name": "update_customer_memory",
                                            "arguments": json.dumps(
                                                {
                                                    "memory_summary": "Khách ngân sách 15tr, thích màn 2.5K 90Hz, đang chuyển sang quan tâm Huawei MateBook 14s (HW-14S)."
                                                }
                                            ),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "tc_r3",
                "usage": {"prompt_tokens": 3100, "completion_tokens": 140, "cached_tokens": 2500},
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": (
                                        "Dạ ngoài Dell thì tầm 15 triệu bên em đang sẵn chiếc Huawei MateBook 14s "
                                        "(i5-12500H / 16GB / 512GB) đúng chuẩn màn 2.5K 90Hz dịu mắt anh hỏi hôm qua luôn ạ, "
                                        "giá 15.200.000đ. Em gửi anh ảnh máy thực tế tại quầy nhé!\n"
                                        "[Ảnh đính kèm: Huawei MateBook 14s ảnh thật tại quầy](/api/media/files/med_hw14s_real)"
                                    ),
                                    "referenced_skus": ["HW-14S"],
                                    "claims": [
                                        {"text": "tầm 15 triệu", "kind": "customer"},
                                        {"sku": "HW-14S", "version": adapter.get_snapshot().items_by_sku["HW-14S"].version,
                                         "fields": ["model", "specs", "price_vnd", "status"], "status": "CON_HANG",
                                         "text": "sẵn chiếc Huawei MateBook 14s (i5-12500H / 16GB / 512GB) đúng chuẩn màn 2.5K 90Hz dịu mắt anh hỏi hôm qua luôn ạ, giá 15.200.000đ"},
                                        {"text": "Huawei MateBook 14s ảnh thật tại quầy](/api/media/files/med_hw14s_real)", "kind": "non_claim"},
                                    ],
                                    "updated_customer_context": "",
                                    "ai_thought_summary": "Đã tra kho Huawei + đọc lại lịch sử màn 2.5K + lấy ảnh thật.",
                                    "draft_only": False,
                                    "need_handoff": False,
                                    "handoff_reason": None,
                                    "opt_out": False,
                                },
                                ensure_ascii=False,
                            ),
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_tool_calling_9r)),
    )

    ok, out, _info = StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db_session,
        account_id=acc.id,
        entity_id=conv.id,
        persona_id="sale_2",
        customer_text="Ngoài Dell thì còn hãng nào khác tầm 15tr không em?",
        catalog_adapter=adapter,
        conversation_history=["[1] KHÁCH: Tin gần nhất"],
        customer_memory={"channel_type": "FANPAGE"},
    )
    assert ok is True and out is not None
    assert out["tools_used"] == [
        "search_catalog",
        "get_chat_history",
        "search_knowledge",
        "get_product_details",
        "get_product_images",
        "update_customer_memory",
    ]
    assert out["referenced_skus"] == ["HW-14S"]
    # Verify tool outputs returned accurate DB/Catalog/Vault facts
    assert observed_tool_outputs["c_search"]["items"][0]["sku"] == "HW-14S"
    assert any("2.5K 90Hz" in m for m in observed_tool_outputs["c_hist"]["messages"])
    assert observed_tool_outputs["c_know"]["ok"] is True
    assert observed_tool_outputs["c_detail"]["products"][0]["price_vnd"] == 15200000
    assert "installment_reference" in observed_tool_outputs["c_detail"]["products"][0]
    assert observed_tool_outputs["c_img"]["media_library_assets"][0]["asset_id"] == "med_hw14s_real"
    # Only the caller can persist staged memory after verifying conversation versions.
    assert "Huawei MateBook 14s" in out["updated_customer_context"]
    assert observed_tool_outputs["c_mem"] == {"ok": True, "staged": True}
    assert get_customer_profile_context(db_session, conv.id) == ""


def test_sticky_conversation_model_pool_routing_and_429_failover(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Proves:
    - Multiple turns of the same `conversation_id` stick to the SAME primary AI model/account slot.
    - 50 distinct conversations distribute across all slots in `ninerouter_model_pool`.
    - When a conversation's primary slot hits HTTP 429, it automatically fails over to the next slot!
    """
    adapter = _build_119_sku_catalog(tmp_path)
    pool_str = "gemini-acc-1,gemini-acc-2,gpt4o-acc-1,gpt4o-acc-2,claude-acc-1"
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_pool_key")
    monkeypatch.setattr(settings, "ninerouter_model_pool", pool_str)
    monkeypatch.setattr(settings, "ai_sticky_conversation_routing", True)

    # Same conversation always gets the exact same primary slot
    slot_turn_1 = resolve_9router_models_for_conversation("acc_pool:conv_long_01")[0]
    slot_turn_2 = resolve_9router_models_for_conversation("acc_pool:conv_long_01")[0]
    assert slot_turn_1 == slot_turn_2

    # 50 conversations spread across all 5 slots
    primary_distribution = {
        resolve_9router_models_for_conversation(f"conv_customer_{i:02d}")[0]
        for i in range(50)
    }
    assert len(primary_distribution) == 5

    # Simulate HTTP 429 on conv_long_01's primary slot -> seamless failover to second slot
    tried_models: list[str] = []

    def _mock_pool(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode("utf-8"))
        m = b["model"]
        tried_models.append(m)
        if m == slot_turn_1:
            return httpx.Response(429, json={"error": "rate_limit_exceeded"})
        return httpx.Response(
            200,
            json={
                "id": "failover_ok",
                "usage": {"prompt_tokens": 1200, "completion_tokens": 50},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"decision": "reply", "reply_text": "Dạ em hỗ trợ anh ngay ạ!", "referenced_skus": []}
                            )
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_pool)),
    )
    ok, out, _ = StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db_session,
        account_id="acc_pool",
        entity_id="conv_long_01",
        persona_id="sale_1",
        customer_text="alo shop",
        catalog_adapter=adapter,
    )
    assert ok is True and out is not None
    assert len(tried_models) == 2
    assert tried_models[0] == slot_turn_1
    assert tried_models[1] != slot_turn_1
    StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db_session, account_id="acc_pool", entity_id="conv_long_01", persona_id="sale_1",
        customer_text="tin mới", catalog_adapter=adapter,
    )
    assert tried_models == [slot_turn_1, tried_models[1], tried_models[1]]

    # Three cooling aliases cannot hide the next available one.
    from app.ai.client import _retry_after

    ordered = resolve_9router_models_for_conversation("acc_pool:conv_long_01")
    for model in ordered[:3]:
        _retry_after[(settings.ninerouter_base_url, model)] = (time.monotonic() + 30, 503)
    StatelessAIOrchestrator().execute_autonomous_chat_reply(
        db_session, account_id="acc_pool", entity_id="conv_long_01", persona_id="sale_1",
        customer_text="Tư vấn tiếp", catalog_adapter=adapter,
    )
    assert tried_models[3:] == [ordered[3]]


def test_cloud_fallback_respects_sticky_order_and_remaining_time(monkeypatch):
    from app.ai.providers import call_cloud_chat_completion, select_sticky_candidates_for_conversation

    providers = [{"id": m, "enabled": True, "base_url": "https://example.invalid", "api_key": "test",
                  "select_model": m, "protocol": "openai"} for m in ("one", "two", "three")]
    monkeypatch.setattr("app.ai.providers.load_cloud_providers", lambda **kw: providers)
    order = select_sticky_candidates_for_conversation(["one", "two", "three"], "page:chat")
    calls = []

    def reply(req):
        calls.append((json.loads(req.content)["model"], req.extensions["timeout"]["read"]))
        if len(calls) == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        options = dict(conversation_key="page:chat", preferred_provider=order[-1], http_client=client)
        assert call_cloud_chat_completion([], deadline=time.monotonic() + 1, **options)[0]
        assert not call_cloud_chat_completion([], deadline=time.monotonic() - 1, **options)[0]
    assert [m for m, _ in calls] == [order[-1], order[0]]
    assert all(0 < timeout <= 1 for _, timeout in calls)


@pytest.mark.parametrize("result", ["ok", "overload", "takeover", "uncertain"])
def test_overload_retries_generation_once_before_dispatch(db_session, catalog_fixture, monkeypatch, result):
    from email.utils import format_datetime

    from app.ai.client import _retry_after
    from app.core.engine import commit_takeover

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_select_model", "test-route")
    monkeypatch.setattr(settings, "ninerouter_fallback_model", "")
    calls, sent = [], []

    def respond(req):
        calls.append(json.loads(req.content)["model"])
        if len(calls) == 1 or result == "overload":
            retry = format_datetime(datetime.now(UTC) + timedelta(seconds=25), usegmt=True)
            return httpx.Response(503 if len(calls) == 1 else 429, headers={"Retry-After": retry})
        text = json.dumps({"decision": "reply", "reply_text": "Chào anh!", "referenced_skus": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    def send(db, *, recipient_psid, **kwargs):
        sent.append(recipient_psid)
        if result == "uncertain":
            return {"ok": False, "uncertain": True}
        return {"ok": True, "message_id": "mid-success"}

    monkeypatch.setattr(StatelessAIOrchestrator, "_make_http_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", send)
    db = db_session
    db.add(Conversation(id="delay", account_id="acc_fanpage", channel_type="FANPAGE",
                        external_thread_id="meta_msg:pg:buyer", handoff_state="AI_AUTO", sync_state="READY"))
    db.flush()
    tid = trigger_ai_for_inbound_conversation(db, conversation_id="delay", customer_text="Shop ơi", commit=True)["task_id"]
    factory = sessionmaker(bind=db.get_bind(), autoflush=False)
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    for _ in range(2):
        assert worker.process_connector_conversations_parallel(factory)["prepared"] == 0
    assert calls == ["test-route"] and not sent
    schedule = db.get(TaskSchedule, tid)
    assert 10 < (schedule.due_at.replace(tzinfo=UTC) - utcnow()).total_seconds() <= 26
    assert db.get(Task, tid).status == "PENDING"
    schedule.due_at = utcnow() - timedelta(seconds=1)
    db.commit()
    _retry_after.clear()
    if result == "takeover":
        commit_takeover(db, "delay")
    for _ in range(2):
        worker.process_connector_conversations_parallel(factory)
        _retry_after.clear()
    db.expire_all()
    assert calls == ["test-route"] * (1 if result == "takeover" else 2)
    assert sent == (["buyer"] if result in ("ok", "uncertain") else [])
    assert db.get(Task, tid).status == {"ok": "SUCCEEDED", "uncertain": "UNCERTAIN"}.get(result, "CANCELLED_STALE")


def test_prepare_limit_counts_only_eligible_distinct_conversations(db_session, catalog_fixture, monkeypatch):
    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    monkeypatch.setattr("app.autosale.schedule.is_account_in_active_hours", lambda *a, **kw: (True, ""))
    for cid in ("browser", "A", "B", "C"):
        db_session.add(Conversation(
            id=cid, account_id="acc_sale_1", channel_type="PERSONAL",
            external_thread_id=cid if cid == "browser" else "meta_msg:" + cid,
        ))
    db_session.flush()
    for i, cid in enumerate(["browser"] * 130 + ["A", "A", "B", "C", "C"]):
        db_session.add(Task(
            id=str(i), account_id="acc_sale_1", conversation_id=cid, type="MESSENGER_SEND",
            idempotency_key=str(i), priority=i,
            payload_json=json.dumps({"text": "ready"} if i == 134 else {"customer_text": "fixture"}),
        ))
    db_session.commit()
    ready, pending, _ = worker._connector_queue(factory, prepare_limit=2)
    assert not ready and [cid for _, _, cid in pending] == ["A", "B"]
    ready, pending, _ = worker._connector_queue(factory)
    assert ready == [("acc_sale_1", "134")] and [cid for _, _, cid in pending] == ["A", "B", "C"]


@pytest.mark.parametrize("customers", [50, 100])
def test_concurrent_customers_parallel_execution_and_burst_coalescing(
    customers: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check peak simultaneous requests and isolated delivery, independent of host speed."""
    db_file = tmp_path / "parallel_load.sqlite"
    eng = make_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(bind=eng)
    factory = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    try:
        check_parallel_load(factory, customers, tmp_path, monkeypatch)
    finally:
        eng.dispose()


def check_parallel_load(SessionFactory, customers, tmp_path, monkeypatch, delay=0):
    adapter = _build_119_sku_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_load_60")
    monkeypatch.setattr(settings, "ninerouter_model_pool", "slot-1,slot-2,slot-3,slot-4,slot-5,slot-6")
    monkeypatch.setattr(settings, "ai_parallel_conversations_max", 20)
    monkeypatch.setattr(settings, "smart_delay_seconds", delay)

    active_concurrent_llm = 0
    peak_concurrent_llm = 0
    llm_calls_by_cust: dict[str, int] = {}
    metrics_lock = threading.Lock()

    def _mock_60_llm(req: httpx.Request) -> httpx.Response:
        nonlocal active_concurrent_llm, peak_concurrent_llm
        body = json.loads(req.content.decode("utf-8"))
        u_payload = json.loads(body["messages"][1]["content"])
        latest_msg = u_payload["customer_latest_message"]
        assert not u_payload["chronological_transcript"]
        with metrics_lock:
            active_concurrent_llm += 1
            if active_concurrent_llm > peak_concurrent_llm:
                peak_concurrent_llm = active_concurrent_llm
            llm_calls_by_cust[latest_msg] = llm_calls_by_cust.get(latest_msg, 0) + 1
        try:
            time.sleep(0.12)
        finally:
            with metrics_lock:
                active_concurrent_llm -= 1

        reply = f"Phản hồi riêng chuẩn ngữ cảnh cho: {latest_msg}"
        return httpx.Response(
            200,
            json={
                "id": "load_ok",
                "usage": {
                    "prompt_tokens": 2200,
                    "completion_tokens": 80,
                    "prompt_tokens_details": {"cached_tokens": 1750},
                },
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": reply,
                                    "claims": [{"kind": "customer" if "15tr" in latest_msg else "non_claim", "text": latest_msg}],
                                    "referenced_skus": [],
                                    "updated_customer_context": f"Đã tư vấn cho ({latest_msg})",
                                    "ai_thought_summary": "Tư vấn song song chuẩn xác.",
                                    "draft_only": False,
                                    "need_handoff": False,
                                    "handoff_reason": None,
                                    "opt_out": False,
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
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_60_llm)),
    )

    sent_by_psid: dict[str, list[str]] = {}
    send_lock = threading.Lock()

    def _mock_meta_send(db, *, recipient_psid, message, page_ref=None, account_id=None, client=None):
        with send_lock:
            sent_by_psid.setdefault(recipient_psid, []).append(message)
            cnt = sum(len(v) for v in sent_by_psid.values())
        return {"ok": True, "message_id": f"mid_load_{recipient_psid}_{cnt}"}

    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", _mock_meta_send)

    page_id = "pg_load_60"
    now = utcnow()
    with SessionFactory() as s:
        s.merge(SystemFlag(key="STOP_ALL", value="FALSE", updated_at=now))
        acc = Account(
            id=f"acc_meta_{page_id}",
            name="Fanpage CitiLap 60 Khách",
            persona_id="sale_1",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=MessengerMode.AI_AUTO.value,
        )
        conn = ExternalConnection(
            id="conn_load_60",
            connector_type="meta_page",
            label="CitiLap",
            external_id=page_id,
            account_id=acc.id,
            enabled=True,
            status="CONNECTED",
            credentials_encrypted="",
        )
        s.add_all([acc, conn])
        s.flush()

        for i in range(customers):
            psid = f"cust_{i:03d}"
            conv = Conversation(
                id=f"conv_load_{i:03d}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_thread_id=f"meta_msg:{page_id}:{psid}",
                customer_name=f"Khách {i:03d}",
                handoff_state=HandoffState.AI_AUTO.value,
                context_version=1,
                handoff_version=1,
                sync_state=SyncState.READY.value,
                created_at=now,
            )
            s.add(conv)
            s.flush()

            if i == 0:
                # Customer 0 sends 3 rapid consecutive messages before worker runs -> must coalesce into 1 turn!
                for b_idx, b_txt in enumerate(("alo shop", "mình tìm máy 15tr", "ưu tiên mỏng nhẹ cho KH_000"), start=1):
                    conv.context_version = b_idx
                    s.add(
                        Message(
                            id=f"m_load_0_{b_idx}",
                            conversation_id=conv.id,
                            account_id=acc.id,
                            channel_type=ChannelType.FANPAGE.value,
                            external_msg_id=f"ext_0_{b_idx}",
                            sender_origin=SenderOrigin.CUSTOMER.value,
                            content_text=b_txt,
                            created_at=now + timedelta(milliseconds=b_idx * 100),
                        )
                    )
                    s.flush()
                    trigger_ai_for_inbound_conversation(s, conversation_id=conv.id, customer_text=b_txt, commit=False)
            else:
                txt = f"Tư vấn laptop mã riêng KH_{i:03d}"
                s.add(
                    Message(
                        id=f"m_load_{i:03d}",
                        conversation_id=conv.id,
                        account_id=acc.id,
                        channel_type=ChannelType.FANPAGE.value,
                        external_msg_id=f"ext_{i:03d}",
                        sender_origin=SenderOrigin.CUSTOMER.value,
                        content_text=txt,
                        created_at=now,
                    )
                )
                s.flush()
                trigger_ai_for_inbound_conversation(s, conversation_id=conv.id, customer_text=txt, commit=False)
        s.commit()

    orch = AccountWorkerOrchestrator(catalog_adapter=adapter)
    t_start = time.perf_counter()
    res = orch.process_connector_conversations_parallel(
        SessionFactory, max_workers=20, now_utc=utcnow() + timedelta(seconds=delay + 1),
    )
    elapsed = time.perf_counter() - t_start

    assert res["ok"] is True
    assert res["flushed"] == (customers if delay else 0)
    assert res["prepared"] == res["dispatched"] == customers
    assert 2 <= peak_concurrent_llm <= 20
    assert len(llm_calls_by_cust) == customers and set(llm_calls_by_cust.values()) == {1}
    assert len(sent_by_psid) == customers
    assert len(sent_by_psid["cust_000"]) == 1
    assert "alo shop" in sent_by_psid["cust_000"][0]
    assert "KH_000" in sent_by_psid["cust_000"][0]
    for i in range(1, customers):
        psid = f"cust_{i:03d}"
        assert len(sent_by_psid[psid]) == 1
        assert f"KH_{i:03d}" in sent_by_psid[psid][0]

    with SessionFactory() as s_chk:
        succeeded_cnt = s_chk.query(Task).filter(Task.status == TaskStatus.SUCCEEDED.value).count()
        coalesced_cnt = (
            s_chk.query(Task)
            .filter(
                Task.conversation_id == "conv_load_000",
                Task.status == TaskStatus.CANCELLED_STALE.value,
            )
            .count()
        )
        assert succeeded_cnt == customers
        kpi = compute_business_kpi_report(s_chk)
        assert kpi.tokens_in_total == customers * 2200
        assert kpi.tokens_out_total == customers * 80
        assert kpi.cached_tokens_total == customers * 1750
        print(f"customers={customers} elapsed={elapsed:.2f}s peak={peak_concurrent_llm} "
              f"mock_in={kpi.tokens_in_total} mock_out={kpi.tokens_out_total} cache={kpi.cached_tokens_total}")
        assert coalesced_cnt == (0 if delay else 2)


def test_senior_specialist_and_unfiltered_group_selector(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies:
    1) Fast primary model (`gemini-2.5-flash`) escalates a complex multi-constraint case via
       `consult_senior_specialist` to `claude-sonnet-4`, and both models' tokens + cached tokens
       are recorded into `AuditLog` & KPI.
    2) Group selection leaves all sellable options available to the model.
    """
    from app.ai.chat_tools import get_active_chat_tool_schemas
    from app.content.guardrail import seed_default_templates

    seed_default_templates(db_session)
    adapter = _build_119_sku_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_senior_test")
    monkeypatch.setattr(settings, "ninerouter_select_model", "gemini-2.5-flash")

    # Without senior model configured -> 6 core tools
    monkeypatch.setattr(settings, "ninerouter_senior_model", "")
    assert len(get_active_chat_tool_schemas()) == 6

    # With senior model configured -> 7 tools including consult_senior_specialist
    monkeypatch.setattr(settings, "ninerouter_senior_model", "claude-sonnet-4")
    assert any(t["function"]["name"] == "consult_senior_specialist" for t in get_active_chat_tool_schemas())

    seen_models: list[str] = []
    selector_skus: list[str] = []

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        model = body["model"]
        seen_models.append(model)

        # Group selector request check
        first_msg = body["messages"][0]["content"]
        if "Inputs:" in first_msg and "catalog_snapshot_json" in first_msg:
            inputs_raw = first_msg.split("Inputs: ", 1)[1]
            inputs_obj = json.loads(inputs_raw)
            cat_snap = json.loads(inputs_obj["catalog_snapshot_json"])
            selector_skus.extend(item["sku"] for item in cat_snap)
            return httpx.Response(
                200,
                json={
                    "id": "sel_group",
                    "usage": {"prompt_tokens": 1800, "completion_tokens": 60, "cached_tokens": 1100},
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "intent": "BUY_LAPTOP",
                                        "lead_score": 90,
                                        "recommended_skus": ["HW-14S"],
                                        "intro_template_id": "s1_intro_general",
                                        "outro_template_id": "s1_outro_battery_tested",
                                        "customer_budget_vnd": 15000000,
                                        "need_handoff": False,
                                        "handoff_reason": None,
                                    }
                                )
                            }
                        }
                    ],
                },
            )

        if model == "claude-sonnet-4":
            return httpx.Response(
                200,
                json={
                    "id": "senior_1",
                    "usage": {"prompt_tokens": 350, "completion_tokens": 120},
                    "choices": [
                        {
                            "message": {
                                "content": "Với Docker + màn 2.5K dịu mắt tầm 15tr, Huawei MateBook 14s i5-12500H đa nhân vượt trội i7-1185G7 4 nhân của Dell 7320."
                            }
                        }
                    ],
                },
            )

        has_tool_result = any(m.get("role") == "tool" for m in body["messages"])
        if not has_tool_result:
            return httpx.Response(
                200,
                json={
                    "id": "fast_1",
                    "usage": {"prompt_tokens": 2000, "completion_tokens": 70, "cached_tokens": 1600},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc_products", "type": "function",
                                        "function": {"name": "get_product_details",
                                                     "arguments": json.dumps({"skus": ["HW-14S", "DL-7320"]})},
                                    },
                                    {
                                        "id": "tc_senior",
                                        "type": "function",
                                        "function": {
                                            "name": "consult_senior_specialist",
                                            "arguments": json.dumps(
                                                {
                                                    "dilemma": "Khách chạy Docker nhẹ + cần màn đẹp tầm 15tr, đang phân vân Dell 7320 (DL-7320) và Huawei 14s (HW-14S)."
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "fast_2",
                "usage": {"prompt_tokens": 2300, "completion_tokens": 110, "cached_tokens": 1950},
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": "Dạ nếu anh chạy thêm Docker và cần màn 2.5K 90Hz dịu mắt thì Huawei MateBook 14s (i5-12500H đa nhân, 15.200.000đ) sẽ khỏe và thoáng hơn hẳn chip đời 11 trên Dell 7320 ạ!",
                                    "claims": [{"sku": "HW-14S", "version": adapter.get_snapshot().items_by_sku["HW-14S"].version,
                                                "fields": ["model", "specs", "price_vnd"],
                                                "text": "2.5K 90Hz dịu mắt thì Huawei MateBook 14s (i5-12500H đa nhân, 15.200.000đ)"},
                                               {"kind": "non_claim", "text": "chip đời 11 trên Dell 7320"}],
                                    "referenced_skus": ["HW-14S"],
                                    "updated_customer_context": "Khách dev Docker tầm 15tr, nghiêng về Huawei 14s.",
                                    "ai_thought_summary": "Đã tham vấn Senior AI về hiệu năng đa nhân Docker.",
                                }
                            ),
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_handler)),
    )

    ai = StatelessAIOrchestrator()
    ok, out, _ = ai.execute_autonomous_chat_reply(
        db_session,
        account_id="acc_sen",
        entity_id="conv_sen_1",
        persona_id="sale_1",
        customer_text="Anh chạy Docker với đọc tài liệu nhiều thì lấy Dell 7320 hay Huawei 14s hợp hơn em?",
        catalog_adapter=adapter,
    )
    assert ok is True and out is not None
    assert out["tools_used"] == ["get_product_details", "consult_senior_specialist"]
    assert seen_models == ["gemini-2.5-flash", "claude-sonnet-4", "gemini-2.5-flash"]

    assert compute_business_kpi_report(db_session).tokens_in_total == 2000 + 350 + 2300
    ok_sel, parsed_sel, info_sel = ai.execute_stateless_workflow(
        db_session,
        account_id="acc_sen",
        entity_id="post_1",
        task_type="comment",
        persona_id="sale_1",
        customer_text="Cần mua Huawei MateBook 14s tầm 15tr",
        catalog_adapter=adapter,
    )
    assert ok_sel is True and parsed_sel is not None, info_sel
    assert selector_skus == [item.sku for item in adapter.get_all_distinct_sellable_items()]


def test_async_background_ai_draft_pool_non_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves `background_draft=True` returns immediately without blocking inbound sync and persists draft."""
    from app.core.models import ConversationInboxState

    db_file = tmp_path / "async_draft.sqlite"
    eng = make_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(bind=eng)
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    adapter = _build_119_sku_catalog(tmp_path)

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "nr_draft_async")
    monkeypatch.setattr(settings, "ninerouter_select_model", "gpt-4o-mini")

    release = threading.Event()

    def _mock_draft_llm(req: httpx.Request) -> httpx.Response:
        assert release.wait(8)
        return httpx.Response(
            200,
            json={
                "id": "draft_bg_1",
                "usage": {"prompt_tokens": 1500, "completion_tokens": 65},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "reply",
                                    "reply_text": "Dạ bản nháp tư vấn song song cho anh Long đây ạ!",
                                    "referenced_skus": [],
                                }
                            )
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        StatelessAIOrchestrator,
        "_make_http_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(_mock_draft_llm)),
    )

    now = utcnow()
    with SessionFactory() as s:
        s.add(SystemFlag(key="STOP_ALL", value="FALSE", updated_at=now))
        acc = Account(
            id="acc_meta_draft_bg",
            name="Fanpage Draft",
            persona_id="sale_1",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=MessengerMode.AI_DRAFT.value,
        )
        conv = Conversation(
            id="conv_draft_bg",
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_thread_id="meta_msg:pg_d:1",
            customer_name="Long Nguyễn",
            handoff_state=HandoffState.AI_DRAFT.value,
            context_version=1,
            handoff_version=1,
            sync_state=SyncState.READY.value,
            created_at=now,
        )
        s.add_all([acc, conv])
        s.commit()

        queued = trigger_ai_for_inbound_conversation(
            s,
            conversation_id=conv.id,
            customer_text="Tư vấn giúp anh máy văn phòng",
            catalog_adapter=adapter,
            commit=True,
            background_draft=True,
            session_factory=SessionFactory,
        )
        assert queued["action"] == "AI_DRAFT_QUEUED_ASYNC"
        fut = queued["future"]
        assert not fut.done()
        release.set()
        bg_out = fut.result(timeout=5.0)
        assert bg_out["action"] == "AI_DRAFT_GENERATED"

    try:
        with SessionFactory() as s_verify:
            st = s_verify.get(ConversationInboxState, "conv_draft_bg")
            assert st is not None
            assert "bản nháp tư vấn song song" in (st.ai_draft_text or "")
    finally:
        eng.dispose()


def test_settings_and_system_ui_expose_pool_concurrency_and_cache_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `/settings` form saves new Pool/Senior/Concurrency/Delay controls and `/system` renders Cache Hit KPI."""
    import re as _re

    from fastapi.testclient import TestClient

    import app.api as api_mod
    import app.config as cfg_mod
    import app.db as db_mod
    from app.core.engine import ensure_stop_all_flag_bootstrapped

    db_file = tmp_path / "ui_pool_settings.sqlite"
    eng = make_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    monkeypatch.setattr(db_mod, "engine", eng)
    monkeypatch.setattr(db_mod, "SessionLocal", TestSession)
    monkeypatch.setattr(settings, "admin_api_token", "tok_ui_pool_test")
    monkeypatch.setattr(cfg_mod, "REPO_ROOT", tmp_path)

    with TestSession() as s:
        ensure_stop_all_flag_bootstrapped(s)

    app = api_mod.app
    for key in settings.model_dump():
        monkeypatch.setattr(settings, key, getattr(settings, key))
    monkeypatch.setattr("app.api.routes_ops._reload_all_catalog_adapters", lambda: None)
    try:
        from contextlib import closing

        with closing(TestClient(app)) as client:
            client.headers.update({"Authorization": "Bearer tok_ui_pool_test"})
            get_set = client.get("/settings")
            assert get_set.status_code == 200
            assert "ninerouter_model_pool" in get_set.text
            assert "ninerouter_senior_model" in get_set.text
            assert "ai_parallel_conversations_max" in get_set.text

            m = _re.search(r'name="csrf_token"\s+value="([^"]+)"', get_set.text)
            assert m is not None
            csrf = m.group(1)

            resp = client.post(
                "/api/settings/save",
                data={
                    "csrf_token": csrf,
                    "ai_provider_mode": "direct_9router",
                    "ai_sticky_conversation_routing": "true",
                    "ninerouter_model_pool": "slot-a, slot-b, slot-c, slot-a",
                    "ninerouter_senior_model": "claude-sonnet-4",
                    "ai_recent_messages_limit": "10",
                    "ai_parallel_conversations_max": "24",
                    "smart_delay_seconds": "4",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert settings.ninerouter_model_pool == "slot-a,slot-b,slot-c"
            assert settings.ninerouter_senior_model == "claude-sonnet-4"
            assert settings.ai_recent_messages_limit == 10
            assert settings.ai_parallel_conversations_max == 24
            assert settings.smart_delay_seconds == 4

            sys_html = client.get("/system").text
            assert "Token AI &amp; Prompt Cache" in sys_html or "Token AI & Prompt Cache" in sys_html
            assert "<strong>24</strong> luồng" in sys_html
            assert "<strong>3</strong> model 9Router" in sys_html
            assert "Chưa có số liệu cache" in sys_html
            assert "NINEROUTER_MODEL_POOL=slot-a,slot-b,slot-c" in (tmp_path / ".env").read_text(encoding="utf-8")
            assert client.post("/api/settings/save", data={
                "csrf_token": csrf, "ninerouter_model_pool": "sk-secret",
            }).status_code == 422
            assert settings.ninerouter_model_pool == "slot-a,slot-b,slot-c"
            assert client.post("/api/settings/save", data={
                "csrf_token": csrf, "ai_sticky_conversation_routing": "false", "ninerouter_model_pool": "",
                "ninerouter_senior_model": "",
            }, follow_redirects=False).status_code == 303
            assert not settings.ai_sticky_conversation_routing
            assert settings.ninerouter_model_pool == settings.ninerouter_senior_model == ""
    finally:
        eng.dispose()



def test_catalog_tools_follow_exact_arguments_and_bind_only_visible_stock(db_session, tmp_path, monkeypatch):
    from app.ai.chat_tools import execute_chat_consultant_tool

    adapter = _build_119_sku_catalog(tmp_path)

    def search(**args):
        return execute_chat_consultant_tool(db_session, tool_name="search_catalog", arguments=args, catalog_adapter=adapter)

    assert search(query="gaming")["items"] == []
    assert search(brand="Huawei", max_price_vnd=15_199_999)["items"] == []
    assert search(brand="Huawei", min_price_vnd=15_200_001)["items"] == []
    assert search(brand="Huawei", max_price_vnd=15_200_000)["items"][0]["sku"] == "HW-14S"
    assert search(query="TP-X1G10")["items"][0]["price_vnd"] is None
    assert search(query="TP-X1G10", include_incoming=False)["items"] == []
    assert search(limit=1, offset=1)["items"][0] == search(limit=2)["items"][1]
    assert not search(limit=True)["ok"] and not search(account_id="other")["ok"]

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    def unseen(_req):
        reply = {"decision": "reply", "reply_text": "Huawei giá 15.200.000đ", "referenced_skus": ["HW-14S"]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    ok, _, reason = StatelessAIOrchestrator(http_transport=httpx.MockTransport(unseen)).execute_autonomous_chat_reply(
        db_session, account_id="acc_sale_1", entity_id="QA", persona_id="sale_1",
        customer_text="Huawei", catalog_adapter=adapter,
    )
    assert not ok and reason == "BLOCKED_UNKNOWN_SKU"


def test_history_and_burst_respect_reset_and_trial_boundaries(db_session, catalog_fixture, monkeypatch):
    from app.ai.chat_tools import execute_chat_consultant_tool
    from app.autosale.advisor_memory import replace
    from app.autosale.smart_delay import flush_due_inbound_batches
    from app.core.engine import set_stop_all

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "smart_delay_seconds", 3)
    set_stop_all(db_session, False)
    aid = "acc_sale_1"
    db_session.get(Account, aid).messenger_mode = "AI_AUTO"
    conv = Conversation(id="reset", account_id=aid, channel_type="FANPAGE",
                        external_thread_id="meta_msg:pg:user", handoff_state="AI_AUTO", sync_state="READY")
    db_session.add(conv)
    db_session.commit()

    def inbound(mid, text, trial=False):
        conv.context_version += 1
        db_session.add(Message(id=mid, account_id=aid, conversation_id=conv.id, channel_type="FANPAGE",
                               external_msg_id=mid, content_text=text, sender_origin="CUSTOMER"))
        db_session.flush()
        return trigger_ai_for_inbound_conversation(
            db_session, conversation_id=conv.id, customer_text=text, commit=True, trial=trial,
        )

    def history(account_id, **kwargs):
        return execute_chat_consultant_tool(
            db_session, account_id=account_id, conversation_id="reset", catalog_adapter=catalog_fixture,
            tool_name="get_chat_history", arguments={"before_offset": 0, **kwargs},
        )

    assert inbound("old", "Cho anh STK đặt cọc luôn em ơi")["action"] == "AI_AUTO_BATCH_BUFFERED"
    replace(db_session, conv.id, conv.context_version, "reset")
    assert flush_due_inbound_batches(db_session, now_utc=utcnow()+timedelta(seconds=5))["tasks_created"] == 0
    assert inbound("new1", "SĐT 0901234567")["action"] == "AI_AUTO_BATCH_BUFFERED"
    assert inbound("new2", "SĐT 0901234567")["message_count"] == 2
    assert not history("other")["ok"]
    assert not history(aid, conversation_id="other")["ok"]
    messages = history(aid)["messages"]
    assert len(messages) == 2 and all("[PHONE]" in msg for msg in messages)
    flushed = flush_due_inbound_batches(db_session, now_utc=utcnow()+timedelta(seconds=5))
    assert flushed["tasks_created"] == 1
    task = db_session.get(Task, flushed["items"][0]["task_id"])
    assert json.loads(task.payload_json)["customer_text"] == "SĐT 0901234567\nSĐT 0901234567"
    trial = inbound("trial", "Tin mới", trial=True)
    assert trial["action"] == "AI_AUTO_TASK_QUEUED"
    assert json.loads(db_session.get(Task, trial["task_id"]).payload_json)["customer_text"] == "Tin mới"


@pytest.mark.parametrize("interruption", ["sale", "attachment", "cooldown"])
def test_no_reply_to_obsolete_buffer(db_session, monkeypatch, interruption):
    from app.autosale.inbox_pro import record_human_yield_window, set_account_yield_minutes
    from app.autosale.smart_delay import flush_due_inbound_batches
    from app.connectors.meta_graph import _apply_external_meta_takeover
    from app.core.engine import set_stop_all

    db = db_session
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "smart_delay_seconds", 3)
    set_stop_all(db, False)
    aid = "acc_sale_2"
    conv = Conversation(id="burst", account_id=aid, channel_type="FANPAGE", external_thread_id="meta_msg:pg:u",
                        handoff_state="AI_AUTO", sync_state="READY")
    db.add(conv)
    db.flush()
    now = utcnow()

    def add(mid, caption, offset):
        conv.context_version += 1
        db.add(Message(id=mid, account_id=aid, conversation_id=conv.id, channel_type="FANPAGE",
                       external_msg_id=mid, sender_origin="CUSTOMER", content_text=caption,
                       created_at=now + timedelta(seconds=offset)))
        db.flush()

    add("first", "Shop ơi", 0)
    assert trigger_ai_for_inbound_conversation(
        db, conversation_id=conv.id, customer_text="Shop ơi", commit=True,
    )["action"] == "AI_AUTO_BATCH_BUFFERED"
    if interruption == "sale":
        set_account_yield_minutes(db, aid, 0)
        _apply_external_meta_takeover(db, conv, source_reason="test")
        assert conv.handoff_state == "AI_AUTO"
    elif interruption == "cooldown":
        record_human_yield_window(db, conv.id, minutes=10)
    else:
        add("photo", "[Ảnh]", 1)
        assert trigger_ai_for_inbound_conversation(
            db, conversation_id=conv.id, customer_text="Shop ơi",
        )["action"] == "SKIPPED_STALE_INBOUND"
    db.commit()
    assert flush_due_inbound_batches(db, now_utc=now + timedelta(seconds=8))["tasks_created"] == 0
    assert not db.query(Task).filter_by(conversation_id=conv.id).count()


def test_cache_unknown_is_not_a_miss_and_failover_usage_is_counted(db_session):
    from app.ai.providers import _anthropic_response_to_openai, extract_cached_tokens_from_usage

    assert extract_cached_tokens_from_usage({}) is None
    assert extract_cached_tokens_from_usage({"input_tokens_details": {"cached_tokens": 0}}) == 0
    usage = _anthropic_response_to_openai(
        {"usage": {"input_tokens": 40, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 50,
                   "output_tokens": 30}}, model_name="fake")["usage"]
    assert usage["prompt_tokens"] == 100 and extract_cached_tokens_from_usage(usage) == 50
    assert not _anthropic_response_to_openai({}, model_name="fake")["usage"]

    def record(cached):
        StatelessAIOrchestrator()._record_audit_log(
            db_session, task_type="chat_autonomous", account_id="acc_sale_1", provider_mode="cloud_ai",
            ok=True, info="ok", workflow_run_id=None, latency_ms=1,
            attempts=[{"model": "example", "status": "succeeded", "usage_status": "known",
                       "tokens_in": 100, "tokens_out": 10, "cached_tokens": cached}],
        )

    record(None)
    assert compute_business_kpi_report(db_session).prompt_cache_hit_rate_pct is None
    record(0)
    record(50)
    kpi = compute_business_kpi_report(db_session)
    assert kpi.tokens_in_total == 300
    assert kpi.cached_tokens_total == 50 and kpi.prompt_cache_hit_rate_pct == 25
