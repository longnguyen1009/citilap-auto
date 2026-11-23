"""Offline regression tests for R3C2: Evidence-backed Attribution Codes (inbound, outcome, report)."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import sessionmaker

from app.autosale.market_radar import compute_market_demand_report
from app.catalog.adapter import CatalogAdapter
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.kpi import tag_conversation_sales_outcome
from app.core.models import (
    Account,
    AccountStatus,
    AttributionCode,
    AttributionMention,
    AttributionWonOrder,
    Base,
    ChannelType,
    Conversation,
    FacebookGroup,
    HandoffState,
    MessengerMode,
    utcnow,
)
from app.core.sync import (
    InboxType,
    handle_chatwoot_message_webhook,
    observe_personal_messenger_event,
)
from app.db import make_engine


def _sample_rows() -> list[dict[str, Any]]:
    return [
        {
            "sku": "TP-T14-ATTR",
            "model_name": "ThinkPad T14 Gen 2",
            "specs_summary": "i5-1145G7 / 16GB / 512GB NVMe",
            "price_vnd": 11_500_000,
            "status": "CON_HANG",
            "source_updated_at": "2026-11-23T01:00:00Z",
        }
    ]


@pytest.fixture()
def r3c2_db(tmp_path: Path):
    db_file = tmp_path / "r3c2_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
    adapter.set_snapshot_from_rows(_sample_rows(), fetched_at=datetime.now(UTC))

    with SessionFactory() as s:
        s.add_all(
            [
                Account(
                    id="acc_sale_1",
                    name="Sale 1",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_1",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                ),
                Account(
                    id="acc_sale_2",
                    name="Sale 2",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_2",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                ),
                FacebookGroup(id="grp_1", name="Group 1", fb_group_id="1001"),
                FacebookGroup(id="grp_2", name="Group 2", fb_group_id="1002"),
            ]
        )
        s.flush()
        s.add_all(
            [
                AttributionCode(
                    code="SV-T11",
                    group_id="grp_1",
                    account_id=None,
                    perk_text="Tang chuot",
                    is_active=True,
                    created_at=utcnow(),
                ),
                AttributionCode(
                    code="INACT-99",
                    group_id=None,
                    account_id=None,
                    perk_text="Old perk",
                    is_active=False,
                    created_at=utcnow(),
                ),
                AttributionCode(
                    code="SALE2-ONLY",
                    group_id=None,
                    account_id="acc_sale_2",
                    perk_text="Sale 2 perk",
                    is_active=True,
                    created_at=utcnow(),
                ),
                AttributionCode(
                    code="GRP2-ONLY",
                    group_id="grp_2",
                    account_id=None,
                    perk_text="Group 2 perk",
                    is_active=True,
                    created_at=utcnow(),
                ),
            ]
        )
        s.commit()

    yield SessionFactory, adapter
    eng.dispose()


def test_inbound_customer_mentions_chatwoot_and_messenger_token_boundaries_echo_and_dedup(r3c2_db) -> None:
    SessionFactory, _adapter = r3c2_db

    with SessionFactory() as s:
        # 1. Chatwoot incoming CUSTOMER message with standalone token SV-T11 -> 1 mention
        out1 = handle_chatwoot_message_webhook(
            s,
            inbox_type=InboxType.FANPAGE_NATIVE.value,
            account_id="acc_sale_1",
            external_thread_id="th_cw_1",
            external_msg_id="m_cw_1",
            message_type="incoming",
            private=False,
            source_id=None,
            content_text="Shop ơi mình nhập mã SV-T11 nha!",
            create_ai_task_if_auto=False,
        )
        assert out1.action == "INGESTED_INBOUND"
        assert s.get(AttributionCode, "SV-T11").mentions_count == 1
        assert s.query(AttributionMention).filter(AttributionMention.code == "SV-T11").count() == 1

        # 2. Duplicate webhook event (same external_msg_id) -> 0 extra mentions
        out_dup = handle_chatwoot_message_webhook(
            s,
            inbox_type=InboxType.FANPAGE_NATIVE.value,
            account_id="acc_sale_1",
            external_thread_id="th_cw_1",
            external_msg_id="m_cw_1",
            message_type="incoming",
            private=False,
            source_id=None,
            content_text="Shop ơi mình nhập mã SV-T11 nha!",
            create_ai_task_if_auto=False,
        )
        assert out_dup.action == "DUPLICATE_IGNORED"
        assert s.get(AttributionCode, "SV-T11").mentions_count == 1

        # 3. Outgoing human, AI echo, and private note containing SV-T11 -> 0 extra mentions
        handle_chatwoot_message_webhook(
            s,
            inbox_type=InboxType.FANPAGE_NATIVE.value,
            account_id="acc_sale_1",
            external_thread_id="th_cw_1",
            external_msg_id="m_cw_out_1",
            message_type="outgoing",
            private=False,
            source_id=None,
            content_text="Dạ em áp dụng mã SV-T11 cho anh nhé!",
        )
        handle_chatwoot_message_webhook(
            s,
            inbox_type=InboxType.FANPAGE_NATIVE.value,
            account_id="acc_sale_1",
            external_thread_id="th_cw_1",
            external_msg_id="m_cw_echo_1",
            message_type="outgoing",
            private=False,
            source_id="br:dsp_123",
            content_text="Mã SV-T11 của bạn",
        )
        handle_chatwoot_message_webhook(
            s,
            inbox_type=InboxType.FANPAGE_NATIVE.value,
            account_id="acc_sale_1",
            external_thread_id="th_cw_1",
            external_msg_id="m_cw_priv_1",
            message_type="incoming",
            private=True,
            source_id=None,
            content_text="Note nội bộ SV-T11",
        )
        assert s.get(AttributionCode, "SV-T11").mentions_count == 1

        # 4. Substring non-matches -> 0 extra mentions
        for idx, sub_txt in enumerate(("ASV-T11", "SV-T119", "MY_SV-T11", "SV-T11-VIP")):
            handle_chatwoot_message_webhook(
                s,
                inbox_type=InboxType.FANPAGE_NATIVE.value,
                account_id="acc_sale_1",
                external_thread_id="th_cw_sub",
                external_msg_id=f"m_sub_{idx}",
                message_type="incoming",
                private=False,
                source_id=None,
                content_text=f"Mã {sub_txt}",
                create_ai_task_if_auto=False,
            )
        assert s.get(AttributionCode, "SV-T11").mentions_count == 1

        # 5. Messenger observer incoming CUSTOMER message with [SV-T11] -> +1 mention (total 2)
        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_ms_1",
            external_msg_id="m_ms_1",
            is_outgoing_on_dom=False,
            content_text="Anh thấy mã [sv-t11] trên group",
        )
        assert s.get(AttributionCode, "SV-T11").mentions_count == 2

        # 6. Messenger observer outgoing -> 0 extra mentions
        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_ms_1",
            external_msg_id="m_ms_out_1",
            is_outgoing_on_dom=True,
            content_text="Dạ em gửi mã SV-T11 ạ",
        )
        assert s.get(AttributionCode, "SV-T11").mentions_count == 2


def test_attribution_scope_inactive_and_preserves_verified_source_tag(r3c2_db) -> None:
    SessionFactory, _adapter = r3c2_db

    with SessionFactory() as s:
        conv = Conversation(
            id="conv_grp1_verified",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_grp1_verified",
            source_tag="src:group:grp_1",
            handoff_state=HandoffState.AI_DRAFT.value,
            created_at=utcnow(),
        )
        s.add(conv)
        s.commit()

        # Inactive code, wrong account scope (SALE2-ONLY), wrong group scope (GRP2-ONLY) -> all ignored!
        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_grp1_verified",
            external_msg_id="m_scope_1",
            is_outgoing_on_dom=False,
            content_text="Thử mã INACT-99 và SALE2-ONLY và GRP2-ONLY",
        )
        assert s.get(AttributionCode, "INACT-99").mentions_count == 0
        assert s.get(AttributionCode, "SALE2-ONLY").mentions_count == 0
        assert s.get(AttributionCode, "GRP2-ONLY").mentions_count == 0
        s.refresh(conv)
        assert conv.source_tag == "src:group:grp_1"

        # Valid in-scope SV-T11 -> recorded AND source_tag preserved
        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_grp1_verified",
            external_msg_id="m_scope_2",
            is_outgoing_on_dom=False,
            content_text="Mình có mã SV-T11 nhé",
        )
        assert s.get(AttributionCode, "SV-T11").mentions_count == 1
        s.refresh(conv)
        assert conv.source_tag == "src:group:grp_1"


def test_won_attribution_idempotent_order_code_dedup_reversal_and_report(r3c2_db) -> None:
    SessionFactory, adapter = r3c2_db

    with SessionFactory() as s:
        # Two conversations mentioning SV-T11
        o1 = observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_won_1",
            external_msg_id="m_w1",
            is_outgoing_on_dom=False,
            content_text="Chốt máy mã SV-T11",
        )
        o2 = observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_won_2",
            external_msg_id="m_w2",
            is_outgoing_on_dom=False,
            content_text="Mình nhắn lại mã SV-T11",
        )
        assert o1.conversation_id is not None and o2.conversation_id is not None

        # 1. Repeated WON on conv 1 with ORD-100 -> counted ONCE
        tag_conversation_sales_outcome(s, conversation_id=o1.conversation_id, outcome="WON", order_code="ORD-100")
        tag_conversation_sales_outcome(s, conversation_id=o1.conversation_id, outcome="WON", order_code="ORD-100")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1

        # 2. Second conversation with SAME order_code="ORD-100" -> STILL counted ONCE!
        tag_conversation_sales_outcome(s, conversation_id=o2.conversation_id, outcome="WON", order_code="ord-100")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1
        assert s.query(AttributionWonOrder).filter(AttributionWonOrder.code == "SV-T11").count() == 1

        # 3. Conv 1 flips WON -> LOST while conv 2 still WON with ORD-100 -> stays 1
        tag_conversation_sales_outcome(s, conversation_id=o1.conversation_id, outcome="LOST")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1

        # 4. Conv 2 flips WON -> QUALIFIED -> drops to 0
        tag_conversation_sales_outcome(s, conversation_id=o2.conversation_id, outcome="QUALIFIED")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 0
        assert s.query(AttributionWonOrder).filter(AttributionWonOrder.code == "SV-T11").count() == 0

        # 5. Fallback without order_code, then upgraded to order_code -> still 1 (no double count)
        tag_conversation_sales_outcome(s, conversation_id=o1.conversation_id, outcome="WON", order_code=None)
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1
        tag_conversation_sales_outcome(s, conversation_id=o1.conversation_id, outcome="WON", order_code="ORD-200")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1

        # 6. Add an unattributed WON conversation and verify Market Radar report honesty
        c_direct = Conversation(
            id="conv_direct_won",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_direct_won",
            lead_outcome="WON",
            order_code="ORD-DIRECT",
            created_at=utcnow(),
        )
        s.add(c_direct)
        s.commit()

        report = compute_market_demand_report(s, catalog_adapter=adapter, days=30)
        summary = report["attribution_summary"]
        assert summary["won_conversations_in_window"] == 2
        assert summary["unique_won_orders_in_window"] == 2
        assert summary["attributed_won_in_window"] == 1
        assert summary["unattributed_won_in_window"] == 1
        assert summary["lifetime_unique_attributed_won_orders"] == 1
        assert summary["lifetime_code_won_associations"] == 1
        assert summary["code_counters_window"] == "lifetime"
        assert summary["coverage_scope"] == "code_mention_evidence_only"
        assert summary["has_monetary_roi"] is False
        sv_row = next(c for c in report["attribution_codes"] if c["code"] == "SV-T11")
        assert sv_row["mentions_count"] == 2
        assert sv_row["won_orders_count"] == 1
        assert sv_row["counters_window"] == "lifetime"


def test_unique_order_summary_multi_code_associations_group_dedup_and_zero_legacy_fallback(
    r3c2_db,
) -> None:
    """
    1. Two WON conversations sharing SAME-ORDER must count as 1 unique order in both
       attribution_summary AND group_roi.won_orders (while won_conversations_in_window == 2).
    2. One order mentioning 2 active codes produces 2 code-order associations but 1 unique order.
    3. Legacy stored counters on AttributionCode with 0 evidence rows MUST report 0, not legacy count.
    """
    SessionFactory, adapter = r3c2_db

    with SessionFactory() as s:
        s.add(
            AttributionCode(
                code="VIP-22",
                group_id=None,
                account_id=None,
                perk_text="VIP perk",
                is_active=True,
                created_at=utcnow(),
            )
        )
        s.add(
            AttributionCode(
                code="LEGACY-NO-EVID",
                group_id=None,
                account_id=None,
                perk_text="Legacy",
                mentions_count=99,
                won_orders_count=42,
                is_active=True,
                created_at=utcnow(),
            )
        )
        s.commit()

        # Two conversations from grp_1 both mentioning SV-T11 & VIP-22 and sharing SAME-ORDER
        c1 = Conversation(
            id="conv_same_ord_1",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_same_ord_1",
            source_tag="src:group:grp_1",
            handoff_state=HandoffState.AI_DRAFT.value,
            created_at=utcnow(),
        )
        c2 = Conversation(
            id="conv_same_ord_2",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="th_same_ord_2",
            source_tag="src:group:grp_1",
            handoff_state=HandoffState.AI_DRAFT.value,
            created_at=utcnow(),
        )
        s.add_all([c1, c2])
        s.commit()

        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_same_ord_1",
            external_msg_id="m_so_1",
            is_outgoing_on_dom=False,
            content_text="Mình dùng cả SV-T11 và VIP-22 nhé",
        )
        observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_same_ord_2",
            external_msg_id="m_so_2",
            is_outgoing_on_dom=False,
            content_text="Nhắc lại mã SV-T11",
        )
        tag_conversation_sales_outcome(s, conversation_id="conv_same_ord_1", outcome="WON", order_code="SAME-ORDER")
        tag_conversation_sales_outcome(s, conversation_id="conv_same_ord_2", outcome="WON", order_code="SAME-ORDER")

        report = compute_market_demand_report(s, catalog_adapter=adapter, days=30)
        summary = report["attribution_summary"]
        assert summary["won_conversations_in_window"] == 2
        assert summary["unique_won_orders_in_window"] == 1
        assert summary["attributed_won_in_window"] == 1
        assert summary["unattributed_won_in_window"] == 0
        # 1 order associated with 2 codes -> 2 associations, 1 unique order!
        assert summary["lifetime_code_won_associations"] == 2
        assert summary["lifetime_unique_attributed_won_orders"] == 1

        # Group won_orders deduplicated by unique order too
        g1 = next(g for g in report["group_roi"] if g["group_id"] == "grp_1")
        assert g1["won_orders"] == 1

        # Legacy stored counter with 0 evidence rows reports 0 (NOT 99 / 42)
        leg = next(c for c in report["attribution_codes"] if c["code"] == "LEGACY-NO-EVID")
        assert leg["mentions_count"] == 0
        assert leg["won_orders_count"] == 0

        # Owner conv_same_ord_1 changes WON/SAME-ORDER -> WON/ORDER-2:
        # SAME-ORDER must be preserved & reassigned to conv_same_ord_2, and ORDER-2 added for conv_same_ord_1!
        tag_conversation_sales_outcome(s, conversation_id="conv_same_ord_1", outcome="WON", order_code="ORDER-2")
        sv_orders = (
            s.query(AttributionWonOrder)
            .filter(AttributionWonOrder.code == "SV-T11")
            .order_by(AttributionWonOrder.order_key.asc())
            .all()
        )
        assert {(r.order_key, r.conversation_id) for r in sv_orders} == {
            ("order:SAME-ORDER", "conv_same_ord_2"),
            ("order:ORDER-2", "conv_same_ord_1"),
        }
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 2


def _get_verified_pg_test_url() -> str:
    import os
    from sqlalchemy.engine import make_url

    if os.getenv("CITILAP_RUN_POSTGRES_TESTS") != "1":
        pytest.skip("PostgreSQL concurrency test is opt-in (set CITILAP_RUN_POSTGRES_TESTS=1)")
    pg_url = os.getenv("CITILAP_TEST_POSTGRES_URL", "").strip()
    if not pg_url:
        pytest.skip("CITILAP_TEST_POSTGRES_URL is not set")
    parsed = make_url(pg_url)
    if not parsed.drivername.startswith("postgresql") or not (parsed.database or "").startswith("citilap_test_"):
        pytest.skip("CITILAP_TEST_POSTGRES_URL must be a postgresql URL targeting a citilap_test_* database")
    return pg_url


def test_postgres_concurrent_attribution_mentions_no_lost_update() -> None:
    """
    Opt-in PostgreSQL READ COMMITTED concurrency regression:
    Two independent DB connections simultaneously record distinct customer mentions for the same
    AttributionCode; sorted FOR UPDATE locking guarantees stored mentions_count == 2 == evidence count.
    """
    import threading
    import uuid
    from sqlalchemy import text

    pg_url = _get_verified_pg_test_url()
    schema_name = f"test_r3c2_{uuid.uuid4().hex[:8]}"
    eng = make_engine(pg_url, schema=schema_name)
    try:
        with eng.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
        Base.metadata.create_all(bind=eng)
        PGSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

        with PGSession() as s:
            s.add(
                Account(
                    id="acc_pg_1",
                    name="PG Sale 1",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_1",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                )
            )
            s.flush()
            s.add(
                AttributionCode(
                    code="PG-RACE-1",
                    group_id=None,
                    account_id=None,
                    perk_text="PG perk",
                    is_active=True,
                    created_at=utcnow(),
                )
            )
            s.commit()

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []
        mu = threading.Lock()

        def _worker(idx: int) -> None:
            with PGSession() as sess:
                barrier.wait(timeout=5.0)
                try:
                    observe_personal_messenger_event(
                        sess,
                        account_id="acc_pg_1",
                        external_thread_id=f"th_pg_{idx}",
                        external_msg_id=f"m_pg_{idx}",
                        is_outgoing_on_dom=False,
                        content_text="Khách dùng mã PG-RACE-1 nhé",
                    )
                except BaseException as exc:
                    with mu:
                        errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(1,))
        t2 = threading.Thread(target=_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert not t1.is_alive() and not t2.is_alive()

        assert errors == [], f"PG concurrent attribution errors: {errors}"
        with PGSession() as verify:
            evid_cnt = verify.query(AttributionMention).filter(AttributionMention.code == "PG-RACE-1").count()
            stored_cnt = verify.get(AttributionCode, "PG-RACE-1").mentions_count
            assert evid_cnt == 2
            assert stored_cnt == 2
    finally:
        with eng.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        eng.dispose()


def test_postgres_inbound_vs_outcome_same_conversation_no_deadlock() -> None:
    """
    Opt-in PostgreSQL deadlock regression:
    Inbound customer mention (`observe_personal_messenger_event`) and sales outcome update
    (`tag_conversation_sales_outcome`) on the SAME conversation both lock Conversation FIRST
    and AttributionCode SECOND, preventing DeadlockDetected across concurrent sessions.
    """
    import threading
    import uuid
    from sqlalchemy import text

    pg_url = _get_verified_pg_test_url()
    schema_name = f"test_r3c2_dl_{uuid.uuid4().hex[:8]}"
    eng = make_engine(pg_url, schema=schema_name)
    try:
        with eng.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
        Base.metadata.create_all(bind=eng)
        PGSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

        with PGSession() as s:
            s.add(
                Account(
                    id="acc_pg_dl",
                    name="PG DL Sale",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_1",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                )
            )
            s.flush()
            s.add(
                AttributionCode(
                    code="PG-DL-1",
                    group_id=None,
                    account_id=None,
                    perk_text="DL perk",
                    is_active=True,
                    created_at=utcnow(),
                )
            )
            s.commit()

            seed_out = observe_personal_messenger_event(
                s,
                account_id="acc_pg_dl",
                external_thread_id="th_pg_dl_1",
                external_msg_id="m_dl_seed",
                is_outgoing_on_dom=False,
                content_text="Seed mã PG-DL-1",
            )
            assert seed_out.conversation_id is not None
            conv_id = seed_out.conversation_id

        for round_idx in range(3):
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []
            mu = threading.Lock()

            def _inbound(r_idx: int) -> None:
                with PGSession() as sess:
                    barrier.wait(timeout=5.0)
                    try:
                        observe_personal_messenger_event(
                            sess,
                            account_id="acc_pg_dl",
                            external_thread_id="th_pg_dl_1",
                            external_msg_id=f"m_dl_round_{r_idx}",
                            is_outgoing_on_dom=False,
                            content_text="Nhắc lại mã PG-DL-1",
                        )
                    except BaseException as exc:
                        with mu:
                            errors.append(exc)

            def _outcome(r_idx: int) -> None:
                with PGSession() as sess:
                    barrier.wait(timeout=5.0)
                    try:
                        tag_conversation_sales_outcome(
                            sess,
                            conversation_id=conv_id,
                            outcome="WON" if r_idx % 2 == 0 else "QUALIFIED",
                            order_code=f"ORD-DL-{r_idx}",
                        )
                    except BaseException as exc:
                        with mu:
                            errors.append(exc)

            t1 = threading.Thread(target=_inbound, args=(round_idx,))
            t2 = threading.Thread(target=_outcome, args=(round_idx,))
            t1.start()
            t2.start()
            t1.join(timeout=15.0)
            t2.join(timeout=15.0)
            assert not t1.is_alive() and not t2.is_alive()
            assert errors == [], f"Deadlock or error in round {round_idx}: {errors}"

        with PGSession() as verify:
            m_evid = verify.query(AttributionMention).filter(AttributionMention.code == "PG-DL-1").count()
            w_evid = verify.query(AttributionWonOrder).filter(AttributionWonOrder.code == "PG-DL-1").count()
            ac = verify.get(AttributionCode, "PG-DL-1")
            assert ac is not None
            assert m_evid == 4
            assert ac.mentions_count == m_evid
            assert ac.won_orders_count == w_evid
    finally:
        with eng.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        eng.dispose()


def test_concurrent_two_conversations_same_order_reversal_sqlite(r3c2_db) -> None:
    """Two conversations sharing SAME-ORDER both flipped WON -> LOST concurrently on SQLite -> final 0."""
    import threading

    SessionFactory, _adapter = r3c2_db
    with SessionFactory() as s:
        o1 = observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_rev_sq_1",
            external_msg_id="m_rev_sq_1",
            is_outgoing_on_dom=False,
            content_text="Mã SV-T11",
        )
        o2 = observe_personal_messenger_event(
            s,
            account_id="acc_sale_1",
            external_thread_id="th_rev_sq_2",
            external_msg_id="m_rev_sq_2",
            is_outgoing_on_dom=False,
            content_text="Mã SV-T11",
        )
        assert o1.conversation_id is not None and o2.conversation_id is not None
        c1_id, c2_id = o1.conversation_id, o2.conversation_id
        tag_conversation_sales_outcome(s, conversation_id=c1_id, outcome="WON", order_code="REV-SQ-1")
        tag_conversation_sales_outcome(s, conversation_id=c2_id, outcome="WON", order_code="REV-SQ-1")
        assert s.get(AttributionCode, "SV-T11").won_orders_count == 1

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    mu = threading.Lock()

    def _flip_lost(cid: str) -> None:
        with SessionFactory() as sess:
            barrier.wait(timeout=5.0)
            try:
                tag_conversation_sales_outcome(sess, conversation_id=cid, outcome="LOST")
            except BaseException as exc:
                with mu:
                    errors.append(exc)

    t1 = threading.Thread(target=_flip_lost, args=(c1_id,))
    t2 = threading.Thread(target=_flip_lost, args=(c2_id,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == [], f"SQLite concurrent reversal errors: {errors}"

    with SessionFactory() as verify:
        assert verify.query(AttributionWonOrder).filter(AttributionWonOrder.code == "SV-T11").count() == 0
        assert verify.get(AttributionCode, "SV-T11").won_orders_count == 0


def test_postgres_concurrent_two_conversations_same_order_reversal_no_deadlock() -> None:
    """
    Opt-in PostgreSQL FK-lock deadlock regression:
    Two conversations c1 and c2 both WON with SHARED-ORD-PG are concurrently flipped to LOST.
    Using Conversation FOR NO KEY UPDATE (`key_share=True`) keeps FK `FOR KEY SHARE` on
    AttributionWonOrder reassignment deadlock-free, ending with 0 evidence rows and won_orders_count=0.
    """
    import threading
    import uuid
    from sqlalchemy import text

    pg_url = _get_verified_pg_test_url()
    schema_name = f"test_r3c2_rev_{uuid.uuid4().hex[:8]}"
    eng = make_engine(pg_url, schema=schema_name)
    try:
        with eng.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
        Base.metadata.create_all(bind=eng)
        PGSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

        with PGSession() as s:
            s.add(
                Account(
                    id="acc_pg_rev",
                    name="PG Rev Sale",
                    channel_type=ChannelType.PERSONAL.value,
                    persona_id="sale_1",
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                )
            )
            s.flush()
            s.add(
                AttributionCode(
                    code="PG-REV-1",
                    group_id=None,
                    account_id=None,
                    perk_text="Rev perk",
                    is_active=True,
                    created_at=utcnow(),
                )
            )
            s.commit()

            o1 = observe_personal_messenger_event(
                s,
                account_id="acc_pg_rev",
                external_thread_id="th_pg_rev_1",
                external_msg_id="m_pg_rev_1",
                is_outgoing_on_dom=False,
                content_text="Dùng mã PG-REV-1",
            )
            o2 = observe_personal_messenger_event(
                s,
                account_id="acc_pg_rev",
                external_thread_id="th_pg_rev_2",
                external_msg_id="m_pg_rev_2",
                is_outgoing_on_dom=False,
                content_text="Dùng mã PG-REV-1",
            )
            assert o1.conversation_id is not None and o2.conversation_id is not None
            c1_id, c2_id = o1.conversation_id, o2.conversation_id
            tag_conversation_sales_outcome(s, conversation_id=c1_id, outcome="WON", order_code="SHARED-ORD-PG")
            tag_conversation_sales_outcome(s, conversation_id=c2_id, outcome="WON", order_code="SHARED-ORD-PG")
            assert s.get(AttributionCode, "PG-REV-1").won_orders_count == 1

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []
        mu = threading.Lock()

        def _flip_lost(cid: str) -> None:
            with PGSession() as sess:
                barrier.wait(timeout=5.0)
                try:
                    tag_conversation_sales_outcome(sess, conversation_id=cid, outcome="LOST")
                except BaseException as exc:
                    with mu:
                        errors.append(exc)

        t1 = threading.Thread(target=_flip_lost, args=(c1_id,))
        t2 = threading.Thread(target=_flip_lost, args=(c2_id,))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == [], f"PG concurrent two-conv reversal deadlock/error: {errors}"

        with PGSession() as verify:
            assert verify.query(AttributionWonOrder).filter(AttributionWonOrder.code == "PG-REV-1").count() == 0
            assert verify.get(AttributionCode, "PG-REV-1").won_orders_count == 0
    finally:
        with eng.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        eng.dispose()
