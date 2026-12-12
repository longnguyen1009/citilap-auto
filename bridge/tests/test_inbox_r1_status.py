"""Offline regression tests for INBOX-QA-R1 honest delivery_status reporting."""
from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
import app.api.routes_ops as routes_ops_mod
from app.api.auth import CSRF_COOKIE_NAME
from app.config import settings
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    HandoffState,
    MessengerMode,
    SyncState,
    Task,
    TaskStatus,
    utcnow,
)
from app.db import get_db
from app.supervisor import supervisor


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", "test_r1_token")
    return {"Authorization": "Bearer test_r1_token"}


@pytest.fixture
def api_client(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Generator[TestClient, None, None]:
    monkeypatch.setattr(settings, "profiles_base_dir", str(tmp_path / "profiles"))
    monkeypatch.setattr(supervisor, "profiles_base_dir", tmp_path / "profiles")

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def _csrf(client: TestClient, headers: dict[str, str]) -> str:
    r = client.get("/inbox", headers=headers)
    assert r.status_code == 200
    tok = client.cookies.get(CSRF_COOKIE_NAME) or ""
    assert tok
    return tok


def _seed_meta_conv(db_session: Session, conv_id: str = "conv_r1_meta") -> tuple[Account, Conversation]:
    acc = Account(
        id="acc_meta_r1_page",
        name="Fanpage R1",
        channel_type=ChannelType.FANPAGE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conv = Conversation(
        id=conv_id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:r1_page:psid_1",
        customer_name="Khach R1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv])
    db_session.commit()
    return acc, conv


def test_human_reply_reports_queued_and_blocked_honestly(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc, conv = _seed_meta_conv(db_session)
    csrf = _csrf(api_client, admin_headers)

    # 1. Normal offline queued task -> delivery_status == "queued" (never fake "sent")
    r_q = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={"csrf_token": csrf, "reply_text": "Chao anh, may san kho"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_q.status_code == 200
    body_q = r_q.json()
    assert body_q["ok"] is True
    assert body_q["delivery_status"] == "queued"
    assert body_q["task_status"] == TaskStatus.PENDING.value

    # /messages reflects queued status on that outgoing message
    r_msgs = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_msgs.status_code == 200
    msgs = r_msgs.json()["messages"]
    assert msgs[-1]["delivery_status"] == "queued"

    # 2. STOP_ALL=TRUE -> delivery_status == "blocked" with STOP_ALL detail
    set_stop_all(db_session, True, actor="test_r1")
    r_stop = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={"csrf_token": csrf, "reply_text": "Tin khi dang STOP_ALL"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_stop.status_code == 200
    body_stop = r_stop.json()
    assert body_stop["delivery_status"] == "blocked"
    assert body_stop["dispatch_detail"] == "STOP_ALL"

    # 3. Account stopped -> delivery_status == "blocked"
    set_stop_all(db_session, False, actor="test_r1")
    acc.stop_flag = True
    db_session.commit()
    r_acc = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={"csrf_token": csrf, "reply_text": "Tin khi account bi stop"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_acc.status_code == 200
    body_acc = r_acc.json()
    assert body_acc["delivery_status"] == "blocked"
    assert body_acc["dispatch_detail"] == "ACCOUNT_STOPPED"


@pytest.mark.parametrize(
    ("final_task_status", "err_msg", "expected_delivery"),
    [
        (TaskStatus.SUCCEEDED.value, None, "sent"),
        (TaskStatus.FAILED.value, "META_API_500", "failed"),
        (TaskStatus.UNCERTAIN.value, "TIMEOUT_AFTER_SEND", "uncertain"),
    ],
)
def test_human_reply_reflects_dispatcher_sent_failed_and_uncertain_without_retry(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    final_task_status: str,
    err_msg: str | None,
    expected_delivery: str,
) -> None:
    _acc, conv = _seed_meta_conv(db_session, conv_id=f"conv_r1_{expected_delivery}")
    csrf = _csrf(api_client, admin_headers)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")

    tick_calls: list[str] = []

    def _fake_tick(session: Session, *, account_id: str, **_kwargs):
        tick_calls.append(account_id)
        t = (
            session.query(Task)
            .filter(Task.conversation_id == conv.id)
            .order_by(Task.created_at.desc())
            .first()
        )
        assert t is not None
        t.status = final_task_status
        t.error_message = err_msg
        session.commit()
        return {
            "ok": final_task_status == TaskStatus.SUCCEEDED.value,
            "account_id": account_id,
            "action": "EXECUTED_CONNECTOR_REPLY",
            "task_id": t.id,
            "detail": err_msg or "ext_mid_1",
        }

    monkeypatch.setattr(routes_ops_mod.worker_manager.orchestrator, "run_account_tick", _fake_tick)

    r = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={"csrf_token": csrf, "reply_text": f"Test {expected_delivery}"},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["delivery_status"] == expected_delivery
    assert body["task_status"] == final_task_status
    assert len(tick_calls) == 1  # No blind retry on failed or UNCERTAIN
    if err_msg:
        assert body["dispatch_detail"] == err_msg

    # Verify /messages also surfaces the exact task outcome
    r_m = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
    assert r_m.status_code == 200
    assert r_m.json()["messages"][-1]["delivery_status"] == expected_delivery
