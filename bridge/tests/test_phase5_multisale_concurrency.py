"""Phase 5 end-to-end multi-sale concurrency & post-restore resync stress test (100% offline)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    assign_waiting_human_conversation,
    bump_ai_cancel_token,
    escalate_overdue_waiting_conversations,
    reset_presence_for_test,
)
from app.core.desk_sync import fetch_desk_sync_events
from app.core.engine import post_restore_quarantine, set_stop_all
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
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_five_sales_twenty_conversations_full_lifecycle_and_quarantine_resync(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "owner-master-p5")
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", False)
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 0)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 24)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)
    set_stop_all(db_session, enabled=False, actor="test")

    client = _make_client(db_session)
    owner_h = {"Authorization": "Bearer owner-master-p5"}
    try:
        # 1. Create 5 distinct Sale Desk sessions
        sale_tokens: list[tuple[str, str, dict[str, str]]] = []
        for idx in range(1, 6):
            resp = client.post(
                "/api/desk/v1/admin/users",
                headers=owner_h,
                json={
                    "username": f"sale_p5_{idx}",
                    "display_name": f"Sale P5 #{idx}",
                    "role": "SALE",
                    "device_label": f"Desk-Quay-{idx}",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            sale_tokens.append(
                (data["user"]["id"], data["user"]["display_name"], {"Authorization": f"Bearer {data['token']}"})
            )

        # 2. Seed 1 active account & 20 conversations
        acc = Account(
            id="acc_p5",
            name="Fanpage CitiLap P5",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=MessengerMode.AI_AUTO.value,
        )
        db_session.add(acc)
        db_session.flush()

        t0 = utcnow()
        convs: list[Conversation] = []
        for i in range(1, 21):
            conv = Conversation(
                id=f"conv_p5_{i:02d}",
                account_id=acc.id,
                channel_type=ChannelType.FANPAGE.value,
                external_thread_id=f"meta_msg:p5_{i:02d}",
                customer_name=f"Khách #{i:02d}",
                handoff_state=HandoffState.WAITING_HUMAN.value,
                sync_state=SyncState.READY.value,
                handoff_version=1,
                context_version=1,
            )
            msg = Message(
                id=f"msg_p5_{i:02d}",
                conversation_id=conv.id,
                channel_type=acc.channel_type,
                account_id=acc.id,
                external_msg_id=f"ext_p5_{i:02d}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=f"Anh hỏi mẫu ThinkPad #{i:02d}",
                created_at=t0,
            )
            db_session.add_all([conv, msg])
            convs.append(conv)
        db_session.commit()

        # 3. Round-Robin distributes 20 waiting threads evenly (4 per Sale)
        counts: dict[str, int] = {}
        for idx, conv in enumerate(convs):
            a = assign_waiting_human_conversation(
                db_session, conv, handoff_reason="buying_signal", now=t0 + timedelta(seconds=idx)
            )
            assert a.assigned_user_id is not None
            counts[a.assigned_user_id] = counts.get(a.assigned_user_id, 0) + 1
        assert len(counts) == 5
        assert set(counts.values()) == {4}

        # 4. Simulate typing yield on conv_p5_01 + claim + WON by Sale #2
        c1 = convs[0]
        sale2_uid, sale2_name, sale2_h = sale_tokens[1]
        r_pres = client.post(
            f"/api/desk/v1/threads/{c1.id}/presence",
            headers=sale2_h,
            json={"state": "typing"},
        )
        assert r_pres.status_code == 200
        assert r_pres.json()["ai_yield_triggered"] is True
        bump_ai_cancel_token(c1.id)

        r_claim = client.post(f"/api/desk/v1/threads/{c1.id}/claim", headers=sale2_h)
        assert r_claim.status_code == 200
        assert r_claim.json()["handoff_state"] == HandoffState.HUMAN_ACTIVE.value
        assert r_claim.json()["assignment"]["assigned_display_name"] == sale2_name

        r_out = client.post(
            f"/api/desk/v1/threads/{c1.id}/outcome",
            headers=sale2_h,
            json={"outcome": "WON", "order_code": "CL-P5-001"},
        )
        assert r_out.status_code == 200

        # 5. SLA escalation rotates remaining unanswered WAITING_HUMAN threads after 180s
        prev_c2 = db_session.get(ConversationAssignment, convs[1].id)
        assert prev_c2 is not None
        prev_uid_c2 = prev_c2.assigned_user_id
        from app.core.desk_collab import DeskSession

        # Advance the last heartbeat as well as the simulated SLA clock.
        for session in db_session.query(DeskSession).filter(DeskSession.user_id.in_([s[0] for s in sale_tokens])):
            session.last_seen_at = t0 + timedelta(seconds=225)
        db_session.commit()
        rotated = escalate_overdue_waiting_conversations(
            db_session, now=t0 + timedelta(seconds=240)
        )
        assert len(rotated) == 19  # c1 was claimed & answered, other 19 rotate
        after_c2 = db_session.get(ConversationAssignment, convs[1].id)
        assert after_c2 is not None
        assert after_c2.assigned_user_id != prev_uid_c2
        assert after_c2.assignment_reason == "sla_reassigned"

        # 6. Verify Owner KPI report aggregates accurately
        r_kpi = client.get("/api/desk/v1/kpi/team", headers=owner_h)
        assert r_kpi.status_code == 200
        kpi = r_kpi.json()
        assert kpi["online_sales_count"] == 5
        sale2_kpi = next(s for s in kpi["sales"] if s["user_id"] == sale2_uid)
        assert sale2_kpi["won_count"] == 1

        # 7. Simulate post-restore quarantine & verify all 5 clients detect CURSOR_AHEAD_OF_SERVER
        pending_task = Task(
            id="tsk_p5_pend",
            account_id=acc.id,
            conversation_id=c1.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.PENDING.value,
            idempotency_key="p5:pend:1",
            payload_json='{"text":"stale"}',
            created_at=t0,
        )
        db_session.add(pending_task)
        db_session.commit()

        quarantined_count = post_restore_quarantine(db_session, enforce_stop_all=True)
        assert quarantined_count >= 1
        db_session.refresh(pending_task)
        assert pending_task.status == TaskStatus.QUARANTINED_RESTORE.value

        # All 5 clients polling with a cursor ahead of the restored server see resync_required=True
        latest_res = fetch_desk_sync_events(db_session, after_cursor=0)
        ahead_cursor = int(latest_res["latest_cursor"]) + 50
        for _uid, _name, sh in sale_tokens:
            r_sync = client.get(f"/api/desk/v1/sync?after_cursor={ahead_cursor}", headers=sh)
            assert r_sync.status_code == 200
            sync_body = r_sync.json()
            assert sync_body["resync_required"] is True
            assert sync_body["resync_reason"] == "CURSOR_AHEAD_OF_SERVER"
    finally:
        app.dependency_overrides.clear()
