"""Phase 8 offline tests: Web /inbox Multi-Sale assignment, live presence/assignment payloads & CSRF."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core.desk_collab import create_desk_user, set_conversation_presence
from app.core.desk_sync import ensure_desk_sync_tables, fetch_desk_sync_events
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import get_db


def test_web_inbox_displays_and_assigns_sales_with_csrf_and_durable_sync(
    db_session: Session,
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "phase8-master-secret")
    ensure_desk_sync_tables(db_session)

    acc = Account(
        id="acc_p8_fan",
        name="Fanpage P8",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
    )
    conn = ExternalConnection(
        id="conn_p8_fan",
        connector_type="meta_page",
        label="Fanpage P8",
        account_id=acc.id,
        external_id="page_p8",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
    )
    conv = Conversation(
        id="conv_p8_1",
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:page_p8:cust_p8",
        customer_name="Khách Phase 8",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
    )
    ai_task = Task(
        id="tsk_p8_ai_pending",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.PENDING.value,
        idempotency_key="idem_p8_ai_1",
        payload_json="{}",
        created_at=utcnow(),
    )
    sale_lan, _sess, _tok = create_desk_user(
        db_session,
        username="sale_lan_p8",
        display_name="Sale Lan P8",
        role="SALE",
        persona_id="sale_1",
        allowed_account_ids=[acc.id],
        issue_initial_token=True,
    )
    db_session.add_all([acc, conn, conv, ai_task])
    db_session.commit()

    set_conversation_presence(
        conv.id,
        user_id=sale_lan.id,
        display_name=sale_lan.display_name,
        state="typing",
        ttl_seconds=30.0,
    )

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)
    headers = {"Authorization": "Bearer phase8-master-secret"}
    try:
        inbox_res = client.get("/inbox", headers=headers)
        assert inbox_res.status_code == 200
        assert "Điều phối Sale (Desk)" in inbox_res.text
        assert "Sale Lan P8" in inbox_res.text

        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', inbox_res.text)
        assert csrf_match is not None
        csrf_tok = csrf_match.group(1)

        # /api/inbox/live exposes assignment and live presence
        live_res = client.get("/api/inbox/live", headers=headers)
        assert live_res.status_code == 200
        items = live_res.json()["conversations"]
        target_item = next(it for it in items if it["id"] == conv.id)
        assert any(p["display_name"] == "Sale Lan P8" and p["state"] == "typing" for p in target_item["presence"])

        # Missing CSRF fails closed (403)
        bad_res = client.post(
            f"/api/chat/{conv.id}/assign-sale",
            headers={**headers, "Accept": "application/json"},
            data={"target_user_id": sale_lan.id},
        )
        assert bad_res.status_code == 403

        # Assign to Sale Lan P8 -> cancels queued AI task, sets WAITING_HUMAN + emits thread.updated
        assign_res = client.post(
            f"/api/chat/{conv.id}/assign-sale",
            headers={**headers, "Accept": "application/json"},
            data={"csrf_token": csrf_tok, "target_user_id": sale_lan.id},
        )
        assert assign_res.status_code == 200, assign_res.text
        body = assign_res.json()
        assert body["ok"] is True
        assert body["handoff_state"] == HandoffState.WAITING_HUMAN.value
        assert body["assignment"]["assigned_user_id"] == sale_lan.id
        assert body["assignment"]["assignment_reason"] == "admin_web_assign"

        db_session.expire_all()
        reloaded_ai_task = db_session.get(Task, ai_task.id)
        assert reloaded_ai_task is not None
        assert reloaded_ai_task.status == TaskStatus.CANCELLED_STALE.value

        sync_delta = fetch_desk_sync_events(db_session, after_cursor=0)
        assert any(
            ev["event_type"] == "thread.updated"
            and ev["conversation_id"] == conv.id
            and ev["data"].get("assigned_user_id") == sale_lan.id
            for ev in sync_delta["events"]
        )

        # Owner takeover (__owner__) transitions to HUMAN_ACTIVE
        owner_res = client.post(
            f"/api/chat/{conv.id}/assign-sale",
            headers={**headers, "Accept": "application/json"},
            data={"csrf_token": csrf_tok, "target_user_id": "__owner__"},
        )
        assert owner_res.status_code == 200, owner_res.text
        assert owner_res.json()["handoff_state"] == HandoffState.HUMAN_ACTIVE.value
        assert owner_res.json()["assignment"]["assigned_user_id"] == "usr_master_owner"
    finally:
        set_conversation_presence(
            conv.id,
            user_id=sale_lan.id,
            display_name=sale_lan.display_name,
            state="idle",
        )
        app.dependency_overrides.pop(get_db, None)
