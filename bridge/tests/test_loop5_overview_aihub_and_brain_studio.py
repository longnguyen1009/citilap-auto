"""Verification tests for Loop 5 (/ Overview Studio, /ai-hub 3-Group Studio & Bulk Decisions, /brain Vault IDE)."""
from __future__ import annotations

import json
import re
from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.api.auth import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, issue_csrf_token, issue_session_cookie_value
from app.config import settings
from app.core.engine import set_stop_all
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    CustomerProfile,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    HandoffState,
    MessengerMode,
    utcnow,
)
from app.db import get_db


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture
def loop5_client(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, str], None, None]:
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_api_token", "tok_loop5_qa_secret")

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            csrf = issue_csrf_token(settings.admin_api_token)
            sess = issue_session_cookie_value(settings.admin_username, settings.admin_api_token)
            client.cookies.set(CSRF_COOKIE_NAME, csrf)
            client.cookies.set(SESSION_COOKIE_NAME, sess)
            yield client, csrf
    finally:
        api_mod.app.dependency_overrides.clear()


def test_overview_studio_layout_and_sql_leaderboard(
    loop5_client: tuple[TestClient, str],
    db_session: Session,
) -> None:
    client, _csrf = loop5_client

    acc = Account(
        id="acc_loop5_s1",
        name="Sale Loop5 Pro",
        channel_type=ChannelType.PERSONAL.value,
        persona_id="sale_1",
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        group_mode=GroupMode.AI_DRAFT.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
        comments_sent_today=4,
        max_comments_per_day=30,
    )
    grp = FacebookGroup(
        id="grp_loop5_1",
        fb_group_id="fb_grp_loop5_1",
        name="Chợ Laptop Loop 5",
        assigned_account_id=acc.id,
        allow_comment=True,
        allow_post=True,
    )
    db_session.add_all([acc, grp])
    db_session.flush()

    db_session.add_all(
        [
            DiscoveredPost(
                id="dp_l5_1",
                fb_post_id="fb_dp_l5_1",
                group_id=grp.id,
                author_id="u_l5_1",
                author_name="Tuấn Dev",
                content_text="Cần tìm ThinkPad T14 12tr",
                status=DiscoveredPostStatus.COMMENTED.value,
                assigned_account_id=acc.id,
                intent="BUY_LAPTOP",
                has_customer_reply=True,
                created_at=utcnow(),
            ),
            DiscoveredPost(
                id="dp_l5_2",
                fb_post_id="fb_dp_l5_2",
                group_id=grp.id,
                author_id="u_l5_2",
                author_name="Khách chờ",
                content_text="Tìm Dell Latitude",
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id=acc.id,
                intent="BUY_LAPTOP",
                has_customer_reply=False,
                created_at=utcnow() - timedelta(minutes=2),
            ),
        ]
    )
    db_session.add_all(
        [
            Conversation(
                id="conv_l5_wait",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_thread_id="th_l5_wait",
                customer_name="Chị Hoa Chờ Sale",
                handoff_state=HandoffState.WAITING_HUMAN.value,
                created_at=utcnow(),
            ),
            Conversation(
                id="conv_l5_won",
                channel_type=ChannelType.ZALO.value,
                account_id=acc.id,
                external_thread_id="th_l5_won",
                customer_name="Anh Nam Chốt Đơn",
                handoff_state=HandoffState.HUMAN_ACTIVE.value,
                lead_outcome="WON",
                created_at=utcnow() - timedelta(minutes=5),
            ),
        ]
    )
    db_session.add(
        AIAgentDecision(
            id="aid_l5_ov",
            cycle_id="cyc_l5",
            tool_name="analyze_catalog_and_demand",
            decision_type="ANALYZE",
            reasoning="Kiểm tra kho sáng",
            execution_mode="ADVISORY",
            status="PROPOSED",
        )
    )
    db_session.commit()

    res = client.get("/")
    assert res.status_code == 200
    html = res.text

    # Loop 5 Studio containers & live cards
    assert "ov-command-bar" in html
    assert "ov-kpi-grid" in html
    assert "overview-studio-grid" in html
    assert "Hộp chat cần Sale tiếp nhận" in html
    assert "Chị Hoa Chờ Sale" in html
    assert "/inbox?conv=conv_l5_wait" in html
    inbox = client.get("/inbox?conv=conv_l5_wait")
    assert 'data-selected-conv="conv_l5_wait"' in inbox.text
    assert 'data-focus-conv="conv_l5_wait"' in inbox.text
    assert client.get("/inbox?conv=conv_l5_wait&account_id=acc_sale_2").status_code == 404
    assert client.get("/inbox?conv=conv_l5_wait&focus=other").status_code == 400
    assert "1 <small" in html or "1 chờ duyệt" in html or "chờ duyệt" in html

    # Legacy test contracts preserved
    assert "Bảng xếp hạng Hiệu suất từng nick Sale" in html
    assert "Báo cáo KPI Kinh doanh" in html
    assert "INCONCLUSIVE" in html
    assert "nick đã đăng nhập" in html

    # SQL GROUP BY metrics reflected in leaderboard row for Sale Loop5 Pro
    assert "Sale Loop5 Pro" in html
    assert "2 nét · 1 cmt" in html
    assert "<strong>1</strong> (100%)" in html
    assert "2 chat" in html


