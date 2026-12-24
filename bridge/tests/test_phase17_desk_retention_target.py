from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core import desk_sync
from app.db import get_db


def test_retention_target_distinguishes_empty_history_from_observed_coverage(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "desk_sync_retention_target_hours", 0)
    assert desk_sync.get_sync_cursor_state(db_session).retention_target_status == "disabled"

    monkeypatch.setattr(settings, "desk_sync_retention_target_hours", 24)
    empty = desk_sync.get_sync_cursor_state(db_session).retention_coverage_dict()
    assert empty["retention_target_seconds"] == 86400
    assert empty["retention_target_status"] == "insufficient_history"
    assert empty["measured_retention_seconds"] is None

    baseline = datetime(2026, 12, 25, tzinfo=UTC)
    for stamp in (baseline, baseline + timedelta(hours=24)):
        monkeypatch.setattr(desk_sync, "utcnow", lambda stamp=stamp: stamp)
        cursor = desk_sync.record_desk_sync_event(
            db_session, event_type="thread.updated", commit=True, defer_broadcast=False,
        )["cursor"]
        if stamp == baseline:
            fresh = desk_sync.get_sync_cursor_state(db_session)
            assert fresh.retention_target_status == "insufficient_history"
            assert fresh.measured_retention_seconds == 0
    observed = desk_sync.get_sync_cursor_state(db_session)
    assert observed.retention_target_status == "met"
    assert observed.measured_retention_seconds == 86400
    assert observed.latest_cursor == cursor
    assert observed.pruned_through_cursor == 0


def test_retention_target_in_http_warns_without_changing_cap_or_resume_cursor(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "desk_sync_retention_target_hours", 8)
    monkeypatch.setattr(settings, "desk_sync_event_retention", 10)
    monkeypatch.setattr(settings, "admin_api_token", "desk_retention_target_test")
    baseline = datetime(2026, 12, 25, tzinfo=UTC)
    cursors = []
    for n in range(12):
        stamp = baseline + timedelta(minutes=n)
        monkeypatch.setattr(desk_sync, "utcnow", lambda stamp=stamp: stamp)
        cursors.append(desk_sync.record_desk_sync_event(
            db_session, event_type="thread.updated", commit=True, defer_broadcast=False,
        )["cursor"])

    def serve_fixture_db() -> Iterator[Session]:
        with Session(bind=db_session.get_bind()) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, serve_fixture_db)
    client = TestClient(app)
    headers = {"Authorization": "Bearer desk_retention_target_test"}
    expired = client.get(f"/api/desk/v1/sync?after_cursor={cursors[0]}", headers=headers)
    assert expired.status_code == 200
    past_watermark = expired.json()
    assert past_watermark["resync_reason"] == "CURSOR_PRUNED_BEHIND_RETENTION"
    coverage = past_watermark["retention_coverage"]
    assert coverage["retention_target_status"] == "shortfall_after_pruning"
    assert coverage["retention_target_seconds"] == 28800
    assert coverage["measured_retention_seconds"] == 540
    assert coverage["retention_limit"] == coverage["available_event_count"] == 10
    assert coverage["pruned_through_cursor"] == cursors[1]

    valid = client.get(f"/api/desk/v1/sync?after_cursor={cursors[1]}", headers=headers)
    assert valid.status_code == 200
    delta = valid.json()
    assert not delta["resync_required"]
    assert [row["cursor"] for row in delta["events"]] == cursors[2:]
    assert delta["next_cursor"] == cursors[-1]
    assert delta["retention_coverage"] == coverage

    bootstrap = client.get("/api/desk/v1/bootstrap", headers=headers)
    assert bootstrap.status_code == 200
    assert bootstrap.json()["sync_retention_coverage"] == coverage
