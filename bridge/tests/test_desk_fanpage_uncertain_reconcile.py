"""Offline regression tests for Fanpage UNCERTAIN reconciliation and Desk HTTP send guards."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.connectors import meta_graph, pancake_chat
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.engine import acquire_account_lock, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator
from app.db import get_db

PAGE_ID = "91234567890"
OTHER_PAGE_ID = "99988877766"
PSID = "445566778899"
OTHER_PSID = "112233445566"
PAGE_TOKEN = "EAAB_TEST_RECONCILE_TOKEN_SECRET"


def _auth_headers() -> dict[str, str]:
    from app.config import settings

    return {"Authorization": f"Bearer {settings.admin_api_token}"}


@pytest.fixture()
def desk_client(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from app.config import settings

    monkeypatch.setattr(settings, "admin_api_token", "test-desk-admin-token-12345")
    set_stop_all(db_session, False, actor="test")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as cli:
            yield cli
    finally:
        app.dependency_overrides.clear()


def _seed_fanpage_thread(
    db: Session,
    *,
    account_id: str = "acc_meta_reconcile",
    page_id: str = PAGE_ID,
    psid: str = PSID,
    connector_type: str = "meta_page",
    handoff_state: str = HandoffState.HUMAN_ACTIVE.value,
) -> tuple[Account, ExternalConnection, Conversation]:
    acc = db.get(Account, account_id)
    if acc is None:
        acc = Account(
            id=account_id,
            name=f"Fanpage {page_id}",
            channel_type=ChannelType.FANPAGE.value,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=MessengerMode.AI_DRAFT.value,
            stop_flag=False,
        )
        db.add(acc)
        db.flush()

    conn_id = f"conn_{connector_type}_{page_id}_{account_id[-6:]}"
    conn = db.get(ExternalConnection, conn_id)
    if conn is None:
        creds = (
            {"page_id": page_id, "page_access_token": PAGE_TOKEN, "api_base_url": "https://pages.fm/api"}
            if connector_type == "pancake_chat"
            else {"page_id": page_id, "page_token": PAGE_TOKEN}
        )
        conn = ExternalConnection(
            id=conn_id,
            connector_type=connector_type,
            label=f"Page {page_id}",
            external_id=page_id,
            account_id=acc.id,
            perm_level="full",
            enabled=True,
            status="CONNECTED",
            credentials_encrypted=encrypt_credentials_dict(creds),
        )
        db.add(conn)
        db.flush()

    ext_thread = f"pancake:{page_id}:{psid}" if connector_type == "pancake_chat" else f"meta_msg:{page_id}:{psid}"
    conv = Conversation(
        id=f"conv_{uuid.uuid4().hex[:10]}",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=ext_thread,
        customer_name="Anh Minh",
        handoff_state=handoff_state,
        handoff_version=2,
        context_version=3,
        sync_state=SyncState.READY.value,
        created_at=utcnow() - timedelta(minutes=10),
    )
    db.add(conv)
    db.commit()
    return acc, conn, conv


def _seed_uncertain_task(
    db: Session,
    conv: Conversation,
    *,
    task_id: str | None = None,
    dispatch_id: str | None = None,
    text: str = "Dạ ThinkPad T14 sẵn kho ạ",
    dispatch_status: str = "uncertain",
    dispatch_ext_mid: str | None = None,
    error_message: str = "META_TEXT_SEND_UNCERTAIN:ReadTimeout",
    extra_payload: dict[str, Any] | None = None,
    created_at_offset_s: int = -120,
    request_id: str | None = None,
) -> tuple[Task, OutboundDispatch, Message]:
    tid = task_id or f"tsk_hum_{uuid.uuid4().hex[:8]}"
    did = dispatch_id or f"dsp_{uuid.uuid4().hex[:8]}"
    now = utcnow() + timedelta(seconds=created_at_offset_s)
    local_msg = Message(
        id=f"msg_{uuid.uuid4().hex[:10]}",
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        account_id=conv.account_id,
        external_msg_id=f"m_desk_{uuid.uuid4().hex[:10]}",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        source_id=f"cw:desk:Sale:{uuid.uuid4().hex[:6]}",
        content_text=text,
        created_at=now,
    )
    db.add(local_msg)
    db.flush()

    payload: dict[str, Any] = {
        "text": text,
        "channel_type": conv.channel_type,
        "external_thread_id": conv.external_thread_id,
        "dispatch_id": did,
        "local_message_id": local_msg.id,
        **(extra_payload or {}),
    }
    idem = f"desk:{conv.id}:{request_id}" if request_id else f"human_msg:{conv.id}:{tid}"
    task = Task(
        id=tid,
        account_id=conv.account_id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=0,
        idempotency_key=idem,
        status=TaskStatus.UNCERTAIN.value,
        lease_generation=1,
        error_message=error_message,
        payload_json=json.dumps(payload, ensure_ascii=False),
        created_at=now,
        sending_started_at=now,
    )
    db.add(task)
    db.flush()

    disp = OutboundDispatch(
        dispatch_id=did,
        task_id=tid,
        channel_type=conv.channel_type,
        account_id=conv.account_id,
        source_id=f"br:{did}",
        external_msg_id=dispatch_ext_mid,
        delivery_status=dispatch_status,
        created_at=now,
    )
    db.add(disp)
    db.commit()
    return task, disp, local_msg


_REAL_HTTPX_CLIENT = httpx.Client


def _mock_meta_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def _factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    monkeypatch.setattr(meta_graph.httpx, "Client", _factory)


def test_timeout_produces_uncertain_with_metadata_then_exact_webhook_echo_resolves_and_allows_next_send(
    db_session: Session,
    desk_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acc, _conn, conv = _seed_fanpage_thread(db_session)
    provider_calls: list[dict[str, Any]] = []

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        provider_calls.append(json.loads(req.content.decode("utf-8")))
        raise httpx.ReadTimeout("timeout after Meta received", request=req)

    _mock_meta_transport(monkeypatch, _timeout_handler)

    # 1. Queue first HUMAN send via Desk HTTP
    r1 = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Dạ máy ThinkPad T14 sẵn kho ạ", "sender_name": "Lan", "client_request_id": "req_first_001"},
    )
    assert r1.status_code == 200
    old_task_id = r1.json()["created_task_id"]

    # 2. Worker executes once -> timeout -> TaskStatus.UNCERTAIN, 1 provider call with exact per-task metadata
    orch = AccountWorkerOrchestrator()
    tick1 = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=old_task_id)
    assert tick1["ok"] is False
    assert len(provider_calls) == 1
    sent_metadata = provider_calls[0]["message"].get("metadata")
    assert sent_metadata and old_task_id in sent_metadata

    old_task = db_session.get(Task, old_task_id)
    assert old_task is not None and old_task.status == TaskStatus.UNCERTAIN.value

    # 3. Old UNCERTAIN is NEVER resent by worker
    tick_retry = orch.run_account_tick(db_session, account_id=acc.id)
    assert tick_retry["action"] == "IDLE_NO_TASKS"
    assert len(provider_calls) == 1

    # 4. GET /messages exposes real task metadata & blocks send without mutating DB
    m_res = desk_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages",
        headers=_auth_headers(),
        params={"client_request_id": "req_first_001"},
    )
    assert m_res.status_code == 200
    m_body = m_res.json()
    assert m_body["conversation"]["has_unresolved_send"] is True
    assert m_body["conversation"]["previous_send_uncertain"] is True
    assert m_body["conversation"]["capabilities"]["send_text"] is False
    assert m_body["conversation"]["capabilities"]["send_media"] is False
    assert m_body["conversation"]["capabilities"]["spec_card"] is False
    assert old_task_id in m_body["conversation"]["send_block_reason"]
    assert m_body["conversation"]["unresolved_send_task"]["task_id"] == old_task_id
    assert m_body["conversation"]["unresolved_send_task"]["status"] == "UNCERTAIN"
    assert m_body["conversation"]["unresolved_send_task"]["has_provider_receipt"] is False
    assert m_body["request_receipt"]["client_request_id"] == "req_first_001"
    assert m_body["request_receipt"]["delivery_status"] == "uncertain"

    # 5. Next different HUMAN send is blocked with 409 naming old_task_id while old stays UNCERTAIN
    r2_blocked = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Anh ghé shop xem máy nhé", "sender_name": "Lan", "client_request_id": "req_second_002"},
    )
    assert r2_blocked.status_code == 409
    assert old_task_id in r2_blocked.json()["detail"]
    db_session.expire_all()
    assert db_session.get(Task, old_task_id).status == TaskStatus.UNCERTAIN.value

    # 6. Exact Meta webhook echo arrives with matching metadata + mid -> atomically resolves ONLY old_task
    wh_res = meta_graph.ingest_meta_webhook_payload(
        db_session,
        {
            "entry": [
                {
                    "id": PAGE_ID,
                    "messaging": [
                        {
                            "sender": {"id": PAGE_ID},
                            "recipient": {"id": PSID},
                            "timestamp": int(utcnow().timestamp() * 1000),
                            "message": {
                                "mid": "m_echo_exact_001",
                                "text": "Dạ máy ThinkPad T14 sẵn kho ạ",
                                "is_echo": True,
                                "metadata": sent_metadata,
                            },
                        }
                    ],
                }
            ]
        },
    )
    assert wh_res["reconciled_uncertain"] == 1
    db_session.expire_all()
    old_task = db_session.get(Task, old_task_id)
    assert old_task is not None and old_task.status == TaskStatus.SUCCEEDED.value
    old_disp = db_session.query(OutboundDispatch).filter_by(task_id=old_task_id).one()
    assert old_disp.delivery_status == "sent"
    assert old_disp.external_msg_id == "meta_out_m_echo_exact_001"
    audit = db_session.query(AuditLog).filter_by(action="RECONCILE_UNCERTAIN_FANPAGE", task_id=old_task_id).one()
    assert audit.result == TaskStatus.SUCCEEDED.value

    # 7. Now exact request_receipt reports sent and next HUMAN send succeeds (1 new provider call, old NEVER resent)
    m_after = desk_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages",
        headers=_auth_headers(),
        params={"client_request_id": "req_first_001"},
    ).json()
    assert m_after["conversation"]["has_unresolved_send"] is False
    assert m_after["conversation"]["previous_send_uncertain"] is False
    assert m_after["conversation"]["unresolved_send_task"] is None
    assert m_after["conversation"]["capabilities"]["send_text"] is True
    assert m_after["conversation"]["send_block_reason"] == ""
    assert m_after["request_receipt"]["delivery_status"] == "sent"

    def _ok_handler(req: httpx.Request) -> httpx.Response:
        provider_calls.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"message_id": "m_second_sent_002", "recipient_id": PSID})

    _mock_meta_transport(monkeypatch, _ok_handler)

    r2_ok = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Anh ghé shop xem máy nhé", "sender_name": "Lan", "client_request_id": "req_second_002"},
    )
    assert r2_ok.status_code == 200
    new_task_id = r2_ok.json()["created_task_id"]
    assert new_task_id != old_task_id

    tick2 = orch.run_account_tick(db_session, account_id=acc.id, only_task_id=new_task_id)
    assert tick2["ok"] is True
    assert len(provider_calls) == 2
    assert provider_calls[1]["message"]["text"] == "Anh ghé shop xem máy nhé"


def test_recorded_exact_provider_receipt_reconciles_on_send_never_on_get(
    db_session: Session,
    desk_client: TestClient,
) -> None:
    _acc, _conn, conv = _seed_fanpage_thread(db_session)
    old_task, _disp, _msg = _seed_uncertain_task(
        db_session,
        conv,
        dispatch_status="sent",
        dispatch_ext_mid="meta_out_m_recorded_777",
        error_message="CRASH_AFTER_RECEIPT",
        request_id="req_rec_777",
    )

    # GET /messages must NOT mutate task status (read-only invariant)
    g1 = desk_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=_auth_headers())
    assert g1.status_code == 200
    assert g1.json()["conversation"]["previous_send_uncertain"] is True
    assert g1.json()["conversation"]["unresolved_send_task"]["has_provider_receipt"] is True
    db_session.expire_all()
    assert db_session.get(Task, old_task.id).status == TaskStatus.UNCERTAIN.value

    # POST /send atomically reconciles exact recorded receipt, then queues the new HUMAN command
    r_send = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Tin mới sau biên nhận", "sender_name": "Sale", "client_request_id": "req_after_rec_1"},
    )
    assert r_send.status_code == 200
    db_session.expire_all()
    assert db_session.get(Task, old_task.id).status == TaskStatus.SUCCEEDED.value


def test_meta_poll_and_pancake_exact_echo_resolve_matching_uncertain_task(
    db_session: Session,
    desk_client: TestClient,
) -> None:
    # A. Meta polling echo matching saved receipt ID
    _acc_m, conn_m, conv_m = _seed_fanpage_thread(db_session, account_id="acc_meta_poll", page_id=PAGE_ID, psid=PSID)
    t_meta, _d_meta, _m_meta = _seed_uncertain_task(
        db_session,
        conv_m,
        dispatch_status="uncertain",
        dispatch_ext_mid="meta_out_m_poll_echo_55",
    )

    def _poll_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "t_meta_conv_1",
                        "senders": {"data": [{"id": PAGE_ID, "name": "CitiLap"}, {"id": PSID, "name": "Anh Minh"}]},
                        "messages": {
                            "data": [
                                {
                                    "id": "m_poll_echo_55",
                                    "message": "Dạ ThinkPad T14 sẵn kho ạ",
                                    "from": {"id": PAGE_ID, "name": "CitiLap"},
                                    "created_time": utcnow().isoformat(),
                                }
                            ]
                        },
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_poll_handler)) as cli:
        poll_res = meta_graph.sync_meta_page_conversations_to_inbox(db_session, connection_id=conn_m.id, client=cli)
    assert poll_res["ok"] is True
    assert poll_res["reconciled_uncertain"] == 1
    db_session.expire_all()
    assert db_session.get(Task, t_meta.id).status == TaskStatus.SUCCEEDED.value

    # B. Pancake webhook echo matching saved Pancake receipt ID
    _acc_p, _conn_p, conv_p = _seed_fanpage_thread(
        db_session,
        account_id="acc_pancake_reconcile",
        page_id="77001122",
        psid="pk_conv_99",
        connector_type="pancake_chat",
    )
    t_pk, _d_pk, _m_pk = _seed_uncertain_task(
        db_session,
        conv_p,
        dispatch_status="uncertain",
        dispatch_ext_mid="pk_out_pk_msg_888",
    )
    pk_res = pancake_chat.ingest_pancake_webhook_payload(
        db_session,
        {
            "page_id": "77001122",
            "conversation_id": "pk_conv_99",
            "message": {
                "id": "pk_msg_888",
                "message": "Dạ ThinkPad T14 sẵn kho ạ",
                "from": {"id": "77001122", "name": "Sale", "admin_id": "adm_1"},
                "inserted_at": utcnow().isoformat(),
            },
        },
    )
    assert pk_res["ok"] is True
    assert pk_res["reconciled_uncertain"] == 1
    db_session.expire_all()
    assert db_session.get(Task, t_pk.id).status == TaskStatus.SUCCEEDED.value

    # Subsequent Desk HTTP send on Pancake thread now succeeds
    r_pk = desk_client.post(
        f"/api/desk/v1/threads/{conv_p.id}/send",
        headers=_auth_headers(),
        json={"text": "Gửi tiếp qua Pancake", "sender_name": "Sale", "client_request_id": "req_pk_next_1"},
    )
    assert r_pk.status_code == 200


@pytest.mark.parametrize(
    "case",
    [
        "customer_message_alone",
        "text_and_name_only_echo",
        "wrong_mid",
        "wrong_page",
        "wrong_thread",
        "stale_echo_timestamp",
        "contradictory_dispatch_failed",
        "contradictory_dispatch_mid",
        "partial_multipart_send",
    ],
)
def test_unsafe_or_mismatched_evidence_stays_fail_closed_409(
    db_session: Session,
    desk_client: TestClient,
    case: str,
) -> None:
    _acc, _conn, conv = _seed_fanpage_thread(db_session)
    extra: dict[str, Any] = {}
    disp_status = "uncertain"
    disp_mid: str | None = "meta_out_m_expected_100"
    msg_text = "Dạ máy sẵn kho ạ"

    if case == "text_and_name_only_echo":
        disp_mid = None
    elif case == "contradictory_dispatch_failed":
        disp_status = "failed"
    elif case == "partial_multipart_send":
        msg_text = "Gửi ảnh máy ạ\n[Ảnh đính kèm: Ảnh](/api/media/files/ast_01)"
        extra = {"sent_meta_message_ids": ["m_expected_100"], "partial_sent_count": 1}

    task, disp, _m = _seed_uncertain_task(
        db_session,
        conv,
        text=msg_text,
        dispatch_status=disp_status,
        dispatch_ext_mid=disp_mid,
        extra_payload=extra,
    )
    meta_tok = meta_graph.build_meta_task_metadata(task.id, disp.dispatch_id)

    if case == "customer_message_alone":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=False,
            echo_metadata=meta_tok,
        )
    elif case == "text_and_name_only_echo":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_unrelated_echo_222",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=None,
        )
    elif case == "wrong_mid":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_wrong_999",
            source="meta_webhook_echo",
            is_outbound_echo=True,
        )
    elif case == "wrong_page":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=OTHER_PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
        )
    elif case == "wrong_thread":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
            echo_thread_id=f"meta_msg:{PAGE_ID}:{OTHER_PSID}",
        )
    elif case == "stale_echo_timestamp":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
            echo_timestamp_utc=utcnow() - timedelta(hours=2),
        )
    elif case == "contradictory_dispatch_failed":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
        )
    elif case == "contradictory_dispatch_mid":
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_different_777",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
        )
    else:  # partial_multipart_send
        rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
            db_session,
            conv=conv,
            page_id=PAGE_ID,
            provider_msg_id="m_expected_100",
            source="meta_webhook_echo",
            is_outbound_echo=True,
            echo_metadata=meta_tok,
        )

    assert rec["resolved"] is False
    db_session.expire_all()
    assert db_session.get(Task, task.id).status == TaskStatus.UNCERTAIN.value

    r_blocked = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Thử gửi tin mới", "sender_name": "Sale", "client_request_id": f"req_blk_{case[:18]}"},
    )
    assert r_blocked.status_code == 409
    assert task.id in r_blocked.json()["detail"]
    db_session.expire_all()
    assert db_session.get(Task, task.id).status == TaskStatus.UNCERTAIN.value


def test_cross_account_and_multiple_uncertain_tasks_remain_blocked(
    db_session: Session,
    desk_client: TestClient,
) -> None:
    _acc1, _conn1, conv1 = _seed_fanpage_thread(db_session, account_id="acc_meta_a", page_id=PAGE_ID, psid=PSID)
    t1, d1, _m1 = _seed_uncertain_task(db_session, conv1, dispatch_ext_mid="meta_out_m_multi_1")
    t2, _d2, _m2 = _seed_uncertain_task(db_session, conv1, dispatch_ext_mid=None, error_message="CRASH_NO_MID")

    # Resolving t1 by exact echo MUST leave t2 UNCERTAIN and keep new sends blocked with t2's ID
    rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
        db_session,
        conv=conv1,
        page_id=PAGE_ID,
        provider_msg_id="m_multi_1",
        source="meta_webhook_echo",
        is_outbound_echo=True,
        echo_metadata=meta_graph.build_meta_task_metadata(t1.id, d1.dispatch_id),
    )
    assert rec["resolved"] is True
    assert rec["task_id"] == t1.id
    db_session.commit()

    assert db_session.get(Task, t1.id).status == TaskStatus.SUCCEEDED.value
    assert db_session.get(Task, t2.id).status == TaskStatus.UNCERTAIN.value

    r_blocked = desk_client.post(
        f"/api/desk/v1/threads/{conv1.id}/send",
        headers=_auth_headers(),
        json={"text": "Tin mới", "sender_name": "Sale", "client_request_id": "req_multi_next"},
    )
    assert r_blocked.status_code == 409
    assert t2.id in r_blocked.json()["detail"]
    db_session.expire_all()
    assert db_session.get(Task, t2.id).status == TaskStatus.UNCERTAIN.value


def test_after_resolution_all_safety_guards_remain_enforced(
    db_session: Session,
    desk_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acc, _conn, conv = _seed_fanpage_thread(db_session, handoff_state=HandoffState.HUMAN_ACTIVE.value)
    t_old, d_old, _m_old = _seed_uncertain_task(db_session, conv, dispatch_ext_mid="meta_out_m_guard_1")

    rec = meta_graph.reconcile_fanpage_uncertain_task_from_echo(
        db_session,
        conv=conv,
        page_id=PAGE_ID,
        provider_msg_id="m_guard_1",
        source="meta_webhook_echo",
        is_outbound_echo=True,
        echo_metadata=meta_graph.build_meta_task_metadata(t_old.id, d_old.dispatch_id),
    )
    assert rec["resolved"] is True
    db_session.commit()

    # 1. STOP_ALL blocks send (423)
    set_stop_all(db_session, True, actor="test")
    r_stop = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Test stop_all", "sender_name": "Sale", "client_request_id": "req_g_stop"},
    )
    assert r_stop.status_code == 423
    set_stop_all(db_session, False, actor="test")

    # 2. Account stop_flag blocks send (403)
    acc.stop_flag = True
    db_session.commit()
    r_acc = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Test acc stop", "sender_name": "Sale", "client_request_id": "req_g_acc"},
    )
    assert r_acc.status_code == 403
    acc.stop_flag = False
    db_session.commit()

    # 3. HUMAN_ACTIVE blocks approve_draft (409)
    r_draft = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={
            "text": "AI draft",
            "sender_name": "Sale",
            "approve_draft": True,
            "expected_handoff_version": conv.handoff_version,
            "expected_context_version": conv.context_version,
            "client_request_id": "req_g_draft",
        },
    )
    assert r_draft.status_code == 409

    # 4. Valid HUMAN send queues cleanly; idempotency replay returns same task; mismatched digest returns 409
    r_ok = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Tin hợp lệ sau đối soát", "sender_name": "Sale", "client_request_id": "req_g_idem"},
    )
    assert r_ok.status_code == 200
    new_tid = r_ok.json()["created_task_id"]

    r_replay = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Tin hợp lệ sau đối soát", "sender_name": "Sale", "client_request_id": "req_g_idem"},
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["action"] == "IDEMPOTENT_REPLAY"
    assert r_replay.json()["created_task_id"] == new_tid

    r_conflict = desk_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=_auth_headers(),
        json={"text": "Nội dung khác trùng key", "sender_name": "Sale", "client_request_id": "req_g_idem"},
    )
    assert r_conflict.status_code == 409

    # 5. AccountLock fencing blocks competing worker (0 provider calls)
    provider_calls: list[str] = []

    def _meta_24h_handler(req: httpx.Request) -> httpx.Response:
        provider_calls.append(req.method)
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": 10,
                    "error_subcode": 2018278,
                    "message": "This message is sent outside of allowed window.",
                }
            },
        )

    _mock_meta_transport(monkeypatch, _meta_24h_handler)
    lock = acquire_account_lock(db_session, account_id=acc.id, worker_id="other_worker_lock", ttl_seconds=60)
    assert lock is not None
    orch = AccountWorkerOrchestrator()
    busy = orch.run_account_tick(db_session, account_id=acc.id, worker_id="my_worker", only_task_id=new_tid)
    assert busy["action"] == "SKIPPED_LOCK_BUSY"
    assert provider_calls == []

    # 6. Once lock held by same worker, human Sale send tries RESPONSE then HUMAN_AGENT (2 pre-delivery POSTs), then FAILED cleanly
    tick_24h = orch.run_account_tick(
        db_session, account_id=acc.id, worker_id="other_worker_lock", only_task_id=new_tid
    )
    assert tick_24h["ok"] is False
    assert provider_calls == ["POST", "POST"]
    db_session.expire_all()
    t_new = db_session.get(Task, new_tid)
    assert t_new is not None and t_new.status == TaskStatus.FAILED.value
    assert "24 giờ" in str(t_new.error_message or "")


def test_pancake_sync_reports_reconciled_uncertain_count(db_session: Session) -> None:
    _acc_p, conn_p, conv_p = _seed_fanpage_thread(
        db_session,
        account_id="acc_pancake_poll_rec",
        page_id="77009988",
        psid="pk_poll_conv_1",
        connector_type="pancake_chat",
    )
    t_pk, _d_pk, _m_pk = _seed_uncertain_task(
        db_session,
        conv_p,
        dispatch_status="uncertain",
        dispatch_ext_mid="pk_out_pk_poll_msg_1",
    )
    now_iso = utcnow().isoformat()

    def _pk_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/public_api/v2/pages/77009988/conversations"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "conversations": [
                        {
                            "id": "pk_poll_conv_1",
                            "customer_id": "cust_pk_poll_1",
                            "customers": [{"id": "cust_pk_poll_1", "name": "Anh Minh"}],
                            "type": "INBOX",
                            "updated_at": now_iso,
                        }
                    ],
                },
            )
        if path.endswith("/public_api/v1/pages/77009988/conversations/pk_poll_conv_1/messages"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "messages": [
                        {
                            "id": "pk_poll_msg_1",
                            "message": "Dạ ThinkPad T14 sẵn kho ạ",
                            "from": {"id": "77009988", "name": "Sale", "admin_id": "adm_1"},
                            "inserted_at": now_iso,
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"success": False})

    with httpx.Client(transport=httpx.MockTransport(_pk_handler)) as cli:
        res1 = pancake_chat.sync_pancake_to_inbox_and_kb(
            db_session, connection_id=conn_p.id, also_ingest_kb=False, also_learn_brain=False, client=cli,
        )
        res2 = pancake_chat.sync_pancake_to_inbox_and_kb(
            db_session, connection_id=conn_p.id, also_ingest_kb=False, also_learn_brain=False, client=cli,
        )
    assert res1["ok"] is True and res1["reconciled_uncertain"] == 1
    assert res2["ok"] is True and res2["reconciled_uncertain"] == 0
    db_session.expire_all()
    assert db_session.get(Task, t_pk.id).status == TaskStatus.SUCCEEDED.value


def test_human_agent_unapproved_error_preserves_24h_window_message(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acc, _conn, _conv = _seed_fanpage_thread(db_session, account_id="acc_meta_ha_err")
    sent_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sent_payloads.append(body)
        if body.get("messaging_type") == "RESPONSE":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 10,
                        "error_subcode": 2018278,
                        "message": "Tin nhắn này được gửi ngoài khoảng thời gian cho phép.",
                    }
                },
            )
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": 100,
                    "message": '(#100) Không thể gắn thẻ tin nhắn là "HUMAN_AGENT" khi chưa được phê duyệt trước.',
                }
            },
        )

    _mock_meta_transport(monkeypatch, _handler)
    res = meta_graph.fb_page_send_messenger_reply(
        db_session,
        recipient_psid=PSID,
        message="alo ạ",
        page_ref=PAGE_ID,
        account_id=acc.id,
        use_human_agent_tag=True,
    )
    assert res["ok"] is False
    assert not res.get("uncertain")
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["messaging_type"] == "RESPONSE"
    assert sent_payloads[1]["messaging_type"] == "MESSAGE_TAG"
    assert sent_payloads[1]["tag"] == "HUMAN_AGENT"
    assert "24 giờ" in res["error"]
    assert "Tham số hoặc loại token không khớp" not in res["error"]
    assert meta_graph._is_meta_pre_delivery_url_fetch_error(
        {"error": {"code": 100, "message": '(#100) Không thể gắn thẻ tin nhắn là "HUMAN_AGENT" khi chưa được phê duyệt trước.'}}
    ) is False
