"""Phase 7 offline tests: AI draft edit learning, P50/P95 Team KPI, remote Zalo relay & binary resolution."""
from __future__ import annotations

import json
import os
import time
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.connectors import ctdozlite
from app.core.desk_collab import (
    ConversationAssignment,
    DeskDraftLearningCandidate,
    compute_team_kpi_report,
    create_desk_user,
    issue_desk_session_token,
    update_desk_user_policy,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    KBExample,
    Message,
    OutboundDispatch,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import get_db


def _seed_account_and_conv(db_session: Session, *, acc_id: str, conv_id: str, channel: str = "FANPAGE") -> tuple[Account, Conversation]:
    acc = Account(
        id=acc_id,
        name=f"Acc {acc_id}",
        channel_type=channel,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
    )
    conv = Conversation(
        id=conv_id,
        account_id=acc_id,
        channel_type=channel,
        external_thread_id=f"zalo:conn_{acc_id}:123456789" if channel == "ZALO" else "meta_msg:page_p7:user_123",
        customer_name="Khách Phase 7",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
    )
    db_session.add_all([acc, conv])
    db_session.flush()
    return acc, conv


def _override_db_ctx(db_session: Session):
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_ai_draft_edit_vs_verbatim_learning_won_staging_and_kpi(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test-master-secret")
    ensure_desk_sync_tables(db_session)

    acc, conv = _seed_account_and_conv(db_session, acc_id="acc_p7_fan", conv_id="conv_p7_learn", channel=ChannelType.FANPAGE.value)
    db_session.add(
        ExternalConnection(
            id="conn_p7_fan",
            connector_type="meta_page",
            label="Fanpage P7",
            account_id=acc.id,
            external_id="page_p7",
            perm_level="full",
            enabled=True,
            status="CONNECTED",
        )
    )
    db_session.add(
        Message(
            id="msg_p7_cust_1",
            conversation_id=conv.id,
            account_id=acc.id,
            channel_type=acc.channel_type,
            external_msg_id="ext_p7_c1",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Em cần tìm ThinkPad T14 giá 12 triệu, sđt 0912345678 ạ",
            created_at=utcnow() - timedelta(minutes=2),
        )
    )
    db_session.add(
        ConversationInboxState(
            conversation_id=conv.id,
            ai_draft_text="Dạ shop có ThinkPad T14 giá 12 triệu ạ",
            ai_draft_context_version=1,
            updated_at=utcnow(),
        )
    )
    now = utcnow()
    user, _sess, raw_tok = create_desk_user(
        db_session,
        username="sale_p7",
        display_name="Sale P7",
        role="SALE",
        persona_id="sale_2",
        allowed_account_ids=[acc.id],
        issue_initial_token=True,
    )
    assert raw_tok is not None

    db_session.add(
        ConversationAssignment(
            conversation_id=conv.id,
            assigned_user_id=user.id,
            assigned_display_name=user.display_name,
            assignment_reason="round_robin",
            assigned_at=now - timedelta(seconds=90),
            first_human_response_at=now - timedelta(seconds=10),
            human_message_count=1,
            ai_draft_approved_count=1,
            updated_at=now,
        )
    )
    db_session.commit()

    client = _override_db_ctx(db_session)
    try:
        # Send an edited version of the AI draft (not approve_draft=True)
        resp = client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={
                "text": "Dạ anh/chị cho em xin nhu cầu làm việc để em gửi máy sẵn kệ giá 11.5 triệu, lh 0987654321 ạ",
                "approve_draft": False,
                "client_request_id": "req_p7_edit_1",
            },
        )
        assert resp.status_code == 200, resp.text

        cands = db_session.query(DeskDraftLearningCandidate).filter_by(conversation_id=conv.id).all()
        assert len(cands) == 1
        cand = cands[0]
        assert cand.was_verbatim is False
        assert cand.persona_id == "sale_2"
        assert "0912345678" not in cand.redacted_customer_text
        assert "0987654321" not in cand.redacted_final_sent_text
        assert "11.5 triệu" not in cand.redacted_final_sent_text

        # Mark deal WON -> automatically stages unapproved DRAFT_EDIT_WON exemplar candidate
        out_resp = client.post(
            f"/api/desk/v1/threads/{conv.id}/outcome",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={"outcome": "WON", "order_code": "CL-P7-001"},
        )
        assert out_resp.status_code == 200, out_resp.text

        db_session.refresh(cand)
        assert cand.staged_kb_example_id is not None
        kb_row = db_session.get(KBExample, cand.staged_kb_example_id)
        assert kb_row is not None
        assert kb_row.category == "DRAFT_EDIT_WON"
        assert kb_row.is_approved is False
        assert kb_row.approved_by is None

        # Team KPI includes P50, P95, edited draft count, verbatim rate, and pending WON candidate count
        kpi = compute_team_kpi_report(db_session)
        assert kpi["pending_won_exemplar_candidates_count"] >= 1
        row_p7 = next(s for s in kpi["sales"] if s["user_id"] == user.id)
        assert row_p7["median_response_seconds"] == 80.0
        assert row_p7["p95_response_seconds"] == 80.0
        assert row_p7["ai_drafts_edited"] == 1
        assert row_p7["ai_draft_verbatim_rate"] == 0.5
        assert row_p7["won_count"] == 1

        # Verify /system and /ai-hub render the Multi-Sale Team KPI card
        sys_html = client.get("/system", headers={"Authorization": "Bearer test-master-secret"})
        assert sys_html.status_code == 200
        assert "Phối hợp AI × Đội ngũ Sale CitiLap Desk" in sys_html.text

        hub_html = client.get("/ai-hub?tab=director", headers={"Authorization": "Bearer test-master-secret"})
        assert hub_html.status_code == 200
        assert "Phối hợp AI × Đội ngũ Sale CitiLap Desk" in hub_html.text

        # Verify /ai-hub?tab=memory lists the candidate and /approve + /delete tombstone work
        mem_html = client.get("/ai-hub?tab=memory", headers={"Authorization": "Bearer test-master-secret"})
        assert mem_html.status_code == 200
        assert kb_row.id in mem_html.text
        import re

        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', mem_html.text)
        assert csrf_match is not None
        csrf_tok = csrf_match.group(1)

        app_resp = client.post(
            f"/api/autosale/kb/{kb_row.id}/approve",
            headers={"Authorization": "Bearer test-master-secret"},
            data={"csrf_token": csrf_tok},
            follow_redirects=False,
        )
        assert app_resp.status_code == 303
        db_session.expire_all()
        kb_after_app = db_session.get(KBExample, kb_row.id)
        assert kb_after_app is not None and kb_after_app.is_approved is True

        del_resp = client.post(
            f"/api/autosale/kb/{kb_row.id}/delete",
            headers={"Authorization": "Bearer test-master-secret", "Accept": "application/json"},
            data={"csrf_token": csrf_tok},
        )
        assert del_resp.status_code == 200
        db_session.expire_all()
        kb_after_del = db_session.get(KBExample, kb_row.id)
        assert kb_after_del is not None
        assert kb_after_del.is_approved is False
        assert kb_after_del.approved_by == "revoked"
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_remote_zalo_outbound_relay_lifecycle_and_no_uncertain_retry(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "test-master-secret")
    ensure_desk_sync_tables(db_session)

    uin = "777888999"
    acc_id = f"acc_zalo_{uin}"
    user, _sess, host_tok = create_desk_user(
        db_session,
        username="host_zalo_relay",
        display_name="Host Relay",
        role="ADMIN",
        persona_id="sale_1",
        allowed_account_ids=[acc_id],
        issue_initial_token=True,
    )
    assert host_tok is not None
    db_session.commit()

    client = _override_db_ctx(db_session)
    try:
        bind_resp = client.post(
            "/api/desk/v1/zalo/auto-bind",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "display_name": "Zalo Relay Sale", "api_port": 17891, "version": "0.2.0-beta", "relay_mode": True},
        )
        assert bind_resp.status_code == 200, bind_resp.text
        assert bind_resp.json()["relay_mode"] is True
        assert ctdozlite.is_zalo_relay_mode_account(db_session, acc_id) is True

        # Seed conversation and 2 outbound Zalo tasks
        conn_id = bind_resp.json()["connection_id"]
        conv = Conversation(
            id="conv_relay_1",
            account_id=acc_id,
            channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn_id}:987654321",
            customer_name="Khách Zalo Xa",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            handoff_version=1,
            context_version=1,
        )
        db_session.add(conv)
        db_session.flush()

        for idx in (1, 2):
            tid = f"tsk_relay_{idx}"
            db_session.add(
                Task(
                    id=tid,
                    account_id=acc_id,
                    conversation_id=conv.id,
                    origin=TaskOrigin.HUMAN.value,
                    type=TaskType.MESSENGER_SEND.value,
                    status=TaskStatus.PENDING.value,
                    priority=10 + idx,
                    idempotency_key=f"idem_relay_{idx}",
                    payload_json=json.dumps({"text": f"Chào khách tin #{idx}", "external_thread_id": conv.external_thread_id}),
                    created_at=utcnow() + timedelta(seconds=idx),
                )
            )
            db_session.flush()
            db_session.add(
                OutboundDispatch(
                    dispatch_id=f"dsp_relay_{idx}",
                    task_id=tid,
                    channel_type=ChannelType.ZALO.value,
                    account_id=acc_id,
                    source_id=f"br:dsp_relay_{idx}",
                    delivery_status="queued",
                )
            )
        db_session.commit()

        # Server-side worker queue must skip ready sends for relay_mode accounts
        orch = AccountWorkerOrchestrator()
        from sqlalchemy.orm import sessionmaker

        factory = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
        ready, _pending, _flushed = orch._connector_queue(factory, account_id=acc_id)
        assert ready == []
        for target in (None, "tsk_relay_1"):
            result = orch.run_account_tick(db_session, account_id=acc_id, only_task_id=target)
            assert result["action"] == "SKIPPED_HOST_RELAY"
        assert db_session.get(Task, "tsk_relay_1").status == "PENDING"

        # Do not lease a Bridge-worker-owned account; mode is explicit.
        conn = db_session.get(ExternalConnection, conn_id)
        original_meta = conn.meta_json
        conn.meta_json = json.dumps({**ctdozlite._safe_meta_dict(original_meta), "relay_mode": False})
        db_session.commit()
        disabled = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert disabled.json() == {"ok": True, "leased": None, "reason": "RELAY_DISABLED"}
        assert db_session.get(Task, "tsk_relay_1").status == "PENDING"
        conn.meta_json = original_meta
        db_session.commit()

        # Two enabled connectors for the same account are ambiguous.
        duplicate_connection = ExternalConnection(
            id="conn_relay_duplicate", connector_type="zalo_ctdozlite", external_id="777888998",
            account_id=acc_id, label="Fixture duplicate", enabled=True, meta_json='{"relay_mode":true}',
        )
        db_session.add(duplicate_connection)
        db_session.commit()
        ambiguous = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert ambiguous.json() == {"ok": True, "leased": None, "reason": "RELAY_ACCOUNT_AMBIGUOUS"}
        assert db_session.get(Task, "tsk_relay_1").status == "PENDING"
        db_session.delete(duplicate_connection)
        db_session.commit()

        # A missing file must fail before the Host gets the caption. A mismatched
        # peer on the same connection must never be leased.
        for suffix, extra in (
            ("missing", {"desk_media_ids": ["missing_asset"], "desk_caption": "caption"}),
            ("wrong_peer", {"external_thread_id": f"zalo:{conn_id}:12345"}),
        ):
            tid = f"tsk_relay_{suffix}"
            db_session.add(Task(
                id=tid, account_id=acc_id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
                type=TaskType.MESSENGER_SEND.value, status=TaskStatus.PENDING.value, priority=1,
                idempotency_key=tid, payload_json=json.dumps({
                    "text": "caption", "external_thread_id": conv.external_thread_id, **extra,
                }),
            ))
            db_session.flush()
            db_session.add(OutboundDispatch(
                dispatch_id=f"dsp_{suffix}", task_id=tid, channel_type=ChannelType.ZALO.value,
                account_id=acc_id, source_id=f"br:dsp_{suffix}", delivery_status="queued",
            ))
        db_session.commit()
        missing = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert missing.json() == {"ok": True, "leased": None, "reason": "RELAY_MEDIA_UNAVAILABLE"}
        assert db_session.get(Task, "tsk_relay_missing", populate_existing=True).status == "FAILED"

        # Lease #1 and complete SUCCEEDED with external_msg_id
        lease1 = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert lease1.status_code == 200, lease1.text
        l1 = lease1.json()["leased"]
        assert l1 is not None and l1["task_id"] == "tsk_relay_1"
        assert l1["raw_thread_id"] == "987654321"
        assert l1["text"] == "Chào khách tin #1"

        # Both concurrent polling from this session and another device
        # cannot renew or release the same in-flight fence.
        _other, other_tok = issue_desk_session_token(db_session, user_id=user.id)
        owner = db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner
        assert owner == l1["worker_id"]
        for tok in (host_tok, other_tok):
            poll = client.post(
                "/api/desk/v1/zalo/outbound-lease",
                headers={"Authorization": f"Bearer {tok}"},
                json={"uin": uin, "lease_seconds": 45},
            )
            assert poll.json()["leased"] is None
            assert db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner == owner
            assert db_session.get(Task, "tsk_relay_2", populate_existing=True).status == "PENDING"
        valid_receipt = {
            "uin": uin, "task_id": l1["task_id"],
            "task_lease_generation": l1["task_lease_generation"],
            "account_lock_generation": l1["account_lock_generation"],
            "outcome": "SUCCEEDED", "external_msg_id": "zl_msg_ok_1",
        }
        for tok, diff in (
            (other_tok, {}),
            (host_tok, {"task_id": "tsk_relay_wrong_peer"}),
            (host_tok, {"task_id": "not-existing"}),
            (host_tok, {"task_lease_generation": l1["task_lease_generation"] + 1}),
            (host_tok, {"account_lock_generation": l1["account_lock_generation"] + 1}),
        ):
            denied = client.post(
                "/api/desk/v1/zalo/outbound-complete",
                headers={"Authorization": f"Bearer {tok}"},
                json={**valid_receipt, **diff},
            )
            assert denied.status_code == 409
            assert db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner == owner
            assert db_session.get(Task, l1["task_id"], populate_existing=True).status == "SENDING"

        # Changed target no longer matches the authorized lease.
        original_target = conv.external_thread_id
        conv.external_thread_id = f"zalo:{conn_id}:12345"
        db_session.commit()
        denied = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers={"Authorization": f"Bearer {host_tok}"},
            json=valid_receipt,
        )
        assert denied.status_code == 409
        assert db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner == owner
        conv.external_thread_id = original_target
        db_session.commit()

        # SUCCEEDED without external_msg_id is rejected
        bad_done = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={
                "uin": uin,
                "task_id": l1["task_id"],
                "task_lease_generation": l1["task_lease_generation"],
                "account_lock_generation": l1["account_lock_generation"],
                "outcome": "SUCCEEDED",
                "external_msg_id": "",
            },
        )
        assert bad_done.status_code == 422

        done1 = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={
                "uin": uin,
                "task_id": l1["task_id"],
                "task_lease_generation": l1["task_lease_generation"],
                "account_lock_generation": l1["account_lock_generation"],
                "outcome": "SUCCEEDED",
                "external_msg_id": "zl_msg_ok_1",
            },
        )
        assert done1.status_code == 200, done1.text
        assert done1.json()["status"] == "SUCCEEDED"

        # Lease #2 and mark UNCERTAIN -> must NEVER be re-leased again
        lease2 = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        l2 = lease2.json()["leased"]
        assert l2 is not None and l2["task_id"] == "tsk_relay_2"

        # A fresh request must observe revoked scope even if it previously leased.
        update_desk_user_policy(db_session, user.id, allowed_account_ids=[], explicit_account_scope=True)
        denied = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={
                "uin": uin, "task_id": l2["task_id"],
                "task_lease_generation": l2["task_lease_generation"],
                "account_lock_generation": l2["account_lock_generation"],
                "outcome": "UNCERTAIN", "error_message": "network_drop",
            },
        )
        assert denied.status_code == 403
        assert db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner == l2["worker_id"]
        update_desk_user_policy(db_session, user.id, allowed_account_ids=[acc_id], explicit_account_scope=True)

        done2 = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={
                "uin": uin,
                "task_id": l2["task_id"],
                "task_lease_generation": l2["task_lease_generation"],
                "account_lock_generation": l2["account_lock_generation"],
                "outcome": "UNCERTAIN",
                "error_message": "network_drop",
            },
        )
        assert done2.status_code == 200, done2.text
        assert done2.json()["status"] == "UNCERTAIN"

        lease3 = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert lease3.status_code == 200
        assert lease3.json()["leased"] is None

        # The service cannot prove a crashed remote process closed; it must
        # refuse to reclaim an expired remote owner without reconciliation.
        lock = db_session.get(AccountLock, acc_id, populate_existing=True)
        lock.lock_owner = "unknown-remote"
        lock.lock_until = utcnow() - timedelta(seconds=1)
        db_session.commit()
        blocked = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": f"Bearer {host_tok}"},
            json={"uin": uin, "lease_seconds": 45},
        )
        assert blocked.json() == {"ok": True, "leased": None, "reason": "ACCOUNT_BUSY_OR_STOPPED"}
        assert db_session.get(AccountLock, acc_id, populate_existing=True).lock_owner == "unknown-remote"
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_resolve_desk_binary_prefers_newest_mtime(tmp_path: Path, monkeypatch) -> None:
    old_bin = tmp_path / "ctdozlite.exe"
    new_bin = tmp_path / "citilap-desk.exe"
    old_bin.write_bytes(b"old")
    new_bin.write_bytes(b"new")
    now = time.time()
    os.utime(old_bin, (now - 100, now - 100))
    os.utime(new_bin, (now, now))

    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (old_bin, new_bin))
    chosen, is_fork = ctdozlite.resolve_desk_binary(tmp_path / "17890")
    assert is_fork is True
    assert chosen == new_bin
