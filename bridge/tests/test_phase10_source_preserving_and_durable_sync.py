"""Phase 10 regression suite: source-preserving Inbox (Desk + Web) and durable sync.

100% offline SQLite with fake transports/clocks; covers:
- 3 accounts with identical display name, native thread ID, and external msg ID never merge
- Verified source badge (channel, nick, verified UIN only for authorized users) on Desk & Web
- Sequential A/B/A sends through mocked dispatch + receipt, idempotency replay & 409 conflict,
  legacy readonly Sale manual send, and UNCERTAIN fail-closed guard
- Stale/rebound/disabled/ambiguous source failing closed at Desk, Web, Relay lease, and worker dispatch
- Missing threadType defaulting to PERSON
- 30s disconnect catch-up across page boundaries & empty permission-filtered pages
- Duplicate/out-of-order delivery convergence, filtered view isolation, retention across cursor holes,
  expired retention / cursor-ahead resync, measured retention coverage, and split-process DB tailer
"""
from __future__ import annotations

import json
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session, sessionmaker

import app.api as api_mod
import app.api.auth as auth_mod
from app.config import settings
from app.connectors import ctdozlite
from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core.desk_collab import create_desk_user
from app.core.desk_sync import (
    DeskSyncDbTailer,
    DeskSyncEvent,
    apply_late_delivery_update,
    ensure_desk_sync_tables,
    fetch_desk_sync_events,
    get_sync_cursor_state,
    prune_desk_sync_events,
    record_desk_sync_event,
)
from app.core.engine import (
    ensure_stop_all_flag_bootstrapped,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SyncState,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import worker_manager
from app.db import get_db


@pytest.fixture()
def p10_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, sessionmaker[Session], dict[str, str]], None, None]:
    db_file = tmp_path / "phase10.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    ensure_desk_sync_tables(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    with SessionLocal() as db:
        ensure_stop_all_flag_bootstrapped(db)
        set_stop_all(db, False, actor="test")

    monkeypatch.setattr(settings, "admin_api_token", "test_p10_admin_token")
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(settings, "offline_test_mode", True)

    def _override_get_db() -> Generator[Session, None, None]:
        with SessionLocal() as db:
            yield db

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client, SessionLocal, {"Authorization": "Bearer test_p10_admin_token"}
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _csrf_token(client: TestClient, headers: dict[str, str]) -> str:
    r = client.get("/inbox", headers=headers)
    assert r.status_code == 200
    tok = client.cookies.get(auth_mod.CSRF_COOKIE_NAME) or ""
    assert tok
    return tok


