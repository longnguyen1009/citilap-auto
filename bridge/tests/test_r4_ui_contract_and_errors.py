"""Offline regression tests for R4: UI contract, honest flashes, accessibility & copy-draft-only."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.db as db_mod
from app.autosale.ai_director import AISalesDirector
from app.config import settings
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import Base
from app.db import make_engine
from app.supervisor import supervisor


@pytest.fixture()
def r4_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "r4_ui.sqlite"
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
    monkeypatch.setattr(settings, "admin_api_token", "r4_secret_token")
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            login = client.post(
                "/login",
                data={"username": "admin", "password": "r4_secret_token", "next": "/ai-hub"},
                follow_redirects=False,
            )
            assert login.status_code == 303
            yield client
    finally:
        api_mod.app.dependency_overrides.clear()
        test_engine.dispose()


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    return m.group(1)


@pytest.mark.parametrize(
    ("fake_cycle_res", "expected_flash_kind"),
    [
        (
            {
                "ok": False,
                "cycle_id": "cyc_rej",
                "autonomy_level": "SEMI_AUTO",
                "audit_result": "PLANNER_REJECTED",
                "error": "PLANNER_REJECTED:invalid_json",
                "decisions_count": 0,
                "decisions": [],
            },
            "danger",
        ),
        (
            {
                "ok": True,
                "cycle_id": "cyc_part",
                "autonomy_level": "SEMI_AUTO",
                "audit_result": "PARTIAL_FAILURE",
                "decisions_count": 2,
                "decisions": [],
            },
            "warn",
        ),
        (
            {
                "ok": True,
                "cycle_id": "cyc_stop",
                "autonomy_level": "SEMI_AUTO",
                "audit_result": "BLOCKED_STOP_ALL",
                "decisions_count": 1,
                "decisions": [],
            },
            "warn",
        ),
        (
            {
                "ok": True,
                "cycle_id": "cyc_ok",
                "autonomy_level": "SEMI_AUTO",
                "audit_result": "SUCCEEDED",
                "decisions_count": 1,
                "decisions": [],
            },
            "ok",
        ),
    ],
)
def test_r4_director_run_html_flash_matches_cycle_audit_result(
    r4_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    fake_cycle_res: dict[str, Any],
    expected_flash_kind: str,
) -> None:
    csrf = _extract_csrf(r4_client.get("/ai-hub?tab=director").text)
    monkeypatch.setattr(AISalesDirector, "run_autonomous_cycle", lambda self, *a, **kw: fake_cycle_res)

    resp = r4_client.post(
        "/api/ai-director/run",
        data={"csrf_token": csrf, "goal": "test flash", "autonomy_level": "SEMI_AUTO"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    loc = resp.headers.get("location") or ""
    assert f"kind={expected_flash_kind}" in loc


def test_r4_ai_hub_tabs_honest_labels_accessibility_and_copy_draft_only(r4_client: TestClient) -> None:
    # Copilot tab: aria-live="polite", Copy Draft (not auto-send), manual trade-in copy
    copilot_html = r4_client.get("/ai-hub?tab=copilot").text
    assert 'aria-live="polite"' in copilot_html
    assert 'data-copy-target="#copilot-compare-out"' in copilot_html
    assert 'data-copy-target="#copilot-installment-out"' in copilot_html
    assert 'data-copy-target="#copilot-tradein-out"' in copilot_html
    assert "định giá thủ công" in copilot_html

    # Memory tab: honest Sparse Token Cosine label (not dense vector claim)
    mem_html = r4_client.get("/ai-hub?tab=memory").text
    assert "Sparse Token Cosine" in mem_html
    assert "không dùng làm nguồn giá/tồn kho" in mem_html

    # Radar tab: honest conversion & attribution disclaimers
    radar_html = r4_client.get("/ai-hub?tab=radar").text
    assert "Chỉ số Chuyển đổi theo Nguồn" in radar_html
    assert "không đại diện 100% đơn thực tế" in radar_html

    # Spec-Card tab: accessible live status container
    sc_html = r4_client.get("/ai-hub?tab=speccard").text
    assert 'id="sc-status"' in sc_html
    assert 'aria-live="polite"' in sc_html
