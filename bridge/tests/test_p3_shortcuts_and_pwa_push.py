"""Offline tests for P3: Safe keyboard shortcuts, compact mobile inbox dialog, and opt-in privacy-safe PWA/Push."""
from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME
from app.autosale.pwa_push import (
    DeskPushSubscription,
    build_lockscreen_safe_push_payload,
)
from app.config import settings
from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import Account, AccountStatus, ChannelType, MessengerMode
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def test_p3_manifest_and_lockscreen_safe_push_payload(db_session: Session) -> None:
    client = _make_client(db_session)
    try:
        r_man = client.get("/manifest.webmanifest")
        assert r_man.status_code == 200
        assert "application/manifest+json" in r_man.headers["content-type"]
        data = r_man.json()
        assert data["start_url"] == "/inbox"
        assert data["display"] == "standalone"
    finally:
        app.dependency_overrides.clear()

    payload = build_lockscreen_safe_push_payload(unread_count=3)
    assert payload["contains_pii"] is False
    assert payload["data"]["url"] == "/inbox"
    assert "3 cập nhật mới" in payload["body"]


def test_p3_push_opt_in_revoke_and_inbox_shortcuts_dialog(db_session: Session, monkeypatch) -> None:
    ensure_desk_sync_tables(db_session)
    acc = Account(
        id="acc_p3_zalo",
        name="Zalo P3",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    db_session.add(acc)
    db_session.commit()

    sale, _s, tok = create_desk_user(
        db_session, username="sale_p3", display_name="Sale P3", role="SALE", allowed_account_ids=[acc.id]
    )
    update_desk_user_policy(
        db_session,
        sale.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True},
    )

    monkeypatch.setattr(settings, "admin_api_token", "master_p3_tok")
    client = _make_client(db_session)
    try:
        # Unauthenticated rejected
        assert client.post("/api/inbox/push/subscribe", json={}).status_code == 401

        # Sale logs in and gets /inbox with shortcuts dialog + manifest link
        r_login = client.post(
            "/login",
            data={"username": "sale_p3", "password": tok, "next": "/inbox"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        csrf = client.cookies.get(CSRF_COOKIE_NAME, "")

        r_inbox = client.get("/inbox")
        assert r_inbox.status_code == 200
        assert 'id="pk-shortcuts-dialog"' in r_inbox.text
        assert "Phím tắt không bao giờ tự động gửi tin nhắn." in r_inbox.text
        assert 'rel="manifest" href="/manifest.webmanifest"' in r_inbox.text

        # Rejects missing opt_in
        r_no_opt = client.post(
            "/api/inbox/push/subscribe",
            json={
                "endpoint": "https://push.example.com/sub/1",
                "p256dh": "k_p256",
                "auth_secret": "k_auth",
                "opt_in": False,
                "csrf_token": csrf,
            },
        )
        assert r_no_opt.status_code == 422
        assert r_no_opt.json()["detail"]["code"] == "PUSH_OPT_IN_REQUIRED"

        # Rejects non-HTTPS endpoint
        r_http = client.post(
            "/api/inbox/push/subscribe",
            json={
                "endpoint": "http://push.example.com/sub/1",
                "p256dh": "k_p256",
                "auth_secret": "k_auth",
                "opt_in": True,
                "csrf_token": csrf,
            },
        )
        assert r_http.status_code == 422
        assert r_http.json()["detail"]["code"] == "INVALID_PUSH_ENDPOINT"

        # Valid opt-in HTTPS subscription succeeds
        r_ok = client.post(
            "/api/inbox/push/subscribe",
            json={
                "endpoint": "https://push.example.com/sub/sale-p3",
                "p256dh": "k_p256_valid",
                "auth_secret": "k_auth_valid",
                "opt_in": True,
                "csrf_token": csrf,
            },
        )
        assert r_ok.status_code == 200
        sub_id = r_ok.json()["subscription"]["id"]
        assert r_ok.json()["subscription"]["opted_in"] is True

        # Revoke works cleanly
        r_rev = client.post("/api/inbox/push/revoke", json={"csrf_token": csrf})
        assert r_rev.status_code == 200
        assert r_rev.json()["revoked_count"] == 1
        row = db_session.get(DeskPushSubscription, sub_id)
        assert row is not None
        assert row.opted_in is False
        assert row.revoked_at is not None
    finally:
        app.dependency_overrides.clear()
