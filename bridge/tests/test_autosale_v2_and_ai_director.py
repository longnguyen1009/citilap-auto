"""Comprehensive tests for AUTO Sale v2.0 (all 8 features) & AI Autonomous Sales Director."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.autosale.schedule import is_account_in_active_hours
from app.autosale.spec_card import generate_spec_card_png
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.kpi import tag_conversation_sales_outcome
from app.core.models import (
    AIAgentDecision,
    AccountSchedule,
    Base,
    ChannelType,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    FollowUpSchedule,
    HandoffState,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import make_engine
from app.supervisor import supervisor


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def v2_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "autosale_v2.sqlite"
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

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "v2_secret_token_999")
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login_resp = client.post(
                "/login",
                data={"username": "admin", "password": "v2_secret_token_999", "next": "/ai-hub"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303
            yield client, TestingSessionLocal, tmp_path
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_ai_hub_all_tabs_render_and_director_lifecycle(v2_client) -> None:
    client, SessionLocal, _tmp = v2_client

    for tab_name in ("director", "reverse", "radar", "speccard", "copilot", "followup", "memory", "schedules"):
        r = client.get(f"/ai-hub?tab={tab_name}")
        assert r.status_code == 200, f"Tab {tab_name} failed"

    csrf = _extract_csrf(client.get("/ai-hub?tab=director").text)

    # Seed a buyer post so Reverse Matching & AI Director have rich data
    with SessionLocal() as s:
        grp = s.query(FacebookGroup).first()
        assert grp is not None
        s.add(
            DiscoveredPost(
                id="dp_v2_thinkpad",
                fb_post_id="fb_v2_tp_1",
                group_id=grp.id,
                author_id="fb_u_tp",
                author_name="Hùng Dev",
                content_text="Cần tìm ThinkPad T14 tầm 11-12tr để code và văn phòng",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id="acc_sale_1",
                intent="BUY_LAPTOP",
                lead_score=90,
                customer_budget_vnd=11_500_000,
                created_at=utcnow(),
            )
        )
        s.commit()

    # 1. Run AI Director in ADVISORY mode -> creates PROPOSED decisions
    adv = client.post(
        "/api/ai-director/run",
        data={
            "csrf_token": csrf,
            "goal": "Phân tích kho và tìm khách cũ hợp ThinkPad",
            "autonomy_level": "ADVISORY",
        },
        headers={"Accept": "application/json"},
    )
    assert adv.status_code == 200
    adv_body = adv.json()
    assert adv_body["ok"] is True
    assert adv_body["decisions_count"] >= 3
    proposed = [d for d in adv_body["decisions"] if d["status"] == "PROPOSED"]
    assert len(proposed) >= 1

    # Approve first proposed decision & reject second if present
    app_res = client.post(
        f"/api/ai-director/decisions/{proposed[0]['id']}/approve",
        data={"csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert app_res.status_code == 200
    assert app_res.json()["status"] == "APPROVED"

    if len(proposed) >= 2:
        rej_res = client.post(
            f"/api/ai-director/decisions/{proposed[1]['id']}/reject",
            data={"csrf_token": csrf},
            headers={"Accept": "application/json"},
        )
        assert rej_res.status_code == 200
        assert rej_res.json()["status"] == "REJECTED"

    # 2. Run AI Director in FULL_AUTO mode -> executes tools autonomously
    auto_res = client.post(
        "/api/ai-director/run",
        data={
            "csrf_token": csrf,
            "goal": "Tự chủ phân tích kho, tạo Spec-Card và lên lịch follow-up",
            "autonomy_level": "FULL_AUTO",
        },
        headers={"Accept": "application/json"},
    )
    assert auto_res.status_code == 200
    assert auto_res.json()["ok"] is True
    with SessionLocal() as s:
        executed_cnt = s.query(AIAgentDecision).filter(AIAgentDecision.status == "EXECUTED").count()
        assert executed_cnt >= 3


def test_spec_card_png_unique_hash_and_copilot_tools(v2_client) -> None:
    client, _SessionLocal, tmp_path = v2_client
    csrf = _extract_csrf(client.get("/ai-hub?tab=copilot").text)

    sellable = api_mod.catalog_adapter.get_sellable_items(limit=5)
    assert len(sellable) >= 2
    sku_a, sku_b = sellable[0].sku, sellable[1].sku

    # Spec-Card PNG endpoint returns valid PNG & different personas produce unique hashes
    png1 = client.get(f"/api/autosale/spec-card/{sku_a}?persona_id=sale_1&promo_code=SV-T11")
    assert png1.status_code == 200
    assert png1.headers["content-type"] == "image/png"
    assert png1.content[:8] == b"\x89PNG\r\n\x1a\n"

    p1 = generate_spec_card_png(sellable[0], persona_id="sale_1", output_dir=tmp_path / "sc")
    p2 = generate_spec_card_png(sellable[0], persona_id="sale_2", output_dir=tmp_path / "sc")
    assert hashlib.sha256(p1.read_bytes()).hexdigest() != hashlib.sha256(p2.read_bytes()).hexdigest()

    # Copilot: /compare
    cmp_res = client.post(
        "/api/autosale/copilot/compare",
        data={"csrf_token": csrf, "sku_a": sku_a, "sku_b": sku_b},
        headers={"Accept": "application/json"},
    )
    assert cmp_res.status_code == 200
    assert cmp_res.json()["ok"] is True
    assert "So sánh nhanh" in cmp_res.json()["copy_text"]

    # Copilot: /installment (deterministic math)
    ins_res = client.post(
        "/api/autosale/copilot/installment",
        data={"csrf_token": csrf, "sku": sku_a, "down_payment_pct": "20"},
        headers={"Accept": "application/json"},
    )
    assert ins_res.status_code == 200
    ins_body = ins_res.json()
    assert ins_body["ok"] is True
    assert ins_body["down_payment_vnd"] + ins_body["principal_vnd"] == ins_body["price_vnd"]
    assert len(ins_body["plans"]) == 4

    # Copilot: /tradein
    ti_res = client.post(
        "/api/autosale/copilot/tradein",
        data={
            "csrf_token": csrf,
            "model_name": "Dell Inspiron 3501",
            "cpu_tier": "i5_gen10",
            "ram_gb": "16",
            "ssd_gb": "512",
            "condition": "GOOD",
            "target_sku": sku_a,
        },
        headers={"Accept": "application/json"},
    )
    assert ti_res.status_code == 200
    ti_body = ti_res.json()
    assert ti_body["ok"] is True
    assert ti_body["manual_valuation_required"] is True
    assert ti_body["estimated_min_vnd"] is None
    assert ti_body["estimated_max_vnd"] is None
    assert ti_body["topup_min_vnd"] is None
    assert ti_body["topup_max_vnd"] is None
    assert ti_body["target_price_vnd"] == sellable[0].price_vnd


def test_followups_semantic_kb_market_radar_and_active_hours(v2_client) -> None:
    client, SessionLocal, _tmp = v2_client
    csrf = _extract_csrf(client.get("/ai-hub?tab=followup").text)

    # 1. Follow-up schedule, due processing, and auto-cancel on WON
    with SessionLocal() as s:
        s.add(
            Conversation(
                id="conv_fup_1",
                channel_type=ChannelType.PERSONAL.value,
                account_id="acc_sale_1",
                external_thread_id="th_fup_1",
                customer_name="Khách Followup",
                handoff_state=HandoffState.AI_DRAFT.value,
                lead_outcome="QUALIFIED",
                created_at=utcnow(),
            )
        )
        s.commit()

    sch_res = client.post(
        "/api/autosale/followups/schedule",
        data={"csrf_token": csrf, "conversation_id": "conv_fup_1", "step1_hours": "24", "step2_hours": "72"},
        headers={"Accept": "application/json"},
    )
    assert sch_res.status_code == 200
    assert sch_res.json()["created_count"] == 2

    # Force step 1 due in the past and process due followups
    with SessionLocal() as s:
        f1 = (
            s.query(FollowUpSchedule)
            .filter(FollowUpSchedule.conversation_id == "conv_fup_1", FollowUpSchedule.step_number == 1)
            .one()
        )
        f1.due_at = utcnow() - timedelta(minutes=5)
        s.commit()

    due_res = client.post(
        "/api/autosale/followups/run-due",
        data={"csrf_token": csrf, "autonomous_send": "false"},
        headers={"Accept": "application/json"},
    )
    assert due_res.status_code == 200
    assert due_res.json()["processed_count"] == 1

    # Marking conversation WON auto-cancels remaining step 2 follow-up
    with SessionLocal() as s:
        tag_conversation_sales_outcome(s, conversation_id="conv_fup_1", outcome="WON", order_code="ORD-V2")
        f2 = (
            s.query(FollowUpSchedule)
            .filter(FollowUpSchedule.conversation_id == "conv_fup_1", FollowUpSchedule.step_number == 2)
            .one()
        )
        assert f2.status == "CANCELLED_OUTCOME"

    # 2. Semantic Vector Memory (Pancake KB ingest + cosine retrieval)
    sample_pancake = json.dumps(
        [
            {
                "conversation_id": "pk_1",
                "messages": [
                    {"sender": "customer", "text": "Sao shop bên kia bán rẻ hơn 500k? SĐT 0912345678"},
                    {"sender": "sale", "text": "Dạ CitiLap tuyển máy pin zin, bao test 7 ngày lỗi 1 đổi 1 và bảo hành 6 tháng ạ!"},
                ],
            },
            {
                "conversation_id": "pk_2",
                "messages": [
                    {"sender": "customer", "text": "Ship tỉnh COD có được mở hộp kiểm tra không?"},
                    {"sender": "sale", "text": "Dạ có ạ, bên em quay video test full máy trước khi đóng gói và anh kiểm hàng rồi mới thanh toán!"},
                ],
            },
        ],
        ensure_ascii=False,
    )
    kb_ing = client.post(
        "/api/autosale/kb/ingest",
        data={"csrf_token": csrf, "pancake_json": sample_pancake},
        headers={"Accept": "application/json"},
    )
    assert kb_ing.status_code == 200
    assert kb_ing.json()["kb_examples_added"] >= 1

    kb_search = client.get("/api/autosale/kb/search?q=bên kia bán rẻ hơn")
    assert kb_search.status_code == 200
    assert len(kb_search.json()["hits"]) >= 1
    assert "0912345678" not in kb_search.json()["hits"][0]["customer_question"]

    # 3. Market Radar & Attribution Code
    attr_add = client.post(
        "/api/autosale/attribution/add",
        data={"csrf_token": csrf, "code": "SV-T11", "perk_text": "Tặng chuột + túi"},
        headers={"Accept": "application/json"},
    )
    assert attr_add.status_code == 200 and attr_add.json()["code"] == "SV-T11"

    radar = client.get("/api/autosale/market-radar")
    assert radar.status_code == 200
    assert any(c["code"] == "SV-T11" for c in radar.json()["attribution_codes"])

    # 4. Active Working Hours Schedule enforcement
    sched_save = client.post(
        "/api/autosale/schedules/save",
        data={
            "csrf_token": csrf,
            "account_id": "acc_sale_1",
            "enabled": "true",
            "work_start_hour": "8",
            "work_end_hour": "18",
            "break_start_hour": "12",
            "break_end_hour": "13",
            "golden_hours_csv": "11,20",
        },
        headers={"Accept": "application/json"},
    )
    assert sched_save.status_code == 200

    with SessionLocal() as s:
        # 02:00 UTC = 09:00 VN -> allowed
        ok_9am, _, _ = is_account_in_active_hours(
            s, account_id="acc_sale_1", now_utc=datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
        )
        assert ok_9am is True
        # 05:30 UTC = 12:30 VN -> lunch break
        ok_lunch, _, rsn_lunch = is_account_in_active_hours(
            s, account_id="acc_sale_1", now_utc=datetime(2026, 11, 23, 5, 30, tzinfo=timezone.utc)
        )
        assert ok_lunch is False and "LUNCH_BREAK" in rsn_lunch
        # 16:00 UTC = 23:00 VN -> outside work hours
        ok_night, _, rsn_night = is_account_in_active_hours(
            s, account_id="acc_sale_1", now_utc=datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)
        )
        assert ok_night is False and "OUTSIDE_WORK_HOURS" in rsn_night

        # Worker skips account cleanly when outside schedule
        sc = s.get(AccountSchedule, "acc_sale_1")
        assert sc is not None
        # Force work window to an hour guaranteed not to match current VN hour
        cur_vn_h = (utcnow() + timedelta(hours=7)).hour
        other_h = (cur_vn_h + 4) % 24
        sc.work_start_hour = other_h
        sc.work_end_hour = (other_h + 1) % 24
        s.commit()

        from app.core.engine import set_stop_all

        set_stop_all(s, enabled=False, actor="test")
        orch = AccountWorkerOrchestrator(catalog_adapter=api_mod.catalog_adapter)
        tick_res = orch.run_account_tick(s, account_id="acc_sale_1")
        assert tick_res["action"] == "SKIPPED_OUTSIDE_SCHEDULE"


def test_brand_policy_and_multi_sale_concurrent_post_fan_out(v2_client, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task, set_stop_all

    client, SessionLocal, _tmp = v2_client
    csrf = _extract_csrf(client.get("/leads").text)

    # 1. Verify official CitiLap brand policy & logo synced from citilap-web2-production / citilap.vn
    bp = client.get("/api/autosale/brand-policy")
    assert bp.status_code == 200
    bp_data = bp.json()
    assert bp_data["ok"] is True
    assert bp_data["logo_exists"] is True
    assert bp_data["brand"]["hotline_hn"] == "0899.188.186"
    assert "23/40 Tạ Quang Bửu" in bp_data["brand"]["locations"][0]["address"]

    # 2. Seed a hot buyer post and fan out across 3 distinct Sale accounts simultaneously
    with SessionLocal() as s:
        grp = s.query(FacebookGroup).first()
        assert grp is not None
        s.add(
            DiscoveredPost(
                id="dp_multi_sale_1",
                fb_post_id="fb_ms_post_777",
                group_id=grp.id,
                author_id="fb_author_ms_777",
                author_name="Tuấn Gaming",
                content_text="Cần tìm laptop tầm 10-12tr học lập trình văn phòng bền pin ổn",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id="acc_sale_1",
                intent="BUY_LAPTOP",
                lead_score=92,
                created_at=utcnow(),
            )
        )
        s.commit()

    # Set stagger=0 so this test validates immediate multi-sale dispatch authorization
    monkeypatch.setattr(settings, "multi_sale_stagger_seconds", 0)
    fan_res = client.post(
        "/api/autosale/posts/dp_multi_sale_1/fan-out-multi-sale",
        data={"csrf_token": csrf, "max_sales": "3"},
        headers={"Accept": "application/json"},
    )
    assert fan_res.status_code == 200
    fan_body = fan_res.json()
    assert fan_body["ok"] is True
    assert fan_body["tasks_created_count"] == 3
    created = fan_body["tasks_created"]
    # Distinct Sale accounts, distinct personas, distinct Spec-Card PNG files & hashes
    assert len({c["account_id"] for c in created}) == 3
    assert len({c["image_path"] for c in created if c["image_path"]}) == 3

    # 3. With multi_sale_comment_mode=True, authorize_dispatch allows Account 1 & Account 2 on the SAME post
    from app.core.models import Account, GroupMode

    monkeypatch.setattr(settings, "multi_sale_comment_mode", True)
    with SessionLocal() as s:
        set_stop_all(s, enabled=False, actor="test")
        for idx in (0, 1):
            acc_id = created[idx]["account_id"]
            acc_row = s.get(Account, acc_id)
            assert acc_row is not None
            acc_row.group_mode = GroupMode.AI_AUTO.value
        s.commit()
        for idx in (0, 1):
            acc_id = created[idx]["account_id"]
            lk = acquire_account_lock(s, account_id=acc_id, worker_id=f"w_{acc_id}")
            assert lk is not None
            leased = lease_next_task(s, account_id=acc_id, worker_id=f"w_{acc_id}")
            assert leased is not None
            auth_ok, reason = authorize_dispatch(
                s,
                task_id=leased.task_id,
                worker_id=f"w_{acc_id}",
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lk.lock_generation,
                pre_send_catalog_validator=api_mod.catalog_adapter.make_task_validator(),
            )
            assert auth_ok is True, f"Multi-sale dispatch blocked unexpectedly: {reason}"


def test_independent_parallel_sales_scanning_shared_group_keep_one_owner(v2_client) -> None:
    from app.core.engine import acquire_account_lock, authorize_dispatch, lease_next_task, set_stop_all
    from app.core.models import Account, GroupMode
    from app.transport import FacebookGroupPipeline

    client, SessionLocal, _tmp = v2_client
    csrf = _extract_csrf(client.get("/leads?tab=groups").text)

    # Create a shared group ("Tất cả Sale cùng quét song song") via UI endpoint
    add_res = client.post(
        "/api/groups/add",
        data={
            "csrf_token": csrf,
            "name": "Chợ Laptop Chung Toàn Đội",
            "fb_group_id": "999888777",
            "assigned_account_id": "SHARED_ALL",
            "allow_comment": "true",
            "allow_post": "true",
        },
        follow_redirects=False,
    )
    assert add_res.status_code == 303

    with SessionLocal() as s:
        set_stop_all(s, enabled=False, actor="test")
        grp = s.query(FacebookGroup).filter(FacebookGroup.fb_group_id == "999888777").one()
        assert grp.assigned_account_id is None

        # Sale 1 & Sale 2 in AI_AUTO; Sale 3 in SHADOW (each follows its own setting!)
        s.get(Account, "acc_sale_1").group_mode = GroupMode.AI_AUTO.value
        s.get(Account, "acc_sale_2").group_mode = GroupMode.AI_AUTO.value
        s.get(Account, "acc_sale_3").group_mode = GroupMode.SHADOW.value
        s.commit()

        pipeline = FacebookGroupPipeline(catalog_adapter=api_mod.catalog_adapter)
        post_kwargs = dict(
            group_id=grp.id,
            fb_post_id="fb_shared_post_999",
            author_id="fb_buyer_shared_999",
            author_name="Hải Sinh Viên",
            content_text="Cần tìm laptop tầm 10 triệu học kế toán có phím số pin ổn",
            created_timestamp=int(utcnow().timestamp()) - 180,
        )

        # 1. Sale 1 scans -> creates DiscoveredPost + Sale 1 task
        p1, t1 = pipeline.process_scanned_post(s, account_id="acc_sale_1", **post_kwargs)
        assert t1 is not None and t1.account_id == "acc_sale_1"

        # 2. Sale 2 scans the SAME post -> keeps the first owner
        p2, t2 = pipeline.process_scanned_post(s, account_id="acc_sale_2", **post_kwargs)
        assert p2.id == p1.id
        assert t2 is None and p2.assigned_account_id == "acc_sale_1"

        # 3. Sale 2 scans AGAIN -> idempotent, NO duplicate task
        _, t2_dup = pipeline.process_scanned_post(s, account_id="acc_sale_2", **post_kwargs)
        assert t2_dup is None

        # 4. Sale 3 (SHADOW mode) scans -> respects its own SHADOW setting, NO auto task
        _, t3 = pipeline.process_scanned_post(s, account_id="acc_sale_3", **post_kwargs)
        assert t3 is None

        # 5. Only the owner can lease and dispatch this opportunity
        for acc_id in ("acc_sale_1", "acc_sale_2"):
            lk = acquire_account_lock(s, account_id=acc_id, worker_id=f"w_{acc_id}")
            assert lk is not None
            leased = lease_next_task(s, account_id=acc_id, worker_id=f"w_{acc_id}")
            if acc_id == "acc_sale_2":
                assert leased is None
                continue
            assert leased is not None and leased.task_id == t1.id
            ok, reason = authorize_dispatch(
                s,
                task_id=leased.task_id,
                worker_id=f"w_{acc_id}",
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lk.lock_generation,
                pre_send_catalog_validator=api_mod.catalog_adapter.make_task_validator(),
            )
            assert ok is True, f"{acc_id} failed dispatch on shared group: {reason}"


