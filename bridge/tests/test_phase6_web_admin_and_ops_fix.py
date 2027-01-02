"""Phase 6 offline tests: Web /settings Sale Team Admin Center, one-time minted tokens, policy & CSRF."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core.desk_collab import DeskSaleToken, DeskSession, DeskUser, load_multisale_runtime_policy
from app.db import get_db


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "CSRF token missing from /settings HTML"
    return m.group(1)


def test_settings_desk_users_csrf_one_time_token_revoke_and_policy(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "phase6-admin-secret")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)
    headers = {"Authorization": "Bearer phase6-admin-secret"}
    orig_night = settings.night_shift_autopilot_enabled
    orig_start = settings.shop_work_start_hour_vn
    orig_end = settings.shop_work_end_hour_vn
    orig_sla = settings.sale_handoff_sla_seconds
    try:
        html = client.get("/settings", headers=headers).text
        assert "Đội ngũ Sale CitiLap Desk" in html
        assert "KPI Đội Sale" in html
        csrf = _extract_csrf(html)

        # Missing CSRF must fail closed (403)
        r_bad = client.post(
            "/api/settings/desk-users/create",
            headers=headers,
            data={"username": "bad_user", "display_name": "Bad User", "role": "SALE"},
            follow_redirects=False,
        )
        assert r_bad.status_code == 403

        # Create Sale user -> redirect carries ONLY minted_ref nonce, NEVER raw ctk_ token
        r_create = client.post(
            "/api/settings/desk-users/create",
            headers=headers,
            data={
                "username": "sale_web_1",
                "display_name": "Sale Web Một",
                "role": "SALE",
                "device_label": "PC-Showroom-01",
                "allowed_accounts_csv": "acc_sale_1",
                "redirect_to": "/settings",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r_create.status_code == 303
        loc = r_create.headers["location"]
        assert "ctk_" not in loc
        qs = parse_qs(urlparse(loc).query)
        assert "minted_ref" in qs

        # First GET renders the minted ctk_ token once
        assert loc.endswith("#desk-sale-token")
        first_page = client.get(loc, headers=headers)
        assert "no-store" in first_page.headers["cache-control"]
        assert first_page.headers["referrer-policy"] == "strict-origin"
        first_html = first_page.text
        assert "Mở Desk Host" in first_html
        m_tok = re.search(r"(ctk_[A-Za-z0-9_-]{20,})", first_html)
        assert m_tok is not None
        raw_token = m_tok.group(1)

        # Second GET with same minted_ref no longer renders the token
        second_html = client.get(loc, headers=headers).text
        assert raw_token not in second_html

        user = db_session.query(DeskUser).filter_by(username="sale_web_1").first()
        assert user is not None
        uid = user.id
        first_sess = db_session.query(DeskSession).filter_by(user_id=uid).first()
        assert first_sess is not None
        first_sess_id = first_sess.id
        secret = db_session.get(DeskSaleToken, first_sess_id)
        assert secret and secret.ciphertext.startswith("enc:") and raw_token not in secret.ciphertext
        reveal = f"/api/settings/desk-sessions/{first_sess_id}/reveal"
        assert reveal in second_html and secret.ciphertext not in second_html
        assert client.post(reveal, headers=headers).status_code == 403
        form = {"csrf_token": csrf}
        denied = client.post(reveal, headers={"Authorization": f"Bearer {raw_token}"}, data=form)
        assert denied.status_code in (401, 403) and raw_token not in denied.text
        for _ in range(2):
            shown = client.post(reveal, headers=headers, data=form)
            assert shown.status_code == 200 and shown.json()["token"] == raw_token
            assert "no-store" in shown.headers["cache-control"]
        from app.core.models import AuditLog

        logs = db_session.query(AuditLog).filter_by(action="desk.sale_token.reveal").all()
        assert len(logs) == 2 and all(raw_token not in row.details_json for row in logs)


        # A valid CSRF token alone must not override a null or foreign Origin.
        issue_url = f"/api/settings/desk-users/{uid}/issue-token"
        for origin in ("null", "http://testserver:8081"):
            denied = client.post(issue_url, headers={**headers, "Origin": origin}, data=form)
            assert denied.status_code == 403
            assert denied.json()["detail"] == "CSRF_ORIGIN_MISMATCH"

        # Issue a second device token
        r_issue = client.post(
            issue_url,
            headers={**headers, "Origin": "http://testserver"},
            data={"device_label": "Laptop-WFH", "redirect_to": "/settings", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_issue.status_code == 303
        assert "ctk_" not in r_issue.headers["location"]
        html_issue = client.get(r_issue.headers["location"], headers=headers).text
        assert "Laptop-WFH" in html_issue
        second = db_session.query(DeskSession).filter(DeskSession.id != first_sess_id).one()
        other = db_session.get(DeskSaleToken, second.id)
        original = secret.ciphertext
        for invalid in (raw_token, other.ciphertext, "enc:broken"):
            secret.ciphertext = invalid
            db_session.flush()
            assert client.post(reveal, headers=headers, data=form).status_code == 404
        db_session.delete(secret)
        db_session.commit()
        assert client.post(reveal, headers=headers, data=form).status_code == 404
        legacy = client.get("/settings", headers=headers).text
        assert reveal not in legacy and "Token cũ" in legacy
        db_session.add(DeskSaleToken(session_id=first_sess_id, ciphertext=original))
        db_session.commit()
        assert client.post(reveal, headers=headers, data=form).json()["token"] == raw_token


        # Revoke first session
        r_rev = client.post(
            f"/api/settings/desk-sessions/{first_sess_id}/revoke",
            headers=headers,
            data={"redirect_to": "/settings", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_rev.status_code == 303
        db_session.refresh(first_sess)
        assert first_sess.revoked_at is not None
        assert db_session.get(DeskSaleToken, first_sess_id) is None
        assert client.post(reveal, headers=headers, data=form).status_code == 404

        # Revoke all & deactivate user
        r_rev_all = client.post(
            f"/api/settings/desk-users/{uid}/revoke-all",
            headers=headers,
            data={"deactivate_user": "true", "redirect_to": "/settings", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_rev_all.status_code == 303
        db_session.refresh(user)
        assert user.is_active is False
        assert not db_session.query(DeskSaleToken).count()
        assert client.post(f"/api/settings/desk-sessions/{second.id}/reveal", headers=headers, data=form).status_code == 404

        # Persist multi-sale policy
        r_pol = client.post(
            "/api/settings/multisale-policy/save",
            headers=headers,
            data={
                "night_shift_autopilot_enabled": "true",
                "shop_work_start_hour_vn": "9",
                "shop_work_end_hour_vn": "21",
                "sale_handoff_sla_seconds": "150",
                "redirect_to": "/settings",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r_pol.status_code == 303
        assert settings.night_shift_autopilot_enabled is True
        assert settings.shop_work_start_hour_vn == 9
        assert settings.shop_work_end_hour_vn == 21
        assert settings.sale_handoff_sla_seconds == 150
        loaded = load_multisale_runtime_policy(db_session)
        assert loaded is not None and loaded["sale_handoff_sla_seconds"] == 150
    finally:
        settings.night_shift_autopilot_enabled = orig_night
        settings.shop_work_start_hour_vn = orig_start
        settings.shop_work_end_hour_vn = orig_end
        settings.sale_handoff_sla_seconds = orig_sla
        app.dependency_overrides.clear()


@pytest.mark.parametrize("role", ["ADMIN", "OWNER"])
def test_sale_promotion_removes_only_own_recovery_copies(db_session: Session, role: str):
    from app.core.desk_collab import (
        create_desk_user,
        issue_desk_session_token,
        reveal_sale_token,
        update_desk_user_policy,
    )

    user, first, _ = create_desk_user(db_session, username="sale_one", display_name="Sale One")
    second, _ = issue_desk_session_token(db_session, user_id=user.id)
    _, other, other_token = create_desk_user(db_session, username="sale_two", display_name="Sale Two")
    assert first and other and db_session.query(DeskSaleToken).count() == 3
    update_desk_user_policy(db_session, user.id, role=role)
    assert db_session.query(DeskSaleToken).count() == 1
    update_desk_user_policy(db_session, user.id, role="SALE")
    for session in (first, second):
        assert not reveal_sale_token(db_session, session.id)
        assert session.revoked_at is None
    assert reveal_sale_token(db_session, other.id) == other_token
