"""Tests for Refactored Modular Web UI, Session Login, Chatwoot Hub, Group Creation & Truthful Playwright Login Verification."""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import Base, FacebookGroup
from app.db import make_engine
from app.supervisor import (
    LOGIN_STATE_CHECKPOINT_REQUIRED,
    LOGIN_STATE_LOGGED_IN,
    LOGIN_STATE_NOT_LOGGED_IN,
    LOGIN_STATE_WAITING_LOGIN,
    PlaywrightSupervisor,
    evaluate_facebook_cookies_and_url,
    supervisor,
)


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None
    return m.group(1)


@pytest.fixture()
def isolated_ui_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "ui_test.sqlite"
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
    monkeypatch.setattr(settings, "admin_api_token", "ui_test_secret_token_999")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client, TestingSessionLocal
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def test_evaluate_facebook_cookies_and_url_truthful_states(tmp_path) -> None:
    # 1. Valid cookies on feed -> LOGGED_IN
    st_ok, uid_ok = evaluate_facebook_cookies_and_url(
        [
            {"name": "c_user", "value": "1000888777666", "domain": ".facebook.com"},
            {"name": "xs", "value": "secret_xs_value", "domain": ".facebook.com"},
        ],
        "https://www.facebook.com/",
    )
    assert st_ok == LOGIN_STATE_LOGGED_IN
    assert uid_ok == "1000888777666"

    # 2. Cookies present but still on /login -> WAITING_LOGIN
    st_login, uid_login = evaluate_facebook_cookies_and_url(
        [{"name": "c_user", "value": "1000888777666", "domain": ".facebook.com"}],
        "https://www.facebook.com/login/",
    )
    assert st_login == LOGIN_STATE_WAITING_LOGIN
    assert uid_login is None

    # 3. Checkpoint URL -> CHECKPOINT_REQUIRED
    st_cp, uid_cp = evaluate_facebook_cookies_and_url(
        [
            {"name": "c_user", "value": "1000888777666", "domain": ".facebook.com"},
            {"name": "xs", "value": "secret_xs_value", "domain": ".facebook.com"},
        ],
        "https://www.facebook.com/checkpoint/1501092823525282/",
    )
    assert st_cp == LOGIN_STATE_CHECKPOINT_REQUIRED
    assert uid_cp is None

    # 4. Fresh profile directory having Chrome Default/ folder alone is NEVER reported as LOGGED_IN
    sup = PlaywrightSupervisor(profiles_base_dir=str(tmp_path / "profiles"))
    pdir = sup.get_profile_dir("acc_sale_1")
    (pdir / "Default").mkdir(parents=True, exist_ok=True)
    state = sup.get_account_session_state("acc_sale_1")
    assert state["login_state"] == LOGIN_STATE_NOT_LOGGED_IN
    assert state["browser_running"] is False

    # 5. Persisted session file never stores secret cookie values
    sup._write_persisted_session_state(
        "acc_sale_1",
        login_state=LOGIN_STATE_LOGGED_IN,
        fb_user_id="1000888777666",
        fb_display_name="Sale 1 Test",
        last_verified_at="2026-11-21T16:00:00+00:00",
    )
    raw = json.loads((pdir / "citilap_session_state.json").read_text(encoding="utf-8"))
    assert raw["login_state"] == LOGIN_STATE_LOGGED_IN
    assert raw["fb_user_id"] == "1000888777666"
    assert "xs" not in raw


