"""Offline tests for the Inbox real-time AI Activity Indicator (working phases + actionable failures)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.realtime_bus import clear_conversation_ai_activity, set_conversation_ai_activity
from app.db import get_db


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", "test_ai_act_tok")
    return {"Authorization": "Bearer test_ai_act_tok"}


@pytest.fixture
def api_client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def _seed_conv(db: Session, *, conv_id: str = "conv_ai_act_1") -> Conversation:
    now = utcnow()
    acc = Account(
        id="acc_ai_act_fp",
        name="Fanpage CitiLap Ultrabook",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conv = Conversation(
        id=conv_id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_msg:page1:cust1",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=5),
    )
    msg = Message(
        id="msg_cust_1",
        conversation_id=conv_id,
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_msg_id="ext_m_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="vâng ạ",
        created_at=now - timedelta(seconds=10),
    )
    db.add_all([acc, conv, msg])
    db.commit()
    return conv


def test_realtime_ai_activity_phases_in_messages_and_live_list(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    conv = _seed_conv(db_session, conv_id="conv_ai_phases")
    clear_conversation_ai_activity(conv.id)
    try:
        for phase, label in (
            ("queued", "AI đã nhận tin, đang xếp hàng xử lý..."),
            ("thinking", "AI đang suy nghĩ & kiểm tra kho giá chuẩn..."),
            ("drafting", "AI đang soạn nội dung & kiểm tra giá chuẩn..."),
            ("sending", "AI đang gửi tin nhắn tới khách..."),
        ):
            set_conversation_ai_activity(conv.id, phase=phase, label=label)
            res_msg = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
            assert res_msg.status_code == 200
            act = res_msg.json()["conversation"]["ai_activity"]
            assert act is not None
            assert act["phase"] == phase
            assert act["level"] == "working"
            assert act["label"] == label

            res_live = api_client.get("/api/inbox/live", headers=admin_headers)
            assert res_live.status_code == 200
            row = next(r for r in res_live.json()["conversations"] if r["id"] == conv.id)
            assert row["ai_activity"]["phase"] == phase
            assert row["ai_activity"]["level"] == "working"

        clear_conversation_ai_activity(conv.id)
        res_idle = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers)
        assert res_idle.status_code == 200
        assert res_idle.json()["conversation"]["ai_activity"] is None
    finally:
        clear_conversation_ai_activity(conv.id)


def test_db_task_fallback_and_no_catalog_error_reporting(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    conv = _seed_conv(db_session, conv_id="conv_ai_task_fallback")
    clear_conversation_ai_activity(conv.id)
    now = utcnow()
    task = Task(
        id="tsk_ai_fb_1",
        account_id=conv.account_id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="idem_ai_fb_1",
        created_at=now - timedelta(seconds=5),
    )
    db_session.add(task)
    db_session.commit()

    # PENDING -> queued working indicator
    r1 = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert r1["conversation"]["ai_activity"]["phase"] == "queued"
    assert r1["conversation"]["ai_activity"]["level"] == "working"

    # LEASED -> thinking working indicator
    task.status = TaskStatus.LEASED.value
    db_session.commit()
    r2 = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert r2["conversation"]["ai_activity"]["phase"] == "thinking"

    # SENDING -> sending working indicator
    task.status = TaskStatus.SENDING.value
    db_session.commit()
    r3 = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert r3["conversation"]["ai_activity"]["phase"] == "sending"

    # CANCELLED_STALE due to empty catalog -> clear error explaining why AI stopped
    task.status = TaskStatus.CANCELLED_STALE.value
    task.error_message = "AI_HANDOFF_OR_FAIL:NO_SELLABLE_CATALOG_ITEMS"
    db_session.commit()
    r4 = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    err_act = r4["conversation"]["ai_activity"]
    assert err_act["phase"] == "blocked"
    assert err_act["level"] == "error"
    assert "CON_HANG" in err_act["label"]
    assert "NO_SELLABLE_CATALOG_ITEMS" in err_act["detail"]

    # After a human or AI sends a reply later, old blocked error clears
    db_session.add(
        Message(
            id="msg_human_reply_after",
            conversation_id=conv.id,
            account_id=conv.account_id,
            channel_type=ChannelType.FANPAGE.value,
            external_msg_id="ext_m_human_after",
            sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
            content_text="Dạ em gửi anh thông tin ạ",
            created_at=now + timedelta(seconds=5),
        )
    )
    db_session.commit()
    r5 = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert r5["conversation"]["ai_activity"] is None

    # SSR /inbox includes the AI activity bar and list spinner markup
    ssr = api_client.get("/inbox", headers=admin_headers)
    assert ssr.status_code == 200
    assert 'id="pk-ai-activity-bar"' in ssr.text
    assert "data-conv-ai-working" in ssr.text
