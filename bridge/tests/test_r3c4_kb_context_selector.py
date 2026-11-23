"""Offline regression tests for R3C4: Approved KB context wired into AI selector."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.ai.client import StatelessAIOrchestrator
from app.autosale.semantic_memory import _build_sparse_vector, retrieve_similar_kb_examples
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import Base, ContentTemplate, KBExample, utcnow
from app.db import make_engine


def _seed_r3c4_env(tmp_path: Path):
    db_file = tmp_path / "r3c4.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(
        [
            {
                "sku": "DELL-5420-I5",
                "model_name": "Dell Latitude 5420",
                "specs_summary": "i5-1145G7 / 16GB / 256GB / 14 FHD",
                "price_vnd": 11500000,
                "status": "CON_HANG",
                "warranty_note": "BH 6 tháng CitiLap",
                "battery_test": "Pin 3h",
                "image_urls": "",
                "source_updated_at": datetime.now(UTC).isoformat(),
            }
        ],
        fetched_at=datetime.now(UTC),
    )

    with SessionFactory() as s:
        s.add(
            ContentTemplate(
                id="tpl_intro_sale1",
                persona_id="sale_1",
                slot_type="INTRO",
                task_type="comment",
                need_tag="general",
                text_template="Chào anh/chị, bên em có sẵn mẫu phù hợp ạ:",
                approved_by="owner",
                is_approved=True,
                version=1,
                created_at=utcnow(),
            )
        )
        s.add(
            ContentTemplate(
                id="tpl_outro_sale1",
                persona_id="sale_1",
                slot_type="OUTRO",
                task_type="comment",
                need_tag="battery_tested",
                text_template="Anh/chị nhắn em gửi ảnh thực tế nhé!",
                approved_by="owner",
                is_approved=True,
                version=1,
                created_at=utcnow(),
            )
        )
        s.commit()

    return eng, SessionFactory, adapter


def test_r3c4_selector_injects_max_3_approved_persona_kb_and_resanitizes_at_read_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, SessionFactory, adapter = _seed_r3c4_env(tmp_path)
    monkeypatch.setattr(settings, "ninerouter_api_key", "test_key")
    monkeypatch.setattr(settings, "ninerouter_select_model", "test-model")
    monkeypatch.setattr(settings, "ninerouter_fallback_model", "")

    try:
        with SessionFactory() as s:
            rows = [
                # 1. Approved sale_1 with legacy unredacted PII + historical prices in DB!
                KBExample(
                    id="kb_sale1_legacy_dirty",
                    category="PRICING",
                    customer_question="Cần mua Dell Latitude 5420 tầm 12tr gọi 0987654321",
                    sale_answer="Bên em bán Dell Latitude 5420 giá 12.500.000 VND hoặc 11tr nhé anh",
                    persona_id="sale_1",
                    embedding_json=json.dumps(
                        _build_sparse_vector("Cần mua Dell Latitude 5420 tầm văn phòng")
                    ),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                ),
                # 2. Approved ALL persona
                KBExample(
                    id="kb_all_ok",
                    category="TECH_ADVICE",
                    customer_question="Dell Latitude 5420 dùng văn phòng bền không",
                    sale_answer="Dòng Latitude 5420 vỏ chắc chắn, gõ phím rất sướng ạ",
                    persona_id="ALL",
                    embedding_json=json.dumps(_build_sparse_vector("Dell Latitude 5420 văn phòng bền")),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                ),
                # 3. Approved sale_1 #2
                KBExample(
                    id="kb_sale1_ok_2",
                    category="WARRANTY",
                    customer_question="Dell Latitude 5420 bảo hành sao em",
                    sale_answer="Shop hỗ trợ kiểm tra máy kỹ trước khi giao ạ",
                    persona_id="sale_1",
                    embedding_json=json.dumps(_build_sparse_vector("Dell Latitude 5420 bảo hành")),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                ),
                # 4. Approved sale_1 #3 (4th match -> must be capped at max 3!)
                KBExample(
                    id="kb_sale1_ok_3",
                    category="GENERAL",
                    customer_question="Dell Latitude 5420 có sẵn không",
                    sale_answer="Dạ có sẵn ạ, mời anh ghé xem máy trực tiếp",
                    persona_id="sale_1",
                    embedding_json=json.dumps(_build_sparse_vector("Dell Latitude 5420 có sẵn")),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                ),
                # 5. Approved WRONG persona (sale_2) -> MUST NOT appear
                KBExample(
                    id="kb_wrong_persona",
                    category="GENERAL",
                    customer_question="Dell Latitude 5420 sale_2 secret",
                    sale_answer="UNIQUE_WRONG_PERSONA_MARKER",
                    persona_id="sale_2",
                    embedding_json=json.dumps(_build_sparse_vector("Dell Latitude 5420 cần mua")),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                ),
                # 6. UNAPPROVED sale_1 -> MUST NOT appear
                KBExample(
                    id="kb_unapproved",
                    category="GENERAL",
                    customer_question="Dell Latitude 5420 unapproved draft",
                    sale_answer="UNIQUE_UNAPPROVED_MARKER",
                    persona_id="sale_1",
                    embedding_json=json.dumps(_build_sparse_vector("Dell Latitude 5420 cần mua")),
                    is_approved=False,
                    usage_count=0,
                    created_at=utcnow(),
                ),
            ]
            s.add_all(rows)
            s.commit()

        captured_bodies: list[dict[str, Any]] = []

        def _fake_9router_handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            selector_json = {
                "intent": "BUY_LAPTOP",
                "lead_score": 88,
                "recommended_skus": ["DELL-5420-I5"],
                "intro_template_id": "tpl_intro_sale1",
                "outro_template_id": "tpl_outro_sale1",
                "customer_budget_vnd": 12_000_000,
                "need_handoff": False,
                "handoff_reason": None,
            }
            return httpx.Response(
                200,
                json={
                    "id": "cmpl_r3c4_1",
                    "usage": {"prompt_tokens": 120, "completion_tokens": 45},
                    "choices": [{"message": {"content": json.dumps(selector_json)}}],
                },
            )

        orch = StatelessAIOrchestrator(
            mode="direct_9router",
            http_transport=httpx.MockTransport(_fake_9router_handler),
        )
        with SessionFactory() as s:
            ok, parsed, _info = orch.execute_stateless_workflow(
                s,
                account_id="acc_sale_1",
                entity_id="post_r3c4_1",
                task_type="comment",
                persona_id="sale_1",
                customer_text="Cần mua Dell Latitude 5420 văn phòng, gọi 0912345678",
                catalog_adapter=adapter,
            )
            assert ok is True and parsed is not None, f"workflow failed: {_info}"

            # Ensure read-only context retrieval did NOT increment usage_count
            assert all((r.usage_count or 0) == 0 for r in s.query(KBExample).all())

            # Truth Guardrail still renders ONLY catalog prices/specs
            allowed = get_allowed_template_ids(s, persona_id="sale_1", task_type="comment")
            rendered = render_and_validate_ai_output(
                ai_output=parsed,
                catalog_adapter=adapter,
                allowed_templates=allowed,
                customer_source_text="Cần mua Dell Latitude 5420 văn phòng",
            )
            assert rendered.passed is True
            assert "11.500.000" in (rendered.rendered_text or "")
            assert "12.500.000" not in (rendered.rendered_text or "")

        assert len(captured_bodies) == 1
        prompt_text = captured_bodies[0]["messages"][0]["content"]
        assert "kb_style_examples_json" in prompt_text
        assert "ONLY use catalog_snapshot_json" in prompt_text
        assert "UNIQUE_WRONG_PERSONA_MARKER" not in prompt_text
        assert "UNIQUE_UNAPPROVED_MARKER" not in prompt_text
        assert "0987654321" not in prompt_text
        assert "0912345678" not in prompt_text
        assert "12.500.000" not in prompt_text
        assert "11tr" not in prompt_text
        assert "[PHONE]" in prompt_text
        assert "[CATALOG_PRICE]" in prompt_text

        # Parse the exact inputs JSON embedded in the prompt to verify <= 3 examples and persona filter
        inputs_marker = "Inputs: "
        inputs_obj = json.loads(prompt_text.split(inputs_marker, 1)[1])
        kb_list = json.loads(inputs_obj["kb_style_examples_json"])
        assert 1 <= len(kb_list) <= 3
        assert all(ex["persona_id"] in ("sale_1", "ALL") for ex in kb_list)
    finally:
        eng.dispose()


def test_r3c4_readonly_retrieval_does_not_commit_open_tx_and_dify_offline_compatible(
    tmp_path: Path,
) -> None:
    eng, SessionFactory, adapter = _seed_r3c4_env(tmp_path)
    try:
        with SessionFactory() as s:
            s.add(
                KBExample(
                    id="kb_tx_check",
                    category="GENERAL",
                    customer_question="Tìm Dell Latitude văn phòng",
                    sale_answer="Dạ bên em sẵn hàng ạ",
                    persona_id="ALL",
                    embedding_json=json.dumps(_build_sparse_vector("Tìm Dell Latitude văn phòng")),
                    is_approved=True,
                    usage_count=0,
                    created_at=utcnow(),
                )
            )
            s.commit()

        # Open a transaction with an uncommitted insert, run record_usage=False retrieval, then rollback
        with SessionFactory() as s:
            s.add(
                KBExample(
                    id="kb_uncommitted_caller_row",
                    category="GENERAL",
                    customer_question="Pending row",
                    sale_answer="Should not be committed by retrieval",
                    persona_id="ALL",
                    embedding_json="{}",
                    is_approved=False,
                    usage_count=0,
                    created_at=utcnow(),
                )
            )
            s.flush()
            hits = retrieve_similar_kb_examples(
                s,
                query_text="Dell Latitude văn phòng",
                persona_id="sale_1",
                top_k=3,
                record_usage=False,
            )
            assert len(hits) == 1
            s.rollback()

        with SessionFactory() as other:
            assert other.get(KBExample, "kb_uncommitted_caller_row") is None

        # Offline heuristic_fallback and Dify request building remain compatible
        orch_offline = StatelessAIOrchestrator(mode="heuristic_fallback")
        with SessionFactory() as s:
            ok_off, parsed_off, _ = orch_offline.execute_stateless_workflow(
                s,
                account_id="acc_sale_1",
                entity_id="post_off_1",
                task_type="comment",
                persona_id="sale_1",
                customer_text="Cần tìm Dell Latitude 5420 văn phòng",
                catalog_adapter=adapter,
            )
            assert ok_off is True and parsed_off is not None, f"offline failed: {_}"

        # Legacy schema without kb_examples table returns empty safely
        with eng.begin() as conn:
            conn.execute(text("DROP TABLE kb_examples"))
        with SessionFactory() as s:
            assert (
                retrieve_similar_kb_examples(
                    s,
                    query_text="Dell Latitude",
                    persona_id="sale_1",
                    top_k=3,
                    record_usage=False,
                )
                == []
            )
    finally:
        eng.dispose()
