"""Verification tests for Loop 4 (/accounts Fleet Studio, Bulk Actions & /connections 2-Column Studio)."""
from __future__ import annotations

import re
from collections.abc import Generator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
import app.api.routes_ops as routes_ops_mod
import app.core.startup_sync as startup_sync_mod
from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    GroupMode,
    MessengerMode,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
)
from app.db import get_db


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture
def loop4_client(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, dict[str, str]], None, None]:
    monkeypatch.setattr(settings, "admin_api_token", "tok_loop4_qa_secret")

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client, {"Authorization": "Bearer tok_loop4_qa_secret"}
    finally:
        api_mod.app.dependency_overrides.clear()


def _seed_sales(db: Session) -> tuple[Account, Account, Account]:
    s1 = Account(
        id="acc_sale_idle",
        name="Sale Idle",
        channel_type=ChannelType.PERSONAL.value,
        persona_id="Linh",
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        group_mode=GroupMode.AI_DRAFT.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
        comments_sent_today=12,
        max_comments_per_day=30,
        posts_sent_today=3,
        max_posts_per_day=5,
    )
    s2 = Account(
        id="acc_sale_busy",
        name="Sale Busy",
        channel_type=ChannelType.PERSONAL.value,
        persona_id="Minh",
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
        group_mode=GroupMode.AI_DRAFT.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
        comments_sent_today=5,
        max_comments_per_day=30,
        posts_sent_today=1,
        max_posts_per_day=5,
    )
    s3 = Account(
        id="acc_sale_auth",
        name="Sale Checkpoint",
        channel_type=ChannelType.PERSONAL.value,
        persona_id="An",
        status=AccountStatus.NEEDS_HUMAN_AUTH.value,
        stop_flag=True,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        comments_sent_today=2,
        max_comments_per_day=30,
        posts_sent_today=0,
        max_posts_per_day=5,
    )
    db.add_all([s1, s2, s3])
    db.commit()
    return s1, s2, s3


def test_accounts_fleet_studio_layout_and_legacy_contracts(
    loop4_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
) -> None:
    client, headers = loop4_client
    _seed_sales(db_session)

    res = client.get("/accounts", headers=headers)
    assert res.status_code == 200
    html = res.text

    # Loop 4 Fleet Studio elements
    assert "accounts-fleet-grid" in html
    assert "acc-command-bar" in html
    assert 'id="fleet-kpi-loggedin"' in html
    assert 'id="fleet-kpi-browsers"' in html
    assert "/connections?tab=meta" in html
    assert "/connections?tab=zalo" in html
    assert "/connections?tab=pancake" in html
    assert 'data-acc-filter="BROWSER_OPEN"' in html

    # Legacy test contracts preserved
    total_personal = (
        db_session.query(Account).filter(Account.channel_type == ChannelType.PERSONAL.value).count()
    )
    assert f"{total_personal} Tài khoản Facebook Cá nhân" in html
    assert "Group phụ trách:" in html
    assert 'id="add-sale-dialog"' in html
    assert 'id="account-search-input"' in html
    assert "/api/fanpage/scan-comments" in html
    assert "Xác nhận đã đăng nhập &amp; Mở lại nick" in html