def test_web_login_flow_all_business_pages_and_group_add(
    isolated_ui_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, SessionFactory = isolated_ui_client

    # 1. Real browser Accept: text/html without session redirects to /login
    r_redir = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r_redir.status_code == 303
    assert r_redir.headers["location"].startswith("/login")

    # 2. API / default Accept without creds still returns 401
    r_api_401 = client.get("/", follow_redirects=False)
    assert r_api_401.status_code == 401

    # 3. Login page renders semantic sign-in form
    r_login_page = client.get("/login")
    assert r_login_page.status_code == 200
    assert 'autocomplete="username"' in r_login_page.text
    assert 'autocomplete="current-password"' in r_login_page.text

    # 4. Wrong password rejected without setting session cookie
    r_bad = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "next": "/"},
        follow_redirects=False,
    )
    assert r_bad.status_code == 200
    assert api_mod.SESSION_COOKIE_NAME not in client.cookies

    # 5. Correct password sets HttpOnly session cookie & CSRF cookie
    r_ok = client.post(
        "/login",
        data={"username": "admin", "password": "ui_test_secret_token_999", "next": "/accounts"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    assert r_ok.headers["location"] == "/accounts"
    assert api_mod.SESSION_COOKIE_NAME in client.cookies
    assert api_mod.CSRF_COOKIE_NAME in client.cookies

    # 6. All 6 main screens render 200 with session cookie
    for path, expected_snippet in (
        ("/", "Lộ trình 4 bước"),
        ("/accounts", "5 Tài khoản Facebook Cá nhân"),
        ("/leads", "Danh sách bài khách cần mua laptop"),
        ("/leads?tab=groups", "Thêm Group Facebook mới"),
        ("/inbox", "Hộp Chat Chatwoot (Mở ở tab riêng)"),
        ("/publish", "Tạo bài đăng mới từ Kho máy còn hàng"),
        ("/system", "Khu vực Thử nghiệm nội bộ"),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"Failed on {path}"
        assert expected_snippet in resp.text

    # Legacy /chat redirects to /inbox (Decision 2B: Chatwoot Omnichannel Hub)
    r_chat = client.get("/chat", follow_redirects=False)
    assert r_chat.status_code == 303
    assert r_chat.headers["location"] == "/inbox"

    # 7. Add Facebook Group by full URL on /leads?tab=groups
    csrf = _extract_csrf(client.get("/leads?tab=groups").text)
    r_add_grp = client.post(
        "/api/groups/add",
        data={
            "csrf_token": csrf,
            "name": "Hội Laptop Bách Khoa Hà Nội",
            "fb_group_id": "https://www.facebook.com/groups/5544332211/?ref=share",
            "assigned_account_id": "acc_sale_1",
            "allow_comment": "true",
            "allow_post": "true",
        },
        follow_redirects=False,
    )
    assert r_add_grp.status_code == 303
    with SessionFactory() as db:
        added = db.query(FacebookGroup).filter(FacebookGroup.fb_group_id == "5544332211").first()
        assert added is not None
        assert added.name == "Hội Laptop Bách Khoa Hà Nội"
        assert added.assigned_account_id == "acc_sale_1"

    # 8. Browser status API & Open/Close endpoints (mocked launcher, never spawns real Chrome in tests)
    opened_accounts: list[str] = []
    closed_accounts: list[str] = []

    def _fake_open(**kwargs):
        opened_accounts.append(kwargs["account_id"])
        return True, "PLAYWRIGHT_BROWSER_STARTING:mock"

    def _fake_close(account_id: str):
        closed_accounts.append(account_id)
        return True, "BROWSER_CLOSED"

    monkeypatch.setattr(supervisor, "open_account_login_browser", _fake_open)
    monkeypatch.setattr(supervisor, "close_account_browser", _fake_close)

    r_status = client.get("/api/accounts/browser-status")
    assert r_status.status_code == 200
    assert len(r_status.json()["accounts"]) == 5

    r_open = client.post(
        "/api/accounts/acc_sale_1/browser/open",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_open.status_code == 303
    assert opened_accounts == ["acc_sale_1"]

    r_close = client.post(
        "/api/accounts/acc_sale_1/browser/close",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_close.status_code == 303
    assert closed_accounts == ["acc_sale_1"]

    # 9. Logout clears session cookie
    r_logout = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert r_logout.status_code == 303
    assert r_logout.headers["location"] == "/login"
