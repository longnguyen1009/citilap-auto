"""Offline regression tests for R3C1: Pancake KB, Market Radar, and Active Hours Schedule."""
from __future__ import annotations

import json
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.ai.client import process_pancake_chat_export_for_kb, strip_historical_prices
from app.autosale.market_radar import compute_market_demand_report
from app.autosale.schedule import is_account_in_active_hours
from app.autosale.semantic_memory import (
    MAX_KB_CONVERSATIONS_PER_BATCH,
    MAX_KB_MESSAGE_LENGTH,
    ingest_pancake_conversations_to_kb,
    retrieve_similar_kb_examples,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import (
    Account,
    AccountSchedule,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    KBExample,
    utcnow,
)
from app.db import make_engine
from app.supervisor import supervisor


@pytest.fixture()
def r3c1_db(tmp_path: Path):
    db_file = tmp_path / "r3c1_test.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")
    SessionFactory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    with SessionFactory() as s:
        s.add(
            Account(
                id="acc_sale_1",
                name="Sale 1",
                channel_type=ChannelType.PERSONAL.value,
                persona_id="sale_1",
                status=AccountStatus.ACTIVE.value,
                stop_flag=False,
            )
        )
        s.add(
            FacebookGroup(
                id="grp_1",
                name="Chợ Laptop HN",
                fb_group_id="111222333",
                allow_comment=True,
                allow_post=True,
            )
        )
        s.commit()

    yield SessionFactory, tmp_path
    eng.dispose()


# ==================== 1. Pancake KB: Price Stripping, Validation, Dedup ====================


def test_kb_price_stripping_full_vnd_and_preserves_hardware_specs() -> None:
    sample_text = (
        "ThinkPad T14 i5-1145G7 Gen 12 RAM 16GB SSD 512GB RTX 3060 man 2K 4K: "
        "Gia 12.500.000 VND, ban nhanh 12,500,000đ hoac 12500000 VNĐ, tam 12.5tr / 12 triệu / giam 500k."
    )
    cleaned = strip_historical_prices(sample_text)

    # All price formats stripped cleanly without fragments
    for forbidden in ("12.500.000", "12,500,000", "12500000", "12.5tr", "12 triệu", "500k", "VND", "VNĐ"):
        assert forbidden not in cleaned, f"Price fragment leaked: {forbidden} in {cleaned}"
    assert "[CATALOG_PRICE]" in cleaned

    # Hardware specs preserved intact
    for spec in ("i5-1145G7", "Gen 12", "16GB", "512GB", "RTX 3060", "2K", "4K"):
        assert spec in cleaned, f"Hardware spec stripped unexpectedly: {spec} in {cleaned}"

    # Verify through process_pancake_chat_export_for_kb directly
    res = process_pancake_chat_export_for_kb(
        [
            {
                "conversation_id": "pk_price_1",
                "messages": [
                    {"sender": "customer", "text": "Giá 12.500.000 VND có bớt không? SĐT 0912345678"},
                    {"sender": "sale", "text": "Mẫu i5-1145G7 16GB 512GB giá 12,500,000đ hoặc 12500000 VNĐ ạ"},
                ],
            }
        ],
        train_ratio=1.0,
    )
    turns = res["kb_train_docs"][0]["turns"]
    assert "12.500.000" not in turns[0]["text"]
    assert "0912345678" not in turns[0]["text"]
    assert "12,500,000" not in turns[1]["text"]
    assert "12500000" not in turns[1]["text"]
    assert "16GB" in turns[1]["text"] and "512GB" in turns[1]["text"]