def test_account_mode_ajax_json_and_bulk_actions(
    loop4_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = loop4_client
    s1, s2, s3 = _seed_sales(db_session)
    total_personal = (
        db_session.query(Account).filter(Account.channel_type == ChannelType.PERSONAL.value).count()
    )

    # Seed a SENDING task on s2 so close_idle_browsers skips s2
    busy_task = Task(
        id="tsk_busy_s2",
        origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value,
        idempotency_key="idem:loop4:busy_s2",
        account_id=s2.id,
        status=TaskStatus.SENDING.value,
    )
    db_session.add(busy_task)
    db_session.commit()

    page = client.get("/accounts", headers=headers)
    csrf = _extract_csrf(page.text)

    # 1) Single-account AJAX mode save returns JSON
    mode_res = client.post(
        f"/api/accounts/{s1.id}/mode",
        data={
            "group_mode": GroupMode.AI_AUTO.value,
            "messenger_mode": MessengerMode.AI_DRAFT.value,
            "csrf_token": csrf,
        },
        headers={**headers, "Accept": "application/json"},
    )
    assert mode_res.status_code == 200
    mode_payload = mode_res.json()
    assert mode_payload["ok"] is True
    assert mode_payload["group_mode"] == GroupMode.AI_AUTO.value
    assert mode_payload["messenger_mode"] == MessengerMode.AI_DRAFT.value

    # 2) Bulk set_modes across fleet
    bulk_mode_res = client.post(
        "/api/accounts/bulk-action",
        data={
            "action": "set_modes",
            "group_mode": GroupMode.AI_DRAFT.value,
            "messenger_mode": MessengerMode.AI_AUTO.value,
            "csrf_token": csrf,
        },
        headers={**headers, "Accept": "application/json"},
    )
    assert bulk_mode_res.status_code == 200
    assert bulk_mode_res.json()["affected"] == total_personal
    db_session.refresh(s1)
    db_session.refresh(s2)
    assert s1.group_mode == GroupMode.AI_DRAFT.value
    assert s2.messenger_mode == MessengerMode.AI_AUTO.value

    # 3) pause_all_sales -> pauses s1 and s2 (s3 already stopped)
    pause_res = client.post(
        "/api/accounts/bulk-action",
        data={"action": "pause_all_sales", "csrf_token": csrf},
        headers={**headers, "Accept": "application/json"},
    )
    assert pause_res.status_code == 200
    assert pause_res.json()["affected"] >= 2
    db_session.refresh(s1)
    db_session.refresh(s2)
    assert s1.stop_flag is True
    assert s2.stop_flag is True

    # 4) resume_stopped_sales -> resumes s1 & s2, leaves s3 (NEEDS_HUMAN_AUTH) stopped
    resume_res = client.post(
        "/api/accounts/bulk-action",
        data={"action": "resume_stopped_sales", "csrf_token": csrf},
        headers={**headers, "Accept": "application/json"},
    )
    assert resume_res.status_code == 200
    resume_json = resume_res.json()
    assert resume_json["affected"] >= 2
    assert resume_json["skipped_auth"] >= 1
    db_session.refresh(s1)
    db_session.refresh(s3)
    assert s1.stop_flag is False
    assert s3.stop_flag is True

    # 5) close_idle_browsers -> closes idle s1, skips busy s2
    closed_ids: list[str] = []

    def _fake_state(account_id: str) -> dict[str, Any]:
        return {
            "account_id": account_id,
            "browser_running": account_id in {s1.id, s2.id},
            "login_state": "LOGGED_IN",
        }

    def _fake_close(account_id: str) -> tuple[bool, str]:
        closed_ids.append(account_id)
        return True, "closed"

    monkeypatch.setattr(routes_ops_mod.supervisor, "get_account_session_state", _fake_state)
    monkeypatch.setattr(routes_ops_mod.supervisor, "close_account_browser", _fake_close)

    close_res = client.post(
        "/api/accounts/bulk-action",
        data={"action": "close_idle_browsers", "csrf_token": csrf},
        headers={**headers, "Accept": "application/json"},
    )
    assert close_res.status_code == 200
    close_json = close_res.json()
    assert close_json["affected"] == 1
    assert close_json["skipped_busy"] == 1
    assert closed_ids == [s1.id]

    # 6) reset_all_quotas -> zeroes today's counters
    quota_res = client.post(
        "/api/accounts/bulk-action",
        data={"action": "reset_all_quotas", "csrf_token": csrf},
        headers={**headers, "Accept": "application/json"},
    )
    assert quota_res.status_code == 200
    db_session.refresh(s1)
    db_session.refresh(s2)
    assert s1.comments_sent_today == 0
    assert s1.posts_sent_today == 0
    assert s2.comments_sent_today == 0

    # 7) Cookie session without matching CSRF token must fail closed (403)
    bad_res = client.post(
        "/api/accounts/bulk-action",
        data={"action": "pause_all_sales", "csrf_token": "wrong_csrf"},
        headers=headers,
    )
    assert bad_res.status_code == 403


def test_connections_split_studio_and_sync_all(
    loop4_client: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = loop4_client
    monkeypatch.setattr(settings, "meta_app_id", "meta_app_qa")
    monkeypatch.setattr(settings, "meta_app_secret", "meta_secret_qa")

    # Verify all 4 active tabs render Split-Screen Studio + legacy selectors
    tab_checks = [
        ("meta", ["Đã cấu hình App sẵn (.env)", "Cấu hình kỹ thuật nâng cao"]),
        ("zalo", ["Zalo OA Chính thức", "zalo-oa-oauth-start-btn"]),
        ("tiktok", ["TikTok Business Messaging", "Mở tab Pancake Hội thoại"]),
        ("pancake", ["Pancake Hội thoại", "/api/webhooks/pancake"]),
    ]
    csrf = ""
    for tab_name, expected_strings in tab_checks:
        res = client.get(f"/connections?tab={tab_name}", headers=headers)
        assert res.status_code == 200
        html = res.text
        assert "connections-studio-grid" in html
        assert "conn-command-bar" in html
        assert "/api/connections/sync-all" in html
        for marker in expected_strings:
            assert marker in html
        if not csrf:
            csrf = _extract_csrf(html)

    # tab=ads must still safely fall back to meta without exposing Ads read-only card
    ads_res = client.get("/connections?tab=ads", headers=headers)
    assert ads_res.status_code == 200
    assert "Meta Ads — Chỉ đọc" not in ads_res.text
    assert "meta-oauth-ads" not in ads_res.text

    # POST /api/connections/sync-all triggers background 7d sync
    called_forces: list[bool] = []

    def _fake_start_sync(*, force: bool = False) -> bool:
        called_forces.append(force)
        return True

    monkeypatch.setattr(startup_sync_mod.sync_coordinator, "start_background_7d_sync", _fake_start_sync)

    sync_res = client.post(
        "/api/connections/sync-all",
        data={"csrf_token": csrf},
        headers={**headers, "Accept": "application/json"},
    )
    assert sync_res.status_code == 200
    sync_json = sync_res.json()
    assert sync_json["ok"] is True
    assert sync_json["sync"]["started"] is True
    assert called_forces == [True]

    # Invalid CSRF fails closed
    bad_sync = client.post(
        "/api/connections/sync-all",
        data={"csrf_token": "invalid_csrf_value"},
        headers=headers,
    )
    assert bad_sync.status_code == 403
