"""Focused offline regression tests for Bridge Desk contract, P0 duplicate-send gate,
read-only bootstrap, auto-bind restrictions, mark_read guards, bounded list queries,
error redaction, and SSE propagation.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_inbox_r1_status import (
    _csrf,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.api import routes_desk, routes_ops
from app.api.state import catalog_adapter
from app.autosale.inbox_pro import (
    clear_conversation_ai_draft,
    ensure_inbox_pro_defaults,
    mark_conversation_unread,
    save_conversation_ai_draft,
)
from app.catalog.adapter import CatalogItem, CatalogSnapshot, CatalogStatus
from app.config import settings
from app.connectors import ctdozlite, meta_graph
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    ConversationInternalNote,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    Message,
    MessageContent,
    MessengerMode,
    OutboundDispatch,
    QuickReplyShortcut,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.realtime_bus import get_latest_inbox_seq, publish_inbox_event


def _seed_meta(
    db: Session,
    *,
    acc_id: str = "acc_bc_meta",
    conn_id: str = "conn_bc_meta",
    page_id: str = "pg_bc_1",
    conv_id: str = "conv_bc_meta",
    ext_tid: str | None = None,
    perm_level: str = "full",
) -> tuple[Account, ExternalConnection, Conversation]:
    acc = Account(
        id=acc_id,
        name="Meta Contract",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=False,
    )
    db.add(acc)
    db.flush()
    conn = ExternalConnection(
        id=conn_id,
        connector_type="meta_page",
        label="Page Contract",
        external_id=page_id,
        account_id=acc.id,
        perm_level=perm_level,
        enabled=True,
        status="CONNECTED",
        created_at=utcnow() - timedelta(days=1),
        updated_at=utcnow() - timedelta(days=1),
    )
    conv = Conversation(
        id=conv_id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id=ext_tid or f"meta_msg:{page_id}:psid_bc_1",
        customer_name="Khach Contract",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db.add_all([conn, conv])
    db.commit()
    return acc, conn, conv


def _seed_zalo_v2(
    db: Session,
    *,
    uin: str = "771122",
    perm_level: str = "full",
    status: str = "CONNECTED",
    enabled: bool = True,
    acc_status: str = AccountStatus.ACTIVE.value,
    stop_flag: bool = False,
    api_port: int = 17890,
) -> tuple[Account, ExternalConnection, Conversation, Message]:
    acc = Account(
        id=f"acc_zalo_{uin}",
        name=f"Zalo {uin}",
        channel_type=ChannelType.ZALO.value,
        status=acc_status,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=stop_flag,
    )
    db.add(acc)
    db.flush()
    conn = ExternalConnection(
        id=f"conn_ctdo_{uin}",
        connector_type="zalo_ctdozlite",
        label=f"Zalo {uin}",
        account_id=acc.id,
        external_id=uin,
        perm_level=perm_level,
        enabled=enabled,
        status=status,
        meta_json=json.dumps({"api_port": api_port, "api_version": "0.2.0-beta", "supports_v2_api": True}),
        created_at=utcnow() - timedelta(days=1),
        updated_at=utcnow() - timedelta(days=1),
    )
    conv = Conversation(
        id=f"conv_zalo_{uin}",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id=f"zalo:{conn.id}:445566",
        customer_name="Khach Zalo",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    ctx = ConversationContext(
        conversation_id=conv.id,
        peer_kind="PERSON",
        thread_type="user",
        native_thread_id="445566",
        display_name="Khach Zalo",
        provider="ctdozlite",
    )
    msg = Message(
        id=f"msg_zalo_{uin}",
        conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_msg_id="99001122",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Chao shop",
        created_at=utcnow(),
    )
    db.add_all([conn, conv, ctx, msg])
    db.commit()
    return acc, conn, conv, msg


def test_bootstrap_is_strictly_read_only_and_preserves_readonly_permissions(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_stop_all(db_session, False, actor="test")
    _acc_z, conn_z, conv_z, msg_z = _seed_zalo_v2(db_session, uin="771100", perm_level="readonly")
    _acc_m, conn_m, _conv_m = _seed_meta(db_session, acc_id="acc_ro_m", conn_id="conn_ro_m", page_id="pg_ro_m", conv_id="conv_ro_m", perm_level="readonly")
    acc_p = Account(id="acc_ro_p", name="Pancake RO", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value)
    db_session.add(acc_p)
    db_session.flush()
    old_ts = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    conn_z.updated_at = old_ts
    conn_m.updated_at = old_ts
    conn_p = ExternalConnection(
        id="conn_ro_p",
        connector_type="pancake_chat",
        label="Pancake RO",
        account_id=acc_p.id,
        external_id="pg_ro_p",
        perm_level="readonly",
        enabled=True,
        status="CONNECTED",
        created_at=old_ts,
        updated_at=old_ts,
    )
    db_session.add(conn_p)
    db_session.commit()
    assert db_session.query(QuickReplyShortcut).count() == 0

    write_stmts: list[str] = []
    bind = db_session.get_bind()

    def _capture(_conn, _cursor, statement, _params, _ctx, _executemany):
        lead = statement.lstrip().split(" ", 1)[0].upper()
        if lead in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            write_stmts.append(statement)

    event.listen(bind, "before_cursor_execute", _capture)
    try:
        res = api_client.get("/api/desk/v1/bootstrap", headers=admin_headers)
    finally:
        event.remove(bind, "before_cursor_execute", _capture)

    assert res.status_code == 200
    assert write_stmts == [], f"GET /bootstrap must not write to DB, saw: {write_stmts}"
    body = res.json()
    assert len(body["quick_replies"]) >= 4
    assert db_session.query(QuickReplyShortcut).count() == 0

    by_id = {c["id"]: c for c in body["connections"]}
    for cid in (conn_z.id, conn_m.id, conn_p.id):
        assert by_id[cid]["perm_level"] == "readonly"
        row = db_session.get(ExternalConnection, cid)
        assert row is not None and row.perm_level == "readonly"
        assert row.updated_at.replace(tzinfo=UTC) == old_ts

    # Startup helper seeds quick replies without changing readonly permissions.
    ensure_inbox_pro_defaults(db_session)
    assert db_session.query(QuickReplyShortcut).count() >= 4
    for cid in (conn_z.id, conn_m.id, conn_p.id):
        assert db_session.get(ExternalConnection, cid).perm_level == "readonly"

    # Readonly blocks provider mark_read even on the latest inbound provider message.
    mark_calls: list[str] = []
    monkeypatch.setattr(ctdozlite, "mark_read", lambda *a, **kw: mark_calls.append("called") or {"ok": True})
    mark_conversation_unread(db_session, conv_z.id, commit=True)
    det = api_client.get(f"/api/desk/v1/threads/{conv_z.id}/messages", headers=admin_headers).json()["conversation"]
    r_read = api_client.post(
        f"/api/desk/v1/threads/{conv_z.id}/read",
        headers=admin_headers,
        json={
            "expected_context_version": det["context_version"],
            "expected_unread_version": det["unread_version"],
            "last_seen_message_id": msg_z.id,
        },
    )
    assert r_read.status_code == 200
    assert r_read.json()["provider_read_synced"] is False
    assert mark_calls == []

    # Legacy Sale manual send policy stays intact on readonly connections.
    r_send = api_client.post(
        f"/api/desk/v1/threads/{conv_z.id}/send",
        headers=admin_headers,
        json={"text": "Chao anh", "client_request_id": "ro_sale_ok_1"},
    )
    assert r_send.status_code == 200


def test_threads_list_bounded_query_count_and_unresolved_parity(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc = Account(id="acc_qcount", name="Meta QC", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value)
    db_session.add(acc)
    db_session.flush()
    db_session.add(ExternalConnection(
        id="conn_qcount", connector_type="meta_page", external_id="pg_qc", account_id=acc.id,
        perm_level="full", enabled=True, status="CONNECTED",
    ))
    base = utcnow() - timedelta(hours=1)

    def _add_thread(idx: int) -> Conversation:
        c = Conversation(
            id=f"conv_qc_{idx:03d}",
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_thread_id=f"meta_msg:pg_qc:peer_{idx:03d}",
            customer_name=f"Khach {idx}",
            created_at=base + timedelta(seconds=idx),
        )
        db_session.add(c)
        db_session.flush()
        status = TaskStatus.UNCERTAIN.value if idx % 2 == 0 else TaskStatus.SENDING.value
        t = Task(
            id=f"tsk_qc_{idx:03d}",
            account_id=acc.id,
            conversation_id=c.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=status,
            lease_generation=idx + 1,
            idempotency_key=f"ik_qc_{idx:03d}",
            error_message="access_token=SUPER_SECRET_TOK timeout" if idx == 0 else "waiting",
            payload_json="{}",
            created_at=base + timedelta(seconds=idx),
        )
        ai_pending = Task(
            id=f"tsk_qc_ai_{idx:03d}",
            account_id=acc.id,
            conversation_id=c.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.PENDING.value,
            idempotency_key=f"ik_qc_ai_{idx:03d}",
            payload_json="{}",
            created_at=base + timedelta(seconds=idx),
        )
        db_session.add_all([t, ai_pending])
        db_session.flush()
        db_session.add(OutboundDispatch(
            dispatch_id=f"dsp_qc_{idx:03d}",
            task_id=t.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            source_id=f"br:dsp_qc_{idx:03d}",
            delivery_status="uncertain" if idx % 2 == 0 else "sending",
        ))
        return c

    for i in range(3):
        _add_thread(i)
    db_session.commit()

    def _count_queries() -> tuple[int, dict[str, Any]]:
        count = 0
        bind = db_session.get_bind()

        def _inc(*_a):
            nonlocal count
            count += 1

        event.listen(bind, "before_cursor_execute", _inc)
        try:
            resp = api_client.get("/api/desk/v1/threads?limit=60", headers=admin_headers)
        finally:
            event.remove(bind, "before_cursor_execute", _inc)
        assert resp.status_code == 200
        return count, resp.json()

    # Warm any metadata cache first.
    _count_queries()
    q_small, _ = _count_queries()

    for i in range(3, 30):
        _add_thread(i)
    db_session.commit()

    q_large, body_large = _count_queries()
    assert q_large == q_small, f"Expected O(1) list queries, got {q_small} (3 threads) vs {q_large} (30 threads)"
    row0 = next(r for r in body_large["threads"] if r["id"] == "conv_qc_000")
    msg0 = api_client.get("/api/desk/v1/threads/conv_qc_000/messages", headers=admin_headers).json()["conversation"]
    for key in ("has_unresolved_send", "previous_send_uncertain", "unresolved_send_count", "unresolved_send_task"):
        assert row0[key] == msg0[key]
    assert row0["unresolved_send_task"]["lease_generation"] == 1
    assert "SUPER_SECRET_TOK" not in row0["unresolved_send_task"]["error_message"]
    assert row0["capabilities"] == msg0["capabilities"]
    assert row0["capabilities"]["send_text"] is False
    assert row0["send_block_reason"] == msg0["send_block_reason"]
    assert "tsk_qc_000" in row0["send_block_reason"]
    assert "SUPER_SECRET_TOK" not in row0["send_block_reason"]


def test_p0_duplicate_transport_gate_and_concurrent_reconcile(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    set_stop_all(db_session, False, actor="test")
    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_p0_g", conn_id="conn_p0_g", page_id="pg_p0_g", conv_id="conv_p0_g"
    )
    conv_cmt = Conversation(
        id="conv_p0_cmt",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="meta_cmt:pg_p0_g:post_1_cmt_1",
        customer_name="Khach CMT",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=utcnow(),
    )
    db_session.add(conv_cmt)
    db_session.flush()
    cmt1 = Message(
        id="cmt_p0_1", conversation_id=conv_cmt.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, external_msg_id="ext_cmt_p0_1", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Bao gia", created_at=utcnow() - timedelta(seconds=10),
    )
    cmt2 = Message(
        id="cmt_p0_2", conversation_id=conv_cmt.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, external_msg_id="ext_cmt_p0_2", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Check ib", created_at=utcnow(),
    )
    db_session.add_all([cmt1, cmt2])
    db_session.commit()

    in_stock = CatalogItem(
        sku="P0-LAP-1", model_name="ThinkPad P0", specs_summary="i5 / 16GB / 512GB",
        status=CatalogStatus.CON_HANG.value, price_vnd=15000000,
    )
    snap = CatalogSnapshot(
        items_by_sku={"P0-LAP-1": in_stock}, warnings=[], fetched_at=utcnow(),
        snapshot_version="v1", policy_version="p1",
    )
    monkeypatch.setattr(catalog_adapter, "get_snapshot", lambda now=None, force_refresh=False: snap)
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "cards"))
    monkeypatch.setattr("app.autosale.inbox_pro.MEDIA_LIBRARY_DIR", tmp_path / "media")

    csrf = _csrf(api_client, admin_headers)

    # 1. Valid queued PENDING and LEASED tasks do NOT block new sends.
    t_pending = Task(
        id="tsk_p0_pend", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.PENDING.value,
        idempotency_key="ik_p0_pend", payload_json='{"text":"q1"}',
    )
    t_leased = Task(
        id="tsk_p0_lease", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.LEASED.value,
        idempotency_key="ik_p0_lease", payload_json='{"text":"q2"}',
    )
    db_session.add_all([t_pending, t_leased])
    db_session.commit()

    r_ok_q = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Tin khi co PENDING/LEASED", "client_request_id": "req_p0_ok_q"},
    )
    assert r_ok_q.status_code == 200
    assert r_ok_q.json()["delivery_status"] == "queued"

    # 2. Block SENDING, UNCERTAIN, QUARANTINED_RESTORE across send, spec-card (0 MediaAsset), private-reply, and web human-reply.
    for idx, blocked_status in enumerate(("SENDING", "UNCERTAIN", "QUARANTINED_RESTORE")):
        tid = f"tsk_p0_blk_{idx}"
        blk_task = Task(
            id=tid, account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value, status=blocked_status,
            idempotency_key=f"ik_p0_blk_{idx}", payload_json='{"text":"old"}',
            error_message="access_token=HIDE_ME timeout",
        )
        db_session.add(blk_task)
        db_session.commit()
        media_before = db_session.query(MediaAsset).count()

        r_send = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/send",
            headers=admin_headers,
            json={"text": "Tin moi bi chan", "client_request_id": f"req_p0_blk_s_{idx}"},
        )
        assert r_send.status_code == 409 and tid in r_send.json()["detail"]
        assert "HIDE_ME" not in r_send.json()["detail"]

        r_spec = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/send-spec-card",
            headers=admin_headers,
            json={"sku": "P0-LAP-1", "client_request_id": f"req_p0_blk_c_{idx}"},
        )
        assert r_spec.status_code == 409 and tid in r_spec.json()["detail"]
        assert db_session.query(MediaAsset).count() == media_before

        r_web = api_client.post(
            f"/api/chat/{conv.id}/human-reply",
            data={"csrf_token": csrf, "reply_text": "Web human reply blocked"},
            headers={**admin_headers, "Accept": "application/json"},
        )
        assert r_web.status_code == 409 and tid in r_web.json()["detail"]

        db_session.delete(blk_task)
        db_session.commit()

    # Private-reply blocked by unresolved task on different comment of same thread.
    t_cmt_unc = Task(
        id="tsk_p0_cmt_unc", account_id=acc.id, conversation_id=conv_cmt.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.UNCERTAIN.value,
        idempotency_key=f"meta_private:{acc.id}:{cmt1.external_msg_id}",
        payload_json='{"text":"cmt1"}',
    )
    db_session.add(t_cmt_unc)
    db_session.commit()
    r_priv_blk = api_client.post(
        f"/api/desk/v1/threads/{conv_cmt.id}/private-reply",
        headers=admin_headers,
        json={"comment_id": cmt2.id, "text": "Reply comment 2", "client_request_id": "req_priv_blk_2"},
    )
    assert r_priv_blk.status_code == 409 and "tsk_p0_cmt_unc" in r_priv_blk.json()["detail"]
    db_session.delete(t_cmt_unc)
    db_session.commit()

    # 3. Idempotent replay still returns existing UNCERTAIN/SENDING task without resend.
    t_replay_id = r_ok_q.json()["created_task_id"]
    t_replay = db_session.get(Task, t_replay_id)
    t_replay.status = TaskStatus.UNCERTAIN.value
    t_replay.error_message = "Bearer SECRET_BEARER lost response"
    db_session.commit()
    r_rep = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Tin khi co PENDING/LEASED", "client_request_id": "req_p0_ok_q"},
    )
    assert r_rep.status_code == 200 and r_rep.json()["action"] == "IDEMPOTENT_REPLAY"
    assert r_rep.json()["delivery_status"] == "uncertain"
    assert "SECRET_BEARER" not in (r_rep.json()["dispatch_detail"] or "")

    # 4. Simulated concurrent SENDING task inserted during reconcile commit -> still returns 409 on recheck.
    t_replay.status = TaskStatus.FAILED.value
    db_session.commit()

    def _race_reconcile(db: Session, target_conv: Conversation) -> list[str]:
        racer = Task(
            id=f"tsk_racer_{target_conv.id}",
            account_id=target_conv.account_id,
            conversation_id=target_conv.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=TaskStatus.SENDING.value,
            idempotency_key=f"ik_racer_{target_conv.id}",
            payload_json="{}",
        )
        db.add(racer)
        return ["fake_resolved"]

    monkeypatch.setattr(routes_desk, "reconcile_fanpage_uncertain_tasks_with_recorded_receipts", _race_reconcile)
    monkeypatch.setattr(meta_graph, "reconcile_fanpage_uncertain_tasks_with_recorded_receipts", _race_reconcile)
    r_race_send = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Race send", "client_request_id": "req_race_send"},
    )
    assert r_race_send.status_code == 409 and f"tsk_racer_{conv.id}" in r_race_send.json()["detail"]


def test_auto_bind_hardening_restrictions_and_wrong_account_uin(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    set_stop_all(db_session, False, actor="test")
    # 1. Disabled zalo_ctdozlite -> 409, stays disabled, PAUSED account stays PAUSED
    acc1, conn1, _c1, _m1 = _seed_zalo_v2(
        db_session, uin="881101", enabled=False, acc_status=AccountStatus.PAUSED.value
    )
    r_dis = api_client.post(
        "/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881101", "display_name": "Try Enable"}
    )
    assert r_dis.status_code == 409
    db_session.expire_all()
    assert db_session.get(ExternalConnection, conn1.id).enabled is False
    assert db_session.get(Account, acc1.id).status == AccountStatus.PAUSED.value

    # 2. Disabled zalo_personal -> 409, stays disabled
    conn1.connector_type = "zalo_personal"
    db_session.commit()
    assert api_client.post("/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881101"}).status_code == 409
    db_session.expire_all()
    assert db_session.get(ExternalConnection, conn1.id).enabled is False

    # 3. Enabled readonly/safe stays readonly/safe; PAUSED account is NOT auto-resumed
    for perm, uin_p, port_p in (("readonly", "881102", 17890), ("safe", "881103", 17891)):
        acc_p, conn_p, _cp, _mp = _seed_zalo_v2(
            db_session, uin=uin_p, perm_level=perm,
            acc_status=AccountStatus.PAUSED.value, api_port=port_p,
        )
        r_ref = api_client.post(
            "/api/desk/v1/zalo/auto-bind",
            headers=admin_headers,
            json={"uin": conn_p.external_id, "api_port": port_p},
        )
        assert r_ref.status_code == 200
        assert r_ref.json()["perm_level"] == perm
        db_session.expire_all()
        assert db_session.get(ExternalConnection, conn_p.id).perm_level == perm
        assert db_session.get(Account, acc_p.id).status == AccountStatus.PAUSED.value

    # 3b. Explicit same-port conflict: second enabled local UIN cannot steal occupied port 17890 -> 409
    r_port_conflict = api_client.post(
        "/api/desk/v1/zalo/auto-bind",
        headers=admin_headers,
        json={"uin": "881103", "api_port": 17890},
    )
    assert r_port_conflict.status_code == 409

    # 4. Duplicate UIN -> 409
    _acc_d, conn_d, _cd, _md = _seed_zalo_v2(db_session, uin="881104", api_port=17892)
    db_session.add(ExternalConnection(
        id="conn_ctdo_881104_dup", connector_type="zalo_ctdozlite", label="Dup",
        account_id=conn_d.account_id, external_id="881104", perm_level="full", enabled=True, status="CONNECTED",
    ))
    db_session.commit()
    assert api_client.post(
        "/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881104", "api_port": 17892}
    ).status_code == 409

    # 5. Wrong row.account_id != acc_zalo_{uin} -> 409
    wrong_acc = Account(id="acc_zalo_other", name="Other", channel_type=ChannelType.ZALO.value)
    db_session.add(wrong_acc)
    db_session.flush()
    db_session.add(ExternalConnection(
        id="conn_ctdo_881105", connector_type="zalo_ctdozlite", label="Wrong Acc",
        account_id=wrong_acc.id, external_id="881105", perm_level="full", enabled=True, status="CONNECTED",
    ))
    db_session.commit()
    assert api_client.post(
        "/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881105", "api_port": 17893}
    ).status_code == 409

    # 6. Wrong Account.channel_type -> 409
    db_session.add(Account(id="acc_zalo_881106", name="Meta Wrong", channel_type=ChannelType.FANPAGE.value))
    db_session.commit()
    assert api_client.post(
        "/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881106", "api_port": 17894}
    ).status_code == 409

    # 7. Occupied conn_ctdo_{uin} belonging to another UIN -> 409
    db_session.add(ExternalConnection(
        id="conn_ctdo_881107", connector_type="zalo_ctdozlite", label="Occupied",
        account_id=wrong_acc.id, external_id="999999", perm_level="full", enabled=True, status="CONNECTED",
    ))
    db_session.commit()
    assert api_client.post(
        "/api/desk/v1/zalo/auto-bind", headers=admin_headers, json={"uin": "881107", "api_port": 17895}
    ).status_code == 409


def test_mark_read_unread_version_and_provider_safeguards(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_stop_all(db_session, False, actor="test")
    acc, conn, conv, msg = _seed_zalo_v2(db_session, uin="772201")
    mark_calls: list[str] = []
    monkeypatch.setattr(ctdozlite, "mark_read", lambda *a, **kw: mark_calls.append("called") or {"ok": True})

    def _do_read() -> dict[str, Any]:
        mark_conversation_unread(db_session, conv.id, commit=True)
        det = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
        res = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/read",
            headers=admin_headers,
            json={
                "expected_context_version": det["context_version"],
                "expected_unread_version": det["unread_version"],
                "last_seen_message_id": msg.id,
            },
        )
        assert res.status_code == 200
        return res.json()

    # Happy path returns fresh unread_version matching DB row.
    ok_body = _do_read()
    assert ok_body["provider_read_synced"] is True
    assert mark_calls == ["called"]
    ist = db_session.get(ConversationInboxState, conv.id, populate_existing=True)
    assert ok_body["unread_version"] == ist.updated_at.replace(tzinfo=UTC).isoformat()

    # Each safeguard blocks provider mark_read while still marking Bridge DB read.
    cases = [
        ("stop_all", lambda: set_stop_all(db_session, True, actor="test"), lambda: set_stop_all(db_session, False, actor="test")),
        ("acc_stop", lambda: setattr(acc, "stop_flag", True), lambda: setattr(acc, "stop_flag", False)),
        ("acc_paused", lambda: setattr(acc, "status", AccountStatus.PAUSED.value), lambda: setattr(acc, "status", AccountStatus.ACTIVE.value)),
        ("conn_status", lambda: setattr(conn, "status", "ERROR"), lambda: setattr(conn, "status", "CONNECTED")),
        ("conn_ro", lambda: setattr(conn, "perm_level", "readonly"), lambda: setattr(conn, "perm_level", "full")),
        ("wrong_channel", lambda: setattr(conv, "channel_type", ChannelType.FANPAGE.value), lambda: setattr(conv, "channel_type", ChannelType.ZALO.value)),
    ]
    for label, apply_fn, undo_fn in cases:
        mark_calls.clear()
        apply_fn()
        db_session.commit()
        body = _do_read()
        assert body["provider_read_synced"] is False, f"{label} should block provider mark_read"
        assert mark_calls == [], f"{label} must not call ctdozlite.mark_read"
        undo_fn()
        db_session.commit()

    # Wrong linked.account_id also blocks provider mark_read.
    other = Account(id="acc_zalo_wrong_mr", name="Wrong", channel_type=ChannelType.ZALO.value)
    db_session.add(other)
    db_session.flush()
    conn.account_id = other.id
    db_session.commit()
    mark_calls.clear()
    assert _do_read()["provider_read_synced"] is False and mark_calls == []

    # GET /messages?mark_read=true bumps inbox SSE seq.
    mark_conversation_unread(db_session, conv.id, commit=True)
    seq_before = get_latest_inbox_seq()
    r_gm = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages?mark_read=true", headers=admin_headers)
    assert r_gm.status_code == 200
    assert get_latest_inbox_seq() > seq_before


def test_inbound_media_pref_notes_ensure_pagination_and_error_redaction(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc, _conn, conv, _m0 = _seed_zalo_v2(db_session, uin="773301")
    ts = utcnow()
    m_inb = Message(
        id="msg_inb_img", conversation_id=conv.id, channel_type=ChannelType.ZALO.value,
        account_id=acc.id, external_msg_id="991100", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Anh may", created_at=ts,
    )
    db_session.add(m_inb)
    db_session.flush()
    db_session.add(MessageContent(
        message_id=m_inb.id, content_kind="IMAGE",
        media_urls_json=json.dumps(["/api/media/inbound/inb_1234567890abcdef.jpg"]),
        caption_text="Anh may", metadata_json="{}",
    ))
    db_session.add_all([
        ConversationInternalNote(id="pref_ai_secret_1", conversation_id=conv.id, author="Sale", note_text="internal"),
        ConversationInternalNote(id="note_visible_1", conversation_id=conv.id, author="Sale", note_text="visible"),
    ])
    # Malformed JSON payload on replay returns 409 (not 500).
    bad_task = Task(
        id="tsk_bad_json", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.FAILED.value,
        idempotency_key=f"desk:{conv.id}:bad_json_req", payload_json="{not-json",
        error_message="access_token=SECRET_REDACT_1 Bearer SECRET_REDACT_2",
    )
    # 160 newer non-MESSENGER_SEND tasks must not crowd out MESSENGER_SEND delivery_updates.
    m_local = Message(
        id="msg_local_keep", conversation_id=conv.id, channel_type=ChannelType.ZALO.value,
        account_id=acc.id, external_msg_id="m_local_keep", sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        content_text="Tin local", created_at=ts + timedelta(seconds=1),
    )
    t_local = Task(
        id="tsk_local_keep", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.FAILED.value,
        idempotency_key=f"desk:{conv.id}:req_redact",
        payload_json=json.dumps({"local_message_id": m_local.id, "dispatch_id": "dsp_local_keep"}),
        error_message="access_token=SECRET_ERR_TOKEN Bearer SECRET_B_TOKEN",
        created_at=ts - timedelta(minutes=5),
    )
    db_session.add_all([m_local, bad_task, t_local])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="dsp_local_keep", task_id=t_local.id, channel_type=ChannelType.ZALO.value,
        account_id=acc.id, source_id="br:dsp_local_keep", delivery_status="failed",
    ))
    for i in range(160):
        db_session.add(Task(
            id=f"tsk_noise_{i:03d}", account_id=acc.id, conversation_id=conv.id,
            origin=TaskOrigin.AI.value, type=TaskType.GROUP_COMMENT.value,
            status=TaskStatus.SUCCEEDED.value, idempotency_key=f"ik_noise_{i:03d}",
            payload_json=json.dumps({"local_message_id": m_local.id}),
            created_at=ts + timedelta(seconds=i + 1),
        ))
    db_session.commit()

    det = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages",
        headers=admin_headers,
        params={"client_request_id": "req_redact"},
    ).json()
    img_row = next(m for m in det["messages"] if m["id"] == m_inb.id)
    assert img_row["media_urls"] == ["/api/media/inbound/inb_1234567890abcdef.jpg"]
    assert img_row["attachments"][0]["url"] == "/api/media/inbound/inb_1234567890abcdef.jpg"
    assert [n["id"] for n in det["notes"]] == ["note_visible_1"]
    assert det["delivery_updates"][m_local.id]["delivery_status"] == "failed"
    for leaked in ("SECRET_ERR_TOKEN", "SECRET_B_TOKEN"):
        assert leaked not in (det["delivery_updates"][m_local.id]["delivery_error"] or "")
        assert leaked not in det["request_receipt"]["delivery_error"]

    # Malformed payload replay returns 409 rather than 500.
    r_bad = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Retry", "client_request_id": "bad_json_req"},
    )
    assert r_bad.status_code == 409

    # /zalo/ensure-thread filters pref_* notes and exposes pagination metadata.
    base_ms = int(ts.timestamp() * 1000) - 90_000
    r_ens = api_client.post(
        "/api/desk/v1/zalo/ensure-thread",
        headers=admin_headers,
        json={
            "uin": "773301",
            "thread_id": "445566",
            "thread_name": "Khach Zalo",
            "is_group": False,
            "messages": [
                {"msgId": f"ens_{i:03d}", "isSelf": False, "ts": base_ms + i * 1000, "text": f"m{i}"}
                for i in range(65)
            ],
        },
    )
    assert r_ens.status_code == 200
    eb = r_ens.json()
    assert [n["id"] for n in eb["notes"]] == ["note_visible_1"]
    assert eb["has_more"] is True
    assert eb["next_cursor"] and eb["latest_cursor"]
    assert isinstance(eb["delivery_updates"], dict)


def test_private_reply_pre_http_receipt_cross_comment_conflict_and_uncertain_sse(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_stop_all(db_session, False, actor="test")
    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_pr_bc", conn_id="conn_pr_bc", page_id="pg_pr_bc",
        conv_id="conv_pr_bc", ext_tid="meta_cmt:pg_pr_bc:post_9_cmt_9",
    )
    c1 = Message(
        id="cmt_pr_1", conversation_id=conv.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, external_msg_id="ext_pr_1", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Hoi gia", created_at=utcnow(),
    )
    c2 = Message(
        id="cmt_pr_2", conversation_id=conv.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, external_msg_id="ext_pr_2", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Hoi gia 2", created_at=utcnow() + timedelta(seconds=5),
    )
    db_session.add(c1)
    db_session.commit()

    seen_payload_during_http: list[dict[str, Any]] = []

    def _fake_priv_send(db: Session, *, comment_id: str, message: str, page_ref: str, account_id: str):
        t = db.query(Task).filter_by(idempotency_key=f"meta_private:{account_id}:{comment_id}").one()
        seen_payload_during_http.append(json.loads(t.payload_json))
        return {"ok": False, "uncertain": True, "error": "access_token=PRIV_SECRET read timeout"}

    monkeypatch.setattr(meta_graph, "fb_page_private_reply_comment", _fake_priv_send)

    seq_before = get_latest_inbox_seq()
    r1 = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/private-reply",
        headers=admin_headers,
        json={"comment_id": c1.id, "text": "Inbox em nhe", "client_request_id": "priv_req_abc"},
    )
    assert r1.status_code == 200
    assert seen_payload_during_http and seen_payload_during_http[0]["desk_request_id"] == "priv_req_abc"
    body = r1.json()
    assert body["delivery_status"] == "uncertain"
    assert "PRIV_SECRET" not in body["dispatch_detail"]
    assert get_latest_inbox_seq() > seq_before

    det = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages",
        headers=admin_headers,
        params={"client_request_id": "priv_req_abc"},
    ).json()
    assert det["request_receipt"]["client_request_id"] == "priv_req_abc"
    assert det["request_receipt"]["delivery_status"] == "uncertain"

    # Reusing same client_request_id on a different comment of same thread returns 409.
    db_session.add(c2)
    db_session.commit()
    r_reuse = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/private-reply",
        headers=admin_headers,
        json={"comment_id": c2.id, "text": "Comment 2", "client_request_id": "priv_req_abc"},
    )
    assert r_reuse.status_code == 409


@pytest.mark.parametrize("status", ["sent", "failed", "uncertain"])
def test_private_reply_request_id_blocks_plain_send_and_spec_card_without_new_dispatch(
    api_client, admin_headers, db_session, monkeypatch, status,
):
    acc, _, conv = _seed_meta(db_session, ext_tid="meta_cmt:pg_bc_1:post_comment")
    db_session.add(Message(
        id="comment", conversation_id=conv.id, account_id=acc.id, channel_type=conv.channel_type,
        external_msg_id="comment_ext", sender_origin=SenderOrigin.CUSTOMER.value, content_text="Báo giá",
    ))
    db_session.commit()
    url = f"/api/desk/v1/threads/{conv.id}"
    request = {"client_request_id": "private_1"}
    calls = []

    def private_send(_db, **kwargs):
        calls.append(kwargs["comment_id"])
        return {"ok": status == "sent", "uncertain": status == "uncertain", "message_id": "mid_private_1"}

    monkeypatch.setattr(meta_graph, "fb_page_private_reply_comment", private_send)
    result = api_client.post(f"{url}/private-reply", headers=admin_headers,
                             json={**request, "text": "Em inbox nhé", "comment_id": "comment"})
    assert result.status_code == (502 if status == "failed" else 200)
    task = db_session.query(Task).one()
    dispatch = db_session.query(OutboundDispatch).one()

    def receipt():
        return api_client.get(f"{url}/messages", headers=admin_headers, params=request).json()["request_receipt"]

    original = receipt()
    assert original["created_task_id"] == task.id and original["delivery_status"] == status
    monkeypatch.setattr(routes_desk, "handle_chatwoot_message_webhook", lambda *_a, **_kw: pytest.fail("new send"))
    monkeypatch.setattr(catalog_adapter, "get_snapshot", lambda: pytest.fail("card generated for conflicting ID"))
    for action, payload in (("send", {"text": "Public"}), ("send-spec-card", {"sku": "CL-DL-5420-01"})):
        response = api_client.post(f"{url}/{action}", headers=admin_headers, json={**request, **payload})
        assert response.status_code == 409
        assert receipt() == original
    assert db_session.query(Task).one().id == task.id
    assert db_session.query(OutboundDispatch).one().dispatch_id == dispatch.dispatch_id
    assert not db_session.query(MediaAsset).count()
    assert calls == ["comment_ext"]


def test_private_request_claimed_during_reconciliation_keeps_exact_receipt(
    api_client, admin_headers, db_session, monkeypatch,
):
    _, _, conv = _seed_meta(db_session, ext_tid="meta_cmt:pg_bc_1:post_comment")
    url = f"/api/desk/v1/threads/{conv.id}"

    def claim(db, thread):
        db.add(Task(id="prior", account_id=thread.account_id, conversation_id=thread.id,
                    type="MESSENGER_SEND", origin="HUMAN", status="FAILED",
                    idempotency_key=f"meta_private:{thread.account_id}:comment",
                    payload_json='{"desk_request_id":"Same_1","dispatch_id":"prior_dispatch"}'))
        db.flush()
        db.add(OutboundDispatch(dispatch_id="prior_dispatch", task_id="prior", account_id=thread.account_id,
                                channel_type=thread.channel_type, source_id="br:prior", delivery_status="failed"))
        return ["reconciled"]

    with monkeypatch.context() as patch:
        patch.setattr(routes_desk, "reconcile_fanpage_uncertain_tasks_with_recorded_receipts", claim)
        conflict = api_client.post(f"{url}/send", headers=admin_headers,
                                   json={"text": "Public", "client_request_id": "Same_1"})
        assert conflict.status_code == 409
        assert db_session.query(OutboundDispatch).one().task_id == "prior"

    distinct = api_client.post(f"{url}/send", headers=admin_headers,
                               json={"text": "Public", "client_request_id": "same_1"})
    assert distinct.status_code == 200
    for req_id, task_id in (("Same_1", "prior"), ("same_1", distinct.json()["created_task_id"])):
        detail = api_client.get(f"{url}/messages", headers=admin_headers, params={"client_request_id": req_id})
        assert detail.json()["request_receipt"]["created_task_id"] == task_id


@pytest.mark.parametrize(("change", "expected"), [
    ("thread", 409), ("context", 409), ("handoff", 409), ("stop", 423), ("send", 409),
])
def test_spec_card_rechecks_under_lock_after_png_and_r2(
    api_client, admin_headers, db_session, monkeypatch, catalog_fixture, change, expected,
):
    from app.catalog import r2_storage

    _, _, conv = _seed_meta(db_session)
    cid = conv.id
    request_id = "card_with_race"
    trace = []
    original_get = db_session.get
    original_render = routes_desk.generate_spec_card_png

    def track_get(entity, *args, **kwargs):
        if entity is Conversation and kwargs.get("with_for_update"):
            trace.append("lock")
        return original_get(entity, *args, **kwargs)

    def render(*args, **kwargs):
        trace.append("render")
        assert not db_session.in_transaction()
        return original_render(*args, **kwargs)

    def upload(**_kwargs):
        trace.append("upload")
        with Session(db_session.get_bind()) as other:
            live = other.get(Conversation, cid)
            if change == "thread":
                live.external_thread_id = "meta_msg:pg_bc_1:different_customer"
            elif change == "context":
                live.context_version += 1
                mark_conversation_unread(other, cid)
                save_conversation_ai_draft(other, cid, draft_text="Mới", context_version=live.context_version)
            elif change == "handoff":
                live.handoff_state = HandoffState.WAITING_HUMAN.value
                live.handoff_version += 1
            elif change == "stop":
                set_stop_all(other, True, actor="test")
            else:
                payload = routes_desk.DeskSendRequest(text="Tin trước", client_request_id=request_id)
                routes_desk._dispatch_desk_send(other, cid, payload, routes_desk._request_digest(payload))
            other.commit()
        trace.append("committed")

    monkeypatch.setattr(db_session, "get", track_get)
    monkeypatch.setattr(routes_desk, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(routes_desk, "generate_spec_card_png", render)
    monkeypatch.setattr(r2_storage, "is_r2_configured", lambda: True)
    monkeypatch.setattr(r2_storage, "upload_bytes_to_r2", upload)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")  # Enable only the mocked R2 branch.
    response = api_client.post(f"/api/desk/v1/threads/{cid}/send-spec-card", headers=admin_headers,
                               json={"sku": "CL-DL-5420-01", "client_request_id": request_id})
    assert trace[:4] == ["render", "upload", "committed", "lock"]
    assert response.status_code == expected, response.text
    assert db_session.query(Task).count() == db_session.query(OutboundDispatch).count() == int(change == "send")
    if change == "context":
        row = db_session.get(ConversationInboxState, cid)
        assert row.is_unread and row.ai_draft_text == "Mới"
    if change == "handoff":
        assert db_session.get(Conversation, cid).handoff_state == HandoffState.WAITING_HUMAN.value


@pytest.mark.parametrize("initial", ["absent", "manual", "inbound"])
def test_draft_only_changes_preserve_read_watermark(api_client, admin_headers, db_session, initial):
    _, _, conv = _seed_meta(db_session)
    url = f"/api/desk/v1/threads/{conv.id}"
    if initial != "absent":
        mark_conversation_unread(db_session, conv.id, manual=initial == "manual", commit=True)

    def watermark():
        thread = api_client.get(f"{url}/messages", headers=admin_headers).json()["conversation"]
        return dict(expected_context_version=thread["context_version"], expected_unread_version=thread["unread_version"],
                    last_seen_message_id=thread["last_message_id"])

    seen = watermark()
    save_conversation_ai_draft(db_session, conv.id, draft_text="Nháp AI", context_version=conv.context_version, commit=True)
    assert watermark() == seen
    clear_conversation_ai_draft(db_session, conv.id, commit=True)
    assert watermark() == seen
    assert api_client.post(f"{url}/read", headers=admin_headers, json=seen).status_code == 200

    for manual in (True, False):
        seen = watermark()
        mark_conversation_unread(db_session, conv.id, manual=manual, commit=True)
        save_conversation_ai_draft(db_session, conv.id, draft_text="Nháp mới", commit=True)
        assert api_client.post(f"{url}/read", headers=admin_headers, json=seen).status_code == 409
        assert db_session.get(ConversationInboxState, conv.id).is_unread

    seen = watermark()
    db_session.add(Message(
        id="new", conversation_id=conv.id, account_id=conv.account_id, channel_type=conv.channel_type,
        external_msg_id="new_ext", sender_origin=SenderOrigin.CUSTOMER.value, content_text="Còn máy không?",
    ))
    db_session.commit()
    assert api_client.post(f"{url}/read", headers=admin_headers, json=seen).status_code == 409
    assert db_session.get(ConversationInboxState, conv.id).is_unread


def test_resolve_uncertain_safety_and_expected_generation(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_ru_bc", conn_id="conn_ru_bc", page_id="pg_ru_bc", conv_id="conv_ru_bc"
    )
    other_acc = Account(id="acc_ru_other", name="Other", channel_type=ChannelType.FANPAGE.value)
    db_session.add(other_acc)
    db_session.flush()
    t_cross = Task(
        id="tsk_ru_cross", account_id=other_acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.UNCERTAIN.value, idempotency_key="ik_ru_cross",
    )
    t_non_msg = Task(
        id="tsk_ru_nonmsg", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.AI.value,
        type=TaskType.GROUP_COMMENT.value, status=TaskStatus.UNCERTAIN.value, idempotency_key="ik_ru_nonmsg",
    )
    t_pend = Task(
        id="tsk_ru_pend", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.PENDING.value, idempotency_key="ik_ru_pend",
    )
    t_rcpt = Task(
        id="tsk_ru_rcpt", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.UNCERTAIN.value, lease_generation=3,
        idempotency_key="ik_ru_rcpt",
    )
    db_session.add_all([t_cross, t_non_msg, t_pend, t_rcpt])
    db_session.flush()
    db_session.add(OutboundDispatch(
        dispatch_id="dsp_ru_rcpt", task_id=t_rcpt.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, source_id="br:dsp_ru_rcpt", external_msg_id="mid_saved_1", delivery_status="uncertain",
    ))
    db_session.commit()

    url = f"/api/desk/v1/threads/{conv.id}/resolve-uncertain"
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_cross.id, "expected_status": "UNCERTAIN", "resolution": "CANCELLED_STALE"}).status_code == 404
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_non_msg.id, "expected_status": "UNCERTAIN", "resolution": "CANCELLED_STALE"}).status_code == 404
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_pend.id, "expected_status": "PENDING", "resolution": "SUCCEEDED"}).status_code == 422
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_rcpt.id, "expected_status": "UNCERTAIN", "expected_generation": 2, "resolution": "SUCCEEDED"}).status_code == 409
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_rcpt.id, "expected_status": "UNCERTAIN", "expected_generation": 3, "resolution": "FAILED"}).status_code == 409
    assert api_client.post(url, headers=admin_headers, json={"task_id": t_rcpt.id, "expected_status": "UNCERTAIN", "expected_generation": 3, "resolution": "CANCELLED_STALE"}).status_code == 409
    r_ok = api_client.post(url, headers=admin_headers, json={"task_id": t_rcpt.id, "expected_status": "UNCERTAIN", "expected_generation": 3, "resolution": "SUCCEEDED"})
    assert r_ok.status_code == 200 and r_ok.json()["ok"] is True


def test_handoff_sse_sees_committed_web_and_desk_state(api_client, admin_headers, db_session, monkeypatch):
    _, _, conv = _seed_meta(db_session)
    csrf = _csrf(api_client, admin_headers)
    seen = []

    def observe(*, conv_id, source, **_kwargs):
        with Session(db_session.get_bind()) as reader:
            committed = reader.get(Conversation, conv_id)
            seen.append((source, committed.handoff_state, committed.handoff_version))

    monkeypatch.setattr("app.core.realtime_bus.publish_inbox_event", observe)
    monkeypatch.setattr(routes_desk, "publish_inbox_event", observe)
    web = api_client.post(f"/api/chat/{conv.id}/set-handoff", headers={**admin_headers, "Accept": "application/json"},
                          data={"csrf_token": csrf, "handoff_state": "WAITING_HUMAN", "expected_handoff_version": 1})
    desk = api_client.post(f"/api/desk/v1/threads/{conv.id}/handoff", headers=admin_headers,
                           json={"state": "HUMAN_ACTIVE", "expected_handoff_version": 2})
    assert web.status_code == desk.status_code == 200
    assert seen == [("web_handoff", "WAITING_HUMAN", 2), ("desk_handoff", "HUMAN_ACTIVE", 3)]


def test_sse_propagation_and_stream_malformed_seq(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_sse_bc", conn_id="conn_sse_bc", page_id="pg_sse_bc", conv_id="conv_sse_bc"
    )
    msg = Message(
        id="msg_sse_1", conversation_id=conv.id, channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id, external_msg_id="ext_sse_1", sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Hello", created_at=utcnow(),
    )
    t_unc = Task(
        id="tsk_sse_unc", account_id=acc.id, conversation_id=conv.id, origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value, status=TaskStatus.UNCERTAIN.value, lease_generation=1,
        idempotency_key="ik_sse_unc",
    )
    db_session.add_all([msg, t_unc])
    db_session.commit()
    csrf = _csrf(api_client, admin_headers)

    def _expect_bump(fn):
        before = get_latest_inbox_seq()
        resp = fn()
        assert resp.status_code in (200, 303), resp.text
        assert get_latest_inbox_seq() > before

    _expect_bump(lambda: api_client.post("/api/system/stop-all", data={"enabled": "true", "csrf_token": csrf}, headers=admin_headers, follow_redirects=False))
    _expect_bump(lambda: api_client.post(f"/api/accounts/{acc.id}/toggle-stop", data={"stop_flag": "true", "csrf_token": csrf}, headers=admin_headers, follow_redirects=False))
    _expect_bump(lambda: api_client.post("/api/system/post-restore-quarantine", data={"csrf_token": csrf}, headers=admin_headers, follow_redirects=False))
    _expect_bump(lambda: api_client.post(
        f"/api/tasks/{t_unc.id}/resolve-uncertain",
        data={"resolution": "CANCELLED_STALE", "expected_status": "UNCERTAIN", "expected_generation": "1", "csrf_token": csrf},
        headers=admin_headers, follow_redirects=False,
    ))
    _expect_bump(lambda: api_client.post(
        f"/api/chat/{conv.id}/set-handoff",
        data={"handoff_state": "AI_DRAFT", "expected_handoff_version": "1", "csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    ))
    _expect_bump(lambda: api_client.post(f"/api/chat/{conv.id}/mark-unread", data={"csrf_token": csrf}, headers=admin_headers))
    ist = db_session.get(ConversationInboxState, conv.id, populate_existing=True)
    _expect_bump(lambda: api_client.post(
        f"/api/chat/{conv.id}/mark-read",
        data={"expected_context_version": str(conv.context_version), "last_seen_message_id": msg.id, "expected_unread_version": ist.updated_at.replace(tzinfo=UTC).isoformat(), "csrf_token": csrf},
        headers=admin_headers,
    ))
    _expect_bump(lambda: api_client.post(
        f"/api/chat/{conv.id}/outcome-form",
        data={"outcome": "QUALIFIED", "csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    ))
    _expect_bump(lambda: api_client.post(
        f"/api/chat/{conv.id}/draft-dismiss",
        data={"csrf_token": csrf},
        headers=admin_headers,
    ))

    # Stream emits valid SSE even when an event lacks a numeric seq.
    async def _read_malformed() -> list[str]:
        from app.core.desk_collab import DeskPrincipal

        resp = routes_desk.desk_sse_stream_endpoint(
            once=False,
            last_event_id=None,
            principal=DeskPrincipal(
                user_id="usr_test",
                username="admin",
                display_name="Admin",
                role="OWNER",
                auth_kind="bearer_token",
                is_master_token=True,
            ),
        )
        gen = resp.body_iterator
        init_chunk = await anext(gen)
        from app.core.realtime_bus import _SUBSCRIBERS

        for q in list(_SUBSCRIBERS.values()):
            q.notify({"type": "resync", "seq": None})
        next_chunk = await anext(gen)
        await gen.aclose()
        return [str(init_chunk), str(next_chunk)]

    publish_inbox_event(source="warmup", imported=0)
    chunks = asyncio.run(_read_malformed())
    assert "desk_sse_init" in chunks[0]
    assert chunks[1].startswith("data: ") and "id: None" not in chunks[1]
    assert '"seq": null' in chunks[1]
    assert routes_ops is not None


def test_unresolved_send_aligns_capabilities_across_list_messages_and_ensure_thread(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_stop_all(db_session, False, actor="test")
    monkeypatch.setattr(ctdozlite, "mark_read", lambda *a, **kw: {"ok": True})
    send_cap_keys = ("send_text", "send_media", "spec_card", "private_reply", "approve_draft", "quote")

    acc_z, _conn_z, conv_z, msg_z = _seed_zalo_v2(db_session, uin="778899")
    conv_z.handoff_state = HandoffState.AI_DRAFT.value
    db_session.add(ConversationInboxState(conversation_id=conv_z.id, ai_draft_text="Nháp AI"))
    db_session.commit()

    def _fetch_zalo_three() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        lst = api_client.get("/api/desk/v1/threads?limit=60", headers=admin_headers)
        assert lst.status_code == 200
        row = next(r for r in lst.json()["threads"] if r["id"] == conv_z.id)
        det_r = api_client.get(f"/api/desk/v1/threads/{conv_z.id}/messages", headers=admin_headers)
        assert det_r.status_code == 200
        det = det_r.json()
        ens_r = api_client.post(
            "/api/desk/v1/zalo/ensure-thread",
            headers=admin_headers,
            json={"uin": "778899", "thread_id": "445566", "thread_name": "Khach Zalo", "is_group": False, "messages": []},
        )
        assert ens_r.status_code == 200
        ens = ens_r.json()
        return row, det, ens

    # 1. Blocking statuses (UNCERTAIN, SENDING, QUARANTINED_RESTORE) gate all 6 send caps on all 3 endpoints.
    for status in (TaskStatus.UNCERTAIN.value, TaskStatus.SENDING.value, TaskStatus.QUARANTINED_RESTORE.value):
        tid = f"tsk_cap_{status.lower()}"
        task = Task(
            id=tid,
            account_id=acc_z.id,
            conversation_id=conv_z.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=status,
            lease_generation=2,
            idempotency_key=f"ik_{tid}",
            error_message="access_token=CAP_SECRET timeout",
            payload_json="{}",
        )
        db_session.add(task)
        db_session.commit()

        row, det, ens = _fetch_zalo_three()
        conv_det = det["conversation"]
        row_ens = ens["thread"]
        for label, obj in (("list", row), ("messages", conv_det), ("ensure", row_ens)):
            assert obj["has_unresolved_send"] is True, f"{status}/{label}"
            assert tid in obj["send_block_reason"], f"{status}/{label}"
            assert "CAP_SECRET" not in obj["send_block_reason"], f"{status}/{label}"
            assert obj["capabilities"]["read_receipt"] is True, f"{status}/{label}"
            for key in send_cap_keys:
                assert obj["capabilities"][key] is False, f"{status}/{label}/{key}"
        for m in det["messages"] + ens["messages"]:
            assert m["can_quote"] is False

        if status == TaskStatus.UNCERTAIN.value:
            mark_conversation_unread(db_session, conv_z.id, commit=True)
            det_u = api_client.get(f"/api/desk/v1/threads/{conv_z.id}/messages", headers=admin_headers).json()["conversation"]
            assert api_client.post(
                f"/api/desk/v1/threads/{conv_z.id}/read",
                headers=admin_headers,
                json={
                    "expected_context_version": det_u["context_version"],
                    "expected_unread_version": det_u["unread_version"],
                    "last_seen_message_id": msg_z.id,
                },
            ).status_code == 200
            assert api_client.post(
                f"/api/desk/v1/threads/{conv_z.id}/handoff",
                headers=admin_headers,
                json={"state": HandoffState.HUMAN_ACTIVE.value, "expected_handoff_version": det_u["handoff_version"]},
            ).status_code == 200
            r_res = api_client.post(
                f"/api/desk/v1/threads/{conv_z.id}/resolve-uncertain",
                headers=admin_headers,
                json={
                    "task_id": tid,
                    "expected_status": TaskStatus.UNCERTAIN.value,
                    "expected_generation": 2,
                    "resolution": "CANCELLED_STALE",
                },
            )
            assert r_res.status_code == 200
        elif status == TaskStatus.SENDING.value:
            try:
                set_stop_all(db_session, True, actor="test")
                r_s, d_s, e_s = _fetch_zalo_three()
                for obj in (r_s, d_s["conversation"], e_s["thread"]):
                    assert "STOP_ALL" in obj["send_block_reason"]
                    assert obj["capabilities"]["send_text"] is False
            finally:
                set_stop_all(db_session, False, actor="test")
            db_session.delete(task)
            db_session.commit()
        else:
            db_session.delete(task)
            db_session.commit()

    # 2. Non-blocking queued tasks (PENDING / LEASED same account) keep send caps enabled.
    for q_status in (TaskStatus.PENDING.value, TaskStatus.LEASED.value):
        qt = Task(
            id=f"tsk_q_{q_status.lower()}",
            account_id=acc_z.id,
            conversation_id=conv_z.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            status=q_status,
            lease_generation=1,
            idempotency_key=f"ik_q_{q_status.lower()}",
            payload_json="{}",
        )
        db_session.add(qt)
        db_session.commit()
        row, det, ens = _fetch_zalo_three()
        for obj in (row, det["conversation"], ens["thread"]):
            assert obj["has_unresolved_send"] is False
            assert obj["send_block_reason"] == ""
            assert obj["capabilities"]["send_text"] is True
            assert obj["capabilities"]["send_media"] is True
            assert obj["capabilities"]["spec_card"] is True
            assert obj["capabilities"]["read_receipt"] is True
        db_session.delete(qt)
        db_session.commit()

    # 3. Comment thread with UNCERTAIN keeps latest_comment_id populated while private_reply is False.
    acc_c, _conn_c, conv_c = _seed_meta(
        db_session,
        acc_id="acc_cmt_cap",
        conn_id="conn_cmt_cap",
        page_id="pg_cmt_cap",
        conv_id="conv_cmt_cap",
        ext_tid="meta_cmt:pg_cmt_cap:post_99_cmt_1",
    )
    cmt_msg = Message(
        id="msg_cmt_cap_1",
        conversation_id=conv_c.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_c.id,
        external_msg_id="cmt_ext_cap_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Bao gia giup em",
        created_at=utcnow(),
    )
    t_cmt = Task(
        id="tsk_cmt_unc_1",
        account_id=acc_c.id,
        conversation_id=conv_c.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.UNCERTAIN.value,
        lease_generation=1,
        idempotency_key="ik_cmt_unc_1",
        payload_json="{}",
    )
    db_session.add_all([cmt_msg, t_cmt])
    db_session.commit()
    lst_c = api_client.get("/api/desk/v1/threads?limit=60", headers=admin_headers).json()
    row_c = next(r for r in lst_c["threads"] if r["id"] == conv_c.id)
    det_c = api_client.get(f"/api/desk/v1/threads/{conv_c.id}/messages", headers=admin_headers).json()["conversation"]
    assert det_c["latest_comment_id"] == cmt_msg.id
    for obj in (row_c, det_c):
        assert obj["has_unresolved_send"] is True
        assert "tsk_cmt_unc_1" in obj["send_block_reason"]
        for key in send_cap_keys:
            assert obj["capabilities"][key] is False


def test_cached_inbound_media_ingestion_and_desk_url_sanitization(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.autosale import inbox_pro

    acc, conn, conv = _seed_meta(
        db_session,
        acc_id="acc_media_ho",
        conn_id="conn_media_ho",
        page_id="pg_media_ho",
        conv_id="conv_media_ho",
        ext_tid="meta_msg:pg_media_ho:psid_media_1",
    )
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    cached_ok = "/api/media/inbound/inb_0123456789abcdef.jpg"
    ext_img = "https://scontent.example.com/photo_1.jpg"
    monkeypatch.setattr(inbox_pro, "cache_inbound_remote_image", lambda _u: (cached_ok, ""))

    wh_ok = meta_graph.ingest_meta_webhook_payload(
        db_session,
        {
            "object": "page",
            "entry": [
                {
                    "id": "pg_media_ho",
                    "messaging": [
                        {
                            "sender": {"id": "psid_media_1"},
                            "recipient": {"id": "pg_media_ho"},
                            "timestamp": int(utcnow().timestamp() * 1000),
                            "message": {
                                "mid": "mid_cached_ok_1",
                                "text": "Xem giúp em ảnh này",
                                "attachments": [{"type": "image", "payload": {"url": ext_img}}],
                            },
                        }
                    ],
                }
            ],
        },
    )
    assert wh_ok["ingested_messages"] == 1
    msg_ok = db_session.query(Message).filter_by(external_msg_id="mid_cached_ok_1").one()
    mc_ok = db_session.get(MessageContent, msg_ok.id)
    assert cached_ok in (msg_ok.content_text or "")
    assert mc_ok is not None and mc_ok.content_kind == "IMAGE"
    assert json.loads(mc_ok.media_urls_json) == [cached_ok]

    det_ok = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers)
    assert det_ok.status_code == 200
    row_ok = next(m for m in det_ok.json()["messages"] if m["id"] == msg_ok.id)
    assert row_ok["media_urls"] == [cached_ok]
    assert row_ok["attachments"] == [{"url": cached_ok, "kind": "IMAGE"}]

    # Unsafe cached path returned by cache helper MUST be rejected, falling back to safe HTTPS URL.
    ext_fallback = "https://scontent.example.com/photo_2.jpg"
    monkeypatch.setattr(
        inbox_pro,
        "cache_inbound_remote_image",
        lambda _u: ("/api/media/inbound/../../etc/passwd", ""),
    )
    meta_graph.ingest_meta_webhook_payload(
        db_session,
        {
            "object": "page",
            "entry": [
                {
                    "id": "pg_media_ho",
                    "messaging": [
                        {
                            "sender": {"id": "psid_media_1"},
                            "recipient": {"id": "pg_media_ho"},
                            "timestamp": int(utcnow().timestamp() * 1000),
                            "message": {
                                "mid": "mid_cached_bad_1",
                                "attachments": [{"type": "image", "payload": {"url": ext_fallback}}],
                            },
                        }
                    ],
                }
            ],
        },
    )
    msg_fb = db_session.query(Message).filter_by(external_msg_id="mid_cached_bad_1").one()
    mc_fb = db_session.get(MessageContent, msg_fb.id)
    assert "../../etc/passwd" not in (msg_fb.content_text or "")
    assert mc_fb is not None and json.loads(mc_fb.media_urls_json) == [ext_fallback]

    # Direct store_page_content retains valid cached inbound + sanitized public HTTPS, rejects unsafe URLs.
    msg_direct = Message(
        id="msg_direct_media_1",
        conversation_id=conv.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_msg_id="mid_direct_media_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="direct",
        created_at=utcnow(),
    )
    db_session.add(msg_direct)
    db_session.flush()
    valid_cached_webp = "/api/media/inbound/inb_fedcba9876543210.webp"
    token_https = "https://cdn.example.com/safe.jpg?access_token=EAAB_SECRET_123"
    meta_graph.store_page_content(
        db_session,
        msg_direct,
        {
            "attachments": [
                {"type": "image", "payload": {"url": valid_cached_webp}},
                {"type": "image", "payload": {"url": token_https}},
                {"type": "image", "payload": {"url": "/api/media/inbound/../../etc/passwd"}},
                {"type": "image", "payload": {"url": "/api/media/inbound/inb_0123456789ABCDEF.jpg"}},
                {"type": "image", "payload": {"url": "/api/media/inbound/inb_0123456789abcdef.svg"}},
                {"type": "image", "payload": {"url": "/api/media/inbound/inb_0123456789abcdef.jpg?x=1"}},
                {"type": "image", "payload": {"url": "/api/media/files/ast_1"}},
                {"type": "image", "payload": {"url": "http://cdn.example.com/a.jpg"}},
                {"type": "image", "payload": {"url": "https://127.0.0.1/a.jpg"}},
                {"type": "image", "payload": {"url": "https://user:pass@cdn.example.com/a.jpg"}},
                {"type": "image", "payload": {"url": "https://cdn.example.com/%2e%2e/secret.jpg"}},
            ]
        },
        conn=conn,
        thread=conv.external_thread_id,
        mid="mid_direct_media_1",
        caption="direct",
        sender_id="psid_media_1",
        sender_name="",
        historical=False,
    )
    db_session.commit()
    mc_direct = db_session.get(MessageContent, msg_direct.id)
    assert mc_direct is not None
    stored_urls = json.loads(mc_direct.media_urls_json)
    assert stored_urls[0] == valid_cached_webp
    assert len(stored_urls) == 2
    assert stored_urls[1].startswith("https://cdn.example.com/safe.jpg")
    assert "EAAB_SECRET_123" not in stored_urls[1]

    # Desk _format_desk_messages allows exact /api/media/files/<id>, valid inbound path, and safe HTTPS only.
    msg_desk = Message(
        id="msg_desk_media_filter",
        conversation_id=conv.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_msg_id="mid_desk_media_filter",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="desk filter",
        created_at=utcnow() + timedelta(seconds=5),
    )
    db_session.add(msg_desk)
    db_session.flush()
    mixed_urls = [
        "/api/media/files/med_0123456789ab",
        "/api/media/inbound/inb_0123456789abcdef.png",
        "https://cdn.example.com/ok.jpg",
        "/api/media/files/../../etc/passwd",
        "/api/media/files/ast_1?x=1",
        "/api/media/files/sub/ast_1",
        "/api/media/files/ast_1\n",
        "/api/media/inbound/../../etc/passwd",
        "/api/media/inbound/inb_0123456789ABCDEF.jpg",
        "/api/media/inbound/inb_0123456789abcdef.svg",
        "http://cdn.example.com/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://user:pass@cdn.example.com/a.jpg",
        "https://cdn.example.com/a/../../b.jpg",
    ]
    db_session.add(
        MessageContent(
            message_id=msg_desk.id,
            content_kind="IMAGE_LIST",
            media_urls_json=json.dumps(mixed_urls),
            caption_text="desk filter",
            metadata_json="{}",
        )
    )
    db_session.commit()
    det_mix = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()
    row_mix = next(m for m in det_mix["messages"] if m["id"] == msg_desk.id)
    assert row_mix["media_urls"] == [
        "/api/media/files/med_0123456789ab",
        "/api/media/inbound/inb_0123456789abcdef.png",
        "https://cdn.example.com/ok.jpg",
    ]


def test_private_reply_lock_order_version_recheck_failed_request_id_and_redaction(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.connectors import secrets_store
    from app.core import engine

    set_stop_all(db_session, False, actor="test")
    acc, conn, conv = _seed_meta(
        db_session,
        acc_id="acc_priv_lo",
        conn_id="conn_priv_lo",
        page_id="pg_priv_lo",
        conv_id="conv_priv_lo",
        ext_tid="meta_cmt:pg_priv_lo:post_lo_1",
    )
    conn.credentials_encrypted = secrets_store.encrypt_credentials_dict(
        {"page_id": "pg_priv_lo", "page_token": "EAAB_PRIV_TOK_1"}
    )
    conv.handoff_state = HandoffState.AI_DRAFT.value
    conv.handoff_version = 1
    conv.context_version = 1
    t0 = utcnow() - timedelta(minutes=1)
    c1 = Message(
        id="cmt_lo_1",
        conversation_id=conv.id,
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_msg_id="ext_cmt_lo_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Báo giá giúp em 1",
        created_at=t0,
    )
    db_session.add(c1)
    db_session.add(ConversationInboxState(conversation_id=conv.id, ai_draft_text="Nháp cũ"))
    db_session.commit()

    trace: list[str] = []
    bind = db_session.get_bind()
    orig_acquire = engine.acquire_account_lock

    def _spy_acquire(*args, **kwargs):
        trace.append("acquire_account_lock")
        return orig_acquire(*args, **kwargs)

    monkeypatch.setattr(engine, "acquire_account_lock", _spy_acquire)

    scripted: list[dict[str, Any]] = [
        {"ok": False, "error": "access_token=PRIV_SECRET_999 Graph rejected"},
        {"ok": False, "uncertain": True, "error": "access_token=PRIV_SECRET_999 timeout"},
        {"ok": True, "message_id": "mid_priv_lo_ok_1"},
    ]
    concurrent_bump_handoff = False

    def _fake_private_send(_db, *, comment_id, message, page_ref, account_id):
        trace.append("meta_http")
        # Task must already be persisted as SENDING with dispatch_id/desk_digest/desk_request_id before HTTP.
        t_row = _db.query(Task).filter_by(idempotency_key=f"meta_private:{account_id}:{comment_id}").one()
        assert t_row.status == TaskStatus.SENDING.value
        p = json.loads(t_row.payload_json)
        assert p.get("dispatch_id")
        if p.get("desk_request_id"):
            assert p.get("desk_digest")
        if concurrent_bump_handoff:
            c_upd = _db.get(Conversation, conv.id, populate_existing=True)
            c_upd.handoff_state = HandoffState.WAITING_HUMAN.value
            c_upd.handoff_version = (c_upd.handoff_version or 1) + 1
            _db.commit()
        return scripted.pop(0)

    monkeypatch.setattr(meta_graph, "fb_page_private_reply_comment", _fake_private_send)

    def _record_lock(_conn, _cursor, statement, _params, _ctx, _executemany):
        if "FOR UPDATE" in statement.upper() and "CONVERSATIONS" in statement.upper():
            trace.append("conv_for_update")

    event.listen(bind, "before_cursor_execute", _record_lock)
    try:
        # 1. Failed Desk private-reply redacts raw secret and persists desk_request_id.
        trace.clear()
        r_fail = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/private-reply",
            headers=admin_headers,
            json={"comment_id": c1.id, "text": "Chào anh ạ", "client_request_id": "req_cmt_fail"},
        )
        assert r_fail.status_code == 502
        assert "PRIV_SECRET_999" not in r_fail.json()["detail"]
        assert "acquire_account_lock" in trace
        assert trace.index("acquire_account_lock") < trace.index("meta_http")
        if "conv_for_update" in trace:
            assert trace.index("acquire_account_lock") < trace.index("conv_for_update")

        # 2. Reusing FAILED Comment-1 client_request_id on Comment-2 returns 409 so _desk_receipt stays exact.
        c2 = Message(
            id="cmt_lo_2",
            conversation_id=conv.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_msg_id="ext_cmt_lo_2",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Báo giá giúp em 2",
            created_at=t0 + timedelta(seconds=10),
        )
        db_session.add(c2)
        db_session.commit()
        r_collide = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/private-reply",
            headers=admin_headers,
            json={"comment_id": c2.id, "text": "Trùng mã req", "client_request_id": "req_cmt_fail"},
        )
        assert r_collide.status_code == 409
        rcpt = api_client.get(
            f"/api/desk/v1/threads/{conv.id}/messages",
            headers=admin_headers,
            params={"client_request_id": "req_cmt_fail"},
        ).json()["request_receipt"]
        assert rcpt is not None and rcpt["delivery_status"] == "failed"
        assert "PRIV_SECRET_999" not in rcpt["delivery_error"]

        # 3. Web private-reply uncertain emits SSE and redacts raw secrets; no FOR UPDATE before AccountLock.
        csrf = _csrf(api_client, admin_headers)
        seq_before = get_latest_inbox_seq()
        trace.clear()
        r_web_unc = api_client.post(
            f"/api/chat/{conv.id}/human-reply",
            headers=admin_headers,
            data={
                "csrf_token": csrf,
                "reply_text": "Web private uncertain",
                "reply_mode": "private_reply",
                "private_target_id": c2.id,
            },
        )
        assert r_web_unc.status_code == 200
        wu_body = r_web_unc.json()
        assert wu_body["delivery_status"] == "uncertain"
        assert "PRIV_SECRET_999" not in wu_body["dispatch_detail"]
        assert get_latest_inbox_seq() > seq_before
        assert "acquire_account_lock" in trace
        if "conv_for_update" in trace:
            assert trace.index("acquire_account_lock") < trace.index("conv_for_update")

        # 4. After resolving Comment-2 as FAILED, retry with concurrent handoff bump preserves concurrent state.
        t_c2 = db_session.query(Task).filter_by(idempotency_key=f"meta_private:{acc.id}:ext_cmt_lo_2").one()
        t_c2.status = TaskStatus.FAILED.value
        db_session.query(OutboundDispatch).filter_by(task_id=t_c2.id).one().delivery_status = "failed"
        db_session.commit()

        concurrent_bump_handoff = True
        trace.clear()
        r_ok = api_client.post(
            f"/api/desk/v1/threads/{conv.id}/private-reply",
            headers=admin_headers,
            json={"comment_id": c2.id, "text": "Gửi thành công", "client_request_id": "req_cmt_ok_2"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["delivery_status"] == "sent"
        assert trace.index("acquire_account_lock") < trace.index("meta_http")
        db_session.expire_all()
        conv_after = db_session.get(Conversation, conv.id)
        assert conv_after is not None
        assert conv_after.handoff_state == HandoffState.WAITING_HUMAN.value
        assert conv_after.handoff_version == 2
        assert conv_after.context_version == 2
        assert db_session.get(Message, r_ok.json()["message_id"]) is not None
    finally:
        event.remove(bind, "before_cursor_execute", _record_lock)


def test_cross_account_task_consistency_and_same_account_priority(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    set_stop_all(db_session, False, actor="test")
    acc1, _conn1, conv1 = _seed_meta(
        db_session, acc_id="acc_xa_1", conn_id="conn_xa_1", page_id="pg_xa_1", conv_id="conv_xa_1"
    )
    acc2 = Account(
        id="acc_xa_2", name="Other Meta", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value
    )
    db_session.add(acc2)
    db_session.flush()
    t_cross = Task(
        id="tsk_xa_cross",
        account_id=acc2.id,
        conversation_id=conv1.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.UNCERTAIN.value,
        lease_generation=1,
        idempotency_key="ik_xa_cross",
        payload_json="{}",
        created_at=utcnow(),
    )
    db_session.add(t_cross)
    db_session.commit()

    lst = api_client.get("/api/desk/v1/threads?limit=60", headers=admin_headers).json()
    row = next(r for r in lst["threads"] if r["id"] == conv1.id)
    det = api_client.get(f"/api/desk/v1/threads/{conv1.id}/messages", headers=admin_headers).json()["conversation"]
    web = api_client.get(f"/api/chat/{conv1.id}/messages", headers=admin_headers).json()["conversation"]
    for obj in (row, det):
        assert obj["has_unresolved_send"] is False
        assert obj["capabilities"]["send_text"] is True
        assert obj["unresolved_send_task"] is None
        assert obj["unresolved_send_count"] == 0
    assert web["has_unresolved_send"] is False

    r_res = api_client.post(
        f"/api/desk/v1/threads/{conv1.id}/resolve-uncertain",
        headers=admin_headers,
        json={"task_id": t_cross.id, "expected_status": "UNCERTAIN", "expected_generation": 1, "resolution": "CANCELLED_STALE"},
    )
    assert r_res.status_code == 404

    r_send = api_client.post(
        f"/api/desk/v1/threads/{conv1.id}/send",
        headers=admin_headers,
        json={"text": "Tin hop le", "client_request_id": "req_xa_ok_1"},
    )
    assert r_send.status_code == 200

    # Priority: same-account UNCERTAIN > SENDING > PENDING, excluding cross-account task from count.
    base = utcnow() - timedelta(minutes=5)
    t_pend = db_session.get(Task, r_send.json()["created_task_id"])
    t_pend.created_at = base
    t_sending = Task(
        id="tsk_xa_sending",
        account_id=acc1.id,
        conversation_id=conv1.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.SENDING.value,
        lease_generation=1,
        idempotency_key="ik_xa_sending",
        payload_json="{}",
        created_at=base + timedelta(seconds=10),
    )
    t_unc = Task(
        id="tsk_xa_unc",
        account_id=acc1.id,
        conversation_id=conv1.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.UNCERTAIN.value,
        lease_generation=1,
        idempotency_key="ik_xa_unc",
        payload_json="{}",
        created_at=base + timedelta(seconds=20),
    )
    db_session.add_all([t_sending, t_unc])
    db_session.commit()

    det_u = api_client.get(f"/api/desk/v1/threads/{conv1.id}/messages", headers=admin_headers).json()["conversation"]
    assert det_u["unresolved_send_count"] == 3
    assert det_u["unresolved_send_task"]["task_id"] == t_unc.id
    assert det_u["has_unresolved_send"] is True

    t_unc.status = TaskStatus.CANCELLED_STALE.value
    db_session.commit()
    det_s = api_client.get(f"/api/desk/v1/threads/{conv1.id}/messages", headers=admin_headers).json()["conversation"]
    assert det_s["unresolved_send_count"] == 2
    assert det_s["unresolved_send_task"]["task_id"] == t_sending.id
    assert det_s["has_unresolved_send"] is True


def test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.client import StatelessAIOrchestrator

    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_sug_dify", conn_id="conn_sug_dify", page_id="pg_sug_dify", conv_id="conv_sug_dify"
    )
    conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
    conv.context_version = 1
    conv.handoff_version = 1
    db_session.add(
        Message(
            id="msg_sug_in",
            conversation_id=conv.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            external_msg_id="ext_sug_in",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Tư vấn giúp em laptop văn phòng",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    monkeypatch.setattr(settings, "ai_provider_mode", "dify_workflow")
    csrf = _csrf(api_client, admin_headers)
    bind = db_session.get_bind()
    for_update_seen: list[str] = []

    def _capture_fu(_conn, _cursor, statement, _params, _ctx, _executemany):
        if "FOR UPDATE" in statement.upper():
            for_update_seen.append(statement)

    mode = {"drift": "context"}

    def _fake_workflow(self, db, **_kw):
        assert for_update_seen == [], f"FOR UPDATE held across dify AI call: {for_update_seen}"
        if mode["drift"] == "context":
            c_upd = db.get(Conversation, conv.id, populate_existing=True)
            c_upd.context_version += 1
            db.commit()
        elif mode["drift"] == "handoff":
            c_upd = db.get(Conversation, conv.id, populate_existing=True)
            c_upd.handoff_version += 1
            db.commit()
        return False, None, "NO_SELLABLE_CATALOG_ITEMS"

    monkeypatch.setattr(StatelessAIOrchestrator, "execute_stateless_workflow", _fake_workflow)
    event.listen(bind, "before_cursor_execute", _capture_fu)
    try:
        for drift_kind in ("context", "handoff"):
            for_update_seen.clear()
            mode["drift"] = drift_kind
            r_drift = api_client.post(
                f"/api/chat/{conv.id}/ai-suggest",
                headers={**admin_headers, "Accept": "application/json"},
                data={"csrf_token": csrf, "persist_draft": "true"},
            )
            assert r_drift.status_code == 200
            assert r_drift.json()["ok"] is False
            db_session.expire_all()
            st = db_session.get(ConversationInboxState, conv.id)
            assert st is None or not (st.ai_draft_text or "")
            assert db_session.get(Conversation, conv.id).handoff_state == HandoffState.HUMAN_ACTIVE.value

        # Without version drift, draft saves cleanly while HUMAN_ACTIVE stays preserved.
        for_update_seen.clear()
        mode["drift"] = "none"
        r_ok = api_client.post(
            f"/api/chat/{conv.id}/ai-suggest",
            headers={**admin_headers, "Accept": "application/json"},
            data={"csrf_token": csrf, "persist_draft": "true"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        db_session.expire_all()
        st_ok = db_session.get(ConversationInboxState, conv.id)
        assert st_ok is not None and bool(st_ok.ai_draft_text)
        assert db_session.get(Conversation, conv.id).handoff_state == HandoffState.HUMAN_ACTIVE.value
    finally:
        event.remove(bind, "before_cursor_execute", _capture_fu)


def test_mark_read_unread_version_atomic_against_concurrent_manual_unread(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _acc, _conn, conv, msg = _seed_zalo_v2(db_session, uin="774455")
    mark_conversation_unread(db_session, conv.id, manual=True, commit=True)
    det = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]

    manual_unread_version: list[str] = []

    def _race_manual_unread(**_kw):
        res = mark_conversation_unread(db_session, conv.id, manual=True, commit=True)
        manual_unread_version.append(str(res["unread_version"]))

    monkeypatch.setattr(routes_desk, "publish_inbox_event", _race_manual_unread)
    r_read = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/read",
        headers=admin_headers,
        json={
            "expected_context_version": det["context_version"],
            "expected_unread_version": det["unread_version"],
            "last_seen_message_id": msg.id,
        },
    )
    assert r_read.status_code == 200
    body = r_read.json()
    assert len(manual_unread_version) == 1
    assert body["is_unread"] is False
    assert body["unread_version"] is not None
    assert body["unread_version"] != manual_unread_version[0]


def test_ensure_defaults_conflict_safe_media_folders_readonly_and_web_resolve_receipt_guard(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.core.models import MediaFolder

    # 1. GET /api/desk/v1/media/folders is strictly read-only on empty DB.
    write_stmts: list[str] = []
    bind = db_session.get_bind()

    def _capture(_conn, _cursor, statement, _params, _ctx, _executemany):
        lead = statement.lstrip().split(" ", 1)[0].upper()
        if lead in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            write_stmts.append(statement)

    event.listen(bind, "before_cursor_execute", _capture)
    try:
        r_fld = api_client.get("/api/desk/v1/media/folders", headers=admin_headers)
    finally:
        event.remove(bind, "before_cursor_execute", _capture)
    assert r_fld.status_code == 200
    assert write_stmts == []
    assert len(r_fld.json()["folders"]) >= 5
    assert db_session.query(MediaFolder).count() == 0

    # 2. ensure_inbox_pro_defaults is repeatable, tolerates partial rows, and swallows IntegrityError.
    db_session.add(MediaFolder(id="fld_thinkpad", name="ThinkPad", slug="thinkpad-lenovo", color="#f59e0b", sort_order=1))
    db_session.commit()
    ensure_inbox_pro_defaults(db_session)
    ensure_inbox_pro_defaults(db_session)
    assert db_session.query(MediaFolder).count() >= 1
    assert db_session.query(QuickReplyShortcut).count() >= 7

    db_session.query(QuickReplyShortcut).delete()
    db_session.commit()
    orig_commit = db_session.commit

    def _boom_commit():
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(db_session, "commit", _boom_commit)
    ensure_inbox_pro_defaults(db_session)
    monkeypatch.setattr(db_session, "commit", orig_commit)

    # 3. Web resolve_uncertain blocks FAILED/CANCELLED_STALE when a provider receipt is already saved.
    acc, _conn, conv = _seed_meta(
        db_session, acc_id="acc_wres", conn_id="conn_wres", page_id="pg_wres", conv_id="conv_wres"
    )
    t_rcpt = Task(
        id="tsk_wres_rcpt",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        status=TaskStatus.UNCERTAIN.value,
        lease_generation=2,
        idempotency_key="ik_wres_rcpt",
        payload_json="{}",
    )
    db_session.add(t_rcpt)
    db_session.flush()
    db_session.add(
        OutboundDispatch(
            dispatch_id="dsp_wres_rcpt",
            task_id=t_rcpt.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc.id,
            source_id="br:dsp_wres_rcpt",
            delivery_status="uncertain",
            external_msg_id="meta_out_m_wres_1",
        )
    )
    db_session.commit()
    csrf = _csrf(api_client, admin_headers)
    for bad_res in ("FAILED", "CANCELLED_STALE"):
        r_blk = api_client.post(
            f"/api/tasks/{t_rcpt.id}/resolve-uncertain",
            data={
                "resolution": bad_res,
                "expected_status": "UNCERTAIN",
                "expected_generation": "2",
                "csrf_token": csrf,
            },
            headers=admin_headers,
            follow_redirects=False,
        )
        assert r_blk.status_code == 409
    r_ok = api_client.post(
        f"/api/tasks/{t_rcpt.id}/resolve-uncertain",
        data={
            "resolution": "SUCCEEDED",
            "expected_status": "UNCERTAIN",
            "expected_generation": "2",
            "csrf_token": csrf,
        },
        headers=admin_headers,
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    db_session.expire_all()
    assert db_session.get(Task, t_rcpt.id).status == TaskStatus.SUCCEEDED.value
