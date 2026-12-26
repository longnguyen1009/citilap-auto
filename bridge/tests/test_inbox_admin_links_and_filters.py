"""Offline tests for optional validated CITILAP_ADMIN_BASE_URL and inbox tag/UI parity."""
from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.config import normalize_safe_admin_base_url, settings
from app.core.desk_collab import create_desk_user
from app.db import get_db


@pytest.fixture
def inbox_client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def test_normalize_safe_admin_base_url_validation() -> None:
    assert normalize_safe_admin_base_url("") == ""
    assert normalize_safe_admin_base_url("   ") == ""
    assert normalize_safe_admin_base_url(None) == ""
    assert normalize_safe_admin_base_url("https://admin.citilap.vn/") == "https://admin.citilap.vn"
    assert normalize_safe_admin_base_url("https://admin.citilap.vn/app/") == "https://admin.citilap.vn/app"
    # Reject non-HTTPS, credentials, query params, fragments, traversal, control chars
    assert normalize_safe_admin_base_url("http://admin.citilap.vn") == ""
    assert normalize_safe_admin_base_url("javascript:alert(1)") == ""
    assert normalize_safe_admin_base_url("https://user:pass@admin.citilap.vn") == ""
    assert normalize_safe_admin_base_url("https://admin.citilap.vn?token=secret") == ""
    assert normalize_safe_admin_base_url("https://admin.citilap.vn#frag") == ""
    assert normalize_safe_admin_base_url("https://admin.citilap.vn/../etc") == ""
    assert normalize_safe_admin_base_url("https://admin.citilap.vn/bad url") == ""


def test_inbox_admin_links_disabled_when_unset_and_enabled_when_valid_https(
    inbox_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test_master_tok_admin_links")
    headers = {"X-Admin-Token": "test_master_tok_admin_links"}

    # Disabled when unset
    monkeypatch.setattr(settings, "citilap_admin_base_url", "")
    r_unset = inbox_client.get("/inbox", headers=headers)
    assert r_unset.status_code == 200
    assert 'id="pk-admin-quick-links"' not in r_unset.text

    # Disabled when invalid (non-HTTPS or query params)
    monkeypatch.setattr(settings, "citilap_admin_base_url", "http://admin.citilap.vn")
    r_http = inbox_client.get("/inbox", headers=headers)
    assert r_http.status_code == 200
    assert 'id="pk-admin-quick-links"' not in r_http.text

    monkeypatch.setattr(settings, "citilap_admin_base_url", "https://admin.citilap.vn?token=leak")
    r_qs = inbox_client.get("/inbox", headers=headers)
    assert r_qs.status_code == 200
    assert 'id="pk-admin-quick-links"' not in r_qs.text

    # Enabled for admin when valid HTTPS base URL
    monkeypatch.setattr(settings, "citilap_admin_base_url", "https://admin.citilap.vn/")
    r_ok = inbox_client.get("/inbox?tag=vip&order=unread", headers=headers)
    assert r_ok.status_code == 200
    html = r_ok.text
    assert 'id="pk-admin-quick-links"' in html
    for path in ("/customers", "/inventory", "/orders", "/reservations"):
        assert f'href="https://admin.citilap.vn{path}"' in html
    assert 'rel="noopener noreferrer"' in html
    assert "token=" not in html
    assert 'data-tag-filter="vip"' in html
    assert 'name="tag" value="vip"' in html
    assert 'name="order" value="unread"' in html
    assert 'id="pk-pinned-bar"' in html
    assert 'id="pk-reply-preview-bar"' in html
    assert 'id="pk-reply-to-id"' in html
    assert 'id="pk-collapsible-filters"' in html
    assert 'id="pk-tag-filter-bar"' in html


def test_inbox_admin_links_hidden_for_non_admin_sale_session(
    inbox_client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test_master_tok_sale_hide")
    monkeypatch.setattr(settings, "citilap_admin_base_url", "https://admin.citilap.vn")

    _sale_user, _sess, raw_tok = create_desk_user(
        db_session,
        username="sale_no_admin_links",
        display_name="Sale Tester",
        role="SALE",
        issue_initial_token=True,
    )
    assert raw_tok

    r_sale = inbox_client.get("/inbox", headers={"Authorization": f"Bearer {raw_tok}"})
    assert r_sale.status_code == 200
    assert 'id="pk-admin-quick-links"' not in r_sale.text
    assert "https://admin.citilap.vn/customers" not in r_sale.text