def test_followup_tab_tracks_delivery_and_requires_selection(loop5_client, db_session):
    from app.core.models import FollowUpSchedule, OutboundDispatch, Task

    client, csrf = loop5_client
    db_session.add(Account(id="sales60", name="Sale", channel_type="PERSONAL", persona_id="sale_1"))
    db_session.flush()
    for cid in ("scheduled60", "open60", "draft_post:60"):
        db_session.add(Conversation(id=cid, external_thread_id=cid, account_id="sales60", channel_type="PERSONAL"))
    db_session.flush()
    db_session.add(FollowUpSchedule(id="f60", account_id="sales60", conversation_id="scheduled60",
                                    due_at=utcnow(), status="QUEUED"))
    task = Task(id="t60", account_id="sales60", conversation_id="scheduled60", type="MESSENGER_SEND",
                idempotency_key="followup:f60", status="PENDING")
    db_session.add(task)
    db_session.flush()
    dispatch = OutboundDispatch(dispatch_id="d60", task_id=task.id, account_id="sales60",
                                channel_type="PERSONAL", source_id="br:d60", delivery_status="queued")
    db_session.add(dispatch)
    db_session.commit()
    page = client.get("/ai-hub?tab=followup").text
    assert '<option value="" selected disabled>' in page
    assert 'value="open60"' in page and 'value="scheduled60"' not in page and 'value="draft_post:60"' not in page
    for first, second in ((0, 72), (72, 72), (72, 24), (169, 300), (24, 337)):
        response = client.post("/api/autosale/followups/schedule", data={
            "csrf_token": csrf, "conversation_id": "open60", "step1_hours": first, "step2_hours": second,
        })
        assert response.status_code == 422
    assert not db_session.query(FollowUpSchedule).filter_by(conversation_id="open60").first()
    assert "/inbox?account_id=sales60&amp;focus=scheduled60" in page
    assert "/followups/f60/cancel" in page
    for status, label in [("UNCERTAIN", "Chưa rõ kết quả"), ("SUCCEEDED", "Chưa đủ bằng chứng gửi")]:
        task.status = status
        db_session.commit()
        page = client.get("/ai-hub?tab=followup").text
        assert label in page and "/followups/f60/cancel" not in page
    dispatch.delivery_status = "sent"
    dispatch.external_msg_id = "receipt"
    db_session.commit()
    assert "Đã gửi" in client.get("/ai-hub?tab=followup").text