def test_kb_nested_validation_bounds_no_pii_echo_no_partial_batch_and_concurrent_dedup(
    r3c1_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    SessionFactory, _tmp = r3c1_db

    with SessionFactory() as s:
        # 1. Invalid nested items: [None], messages=[None], non-string text -> ValueError, 0 DB writes
        for bad_batch in (
            [None],
            [{"conversation_id": "ok", "messages": [None]}],
            [{"conversation_id": "ok", "messages": "not_a_list"}],
            [{"conversation_id": "ok", "messages": [{"sender": "customer", "text": 12345}]}],
            # Partial batch: first valid, second invalid with PII in text -> 0 writes, NO PII in error!
            [
                {
                    "conversation_id": "valid_1",
                    "messages": [
                        {"sender": "customer", "text": "Máy có bảo hành không?"},
                        {"sender": "sale", "text": "Dạ bảo hành 6 tháng ạ!"},
                    ],
                },
                {
                    "conversation_id": "bad_2",
                    "messages": [
                        {
                            "sender": "customer",
                            "text": "0987654321 " + ("x" * (MAX_KB_MESSAGE_LENGTH + 10)),
                        }
                    ],
                },
            ],
            # Exceeds max batch size
            [
                {"conversation_id": f"c_{i}", "messages": [{"sender": "customer", "text": "hi"}]}
                for i in range(MAX_KB_CONVERSATIONS_PER_BATCH + 1)
            ],
        ):
            with pytest.raises(ValueError) as exc_info:
                ingest_pancake_conversations_to_kb(s, conversations=bad_batch)
            err_str = str(exc_info.value)
            assert err_str.startswith("INVALID_KB_PAYLOAD:")
            assert "0987654321" not in err_str
            assert s.query(KBExample).count() == 0

    # 2. Concurrent & repeated ingest deduplicates cleanly on source pair
    payload = [
        {
            "conversation_id": "pk_dedup_1",
            "messages": [
                {"sender": "customer", "text": "Ship tỉnh COD có được mở hộp đồng kiểm không? Giá 12.500.000 VND"},
                {"sender": "sale", "text": "Dạ có ạ, bên CitiLap ship COD đồng kiểm toàn quốc ạ!"},
            ],
        }
    ]
    barrier = threading.Barrier(2)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    mu = threading.Lock()

    def _ingest_worker() -> None:
        with SessionFactory() as sess:
            barrier.wait(timeout=5.0)
            try:
                res = ingest_pancake_conversations_to_kb(sess, conversations=payload)
                with mu:
                    results.append(res)
            except BaseException as exc:
                with mu:
                    errors.append(exc)

    t1 = threading.Thread(target=_ingest_worker)
    t2 = threading.Thread(target=_ingest_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == [], f"Unexpected concurrent KB ingest errors: {errors}"
    assert sum(r["kb_examples_added"] for r in results) == 1
    assert sum(r["skipped_duplicates"] for r in results) == 1

    with SessionFactory() as s:
        assert s.query(KBExample).count() == 1
        row = s.query(KBExample).one()
        assert "12.500.000" not in row.customer_question

        # Add an unapproved row and verify retrieval only returns approved examples
        s.add(
            KBExample(
                id="kb_unapproved_1",
                category="OBJECTION_SHIPPING",
                customer_question="Ship tỉnh COD đồng kiểm",
                sale_answer="Unapproved answer",
                persona_id="ALL",
                keywords_json="[]",
                embedding_json="{}",
                is_approved=False,
                created_at=utcnow(),
            )
        )
        s.commit()
        hits = retrieve_similar_kb_examples(s, query_text="Ship tỉnh COD đồng kiểm", top_k=5)
        assert len(hits) == 1
        assert hits[0]["id"] == row.id

    # 2b. Atomic batch rollback on second INSERT failure -> 0 rows persisted in a fresh Session
    from sqlalchemy import event

    db_file_atom = tmp_path / "r3c1_kb_atom.sqlite"
    atom_eng = make_engine(f"sqlite:///{db_file_atom}")
    Base.metadata.create_all(bind=atom_eng)
    AtomSession = sessionmaker(bind=atom_eng, autoflush=False, autocommit=False, expire_on_commit=False)

    insert_counter = 0

    def _fail_second_kb_insert(conn, cursor, statement, parameters, context, executemany):
        nonlocal insert_counter
        if "INSERT" in statement.upper() and "KB_EXAMPLES" in statement.upper():
            insert_counter += 1
            if insert_counter == 2:
                raise RuntimeError("REVIEW_SECOND_INSERT_ERROR")

    event.listen(atom_eng, "before_cursor_execute", _fail_second_kb_insert)
    try:
        two_qa_batch = [
            {
                "conversation_id": "pk_atom_1",
                "messages": [
                    {"sender": "customer", "text": "Hỏi câu 1"},
                    {"sender": "sale", "text": "Trả lời câu 1"},
                ],
            },
            {
                "conversation_id": "pk_atom_2",
                "messages": [
                    {"sender": "customer", "text": "Hỏi câu 2"},
                    {"sender": "sale", "text": "Trả lời câu 2"},
                ],
            },
        ]
        with AtomSession() as sa:
            with pytest.raises(RuntimeError, match="REVIEW_SECOND_INSERT_ERROR"):
                ingest_pancake_conversations_to_kb(sa, conversations=two_qa_batch)
            sa.rollback()

        with AtomSession() as s_verify:
            assert s_verify.query(KBExample).count() == 0
    finally:
        event.remove(atom_eng, "before_cursor_execute", _fail_second_kb_insert)
        atom_eng.dispose()

    # 3. API endpoint rejects [null] with HTTP 400 and no PII leak
    db_file = tmp_path / "r3c1_api.sqlite"
    test_engine = make_engine(f"sqlite:///{db_file}")
    TestingSessionLocal = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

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

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "r3c1_token")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            assert client.post(
                "/login",
                data={"username": "admin", "password": "r3c1_token", "next": "/ai-hub"},
                follow_redirects=False,
            ).status_code == 303
            html = client.get("/ai-hub?tab=memory").text
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
            assert m is not None
            csrf = m.group(1)

            r_null = client.post(
                "/api/autosale/kb/ingest",
                data={"csrf_token": csrf, "pancake_json": "[null]"},
                headers={"Accept": "application/json"},
            )
            assert r_null.status_code == 400
            assert "INVALID_KB_PAYLOAD" in r_null.json()["detail"]

            r_pii = client.post(
                "/api/autosale/kb/ingest",
                data={
                    "csrf_token": csrf,
                    "pancake_json": json.dumps(
                        [{"conversation_id": "x", "messages": [{"sender": "customer", "text": "0911222333 " + ("a" * 4500)}]}]
                    ),
                },
                headers={"Accept": "application/json"},
            )
            assert r_pii.status_code == 400
            assert "0911222333" not in r_pii.text
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


# ==================== 2. Market Radar: Stale vs Out-of-Stock, Brand/Use-case, Time Window ====================


def test_market_radar_stale_vs_out_of_stock_brand_usecase_and_window(r3c1_db) -> None:
    SessionFactory, tmp_path = r3c1_db
    now = utcnow()

    with SessionFactory() as s:
        # Buyer posts within 7 days
        s.add_all(
            [
                DiscoveredPost(
                    id="dp_match_tp",
                    fb_post_id="fb_mr_1",
                    group_id="grp_1",
                    content_text="Tìm ThinkPad T14 văn phòng tầm 11.5tr",
                    status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                    intent="BUY_LAPTOP",
                    lead_score=85,
                    customer_budget_vnd=11_500_000,
                    created_at=now - timedelta(days=1),
                ),
                DiscoveredPost(
                    id="dp_miss_mac",
                    fb_post_id="fb_mr_2",
                    group_id="grp_1",
                    content_text="Cần mua MacBook tầm 12tr",
                    status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                    intent="BUY_LAPTOP",
                    lead_score=85,
                    customer_budget_vnd=12_000_000,
                    created_at=now - timedelta(days=1),
                ),
                DiscoveredPost(
                    id="dp_miss_gaming",
                    fb_post_id="fb_mr_3",
                    group_id="grp_1",
                    content_text="Cần laptop gaming RTX tầm 12tr",
                    status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                    intent="BUY_LAPTOP",
                    lead_score=85,
                    customer_budget_vnd=12_000_000,
                    created_at=now - timedelta(days=1),
                ),
                # WON conversation inside 7d window
                Conversation(
                    id="conv_won_recent",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_sale_1",
                    external_thread_id="th_won_rec",
                    source_tag="src:group:grp_1",
                    lead_outcome="WON",
                    created_at=now - timedelta(days=2),
                ),
                # WON conversation OUTSIDE 7d window (20 days ago)
                Conversation(
                    id="conv_won_old",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_sale_1",
                    external_thread_id="th_won_old",
                    source_tag="src:group:grp_1",
                    lead_outcome="WON",
                    created_at=now - timedelta(days=20),
                ),
            ]
        )
        s.commit()

        adapter = CatalogAdapter(source_mode="csv", csv_path=tmp_path / "missing.csv")
        rows = [
            {
                "sku": "TP-T14-MR",
                "model_name": "ThinkPad T14 Gen 2",
                "specs_summary": "i5-1145G7 / 16GB / 512GB / 14 FHD văn phòng",
                "price_vnd": 11_500_000,
                "status": "CON_HANG",
                "source_updated_at": "2026-11-23T01:00:00Z",
            }
        ]

        # 1. Stale catalog -> STALE_OR_UNAVAILABLE, does NOT infer missed_demand
        adapter.set_snapshot_from_rows(rows, fetched_at=datetime.now(UTC) - timedelta(minutes=45))
        rep_stale = compute_market_demand_report(s, catalog_adapter=adapter, days=7)
        assert rep_stale["catalog_status"] == "STALE_OR_UNAVAILABLE"
        assert rep_stale["missed_demand_evaluated"] is False
        assert rep_stale["missed_demand_count"] == 0

        # 2. Fresh catalog with ThinkPad T14 11.5M -> ThinkPad matched, MacBook & Gaming RTX missed!
        adapter.set_snapshot_from_rows(rows, fetched_at=datetime.now(UTC))
        rep_fresh = compute_market_demand_report(s, catalog_adapter=adapter, days=7)
        assert rep_fresh["catalog_status"] == "FRESH"
        assert rep_fresh["missed_demand_evaluated"] is True
        assert rep_fresh["metric_basis"] == "source_conversion_counts_only"
        assert rep_fresh["has_monetary_roi"] is False
        missed_ids = {m["post_id"] for m in rep_fresh["missed_demand"]}
        assert missed_ids == {"dp_miss_mac", "dp_miss_gaming"}

        # Time window respected: 7-day window counts ONLY recent WON (1), 30-day counts both (2)
        g7 = next(g for g in rep_fresh["group_roi"] if g["group_id"] == "grp_1")
        assert g7["won_orders"] == 1
        rep_30 = compute_market_demand_report(s, catalog_adapter=adapter, days=30)
        g30 = next(g for g in rep_30["group_roi"] if g["group_id"] == "grp_1")
        assert g30["won_orders"] == 2

        # 3. Fresh catalog with 0 sellable items -> OUT_OF_STOCK (distinct from STALE_OR_UNAVAILABLE)
        adapter.set_snapshot_from_rows(
            [{**rows[0], "status": "HET_HANG"}],
            fetched_at=datetime.now(UTC),
        )
        rep_oos = compute_market_demand_report(s, catalog_adapter=adapter, days=7)
        assert rep_oos["catalog_status"] == "OUT_OF_STOCK"
        assert rep_oos["missed_demand_evaluated"] is True
        assert rep_oos["missed_demand_count"] == 3

        # 4. Same manufacturer ("Dell") + same price (12M), different model-family ("XPS" vs "Latitude")
        from app.autosale.market_radar import _item_matches_demand
        from app.catalog.adapter import CatalogItem

        dell_lat = CatalogItem(
            sku="DELL-5420",
            model_name="Dell Latitude 5420",
            specs_summary="i5-1135G7 / 16GB / 256GB / 14 FHD",
            price_vnd=12_000_000,
            status="CON_HANG",
        )
        assert _item_matches_demand(dell_lat, budget_vnd=12_000_000, customer_text_lower="tìm dell xps 12tr") is False
        assert _item_matches_demand(dell_lat, budget_vnd=12_000_000, customer_text_lower="tìm dell 12tr văn phòng") is True
        assert _item_matches_demand(dell_lat, budget_vnd=12_000_000, customer_text_lower="tìm thinkpad hoặc latitude 12tr") is True


# ==================== 3. Active Hours Schedule: Overnight Break, Offset 0, Boundaries, Fail-Closed ====================


def test_active_hours_overnight_break_offset_zero_and_fail_closed(r3c1_db) -> None:
    SessionFactory, _tmp = r3c1_db

    with SessionFactory() as s:
        # 1. Overnight work 20h-08h with overnight break 23h-01h (tz=0 UTC for direct hour checks)
        sched = AccountSchedule(
            account_id="acc_sale_1",
            enabled=True,
            work_start_hour=20,
            work_end_hour=8,
            break_start_hour=23,
            break_end_hour=1,
            golden_hours_csv="21,22",
            timezone_offset_hours=0,
        )
        s.add(sched)
        s.commit()

        def _check(hour_utc: int) -> tuple[bool, bool, str]:
            return is_account_in_active_hours(
                s,
                account_id="acc_sale_1",
                now_utc=datetime(2026, 11, 23, hour_utc, 0, tzinfo=UTC),
            )

        # Overnight work & break boundaries
        assert _check(19)[0] is False  # before work start
        assert _check(20)[0] is True  # start boundary inclusive
        assert _check(21) == (True, True, "GOLDEN_HOUR_ACTIVE")
        assert _check(23)[0] is False and "LUNCH_BREAK_WINDOW" in _check(23)[2]
        assert _check(0)[0] is False and "LUNCH_BREAK_WINDOW" in _check(0)[2]  # 00h blocked!
        assert _check(1)[0] is True  # break end exclusive
        assert _check(7)[0] is True
        assert _check(8)[0] is False and "OUTSIDE_WORK_HOURS" in _check(8)[2]  # work end exclusive

        # 2. timezone_offset_hours = 0 must NOT coerce to +7 (09h UTC in 08h-10h is allowed!)
        sched.work_start_hour = 8
        sched.work_end_hour = 10
        sched.break_start_hour = 12
        sched.break_end_hour = 12  # equal start/end = no break window
        sched.timezone_offset_hours = 0
        s.commit()
        assert _check(8)[0] is True
        assert _check(9)[0] is True
        assert _check(10)[0] is False

        # 3. Invalid configs fail closed
        # 3a. work_start_hour == work_end_hour
        sched.work_start_hour = 9
        sched.work_end_hour = 9
        s.commit()
        ok_eq, _, rsn_eq = _check(9)
        assert ok_eq is False and "INVALID_SCHEDULE_CONFIG" in rsn_eq

        # 3b. out-of-range hour
        sched.work_start_hour = 8
        sched.work_end_hour = 25
        s.commit()
        ok_oor, _, rsn_oor = _check(9)
        assert ok_oor is False and "INVALID_SCHEDULE_CONFIG" in rsn_oor

        # 3c. invalid golden_hours_csv (including Unicode superscript digit U+00B2)
        sched.work_end_hour = 18
        for bad_gold in ("10,bad_token,20", "²", "25"):
            sched.golden_hours_csv = bad_gold
            s.commit()
            ok_gold, _, rsn_gold = _check(9)
            assert ok_gold is False and "INVALID_SCHEDULE_CONFIG" in rsn_gold

        # 3d. out-of-range timezone offset
        sched.golden_hours_csv = "10,20"
        sched.timezone_offset_hours = 99
        s.commit()
        ok_tz, _, rsn_tz = _check(9)
        assert ok_tz is False and "INVALID_SCHEDULE_CONFIG" in rsn_tz
