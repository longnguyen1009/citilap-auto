"""Offline tests for model-accurate CatalogAdapter search and the enthusiastic Laptop Sales Brain/Skills."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.brain.skills import list_skills, match_relevant_skills
from app.brain.vault import build_brain_prompt_context, get_brain_root
from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import get_allowed_template_ids, seed_default_templates
from app.core.models import Account, AccountStatus, ChannelType, GroupMode, MessengerMode


def _make_multi_model_catalog(tmp_path: Path) -> CatalogAdapter:
    now_iso = datetime.now(UTC).isoformat()
    csv_path = tmp_path / "catalog_multi.csv"
    rows = [
        f"1972,Dell Latitude 7320 Detachable,i7 1180G7/16GB/512GB/13 FHD Touch,12000000,CON_HANG,{now_iso}",
        f"2338,Acer Nitro 5 Tiger 2022,i5-12500H/16/512/3050/FHD 165Hz,15490000,CON_HANG,{now_iso}",
        f"2332,Legion 5 2021 R7000P,R5-5600H/16/512/RTX 3050Ti/FHD 165Hz,17470000,CON_HANG,{now_iso}",
        f"2331,Legion 5 2021 R7000P,R7-5800H/16/512/RTX 3050Ti/FHD 165Hz,18060000,CON_HANG,{now_iso}",
        f"2136,Legion 5 2022 Y7000P,i5-12500H/16/512/RTX 3050/2.5K 165Hz,20510000,CON_HANG,{now_iso}",
        f"2275,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,29160000,CON_HANG,{now_iso}",
        f"2276,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,29160000,CON_HANG,{now_iso}",
        f"2360,Legion 5 2024 Y7000,i7-13650HX/24/512/4060/FHD 144Hz,28160000,CON_HANG,{now_iso}",
        f"1567,Honor Magicbook pro 14 2025,Ultra5 225H/32/1T/3K 120Hz,20780000,CON_HANG,{now_iso}",
    ]
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,source_updated_at\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )
    return CatalogAdapter(source_mode="csv", csv_path=csv_path)


def test_search_sellable_items_ranks_exact_y7000_2024_above_cheaper_r7000p(
    tmp_path: Path,
    db_session: Session,
) -> None:
    adapter = _make_multi_model_catalog(tmp_path)

    # Even though 2275/2360 cost ~28-29M (above the cheapest 8 laptops), exact query MUST put Y7000 2024 #1
    hits_2024 = adapter.search_sellable_items_for_query("Y7000 2024 còn ko ạ", limit=5)
    assert len(hits_2024) >= 2
    assert "2024" in hits_2024[0].model_name and "Y7000" in hits_2024[0].model_name
    # Identical (model_name, price_vnd) duplicates (2275 & 2276 at 29.16M) are deduplicated
    assert sum(1 for it in hits_2024 if it.price_vnd == 29160000) == 1

    # When customer asks for 2025 (not stocked), closest Y7000 2024 / Y7000P must beat unrelated Dell Latitude
    hits_2025 = adapter.search_sellable_items_for_query("thế còn mã Y7000 2025 không bạn ?", limit=5)
    assert "Y7000" in hits_2025[0].model_name

    # End-to-end heuristic selector chooses Y7000 2024 for "Y7000 2024 còn ko ạ"
    seed_default_templates(db_session)
    acc = Account(
        id="acc_test_y7000",
        name="Fanpage CitiLap",
        persona_id="sale_3",
        channel_type=ChannelType.FANPAGE.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
        status=AccountStatus.ACTIVE.value,
    )
    db_session.add(acc)
    db_session.commit()

    orch = StatelessAIOrchestrator()
    ok, parsed, info = orch.execute_stateless_workflow(
        db_session,
        account_id=acc.id,
        entity_id="conv_y7000_2024",
        task_type="chat",
        persona_id="sale_3",
        customer_text="Y7000 2024 còn ko ạ",
        catalog_adapter=adapter,
    )
    assert ok is True, info
    assert parsed is not None
    assert parsed["recommended_skus"][0] in ("2360", "2275")
    tpls = get_allowed_template_ids(db_session, persona_id="sale_3", task_type="chat")
    assert "sẵn hàng" in tpls["s3_chat_intro_general"].text_template.lower()


def test_laptop_sales_brain_and_5_new_skills_load_and_match() -> None:
    brain_root = get_brain_root()
    skills = list_skills(brain_root)
    slugs = {s["slug"] for s in skills if s["enabled"]}
    for expected in (
        "sale-chot-nhanh-nhiet-tinh",
        "tu-van-dung-ma-hoac-thay-the",
        "tu-van-gaming-do-hoa",
        "tu-van-ultrabook-van-phong",
        "chot-hen-xem-may-va-coc",
    ):
        assert expected in slugs

    matched_y7000 = match_relevant_skills(brain_root, "Y7000 2024 gaming đồ họa", top_k=3)
    assert len(matched_y7000) >= 1
    ctx = build_brain_prompt_context(query="Y7000 2024 còn ko", persona_id="sale_3")
    assert "Sale 3" in ctx
    assert "SKILLS" in ctx