def _seed_three_zalo_accounts(
    db: Session,
    *,
    perm_levels: tuple[str, str, str] = ("full", "full", "readonly"),
) -> list[tuple[Account, ExternalConnection]]:
    out: list[tuple[Account, ExternalConnection]] = []
    for idx, (uin, label, port, perm) in enumerate(
        [
            ("10001", "Zalo Shop 01", 17890, perm_levels[0]),
            ("10002", "Zalo Shop 02", 17891, perm_levels[1]),
            ("10003", "Zalo Shop 03", 17892, perm_levels[2]),
        ],
        start=1,
    ):
        acc = Account(
            id=f"acc_zalo_{uin}",
            name=label,
            channel_type=ChannelType.ZALO.value,
            status=AccountStatus.ACTIVE.value,
            stop_flag=False,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
        )
        conn = ExternalConnection(
            id=f"conn_ctdo_{uin}",
            connector_type="zalo_ctdozlite",
            label=label,
            account_id=acc.id,
            external_id=uin,
            perm_level=perm,
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps(
                {
                    "api_port": port,
                    "version": "0.2.0-beta",
                    "ctdozlite_version": "0.2.0-beta",
                    "supports_v2_api": True,
                }
            ),
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add_all([acc, conn])
        out.append((acc, conn))
    db.commit()
    return out


def test_three_accounts_same_thread_and_msg_id_never_merge_and_badges(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
) -> None:
    client, SessionLocal, admin_headers = p10_env
    with SessionLocal() as db:
        seeded = _seed_three_zalo_accounts(db)
        # Same customer name, same native thread ID, same external msgId across all 3 accounts,
        # AND missing threadType -> must default to PERSON.
        for acc, conn in seeded:
            res = sync_zalo_messages_to_inbox(
                db,
                connection_id=conn.id,
                raw_messages=[
                    {
                        "threadId": "999888777",
                        "threadName": "Anh Minh",
                        "msgId": "777000111",
                        "isSelf": False,
                        "senderName": "Anh Minh",
                        "text": f"Chao shop tu {conn.label}",
                    }
                ],
                allow_desk_push=True,
            )
            assert res["ok"] is True
            assert res["imported_messages"] == 1

        convs = db.query(Conversation).order_by(Conversation.account_id.asc()).all()
        assert len(convs) == 3
        assert len({c.id for c in convs}) == 3
        assert len({c.external_thread_id for c in convs}) == 3
        assert db.query(Message).count() == 3
        for c in convs:
            ctx = db.get(ConversationContext, c.id)
            assert ctx is not None
            assert ctx.peer_kind == "PERSON"

        # Create a restricted SALE principal who can ONLY see acc_zalo_10001
        _sale_user, _sale_sess, sale_token = create_desk_user(
            db,
            username="sale_only_1",
            display_name="Sale Mot",
            role="SALE",
            allowed_account_ids=["acc_zalo_10001"],
            issue_initial_token=True,
        )
        conv_ids = [c.id for c in convs]

    sale_headers = {"Authorization": f"Bearer {sale_token}"}

    # Desk list & detail: admin sees all 3 distinct sources with verified UINs
    r_list = client.get("/api/desk/v1/threads", headers=admin_headers)
    assert r_list.status_code == 200
    body_list = r_list.json()
    assert len(body_list["threads"]) == 3
    by_acc = {t["account_id"]: t for t in body_list["threads"]}
    for uin, label in [("10001", "Zalo Shop 01"), ("10002", "Zalo Shop 02"), ("10003", "Zalo Shop 03")]:
        row = by_acc[f"acc_zalo_{uin}"]
        sr = row["source_refs"]
        assert sr["connection_id"] == f"conn_ctdo_{uin}"
        assert sr["account_id"] == f"acc_zalo_{uin}"
        assert sr["provider"] == "zalo_ctdozlite"
        assert sr["native_thread_id"] == "999888777"
        assert sr["thread_type"] == "PERSON"
        assert sr["verified"] is True
        assert sr["verified_uin"] == uin
        assert label in sr["badge_text"]
        assert uin in sr["badge_text"]

    # Desk detail & Web detail both carry verified source_refs
    for cid, uin in zip(conv_ids, ["10001", "10002", "10003"], strict=True):
        rd = client.get(f"/api/desk/v1/threads/{cid}/messages", headers=admin_headers)
        assert rd.status_code == 200
        assert rd.json()["conversation"]["source_refs"]["verified_uin"] == uin
        assert rd.json()["conversation"]["source_refs"]["verified"] is True

        rw = client.get(f"/api/chat/{cid}/messages", headers=admin_headers)
        assert rw.status_code == 200
        assert rw.json()["conversation"]["source_refs"]["verified_uin"] == uin
        assert rw.json()["conversation"]["source_refs"]["verified"] is True

    # Web /api/inbox/live also returns 3 distinct threads with verified source_refs
    r_live = client.get("/api/inbox/live", headers=admin_headers)
    assert r_live.status_code == 200
    assert len(r_live.json()["conversations"]) == 3
    assert {c["source_refs"]["verified_uin"] for c in r_live.json()["conversations"]} == {"10001", "10002", "10003"}

    # Restricted SALE only sees acc_zalo_10001 and gets 403 on acc_zalo_10002/10003
    r_sale_list = client.get("/api/desk/v1/threads", headers=sale_headers)
    assert r_sale_list.status_code == 200
    assert [t["account_id"] for t in r_sale_list.json()["threads"]] == ["acc_zalo_10001"]
    assert client.get(f"/api/desk/v1/threads/{conv_ids[0]}/messages", headers=sale_headers).status_code == 200
    assert client.get(f"/api/desk/v1/threads/{conv_ids[1]}/messages", headers=sale_headers).status_code == 403
    assert client.get(f"/api/desk/v1/threads/{conv_ids[2]}/messages", headers=sale_headers).status_code == 403


def test_aba_sequential_send_through_mocked_dispatch_and_receipt(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, SessionLocal, admin_headers = p10_env
    with SessionLocal() as db:
        seeded = _seed_three_zalo_accounts(db, perm_levels=("full", "full", "readonly"))
        conv_by_uin: dict[str, str] = {}
        for _acc, conn in seeded:
            sync_zalo_messages_to_inbox(
                db,
                connection_id=conn.id,
                raw_messages=[
                    {
                        "threadId": "555666777",
                        "threadName": "Khach A/B/A",
                        "msgId": "8880001",
                        "isSelf": False,
                        "senderName": "Khach A/B/A",
                        "text": "Tu van giup em",
                    }
                ],
                allow_desk_push=True,
            )
            conv = db.query(Conversation).filter_by(account_id=conn.account_id).one()
            conv_by_uin[str(conn.external_id)] = conv.id

    dispatched: list[tuple[str, str, str, str]] = []
    receipt_counter = {"n": 0}

    def _fake_dispatch_text(
        db: Session,
        conn: ExternalConnection,
        conv: Conversation,
        text: str,
        origin: str = "HUMAN",
    ) -> dict[str, Any]:
        receipt_counter["n"] += 1
        dispatched.append((conn.id, str(conn.external_id), conv.id, text))
        return {"ok": True, "message_id": f"90000{receipt_counter['n']}"}

    monkeypatch.setattr(ctdozlite, "dispatch_text", _fake_dispatch_text)

    # Sequential A -> B -> A sends, plus legacy readonly C manual send!
    plan = [
        ("10001", "req_aba_a1", "Tra loi tu nick A lan 1"),
        ("10002", "req_aba_b1", "Tra loi tu nick B"),
        ("10001", "req_aba_a2", "Tra loi tu nick A lan 2"),
        ("10003", "req_readonly_c1", "Sale gui thu cong qua nick readonly C"),
    ]
    task_ids: list[str] = []
    for uin, req_id, body_text in plan:
        cid = conv_by_uin[uin]
        r = client.post(
            f"/api/desk/v1/threads/{cid}/send",
            headers=admin_headers,
            json={"text": body_text, "sender_name": "Sale A", "client_request_id": req_id},
        )
        assert r.status_code == 200, r.text
        tid = r.json()["created_task_id"]
        task_ids.append(tid)

        # Idempotent replay with same request_id + same text
        r_rep = client.post(
            f"/api/desk/v1/threads/{cid}/send",
            headers=admin_headers,
            json={"text": body_text, "sender_name": "Sale A", "client_request_id": req_id},
        )
        assert r_rep.status_code == 200
        assert r_rep.json()["action"] == "IDEMPOTENT_REPLAY"
        assert r_rep.json()["created_task_id"] == tid

        # Digest conflict with same request_id + different text -> 409
        r_conf = client.post(
            f"/api/desk/v1/threads/{cid}/send",
            headers=admin_headers,
            json={"text": body_text + " (khac)", "sender_name": "Sale A", "client_request_id": req_id},
        )
        assert r_conf.status_code == 409

        # Execute real worker dispatch tick for that exact account
        with SessionLocal() as db:
            tick = worker_manager.orchestrator.run_account_tick(db, account_id=f"acc_zalo_{uin}")
            assert tick["ok"] is True

    assert dispatched == [
        ("conn_ctdo_10001", "10001", conv_by_uin["10001"], "Tra loi tu nick A lan 1"),
        ("conn_ctdo_10002", "10002", conv_by_uin["10002"], "Tra loi tu nick B"),
        ("conn_ctdo_10001", "10001", conv_by_uin["10001"], "Tra loi tu nick A lan 2"),
        ("conn_ctdo_10003", "10003", conv_by_uin["10003"], "Sale gui thu cong qua nick readonly C"),
    ]

    with SessionLocal() as db:
        for idx, tid in enumerate(task_ids, start=1):
            t = db.get(Task, tid)
            assert t is not None and t.status == TaskStatus.SUCCEEDED.value
            disp = db.query(OutboundDispatch).filter_by(task_id=tid).one()
            assert disp.delivery_status == "sent"
            assert disp.external_msg_id == f"90000{idx}"

    # UNCERTAIN transport outcome blocks subsequent send on same thread
    def _fake_uncertain(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "uncertain": True, "error": "CTDOZLITE_UNCONFIRMED"}

    monkeypatch.setattr(ctdozlite, "dispatch_text", _fake_uncertain)
    r_u = client.post(
        f"/api/desk/v1/threads/{conv_by_uin['10001']}/send",
        headers=admin_headers,
        json={"text": "Tin se bi uncertain", "sender_name": "Sale A", "client_request_id": "req_unc_1"},
    )
    assert r_u.status_code == 200
    with SessionLocal() as db:
        worker_manager.orchestrator.run_account_tick(db, account_id="acc_zalo_10001")
        t_u = db.get(Task, r_u.json()["created_task_id"])
        assert t_u is not None and t_u.status == TaskStatus.UNCERTAIN.value

    r_blocked = client.post(
        f"/api/desk/v1/threads/{conv_by_uin['10001']}/send",
        headers=admin_headers,
        json={"text": "Thu gui them khi dang uncertain", "sender_name": "Sale A", "client_request_id": "req_unc_2"},
    )
    assert r_blocked.status_code == 409


def test_stale_rebound_disabled_source_fails_closed_everywhere(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, SessionLocal, admin_headers = p10_env
    csrf = _csrf_token(client, admin_headers)
    with SessionLocal() as db:
        seeded = _seed_three_zalo_accounts(db)
        convs: dict[str, str] = {}
        for _acc, conn in seeded:
            sync_zalo_messages_to_inbox(
                db,
                connection_id=conn.id,
                raw_messages=[
                    {
                        "threadId": "444333222",
                        "threadName": "Khach Guard",
                        "msgId": "5550001",
                        "isSelf": False,
                        "text": "Hoi gia",
                    }
                ],
                allow_desk_push=True,
            )
            conv = db.query(Conversation).filter_by(account_id=conn.account_id).one()
            convs[str(conn.external_id)] = conv.id

        # 1. Disable conn_ctdo_10002
        c2 = db.get(ExternalConnection, "conn_ctdo_10002")
        assert c2 is not None
        c2.enabled = False
        # 2. Rebind conn_ctdo_10003 to acc_zalo_10001 (stale/wrong account binding!)
        c3 = db.get(ExternalConnection, "conn_ctdo_10003")
        assert c3 is not None
        c3.account_id = "acc_zalo_10001"
        db.commit()

    # Desk detail exposes verified=False and verified_uin=None on disabled & rebound connections
    for uin in ("10002", "10003"):
        rd = client.get(f"/api/desk/v1/threads/{convs[uin]}/messages", headers=admin_headers)
        assert rd.status_code == 200
        sr = rd.json()["conversation"]["source_refs"]
        assert sr["verified"] is False
        assert sr["verified_uin"] is None
        assert rd.json()["conversation"]["capabilities"]["send_text"] is False

        # Desk send fails closed (403)
        rs = client.post(
            f"/api/desk/v1/threads/{convs[uin]}/send",
            headers=admin_headers,
            json={"text": "Khong duoc gui", "client_request_id": f"req_blk_{uin}"},
        )
        assert rs.status_code == 403

        # Web human-reply fails closed (403)
        rw = client.post(
            f"/api/chat/{convs[uin]}/human-reply",
            headers={**admin_headers, "Accept": "application/json"},
            data={"csrf_token": csrf, "reply_text": "Khong duoc gui web"},
        )
        assert rw.status_code == 403

    # Even if a task was already queued BEFORE a connection got rebound, worker dispatch fails closed
    called_transport = {"count": 0}

    def _must_not_call(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        called_transport["count"] += 1
        return {"ok": True, "message_id": "999"}

    monkeypatch.setattr(ctdozlite, "dispatch_text", _must_not_call)
    with SessionLocal() as db:
        stale_task = Task(
            id="task_stale_rebound_1",
            type=TaskType.MESSENGER_SEND.value,
            account_id="acc_zalo_10003",
            conversation_id=convs["10003"],
            origin="HUMAN",
            status=TaskStatus.PENDING.value,
            idempotency_key="stale_rebound_key_1",
            payload_json=json.dumps(
                {
                    "external_thread_id": "zalo:conn_ctdo_10003:444333222",
                    "text": "Tin cu truoc khi doi lien ket",
                }
            ),
            created_at=utcnow(),
        )
        db.add(stale_task)
        db.commit()
        worker_manager.orchestrator.run_account_tick(db, account_id="acc_zalo_10003")
        t_after = db.get(Task, "task_stale_rebound_1")
        assert t_after is not None
        assert t_after.status == TaskStatus.FAILED.value
        assert "ZALO_SOURCE_BINDING_MISMATCH" in (t_after.error_message or "")
    assert called_transport["count"] == 0

    # Relay lease also refuses to lease a task whose external_thread_id pins a different connection
    with SessionLocal() as db:
        wrong_conn_task = Task(
            id="task_relay_wrong_conn",
            type=TaskType.MESSENGER_SEND.value,
            account_id="acc_zalo_10001",
            conversation_id=convs["10001"],
            origin="HUMAN",
            status=TaskStatus.PENDING.value,
            idempotency_key="relay_wrong_conn_key",
            payload_json=json.dumps(
                {
                    "external_thread_id": "zalo:conn_ctdo_99999:444333222",
                    "text": "Wrong conn task",
                }
            ),
            created_at=utcnow(),
        )
        db.add(wrong_conn_task)
        db.commit()
    r_lease = client.post(
        "/api/desk/v1/zalo/outbound-lease",
        headers=admin_headers,
        json={"uin": "10001", "lease_seconds": 30},
    )
    assert r_lease.status_code == 200
    assert r_lease.json()["leased"] is None


def test_30s_disconnect_page_boundaries_filtered_views_retention_holes_and_tailer(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
) -> None:
    client, SessionLocal, admin_headers = p10_env
    with SessionLocal() as db:
        _seed_three_zalo_accounts(db)
        _u, _s, sale_a_token = create_desk_user(
            db,
            username="sale_sync_a",
            display_name="Sale Sync A",
            role="SALE",
            allowed_account_ids=["acc_zalo_10001"],
            issue_initial_token=True,
        )
        # Seed 10 events across acc_zalo_10001 (A) and acc_zalo_10002 (B),
        # with 4 consecutive B events in the middle to force an empty permission-filtered page.
        db.execute(delete(DeskSyncEvent))
        db.commit()
        base_t = utcnow() - timedelta(seconds=30)
        seq_accounts = [
            "acc_zalo_10001",
            "acc_zalo_10002",
            "acc_zalo_10002",
            "acc_zalo_10002",
            "acc_zalo_10002",
            "acc_zalo_10002",
            "acc_zalo_10001",
            "acc_zalo_10001",
            "acc_zalo_10001",
            "acc_zalo_10002",
        ]
        cursors: list[int] = []
        for idx, acc_id in enumerate(seq_accounts):
            ev = record_desk_sync_event(
                db,
                event_type="message.created",
                conversation_id=f"conv_{acc_id}",
                account_id=acc_id,
                entity_id=f"msg_{idx}",
                source="disconnect_30s",
                payload={"idx": idx, "account_id": acc_id},
                commit=False,
            )
            row = db.get(DeskSyncEvent, ev["cursor"])
            assert row is not None
            row.created_at = base_t + timedelta(seconds=idx * 3)
            cursors.append(ev["cursor"])
        db.commit()

    sale_a_headers = {"Authorization": f"Bearer {sale_a_token}"}

    # Drain /api/desk/v1/sync with limit=3 for restricted Sale A (must drain empty B-only page!)
    after = 0
    seen_a_cursors: list[int] = []
    saw_empty_has_more_page = False
    pages = 0
    while True:
        pages += 1
        assert pages <= 10
        r = client.get(
            f"/api/desk/v1/sync?after_cursor={after}&limit=3",
            headers=sale_a_headers,
        )
        assert r.status_code == 200
        body = r.json()
        assert body["resync_required"] is False
        assert body["filtered"] is False
        assert body["retention_coverage"]["available_event_count"] == 10
        assert body["retention_coverage"]["measured_retention_seconds"] == pytest.approx(27.0, abs=0.5)
        assert body["retention_coverage"]["measured_events_per_minute"] is not None
        if not body["events"] and body["has_more"]:
            saw_empty_has_more_page = True
        for ev in body["events"]:
            assert ev["account_id"] == "acc_zalo_10001"
            seen_a_cursors.append(ev["cursor"])
        assert body["next_cursor"] >= after
        after = body["next_cursor"]
        if not body["has_more"]:
            break

    assert saw_empty_has_more_page is True
    expected_a = [c for c, a in zip(cursors, seq_accounts, strict=True) if a == "acc_zalo_10001"]
    assert seen_a_cursors == expected_a

    # SSE reconnect with limit=3:
    # 1) When replayed_events is non-empty and has_more=True, init `id:` MUST stay at client_cursor (0),
    #    NOT jump to next_cursor or latest_cursor, so a disconnect right after init replays page 1.
    r_sse = client.get("/api/desk/v1/stream?once=true&after_cursor=0&limit=3", headers=admin_headers)
    assert r_sse.status_code == 200
    sse_lines = r_sse.text.splitlines()
    id_lines = [ln[4:].strip() for ln in sse_lines if ln.startswith("id: ")]
    data_lines = [ln[6:] for ln in sse_lines if ln.startswith("data: ")]
    init_evt = json.loads(data_lines[0])
    assert init_evt["has_more"] is True
    assert init_evt["next_cursor"] == cursors[2]
    assert init_evt["replay_count"] == 3
    assert id_lines[0] == "0"
    assert id_lines[1:4] == [str(cursors[0]), str(cursors[1]), str(cursors[2])]

    # 2) When replayed_events is empty (permission-filtered page for Sale A) and has_more=True,
    #    init `id:` MUST be next_cursor (cursors[5]), NOT latest_cursor (cursors[9]).
    r_sse_perm = client.get(
        f"/api/desk/v1/stream?once=true&after_cursor={cursors[2]}&limit=3",
        headers=sale_a_headers,
    )
    assert r_sse_perm.status_code == 200
    perm_lines = r_sse_perm.text.splitlines()
    perm_ids = [ln[4:].strip() for ln in perm_lines if ln.startswith("id: ")]
    perm_init = json.loads([ln[6:] for ln in perm_lines if ln.startswith("data: ")][0])
    assert perm_init["has_more"] is True
    assert perm_init["replay_count"] == 0
    assert perm_init["next_cursor"] == cursors[5]
    assert perm_ids == [str(cursors[5])]
    assert perm_ids[0] != str(cursors[-1])

    # Filtered view (/sync?account_id=acc_zalo_10001) marks filtered=True and does not discard B events
    r_filt = client.get("/api/desk/v1/sync?after_cursor=0&account_id=acc_zalo_10001", headers=admin_headers)
    assert r_filt.status_code == 200
    assert r_filt.json()["filtered"] is True
    assert [e["cursor"] for e in r_filt.json()["events"]] == expected_a
    r_unfilt = client.get("/api/desk/v1/sync?after_cursor=0", headers=admin_headers)
    assert len(r_unfilt.json()["events"]) == 10

    # Cursor ahead -> resync_required
    r_ahead = client.get(f"/api/desk/v1/sync?after_cursor={cursors[-1] + 50}", headers=admin_headers)
    assert r_ahead.status_code == 200
    assert r_ahead.json()["resync_required"] is True
    assert r_ahead.json()["resync_reason"] == "CURSOR_AHEAD_OF_SERVER"

    # Bootstrap surfaces measured retention coverage (health preserves strict wire keys)
    r_boot = client.get("/api/desk/v1/bootstrap", headers=admin_headers)
    assert r_boot.status_code == 200
    assert r_boot.json()["sync_retention_coverage"]["available_event_count"] == 10
    r_health = client.get("/api/desk/v1/health", headers=admin_headers)
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True

    # Retention across cursor holes: delete 3 interior cursors (holes) and add 4 more -> total 11 rows.
    # Pruning with keep_last=10 must delete ONLY 1 oldest committed row, NOT miscalculate from cursor span!
    with SessionLocal() as db:
        db.execute(delete(DeskSyncEvent).where(DeskSyncEvent.cursor.in_([cursors[2], cursors[3], cursors[4]])))
        for extra in range(4):
            record_desk_sync_event(
                db,
                event_type="thread.updated",
                conversation_id="conv_hole",
                account_id="acc_zalo_10001",
                entity_id=f"extra_{extra}",
                source="hole_test",
                payload={"extra": extra},
                commit=False,
            )
        db.commit()
        deleted = prune_desk_sync_events(db, keep_last=10, commit=True)
        assert deleted == 1
        state = get_sync_cursor_state(db)
        assert state.available_event_count == 10
        assert state.pruned_through_cursor == cursors[0]

        # Expired retention behind pruned_through_cursor -> resync_required
        expired = fetch_desk_sync_events(db, after_cursor=0)
        assert expired["resync_required"] is True
        assert expired["resync_reason"] == "CURSOR_PRUNED_BEHIND_RETENTION"

        # Exact pruned_through_cursor -> NOT resync_required, delivers remaining rows
        exact = fetch_desk_sync_events(db, after_cursor=state.pruned_through_cursor)
        assert exact["resync_required"] is False
        assert len(exact["events"]) == 10

        # Split-process DeskSyncDbTailer picks up newly committed rows
        tailer = DeskSyncDbTailer(session_factory=SessionLocal)
        tailer.seed_cursor()
        record_desk_sync_event(
            db,
            event_type="thread.updated",
            conversation_id="conv_tail",
            account_id="acc_zalo_10001",
            entity_id="tail_1",
            source="worker_proc",
            payload={"tail": True},
            commit=True,
            defer_broadcast=False,
        )
        assert tailer.poll_once() == 1
        assert tailer.poll_once() == 0


def test_duplicate_and_out_of_order_delivery_convergence(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
) -> None:
    _client, SessionLocal, _admin_headers = p10_env
    with SessionLocal() as db:
        _seed_three_zalo_accounts(db)
        conv = Conversation(
            id="conv_deliv_1",
            channel_type=ChannelType.ZALO.value,
            account_id="acc_zalo_10001",
            external_thread_id="zalo:conn_ctdo_10001:12345",
            customer_name="Khach Deliv",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        task = Task(
            id="task_deliv_1",
            type=TaskType.MESSENGER_SEND.value,
            account_id="acc_zalo_10001",
            conversation_id=conv.id,
            origin="HUMAN",
            status=TaskStatus.SENDING.value,
            idempotency_key="deliv_key_1",
            payload_json=json.dumps({"local_message_id": "msg_deliv_1"}),
            created_at=utcnow(),
        )
        disp = OutboundDispatch(
            dispatch_id="disp_deliv_1",
            task_id=task.id,
            account_id=task.account_id,
            channel_type=ChannelType.ZALO.value,
            source_id="br:zalo:task_deliv_1",
            delivery_status="sending",
            created_at=utcnow(),
        )
        db.add_all([conv, task, disp])
        db.commit()

        # Transition to sent with valid receipt
        r1 = apply_late_delivery_update(
            db, task_id=task.id, delivery_status="sent", external_msg_id="rcpt_100", commit=True
        )
        assert r1["ok"] is True and r1["updated"] is True

        # Duplicate sent -> idempotent no-op
        r_dup = apply_late_delivery_update(
            db, task_id=task.id, delivery_status="sent", external_msg_id="rcpt_100", commit=True
        )
        assert r_dup["ok"] is True and r_dup["updated"] is False

        # Out-of-order stale sending or failed -> ignored monotonically
        r_stale = apply_late_delivery_update(
            db, task_id=task.id, delivery_status="sending", commit=True
        )
        assert r_stale["ok"] is True and r_stale["updated"] is False
        assert r_stale["reason"] == "IGNORED_STALE_REGRESSION"

        r_fail = apply_late_delivery_update(
            db, task_id=task.id, delivery_status="failed", error_message="late timeout", commit=True
        )
        assert r_fail["ok"] is True and r_fail["updated"] is False
        assert r_fail["reason"] == "ALREADY_HAS_RECEIPT"


def test_empty_zalo_db_missing_conn_null_status_and_swapped_account_fail_closed(
    p10_env: tuple[TestClient, sessionmaker[Session], dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2/B3 regression: zero-connection DB, NULL/non-CONNECTED status, and swapped account never dispatch."""
    from types import SimpleNamespace

    from app.connectors import zalo_mcp

    client, SessionLocal, admin_headers = p10_env
    csrf = _csrf_token(client, admin_headers)

    transport_calls: list[str] = []

    def _forbidden_cli(*_args: Any, **_kwargs: Any) -> tuple[bool, Any, str]:
        transport_calls.append("cli")
        return True, {"msgId": "999999"}, ""

    def _forbidden_live(**_kwargs: Any) -> dict[str, Any]:
        transport_calls.append("live")
        return {"ok": True, "data": {"msgId": "999999"}}

    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", _forbidden_cli)
    monkeypatch.setattr(zalo_mcp.zalo_live_pool, "send_message_live", _forbidden_live)

    img = tmp_path / "strict_guard.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    with SessionLocal() as db:
        # Ensure 0 ExternalConnection rows in DB (empty Zalo database!)
        assert db.query(ExternalConnection).count() == 0

        acc = Account(
            id="acc_zalo_orphan",
            name="Zalo Orphan",
            channel_type=ChannelType.ZALO.value,
            status=AccountStatus.ACTIVE.value,
            stop_flag=False,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
        )
        conv = Conversation(
            id="conv_zalo_orphan",
            channel_type=ChannelType.ZALO.value,
            account_id=acc.id,
            external_thread_id="zalo:conn_deleted_sole:123456",
            customer_name="Khach Deleted Conn",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        task = Task(
            id="task_zalo_deleted_sole",
            type=TaskType.MESSENGER_SEND.value,
            account_id=acc.id,
            conversation_id=conv.id,
            origin="HUMAN",
            status=TaskStatus.PENDING.value,
            idempotency_key="idem_deleted_sole",
            payload_json=json.dumps({"external_thread_id": conv.external_thread_id, "text": "Must not send"}),
            created_at=utcnow(),
        )
        db.add_all([acc, conv, task])
        db.commit()

        # 1) Worker dispatch with 0 ExternalConnection rows in DB MUST fail closed
        tick = worker_manager.orchestrator.run_account_tick(db, account_id=acc.id)
        assert tick["ok"] is False
        db.refresh(task)
        assert task.status == TaskStatus.FAILED.value
        assert "ZALO_SOURCE_BINDING_MISMATCH" in (task.error_message or "")
        assert transport_calls == []

        # 2) Direct zalo_send_message / zalo_send_image with NULL or non-CONNECTED status MUST fail closed
        for bad_status in (None, "", "NEEDS_QR", "ERROR"):
            bad_conn = SimpleNamespace(
                id="conn_bad_status",
                home_dir="unused",
                perm_level="full",
                account_id=acc.id,
                status=bad_status,
            )
            monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *_a, _c=bad_conn: (_c, ""))
            r_txt = zalo_mcp.zalo_send_message(
                db, thread_id="123456", message="Blocked", connection_id="conn_bad_status", expected_account_id=acc.id
            )
            assert r_txt["ok"] is False
            assert "ZALO_CONNECTION_NOT_CONNECTED" in str(r_txt.get("error") or "")
            r_img = zalo_mcp.zalo_send_image(
                db, thread_id="123456", image_path=img, connection_id="conn_bad_status", expected_account_id=acc.id
            )
            assert r_img["ok"] is False
            assert "ZALO_CONNECTION_NOT_CONNECTED" in str(r_img.get("error") or "")

        # 3) Swapped expected_account_id MUST fail closed on both text and image
        good_conn = SimpleNamespace(
            id="conn_other_acc",
            home_dir="unused",
            perm_level="full",
            account_id="acc_other",
            status="CONNECTED",
        )
        monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *_a: (good_conn, ""))
        r_swap_t = zalo_mcp.zalo_send_message(
            db, thread_id="123456", message="Blocked swap", connection_id="conn_other_acc", expected_account_id=acc.id
        )
        assert r_swap_t["ok"] is False and "ZALO_SOURCE_BINDING_MISMATCH" in str(r_swap_t.get("error") or "")
        r_swap_i = zalo_mcp.zalo_send_image(
            db, thread_id="123456", image_path=img, connection_id="conn_other_acc", expected_account_id=acc.id
        )
        assert r_swap_i["ok"] is False and "ZALO_SOURCE_BINDING_MISMATCH" in str(r_swap_i.get("error") or "")
        assert transport_calls == []

    # 4) Web /api/chat/{id}/human-reply with 0 ExternalConnection rows MUST fail closed (403)
    r_web = client.post(
        "/api/chat/conv_zalo_orphan/human-reply",
        headers={**admin_headers, "Accept": "application/json"},
        data={"csrf_token": csrf, "reply_text": "Must fail closed on empty Zalo DB"},
    )
    assert r_web.status_code == 403
    assert transport_calls == []


def test_web_inbox_js_clears_composer_source_badge_on_switch_and_error() -> None:
    """B4 JS DOM regression: execute app.js inbox composer logic in Node with a minimal DOM mock."""
    import subprocess

    app_js = Path(__file__).resolve().parents[1] / "app" / "web" / "static" / "app.js"
    assert app_js.is_file()
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const appJsPath = process.argv[1];
const src = fs.readFileSync(appJsPath, 'utf8');

// Verify source-badge clearing & stale-send guard invariants in app.js
if (!src.includes('renderComposerSourceBadge(null, "")')) {
  throw new Error('Missing renderComposerSourceBadge(null, "") clear calls');
}
if (!src.includes('loadedConvMeta.source_refs.verified !== false')) {
  throw new Error('Missing verified source guard in isConvReadyForSend');
}

// Simulate the exact state transitions extracted from app.js
function makeEl(id) {
  const classes = new Set();
  const attrs = new Map();
  return {
    id,
    hidden: true,
    disabled: true,
    textContent: '',
    value: '',
    classList: {
      add(...names) { names.forEach(name => classes.add(name)); },
      remove(...names) { names.forEach(name => classes.delete(name)); },
      toggle(cls, force) { if (force) classes.add(cls); else classes.delete(cls); },
      contains(cls) { return classes.has(cls); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) || ''; },
  };
}

const badge = makeEl('pk-composer-source-badge');
const sendBtn = makeEl('pk-live-send-btn');
const replyInput = makeEl('pk-live-reply-input');

const mBadge = src.match(/const renderComposerSourceBadge = [\s\S]*?\n    \};/);
const mReady = src.match(/const isConvReadyForSend = [\s\S]*?;/);
if (!mBadge || !mReady) throw new Error('Could not extract composer helpers from app.js');

const ctx = {
  pkComposerSourceBadge: badge,
  loadedConvId: '',
  loadedConvMeta: null,
  selectedConvId: '',
};
vm.runInNewContext(
  `var renderComposerSourceBadge, isConvReadyForSend;\n` +
  mBadge[0].replace('const renderComposerSourceBadge =', 'renderComposerSourceBadge =') + '\n' +
  mReady[0].replace('const isConvReadyForSend =', 'isConvReadyForSend ='),
  ctx
);

// 1) Conv A loaded with verified source -> badge visible, send ready
ctx.selectedConvId = 'conv_a';
ctx.loadedConvId = 'conv_a';
ctx.loadedConvMeta = {
  id: 'conv_a',
  ctdozlite_mode: 'text',
  source_refs: { verified: true, badge_text: 'Zalo · Shop 01 · UIN 10001' },
};
ctx.renderComposerSourceBadge(ctx.loadedConvMeta.source_refs, '');
if (badge.hidden || !badge.textContent.includes('UIN 10001') || !ctx.isConvReadyForSend('conv_a')) {
  throw new Error('Conv A should show verified badge and allow send');
}

ctx.composerMode = 'note';
ctx.renderComposerSourceBadge(ctx.loadedConvMeta.source_refs, '');
if (!badge.classList.contains('is-internal-note-badge') || badge.classList.contains('is-verified')) {
  throw new Error('Internal notes must not display a customer transport badge');
}
ctx.composerMode = 'reply';
// 2) Switch to Conv B (before load finishes) -> badge cleared, send blocked
ctx.selectedConvId = 'conv_b';
ctx.loadedConvId = '';
ctx.loadedConvMeta = null;
ctx.renderComposerSourceBadge(null, '');
if (!badge.hidden || badge.textContent !== '' || ctx.isConvReadyForSend('conv_b')) {
  throw new Error('Switch to Conv B must clear badge and block send');
}

// 3) Conv B loads unverified/disabled source -> warning badge shown, send blocked
ctx.loadedConvId = 'conv_b';
ctx.loadedConvMeta = {
  id: 'conv_b',
  ctdozlite_mode: 'disabled',
  source_refs: { verified: false, badge_text: 'Zalo · Shop 02 (chưa xác minh nguồn)' },
};
ctx.renderComposerSourceBadge(ctx.loadedConvMeta.source_refs, 'Kết nối đã tắt');
if (badge.hidden || !badge.classList.contains('is-unverified') || ctx.isConvReadyForSend('conv_b')) {
  throw new Error('Unverified Conv B must show warning badge and block send');
}
console.log('WEB_COMPOSER_DOM_OK');
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(app_js)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node DOM test failed: {proc.stderr}\n{proc.stdout}"
    assert "WEB_COMPOSER_DOM_OK" in proc.stdout