def test_ai_hub_3group_studio_lazy_tabs_and_bulk_decisions(
    loop5_client: tuple[TestClient, str],
    db_session: Session,
) -> None:
    client, csrf = loop5_client

    # Verify /api/realtime/state includes ai_hub signature
    rt_res = client.get("/api/realtime/state")
    assert rt_res.status_code == 200
    assert "ai_hub" in rt_res.json()["signatures"]
    full = rt_res.json()
    for scope in ("badges", "accounts", "overview", "publish", "ai_hub", "system"):
        scoped = client.get("/api/realtime/state", params={"scope": scope}).json()
        assert scoped["badges"] == full["badges"]
        assert scoped["signatures"] == ({} if scope == "badges" else {scope: full["signatures"][scope]})
    assert client.get("/api/realtime/state?scope=unknown").status_code == 422

    # Render all 10 tabs cleanly with 3-group navigation & /brain link
    all_tabs = (
        "director",
        "reverse",
        "radar",
        "speccard",
        "copilot",
        "followup",
        "retention",
        "qa",
        "memory",
        "schedules",
    )
    for tab in all_tabs:
        r = client.get(f"/ai-hub?tab={tab}")
        assert r.status_code == 200, f"Tab {tab} failed"
        assert "aihub-command-bar" in r.text
        assert "aihub-nav-groups" in r.text
        assert 'href="/brain"' in r.text

    # Seed PROPOSED AI decisions for bulk approve / reject testing
    d1 = AIAgentDecision(
        id="aid_l5_bulk_1",
        cycle_id="cyc_l5_bulk",
        tool_name="analyze_catalog_and_demand",
        decision_type="ANALYZE",
        reasoning="Phân tích tồn kho ngày",
        payload_json="{}",
        execution_mode="ADVISORY",
        status="PROPOSED",
    )
    d2 = AIAgentDecision(
        id="aid_l5_bulk_2",
        cycle_id="cyc_l5_bulk",
        tool_name="find_reverse_demand_matches",
        decision_type="MATCH",
        reasoning="Khớp khách cũ theo kho",
        payload_json="{}",
        execution_mode="ADVISORY",
        status="PROPOSED",
    )
    db_session.add_all([d1, d2])
    db_session.commit()

    dir_page = client.get("/ai-hub?tab=director")
    assert dir_page.status_code == 200
    assert "aihub-director-grid" in dir_page.text
    assert "/api/ai-director/decisions-bulk" in dir_page.text
    assert "data-ai-dec-filter" in dir_page.text
    html_csrf = _extract_csrf(dir_page.text)

    # Invalid CSRF fails closed
    bad_bulk = client.post(
        "/api/ai-director/decisions-bulk",
        data={"action": "approve_all", "csrf_token": "wrong_csrf"},
        headers={"Accept": "application/json"},
    )
    assert bad_bulk.status_code == 403

    # Bulk reject all PROPOSED
    rej_res = client.post(
        "/api/ai-director/decisions-bulk",
        data={"action": "reject_all", "csrf_token": html_csrf},
        headers={"Accept": "application/json"},
    )
    assert rej_res.status_code == 200
    rej_json = rej_res.json()
    assert rej_json["ok"] is True
    assert rej_json["action"] == "reject_all"
    assert rej_json["succeeded"] == 2
    db_session.refresh(d1)
    db_session.refresh(d2)
    assert d1.status == "REJECTED"
    assert d2.status == "REJECTED"

    # Seed new PROPOSED decision -> bulk approve executes cleanly
    d3 = AIAgentDecision(
        id="aid_l5_bulk_3",
        cycle_id="cyc_l5_bulk_2",
        tool_name="analyze_catalog_and_demand",
        decision_type="ANALYZE",
        reasoning="Kiểm tra lại kho",
        payload_json="{}",
        execution_mode="ADVISORY",
        status="PROPOSED",
    )
    db_session.add(d3)
    db_session.commit()

    app_res = client.post(
        "/api/ai-director/decisions-bulk",
        data={"action": "approve_all", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert app_res.status_code == 200
    assert app_res.json()["ok"] is True
    assert app_res.json()["succeeded"] == 1
    db_session.refresh(d3)
    assert d3.status == "APPROVED"

    # STOP_ALL blocks mutating tools during bulk approve (does not bypass safety invariant)
    set_stop_all(db_session, enabled=True, actor="test_loop5")
    d4 = AIAgentDecision(
        id="aid_l5_bulk_4",
        cycle_id="cyc_l5_bulk_3",
        tool_name="run_daily_qa_coach",
        decision_type="QA_COACH",
        reasoning="Thử gửi Telegram khi STOP_ALL bật",
        payload_json=json.dumps({"limit_conversations": 10, "send_telegram": True}),
        execution_mode="ADVISORY",
        status="PROPOSED",
    )
    db_session.add(d4)
    db_session.commit()

    blocked_res = client.post(
        "/api/ai-director/decisions-bulk",
        data={"action": "approve_all", "csrf_token": csrf},
        headers={"Accept": "application/json"},
    )
    assert blocked_res.status_code == 200
    assert blocked_res.json()["failed"] == 1
    assert blocked_res.json()["ok"] is False


def test_brain_studio_6tabs_ide_split_and_bounded_profiles(
    loop5_client: tuple[TestClient, str],
    db_session: Session,
) -> None:
    client, _csrf = loop5_client

    acc = Account(
        id="acc_l5_brain",
        name="Sale Brain",
        channel_type=ChannelType.PERSONAL.value,
        persona_id="sale_2",
        status=AccountStatus.ACTIVE.value,
    )
    conv = Conversation(
        id="conv_l5_prof",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id="th_l5_prof",
        customer_name="Minh Khách Brain",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
    )
    prof = CustomerProfile(
        conversation_id=conv.id,
        account_id=acc.id,
        customer_name="Minh Khách Brain",
        profile_text="Tìm Dell XPS mỏng nhẹ tầm 15tr",
        version=2,
        updated_by="auto",
    )
    db_session.add_all([acc, conv, prof])
    db_session.commit()

    for tab in ("graph", "files", "learn", "reason", "skills", "profiles"):
        res = client.get(f"/brain?tab={tab}", headers={"Accept": "text/html"})
        assert res.status_code == 200, f"/brain?tab={tab} failed"
        html = res.text
        assert "Second Brain" in html
        assert "brain-command-bar" in html
        assert "/ai-hub?tab=director" in html

    files_html = client.get("/brain?tab=files").text
    assert 'id="brain-file-filter-input"' in files_html
    assert 'id="brain-md-preview-pane"' in files_html
    assert "data-brain-md-mode" in files_html

    reason_html = client.get("/brain?tab=reason").text
    assert "brain-studio-2col" in reason_html
    assert "Bộ não Tự Suy Luận" in reason_html

    prof_html = client.get("/brain?tab=profiles").text
    assert 'id="brain-profile-filter-input"' in prof_html
    assert "brain-profiles-grid" in prof_html
    assert "Hồ sơ khách hàng (1)" in prof_html
    assert "Minh Khách Brain" in prof_html
