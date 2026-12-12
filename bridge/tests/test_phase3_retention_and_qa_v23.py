"""Automated offline verification for Phase 3 (v2.3): Post-Purchase Retention (B3) & AI QA Coach (B5)."""
from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.api.routes_autosale as autosale_mod
import app.api.routes_ops as ops_mod
import app.api.routes_ui as ui_mod
import app.api.state as state_mod
import app.db as db_mod
from app.autosale.ai_director import AISalesDirector
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    PostPurchaseCareSchedule,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.notify import notifier


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def v23_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_fixture: CatalogAdapter):
    db_file = tmp_path / "v23_phase3.db"
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")

    def _override_get_db():
        with TestingSession() as s:
            yield s

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(settings, "admin_api_token", "test_v23_secret_token")
    monkeypatch.setattr(state_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ops_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ui_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(autosale_mod, "catalog_adapter", catalog_fixture)
    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db

    try:
        with TestClient(api_mod.app) as client:
            r_login = client.post(
                "/login",
                data={"username": settings.admin_username, "password": "test_v23_secret_token", "next": "/"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            yield client, TestingSession, catalog_fixture
    finally:
        api_mod.app.dependency_overrides.pop(api_mod.get_db, None)
        engine.dispose()


def test_b3_won_auto_schedules_3d_6m_care_and_b5_qa_coach_audit_and_director_tools(v23_env) -> None:
    client, SessionFactory, cat = v23_env
    now = utcnow()

    with SessionFactory() as db:
        set_stop_all(db, enabled=False, actor="test")
        if db.get(Account, "acc_sale_1") is None:
            db.add(
                Account(
                    id="acc_sale_1",
                    name="Sale 1",
                    persona_id="sale_1",
                    channel_type=ChannelType.PERSONAL.value,
                    group_mode=GroupMode.AI_AUTO.value,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    created_at=now,
                )
            )
        # Conversation 1: Excellent consultation -> will be marked WON via /outcome-form
        conv_good = Conversation(
            id="conv_v23_won",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_1",
            external_thread_id="ext_v23_won",
            customer_name="Anh Hùng ThinkPad",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=now - timedelta(minutes=20),
        )
        # Conversation 2: Weak consultation -> slow reply (>25 mins), price hesitation ignored, no showroom/warranty -> LOST
        conv_weak = Conversation(
            id="conv_v23_lost",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_sale_1",
            external_thread_id="ext_v23_lost",
            customer_name="Chị Mai Phân Vân Giá",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            lead_outcome="LOST",
            created_at=now - timedelta(hours=2),
        )
        db.add_all([conv_good, conv_weak])
        db.flush()

        db.add_all(
            [
                Message(
                    id="m_g1",
                    conversation_id="conv_v23_won",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_sale_1",
                    external_msg_id="eg1",
                    sender_origin=SenderOrigin.CUSTOMER.value,
                    content_text="Shop ơi mẫu này giá hơi cao quá có hỗ trợ trả góp không?",
                    created_at=now - timedelta(minutes=18),
                ),
                Message(
                    id="m_g2",
                    conversation_id="conv_v23_won",
                    channel_type=ChannelType.PERSONAL.value,
                    account_id="acc_sale_1",
                    external_msg_id="eg2",
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                    content_text=(
                        "Dạ chào anh Hùng, mẫu CL-TP-T14G2-01 cấu hình i5/16GB pin 92% bên em có hỗ trợ trả góp thẻ tín dụng "
                        "và thu cũ lên đời ạ! Mời anh ghé Showroom 23/40 Tạ Quang Bửu test trực tiếp hoặc bên em Ship COD đồng kiểm, "
                        "cam kết lỗi 1 đổi 1 trong 7 ngày và bảo hành phần cứng đầy đủ ạ!"
                    ),
                    created_at=now - timedelta(minutes=16),
                ),
                Message(
                    id="m_w1",
                    conversation_id="conv_v23_lost",
                    channel_type=ChannelType.FANPAGE.value,
                    account_id="acc_sale_1",
                    external_msg_id="ew1",
                    sender_origin=SenderOrigin.CUSTOMER.value,
                    content_text="Sao giá đắt thế shop, có bớt được không?",
                    created_at=now - timedelta(minutes=90),
                ),
                Message(
                    id="m_w2",
                    conversation_id="conv_v23_lost",
                    channel_type=ChannelType.FANPAGE.value,
                    account_id="acc_sale_1",
                    external_msg_id="ew2",
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                    content_text="Dạ đúng giá niêm yết không bớt chị nhé.",
                    created_at=now - timedelta(minutes=50),
                ),
            ]
        )
        db.commit()

    r_inbox = client.get("/inbox")
    assert r_inbox.status_code == 200
    assert 'id="pk-qa-retention-box"' in r_inbox.text
    csrf = _extract_csrf(r_inbox.text)
    json_hdrs = {"Accept": "application/json"}

    # 1. B3: Marking conv_v23_won as WON automatically creates BOTH 3-day & 6-month care schedules!
    r_won = client.post(
        "/api/chat/conv_v23_won/outcome-form",
        data={"csrf_token": csrf, "outcome": "WON", "order_code": "ORD-2026-888"},
        headers=json_hdrs,
    )
    assert r_won.status_code == 200 and r_won.json()["ok"] is True

    with SessionFactory() as db_chk:
        care_rows = (
            db_chk.query(PostPurchaseCareSchedule)
            .filter(PostPurchaseCareSchedule.conversation_id == "conv_v23_won")
            .order_by(PostPurchaseCareSchedule.due_at.asc())
            .all()
        )
        assert len(care_rows) == 2
        assert care_rows[0].milestone_type == "DAY_3_CHECKIN"
        assert care_rows[0].sku == "CL-TP-T14G2-01"
        assert "ORD-2026-888" in (care_rows[0].draft_text or "")
        assert care_rows[1].milestone_type == "MONTH_6_MAINTENANCE"
        assert "vệ sinh" in (care_rows[1].draft_text or "").lower()
        day3_id = care_rows[0].id

    # Trigger 3-day care schedule into Inbox draft immediately
    r_trig = client.post(
        f"/api/autosale/retention/{day3_id}/trigger",
        data={"csrf_token": csrf},
        headers=json_hdrs,
    )
    assert r_trig.status_code == 200 and r_trig.json()["processed_count"] == 1
    assert r_trig.json()["items"][0]["status"] == "DRAFT_CREATED"

    # 2. B5: Run AI QA Coach with Telegram briefing enabled
    before_tg = len(notifier.sent_messages)
    r_qa = client.post(
        "/api/autosale/qa-coach/run",
        data={"csrf_token": csrf, "send_telegram": "true", "limit_conversations": "20"},
        headers=json_hdrs,
    )
    assert r_qa.status_code == 200
    qa_data = r_qa.json()
    assert qa_data["ok"] is True
    assert qa_data["audited_count"] >= 2
    assert qa_data["telegram_sent"] is True
    assert len(notifier.sent_messages) == before_tg + 1
    assert "AI QA Coach" in notifier.sent_messages[-1]

    by_conv = {r["conversation_id"]: r for r in qa_data["reports"]}
    assert by_conv["conv_v23_won"]["overall_score"] == 100
    assert by_conv["conv_v23_won"]["missed_opportunities"] == []
    assert by_conv["conv_v23_lost"]["overall_score"] < 40
    assert len(by_conv["conv_v23_lost"]["missed_opportunities"]) >= 3

    # Verify /ai-hub?tab=retention & /ai-hub?tab=qa render cleanly
    r_tab_ret = client.get("/ai-hub?tab=retention")
    assert r_tab_ret.status_code == 200 and "ORD-2026-888" in r_tab_ret.text
    r_tab_qa = client.get("/ai-hub?tab=qa")
    assert r_tab_qa.status_code == 200 and "Chị Mai Phân Vân Giá" in r_tab_qa.text

    # 3. Verify AI Sales Director tools (`run_post_purchase_retention` & `run_daily_qa_coach`) + STOP_ALL guard
    director = AISalesDirector(catalog_adapter=cat)
    with SessionFactory() as db_dir:
        res_ret_tool = director.execute_tool(
            db_dir,
            tool_name="run_post_purchase_retention",
            arguments={},
            autonomy_level="SEMI_AUTO",
        )
        assert res_ret_tool["ok"] is True

        set_stop_all(db_dir, enabled=True, actor="test")
        res_qa_blocked = director.execute_tool(
            db_dir,
            tool_name="run_daily_qa_coach",
            arguments={"limit_conversations": 10, "send_telegram": True},
            autonomy_level="SEMI_AUTO",
        )
        assert res_qa_blocked["ok"] is False
        assert res_qa_blocked.get("blocked_by_stop_all") is True
        set_stop_all(db_dir, enabled=False, actor="test")
