"""Offline regression tests for R3A: Catalog truth (Copilot, Spec-Card) & Reverse matching / Outreach."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.autosale.ai_director import AISalesDirector
from app.autosale.copilot import calculate_installment, compare_skus, estimate_tradein
from app.autosale.followups import schedule_followups_for_conversation
from app.autosale.reverse_matching import find_reverse_demand_matches
from app.autosale.spec_card import generate_spec_card_png
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AttributionCode,
    Base,
    ChannelType,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import make_engine
from app.supervisor import supervisor


def _r3a_catalog_rows() -> list[dict[str, Any]]:
    return [
        {
            "sku": "TP-T14-OK",
            "model_name": "ThinkPad T14 Gen 2",
            "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 11_500_000,
            "status": "CON_HANG",
            "warranty_note": "BH 6 tháng CitiLap",
            "battery_test": "",  # Intentionally empty to verify no fabricated battery claim
            "source_updated_at": "2026-11-23T01:00:00Z",
        },
        {
            "sku": "DELL-5420-OK",
            "model_name": "Dell Latitude 5420",
            "specs_summary": "i5-1135G7 / 16GB / 256GB NVMe / 14 FHD",
            "price_vnd": 10_200_000,
            "status": "CON_HANG",
            "warranty_note": "BH 3 tháng CitiLap",
            "battery_test": "Pin ~4h30 xem YouTube",
            "source_updated_at": "2026-11-23T01:00:00Z",
        },
        {
            "sku": "DELL-7420-COC",
            "model_name": "Dell Latitude 7420",
            "specs_summary": "i7-1185G7 / 16GB / 512GB NVMe / 14 FHD",
            "price_vnd": 12_900_000,
            "status": "DAT_COC",
            "warranty_note": "BH 6 tháng",
            "battery_test": "Pin ~5h",
            "source_updated_at": "2026-11-23T01:00:00Z",
        },
    ]


@pytest.fixture()
def r3a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r3a_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_r3a_catalog_rows(), fetched_at=datetime.now(UTC))
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))

    with SessionFactory() as s:
        s.add(
            Account(
                id="acc_sale_1",
                name="Sale 1",
                channel_type=ChannelType.PERSONAL.value,
                persona_id="sale_1",
                status=AccountStatus.ACTIVE.value,
                stop_flag=False,
                messenger_mode=MessengerMode.AI_AUTO.value,
            )
        )
        s.add(
            Account(
                id="acc_paused",
                name="Sale Paused",
                channel_type=ChannelType.PERSONAL.value,
                persona_id="sale_2",
                status=AccountStatus.PAUSED.value,
                stop_flag=False,
                messenger_mode=MessengerMode.AI_AUTO.value,
            )
        )
        s.add(
            FacebookGroup(
                id="grp_1",
                name="Chợ Laptop HN",
                fb_group_id="123456",
                allow_comment=True,
                allow_post=True,
            )
        )
        set_stop_all(s, enabled=False, actor="test")
        yield s, adapter, tmp_path

    eng.dispose()


# ==================== 1. Copilot Catalog Truth & Manual Trade-in ====================


def test_copilot_rejects_dat_coc_missing_and_stale_and_no_fake_battery(r3a_env) -> None:
    _s, adapter, _tmp = r3a_env

    # R0-01: compare_skus rejects DAT_COC
    cmp_coc = compare_skus(adapter, sku_a="TP-T14-OK", sku_b="DELL-7420-COC")
    assert cmp_coc["ok"] is False
    assert "SKU_NOT_SELLABLE" in cmp_coc["error"]

    # Missing SKU rejected
    cmp_miss = compare_skus(adapter, sku_a="TP-T14-OK", sku_b="NO-SUCH-SKU")
    assert cmp_miss["ok"] is False
    assert "SKU_NOT_FOUND" in cmp_miss["error"]

    # Valid CON_HANG pair with empty battery_test does NOT claim "Đã test kỹ tại shop"
    cmp_ok = compare_skus(adapter, sku_a="TP-T14-OK", sku_b="DELL-5420-OK")
    assert cmp_ok["ok"] is True
    assert "Đã test kỹ tại shop" not in cmp_ok["copy_text"]
    assert "Pin ~4h30 xem YouTube" in cmp_ok["copy_text"]

    # Installment rejects DAT_COC
    ins_coc = calculate_installment(adapter, sku="DELL-7420-COC", down_payment_pct=20)
    assert ins_coc["ok"] is False
    assert "SKU_NOT_SELLABLE" in ins_coc["error"]

    # Trade-in: manual valuation required, null estimates/topup, target_sku validated
    ti_ok = estimate_tradein(
        model_name="Dell Inspiron 3501",
        cpu_tier="i5_gen10",
        ram_gb=8,
        ssd_gb=256,
        condition="GOOD",
        target_sku="TP-T14-OK",
        catalog_adapter=adapter,
    )
    assert ti_ok["ok"] is True
    assert ti_ok["manual_valuation_required"] is True
    assert ti_ok["estimated_min_vnd"] is None
    assert ti_ok["estimated_max_vnd"] is None
    assert ti_ok["topup_min_vnd"] is None
    assert ti_ok["topup_max_vnd"] is None
    assert ti_ok["target_price_vnd"] == 11_500_000

    ti_coc = estimate_tradein(
        model_name="Dell Inspiron 3501",
        target_sku="DELL-7420-COC",
        catalog_adapter=adapter,
    )
    assert ti_coc["ok"] is False
    assert "SKU_NOT_SELLABLE" in ti_coc["error"]

    # Stale catalog rejected across compare, installment, and trade-in with target_sku
    stale_ts = datetime.now(UTC) - timedelta(minutes=45)
    adapter.set_snapshot_from_rows(_r3a_catalog_rows(), fetched_at=stale_ts)
    assert compare_skus(adapter, sku_a="TP-T14-OK", sku_b="DELL-5420-OK")["ok"] is False
    assert "CATALOG_STALE" in compare_skus(adapter, sku_a="TP-T14-OK", sku_b="DELL-5420-OK")["error"]
    assert "CATALOG_STALE" in calculate_installment(adapter, sku="TP-T14-OK")["error"]
    assert "CATALOG_STALE" in estimate_tradein(
        model_name="Dell", target_sku="TP-T14-OK", catalog_adapter=adapter
    )["error"]


# ==================== 2. Spec-Card Truth & Promo Perk Verification ====================


def test_spec_card_service_and_api_truth_and_promo_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "r3a_sc.sqlite"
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
    adapter.set_snapshot_from_rows(_r3a_catalog_rows(), fetched_at=datetime.now(UTC))

    # Direct generator rejects DAT_COC item
    coc_item = adapter.get_snapshot().items_by_sku["DELL-7420-COC"]
    with pytest.raises(ValueError, match="SKU_NOT_SELLABLE"):
        generate_spec_card_png(coc_item, persona_id="sale_1", output_dir=tmp_path / "sc")

    # Direct generator with arbitrary promo_code WITHOUT promo_perk produces identical PNG to no promo
    ok_item = adapter.get_snapshot().items_by_sku["TP-T14-OK"]
    p_none = generate_spec_card_png(ok_item, persona_id="sale_1", output_dir=tmp_path / "sc")
    p_unapproved = generate_spec_card_png(
        ok_item, persona_id="sale_1", promo_code="FREE-MACBOOK", promo_perk=None, output_dir=tmp_path / "sc"
    )
    assert hashlib.sha256(p_none.read_bytes()).hexdigest() == hashlib.sha256(p_unapproved.read_bytes()).hexdigest()

    p_approved = generate_spec_card_png(
        ok_item,
        persona_id="sale_1",
        promo_code="SV-T11",
        promo_perk="Tang chuot khong day",
        output_dir=tmp_path / "sc",
    )
    assert hashlib.sha256(p_none.read_bytes()).hexdigest() != hashlib.sha256(p_approved.read_bytes()).hexdigest()

    # HTTP endpoint checks
    import app.api.routes_autosale as routes_mod

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(routes_mod, "catalog_adapter", adapter)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "r3a_token")
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "sc_api"))
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login = client.post(
                "/login",
                data={"username": "admin", "password": "r3a_token", "next": "/ai-hub"},
                follow_redirects=False,
            )
            assert login.status_code == 303

            with TestingSessionLocal() as s:
                s.add(AttributionCode(code="ACTIVE-1", perk_text="Tang tui chong soc", is_active=True, created_at=utcnow()))
                s.add(AttributionCode(code="INACTIVE-1", perk_text="Tang qua cu", is_active=False, created_at=utcnow()))
                s.commit()

            # DAT_COC -> 409
            r_coc = client.get("/api/autosale/spec-card/DELL-7420-COC")
            assert r_coc.status_code == 409

            # Missing -> 404
            r_miss = client.get("/api/autosale/spec-card/NO-SKU")
            assert r_miss.status_code == 404

            # Unknown / inactive promo produces identical bytes to no promo (no invented gift promise)
            b_base = client.get("/api/autosale/spec-card/TP-T14-OK?persona_id=sale_1").content
            b_unk = client.get("/api/autosale/spec-card/TP-T14-OK?persona_id=sale_1&promo_code=RANDOM999").content
            b_inact = client.get("/api/autosale/spec-card/TP-T14-OK?persona_id=sale_1&promo_code=INACTIVE-1").content
            b_act = client.get("/api/autosale/spec-card/TP-T14-OK?persona_id=sale_1&promo_code=ACTIVE-1").content
            assert hashlib.sha256(b_base).hexdigest() == hashlib.sha256(b_unk).hexdigest()
            assert hashlib.sha256(b_base).hexdigest() == hashlib.sha256(b_inact).hexdigest()
            assert hashlib.sha256(b_base).hexdigest() != hashlib.sha256(b_act).hexdigest()

            # Stale catalog -> 503
            adapter.set_snapshot_from_rows(_r3a_catalog_rows(), fetched_at=datetime.now(UTC) - timedelta(minutes=45))
            r_stale = client.get("/api/autosale/spec-card/TP-T14-OK")
            assert r_stale.status_code == 503
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


# ==================== 3. Reverse Matching & Proactive Outreach ====================


def test_reverse_matching_excludes_closed_human_active_and_inactive_accounts(r3a_env) -> None:
    session, adapter, _tmp = r3a_env

    # 1. LOST + HUMAN_ACTIVE conversation asking for Dell Latitude -> MUST be excluded
    c_lost_human = Conversation(
        id="conv_lost_human",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_lost_human",
        customer_name="Khách Đã Đóng",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="LOST",
        created_at=utcnow(),
    )
    # 2. Open HUMAN_ACTIVE conversation -> MUST be excluded
    c_human = Conversation(
        id="conv_human_only",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_human_only",
        customer_name="Khách Sale Đang Chat",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="QUALIFIED",
        created_at=utcnow(),
    )
    # 3. Conversation on PAUSED account -> MUST be excluded
    c_paused = Conversation(
        id="conv_on_paused",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_paused",
        external_thread_id="th_on_paused",
        customer_name="Khách Nick Tạm Dừng",
        handoff_state=HandoffState.AI_DRAFT.value,
        lead_outcome="QUALIFIED",
        created_at=utcnow(),
    )
    # 4. Eligible open AI_DRAFT conversation on active account -> SHOULD match
    c_ok = Conversation(
        id="conv_eligible_rm",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_eligible_rm",
        customer_name="Anh Tuấn",
        handoff_state=HandoffState.AI_DRAFT.value,
        lead_outcome="QUALIFIED",
        created_at=utcnow(),
    )
    session.add_all([c_lost_human, c_human, c_paused, c_ok])
    session.flush()
    for c in (c_lost_human, c_human, c_paused, c_ok):
        session.add(
            Message(
                id=f"m_{c.id}",
                conversation_id=c.id,
                channel_type=c.channel_type,
                account_id=c.account_id,
                external_msg_id=f"ext_{c.id}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Mình cần tìm ThinkPad T14 tầm 11-12tr văn phòng",
                created_at=utcnow(),
            )
        )
    session.commit()

    matches = find_reverse_demand_matches(session, catalog_adapter=adapter, min_score=50)
    matched_ids = {m.source_id for m in matches}
    assert "conv_eligible_rm" in matched_ids
    assert "conv_lost_human" not in matched_ids
    assert "conv_human_only" not in matched_ids
    assert "conv_on_paused" not in matched_ids

    # Suggested message for TP-T14-OK (empty battery_test) must NOT fabricate battery tested claim
    for m in matches:
        if m.sku == "TP-T14-OK":
            assert "đã test kỹ tại shop" not in m.suggested_message.lower()


def test_outreach_history_consent_budget_and_query_count(r3a_env):
    from sqlalchemy import event

    from app.autosale.inbox_pro import record_customer_opt_out

    session, adapter, _ = r3a_env
    engine = session.get_bind()
    reads = []

    def count_reads(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", count_reads)
    try:
        for n in range(8):
            cid = f"buyer_{n}"
            session.add(Conversation(id=cid, account_id="acc_sale_1", external_thread_id=cid,
                                     channel_type="PERSONAL", handoff_state="AI_DRAFT"))
            session.flush()
            turns = ["Đừng nhắn nữa", "ThinkPad T14 15tr5", "văn phòng", "máy cũ", "ThinkPad", "12tr"]
            if n != 1:
                turns.append("Đồng ý nhận tin")
            for k, body in enumerate(turns):
                mid = f"{cid}_{k}"
                session.add(Message(id=mid, conversation_id=cid, external_msg_id=mid,
                                    account_id="acc_sale_1", channel_type="PERSONAL",
                                    sender_origin="CUSTOMER", content_text=body))
            if n == 2:
                record_customer_opt_out(session, cid)
            session.commit()
            if n in (0, 7):
                reads.clear()
                matches = find_reverse_demand_matches(session, catalog_adapter=adapter, min_score=1)
                if n == 0:
                    baseline = len(reads)
                else:
                    assert len(reads) == baseline
        found = {m.source_id: m for m in matches}
        assert found["buyer_0"].customer_budget_vnd == 12_000_000
        assert "buyer_1" not in found and "buyer_2" not in found
        director = AISalesDirector(catalog_adapter=adapter)
        for cid in ("buyer_1", "buyer_2"):
            result = director.execute_tool(
                session, tool_name="draft_proactive_outreach", autonomy_level="FULL_AUTO",
                arguments={"sku": "TP-T14-OK", "customer_name": "A", "source_id": cid,
                           "account_id": "acc_sale_1", "message_text": "Hi"},
            )
            assert result == {"ok": False, "error": "CUSTOMER_OPT_OUT"}
            assert not session.query(Message).filter(Message.conversation_id == cid,
                                                      Message.sender_origin != "CUSTOMER").first()
    finally:
        event.remove(engine, "before_cursor_execute", count_reads)


def test_draft_proactive_outreach_guards_dedup_original_thread_and_post_draft(r3a_env) -> None:
    session, adapter, _tmp = r3a_env
    director = AISalesDirector(catalog_adapter=adapter)

    # Seed conversations & post
    c_human = Conversation(
        id="conv_human_block",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_human_block",
        customer_name="Anh A",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="QUALIFIED",
        created_at=utcnow(),
    )
    c_open = Conversation(
        id="conv_open_orig",
        channel_type=ChannelType.PERSONAL.value,
        account_id="acc_sale_1",
        external_thread_id="th_open_orig",
        customer_name="Chị B",
        handoff_state=HandoffState.AI_DRAFT.value,
        lead_outcome="QUALIFIED",
        created_at=utcnow(),
    )
    p_buyer = DiscoveredPost(
        id="dp_buyer_1",
        fb_post_id="fb_p_1",
        group_id="grp_1",
        author_id="fb_u_1",
        author_name="Hùng Dev",
        content_text="Cần tìm ThinkPad T14 tầm 11.5tr",
        status=DiscoveredPostStatus.SHADOW_LOGGED.value,
        assigned_account_id="acc_sale_1",
        intent="BUY_LAPTOP",
        lead_score=90,
        created_at=utcnow(),
    )
    session.add_all([c_human, c_open, p_buyer])
    session.commit()

    # 1. Rejects unknown source, paused account, DAT_COC SKU, and HUMAN_ACTIVE conversation
    assert director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "X", "source_id": "missing_src", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )["error"] == "SOURCE_NOT_FOUND:missing_src"

    assert director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "X", "source_id": "conv_open_orig", "account_id": "acc_paused"},
        autonomy_level="FULL_AUTO",
    )["error"] == "ACCOUNT_INACTIVE_OR_STOPPED:acc_paused"

    assert "SKU_NOT_SELLABLE" in director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "DELL-7420-COC", "customer_name": "X", "source_id": "conv_open_orig", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )["error"]

    assert director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Anh A", "source_id": "conv_human_block", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )["error"] == "CONVERSATION_HUMAN_ACTIVE"
    # Verify NO synthetic proactive_conv_human_block thread was created!
    assert session.query(Conversation).filter(Conversation.external_thread_id.like("proactive_%")).count() == 0

    # 2. Open Conversation: writes to ORIGINAL thread, preserves handoff_state, ignores fake LLM price, deduplicates
    r1 = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={
            "sku": "TP-T14-OK",
            "customer_name": "Tên sai",
            "source_id": "conv_open_orig",
            "account_id": "acc_sale_1",
            "message_text": "Giảm sốc chỉ còn 5.000.000đ pin 10 tiếng!",  # LLM hallucinated price/spec
        },
        autonomy_level="FULL_AUTO",
    )
    assert r1["ok"] is True
    assert r1["conversation_id"] == "conv_open_orig"
    assert r1["deduplicated"] is False
    session.refresh(c_open)
    assert c_open.handoff_state == HandoffState.AI_DRAFT.value  # Unchanged!
    msgs = session.query(Message).filter(Message.conversation_id == "conv_open_orig").all()
    assert len(msgs) == 1
    assert "Chị B" in msgs[0].content_text and "Tên sai" not in msgs[0].content_text
    assert "11.500.000đ" in msgs[0].content_text
    assert "5.000.000đ" not in msgs[0].content_text

    # Repeated call deduplicates (does NOT append duplicate draft)
    r2 = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Chị B", "source_id": "conv_open_orig", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )
    assert r2["ok"] is True and r2["deduplicated"] is True
    assert session.query(Message).filter(Message.conversation_id == "conv_open_orig").count() == 1

    # 3. DiscoveredPost source (even in FULL_AUTO): draft-only, NEVER AI_AUTO, NEVER enters auto-followup!
    rp1 = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Hùng Dev", "source_id": "dp_buyer_1", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )
    assert rp1["ok"] is True
    assert rp1["draft_only"] is True
    assert rp1["can_auto_send"] is False
    draft_conv = session.get(Conversation, rp1["conversation_id"])
    assert draft_conv is not None
    assert draft_conv.handoff_state == HandoffState.AI_DRAFT.value
    assert draft_conv.sync_state != SyncState.READY.value
    assert schedule_followups_for_conversation(session, conversation_id=draft_conv.id) == []

    # Repeated call for same post + SKU deduplicates
    rp2 = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Hùng Dev", "source_id": "dp_buyer_1", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )
    assert rp2["ok"] is True and rp2["deduplicated"] is True
    assert session.query(Message).filter(Message.conversation_id == draft_conv.id).count() == 1

    # 4. Calling outreach using the synthetic draft_post conversation ID MUST be rejected
    r_synth = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Hùng Dev", "source_id": draft_conv.id, "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )
    assert r_synth["ok"] is False
    assert r_synth["error"] == "SYNTHETIC_DRAFT_SOURCE_NOT_ALLOWED"

    # 5. Post assigned to paused/stopped account CANNOT be hijacked by passing an active account_id
    p_paused_post = DiscoveredPost(
        id="dp_paused_acc_post",
        fb_post_id="fb_p_paused",
        group_id="grp_1",
        author_id="fb_u_p",
        author_name="Khách Paused",
        content_text="Tìm ThinkPad T14",
        status=DiscoveredPostStatus.SHADOW_LOGGED.value,
        assigned_account_id="acc_paused",
        intent="BUY_LAPTOP",
        lead_score=85,
        created_at=utcnow(),
    )
    session.add(p_paused_post)
    session.commit()
    r_hijack = director.execute_tool(
        session,
        tool_name="draft_proactive_outreach",
        arguments={"sku": "TP-T14-OK", "customer_name": "Khách Paused", "source_id": "dp_paused_acc_post", "account_id": "acc_sale_1"},
        autonomy_level="FULL_AUTO",
    )
    assert r_hijack["ok"] is False
    assert r_hijack["error"] == "POST_ACCOUNT_MISMATCH:acc_paused!=acc_sale_1"


def test_draft_proactive_outreach_reloads_stale_session_for_human_active_and_stop_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Two-session stale identity map regression:
    Session A holds stale Account(stop_flag=False) and Conversation(AI_DRAFT).
    Session B flips Conversation -> HUMAN_ACTIVE (and in case 2 Account.stop_flag -> True) and commits.
    Real execute_tool('draft_proactive_outreach') from Session A MUST reload fresh DB state and reject.
    """
    db_file = tmp_path / "r3a_stale_sess.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_r3a_catalog_rows(), fetched_at=datetime.now(UTC))
    director = AISalesDirector(catalog_adapter=adapter)

    with SessionFactory() as s:
        s.add(
            Account(
                id="acc_sale_1",
                name="Sale 1",
                channel_type=ChannelType.PERSONAL.value,
                persona_id="sale_1",
                status=AccountStatus.ACTIVE.value,
                stop_flag=False,
                messenger_mode=MessengerMode.AI_AUTO.value,
            )
        )
        s.add(
            Conversation(
                id="conv_stale_1",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_thread_id="th_stale_1",
                customer_name="Anh Minh",
                handoff_state=HandoffState.AI_DRAFT.value,
                lead_outcome="QUALIFIED",
                created_at=utcnow(),
            )
        )
        s.add(
            Conversation(
                id="conv_stale_2",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_thread_id="th_stale_2",
                customer_name="Chị Hoa",
                handoff_state=HandoffState.AI_DRAFT.value,
                lead_outcome="QUALIFIED",
                created_at=utcnow(),
            )
        )
        s.commit()

    # Case 1: Session A holds stale AI_DRAFT; Session B commits HUMAN_ACTIVE
    sa, sb = SessionFactory(), SessionFactory()
    try:
        assert sa.get(Conversation, "conv_stale_1").handoff_state == HandoffState.AI_DRAFT.value
        assert sa.get(Account, "acc_sale_1").stop_flag is False

        conv_b = sb.get(Conversation, "conv_stale_1")
        assert conv_b is not None
        conv_b.handoff_state = HandoffState.HUMAN_ACTIVE.value
        sb.commit()

        res_h = director.execute_tool(
            sa,
            tool_name="draft_proactive_outreach",
            arguments={"sku": "TP-T14-OK", "customer_name": "Anh Minh", "source_id": "conv_stale_1", "account_id": "acc_sale_1"},
            autonomy_level="FULL_AUTO",
        )
        assert res_h["ok"] is False
        assert res_h["error"] == "CONVERSATION_HUMAN_ACTIVE"

        # Case 2: Session A still holds stale stop_flag=False; Session B commits stop_flag=True
        acc_b = sb.get(Account, "acc_sale_1")
        assert acc_b is not None
        acc_b.stop_flag = True
        sb.commit()

        res_stop = director.execute_tool(
            sa,
            tool_name="draft_proactive_outreach",
            arguments={"sku": "TP-T14-OK", "customer_name": "Chị Hoa", "source_id": "conv_stale_2", "account_id": "acc_sale_1"},
            autonomy_level="FULL_AUTO",
        )
        assert res_stop["ok"] is False
        assert res_stop["error"] == "ACCOUNT_INACTIVE_OR_STOPPED:acc_sale_1"
    finally:
        sa.close()
        sb.close()
        eng.dispose()
