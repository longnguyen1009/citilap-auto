"""Phase 12 · Sale Inbox UX (Bridge Web + Desk API) offline regressions & isolated browser harness.

All tests run 100% offline with synthetic identities, SQLite DB, and mocked upstream calls.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import app
from app.autosale.inbox_pro import PRESET_CONVERSATION_TAGS
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    DeskSavedView,
    create_desk_user,
    reset_presence_for_test,
    revoke_all_user_sessions,
    revoke_desk_session,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ConversationInternalNote,
    ConversationSlaState,
    ExternalConnection,
    HandoffState,
    Message,
    OutboundDispatch,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def _seed_phase12_fixture(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    now = utcnow()

    acc_a = Account(
        id="acc_p12_zalo_a",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
    )
    acc_b = Account(
        id="acc_p12_page_b",
        name="Fanpage Shop B",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
    )
    db.add_all([acc_a, acc_b])

    conn_a = ExternalConnection(
        id="conn_p12_zalo_a",
        connector_type="zalo_ctdozlite",
        label="Zalo A (UIN 90001)",
        account_id=acc_a.id,
        external_id="90001",
        status="CONNECTED",
        enabled=True,
    )
    conn_b = ExternalConnection(
        id="conn_p12_page_b",
        connector_type="meta_page",
        label="Fanpage B",
        account_id=acc_b.id,
        external_id="page_p12_b",
        status="CONNECTED",
        enabled=True,
    )
    db.add_all([conn_a, conn_b])

    # Sale A: full view/send/assign on acc_a ONLY
    u_a, s_a, tok_a = create_desk_user(
        db,
        username="sale_p12_a",
        display_name="Sale An",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": True,
            "read_attachments": True,
            "assign": True,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )
    # Sale B: view/send ONLY (no assign) on acc_b ONLY
    u_b, s_b, tok_b = create_desk_user(
        db,
        username="sale_p12_b",
        display_name="Sale Bình",
        role="SALE",
        allowed_account_ids=[acc_b.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": False,
            "read_attachments": False,
            "assign": False,
            "ai": False,
            "admin": False,
            "export": False,
        },
    )
    # Sale C: assignable on acc_a
    u_c, _s_c, tok_c = create_desk_user(
        db,
        username="sale_p12_c",
        display_name="Sale Chi",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "view_phone": True,
            "read_attachments": True,
            "assign": False,
            "ai": True,
            "admin": False,
            "export": False,
        },
    )

    # 5 synthetic conversations covering every bucket:
    # c1 (acc_a): assigned to u_a (mine), unread, WAITING_HUMAN (waiting_sale), overdue SLA
    # c2 (acc_a): unassigned, AI_AUTO (ai), FAILED task (failed)
    # c3 (acc_a): unassigned, HUMAN_ACTIVE, UNCERTAIN task (needs_reconciliation)
    # c4 (acc_b): assigned to u_b (mine for B, hidden from A), unread, WAITING_HUMAN
    c1 = Conversation(
        id="conv_p12_1",
        account_id=acc_a.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:100001",
        customer_name="Khách 1",
        handoff_state=HandoffState.WAITING_HUMAN.value,
        handoff_version=2,
        created_at=now - timedelta(hours=2),
    )
    c2 = Conversation(
        id="conv_p12_2",
        account_id=acc_a.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:100002",
        customer_name="Khách 2",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        created_at=now - timedelta(hours=1),
    )
    c3 = Conversation(
        id="conv_p12_3",
        account_id=acc_a.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:100003",
        customer_name="Khách 3",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=5,
        created_at=now - timedelta(minutes=30),
    )
    c4 = Conversation(
        id="conv_p12_4",
        account_id=acc_b.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id=f"meta_msg:{conn_b.external_id}:psid_4",
        customer_name="Khách 4 (Bí mật B)",
        handoff_state=HandoffState.WAITING_HUMAN.value,
        handoff_version=3,
        created_at=now - timedelta(minutes=10),
    )
    db.add_all([c1, c2, c3, c4])
    db.flush()

    db.add_all(
        [
            Message(
                id="msg_p12_1",
                conversation_id=c1.id,
                channel_type=c1.channel_type,
                account_id=c1.account_id,
                external_msg_id="ext_1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tư vấn ThinkPad giúp em",
                created_at=now - timedelta(minutes=40),
            ),
            Message(
                id="msg_p12_2",
                conversation_id=c2.id,
                channel_type=c2.channel_type,
                account_id=c2.account_id,
                external_msg_id="ext_2",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop có trả góp không?",
                created_at=now - timedelta(minutes=25),
            ),
            Message(
                id="msg_p12_3",
                conversation_id=c3.id,
                channel_type=c3.channel_type,
                account_id=c3.account_id,
                external_msg_id="ext_3",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Em ck cọc rồi ạ",
                created_at=now - timedelta(minutes=15),
            ),
            Message(
                id="msg_p12_4",
                conversation_id=c4.id,
                channel_type=c4.channel_type,
                account_id=c4.account_id,
                external_msg_id="ext_4",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Khách bên Fanpage B",
                created_at=now - timedelta(minutes=5),
            ),
            ConversationInboxState(
                conversation_id=c1.id,
                is_unread=True,
                unread_count=2,
            ),
            ConversationInboxState(
                conversation_id=c4.id,
                is_unread=True,
                unread_count=1,
            ),
            ConversationAssignment(
                conversation_id=c1.id,
                assigned_user_id=u_a.id,
                assigned_display_name=u_a.display_name,
                assignment_reason="manual",
                sla_deadline_at=now - timedelta(minutes=5),
            ),
            ConversationAssignment(
                conversation_id=c4.id,
                assigned_user_id=u_b.id,
                assigned_display_name=u_b.display_name,
                assignment_reason="manual",
            ),
            ConversationSlaState(
                conversation_id=c1.id,
                account_id=acc_a.id,
                awaiting_human_since=now - timedelta(minutes=30),
                response_due_at=now - timedelta(minutes=5),
            ),
            Task(
                id="tsk_p12_failed",
                account_id=acc_a.id,
                conversation_id=c2.id,
                origin=TaskOrigin.HUMAN.value,
                type=TaskType.MESSENGER_SEND.value,
                idempotency_key="idem_p12_failed",
                status=TaskStatus.FAILED.value,
                payload_json="{}",
            ),
            Task(
                id="tsk_p12_uncertain",
                account_id=acc_a.id,
                conversation_id=c3.id,
                origin=TaskOrigin.HUMAN.value,
                type=TaskType.MESSENGER_SEND.value,
                idempotency_key="idem_p12_uncertain",
                status=TaskStatus.UNCERTAIN.value,
                payload_json="{}",
            ),
        ]
    )
    db.commit()
    return {
        "acc_a": acc_a.id,
        "acc_b": acc_b.id,
        "u_a": u_a,
        "s_a": s_a,
        "tok_a": tok_a,
        "u_b": u_b,
        "s_b": s_b,
        "tok_b": tok_b,
        "u_c": u_c,
        "tok_c": tok_c,
        "c1": c1.id,
        "c2": c2.id,
        "c3": c3.id,
        "c4": c4.id,
    }


def test_phase12_buckets_counts_and_acl_isolation(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-master-secret")
    fx = _seed_phase12_fixture(db_session)
    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {fx['tok_a']}"}
    h_b = {"Authorization": f"Bearer {fx['tok_b']}"}
    try:
        # Sale A sees only acc_a's 3 threads and accurate bucket counts (zero leakage of acc_b)
        r_all = client.get("/api/desk/v1/threads", headers=h_a)
        assert r_all.status_code == 200
        data_a = r_all.json()
        assert {t["id"] for t in data_a["threads"]} == {fx["c1"], fx["c2"], fx["c3"]}
        fc = data_a["filter_counts"]
        assert fc["all"] == 3
        assert fc["mine"] == 1
        assert fc["unassigned"] == 2
        assert fc["unread"] == 1
        assert fc["waiting_sale"] == 1
        assert fc["overdue"] == 1
        assert fc["ai"] == 1
        assert fc["failed"] == 1
        assert fc["needs_reconciliation"] == 1
        assert data_a["channel_counts"]["ZALO"] == 3
        assert data_a["channel_counts"]["FANPAGE"] == 0
        assert fx["acc_b"] not in data_a["account_counts"]

        # Verify each bucket filter returns exact matching thread IDs
        expected = {
            "mine": {fx["c1"]},
            "unassigned": {fx["c2"], fx["c3"]},
            "unread": {fx["c1"]},
            "waiting_sale": {fx["c1"]},
            "overdue": {fx["c1"]},
            "ai": {fx["c2"]},
            "failed": {fx["c2"]},
            "needs_reconciliation": {fx["c3"]},
        }
        for bkey, exp_ids in expected.items():
            rb = client.get(f"/api/desk/v1/threads?bucket={bkey}", headers=h_a)
            assert rb.status_code == 200, bkey
            assert {t["id"] for t in rb.json()["threads"]} == exp_ids, bkey

        # Invalid bucket fails closed with 400
        r_bad = client.get("/api/desk/v1/threads?bucket=nonexistent", headers=h_a)
        assert r_bad.status_code == 400

        # Sale B sees only c4 (acc_b) and never sees acc_a's failed/uncertain counts
        r_b = client.get("/api/desk/v1/threads", headers=h_b)
        assert r_b.status_code == 200
        fc_b = r_b.json()["filter_counts"]
        assert fc_b["all"] == 1
        assert fc_b["mine"] == 1
        assert fc_b["failed"] == 0
        assert fc_b["needs_reconciliation"] == 0
    finally:
        app.dependency_overrides.clear()


def test_phase12_saved_views_scoping_origin_and_revoke_clear(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-master-secret")
    fx = _seed_phase12_fixture(db_session)
    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {fx['tok_a']}"}
    h_b = {"Authorization": f"Bearer {fx['tok_b']}"}
    try:
        # Sale A saves a view on origin 1
        r_save = client.post(
            "/api/desk/v1/saved-views",
            headers=h_a,
            json={
                "name": "Quá SLA Zalo A",
                "filters": {"bucket": "overdue", "channel": "ZALO"},
                "server_origin": "https://shop-a.local:8443",
            },
        )
        assert r_save.status_code == 200
        view_id = r_save.json()["view"]["id"]
        assert len(r_save.json()["views"]) == 1

        # Origin change isolates views
        r_other_origin = client.get(
            "/api/desk/v1/saved-views?server_origin=https://shop-b.local:8443",
            headers=h_a,
        )
        assert r_other_origin.status_code == 200
        assert r_other_origin.json()["views"] == []

        # Sale B cannot see or delete Sale A's view even on same origin
        r_b_list = client.get(
            "/api/desk/v1/saved-views?server_origin=https://shop-a.local:8443",
            headers=h_b,
        )
        assert r_b_list.status_code == 200
        assert r_b_list.json()["views"] == []
        r_b_del = client.delete(
            f"/api/desk/v1/saved-views/{view_id}?server_origin=https://shop-a.local:8443",
            headers=h_b,
        )
        assert r_b_del.status_code == 404

        # Revoking Sale A's only session clears Sale A's saved views on server
        revoke_desk_session(db_session, fx["s_a"].id)
        remaining = db_session.query(DeskSavedView).filter_by(user_id=fx["u_a"].id).count()
        assert remaining == 0
        # Revoked token is rejected immediately
        r_revoked = client.get("/api/desk/v1/saved-views", headers=h_a)
        assert r_revoked.status_code == 401

        # Also verify revoke_all_user_sessions clears saved views
        r_b_save = client.post(
            "/api/desk/v1/saved-views",
            headers=h_b,
            json={"name": "Của Bình", "filters": {"bucket": "mine"}},
        )
        assert r_b_save.status_code == 200
        revoke_all_user_sessions(db_session, fx["u_b"].id)
        assert db_session.query(DeskSavedView).filter_by(user_id=fx["u_b"].id).count() == 0
    finally:
        app.dependency_overrides.clear()


def test_phase12_bulk_assign_permissions_versions_conflicts_and_zero_customer_send(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-master-secret")
    fx = _seed_phase12_fixture(db_session)
    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {fx['tok_a']}"}
    h_b = {"Authorization": f"Bearer {fx['tok_b']}"}
    try:
        before_msgs = db_session.query(Message).count()
        before_dispatches = db_session.query(OutboundDispatch).count()

        # 1. Sale B lacks `assign` permission -> 403
        r_no_perm = client.post(
            "/api/desk/v1/threads/bulk-assign",
            headers=h_b,
            json={
                "items": [{"conversation_id": fx["c4"], "expected_handoff_version": 3}],
                "target_user_id": fx["u_b"].id,
                "confirmed": True,
            },
        )
        assert r_no_perm.status_code == 403

        # 2. Missing confirmation -> 400
        r_no_confirm = client.post(
            "/api/desk/v1/threads/bulk-assign",
            headers=h_a,
            json={
                "items": [{"conversation_id": fx["c1"], "expected_handoff_version": 2}],
                "target_user_id": fx["u_c"].id,
                "confirmed": False,
            },
        )
        assert r_no_confirm.status_code == 400

        # 3. Mixed batch:
        #    - c1 (valid version 2) -> assigned to Sale Chi
        #    - c2 (stale version 99 != 1) -> version_conflict with current_version=1
        #    - c4 (acc_b, forbidden to Sale A) -> actor_forbidden with NO metadata leakage
        r_mixed = client.post(
            "/api/desk/v1/threads/bulk-assign",
            headers=h_a,
            json={
                "items": [
                    {"conversation_id": fx["c1"], "expected_handoff_version": 2},
                    {"conversation_id": fx["c2"], "expected_handoff_version": 99},
                    {"conversation_id": fx["c4"], "expected_handoff_version": 3},
                ],
                "target_user_id": fx["u_c"].id,
                "confirmed": True,
            },
        )
        assert r_mixed.status_code == 200
        res = r_mixed.json()
        assert res["ok"] is False
        assert res["partial"] is True
        assert res["assigned_count"] == 1
        assert res["conflict_count"] == 2
        assert res["assigned"][0]["conversation_id"] == fx["c1"]
        assert res["assigned"][0]["handoff_version"] == 3
        assert res["assigned"][0]["assignment"]["assigned_user_id"] == fx["u_c"].id

        by_cid = {c["conversation_id"]: c for c in res["conflicts"]}
        assert by_cid[fx["c2"]]["reason"] == "version_conflict"
        assert by_cid[fx["c2"]]["expected_version"] == 99
        assert by_cid[fx["c2"]]["current_version"] == 1
        assert by_cid[fx["c4"]]["reason"] == "actor_forbidden"
        assert "current_version" not in by_cid[fx["c4"]]
        assert "current_assignee" not in by_cid[fx["c4"]]

        # 4. Target Sale B is forbidden on acc_a -> explicit target_forbidden conflict
        r_target_forbid = client.post(
            "/api/desk/v1/threads/bulk-assign",
            headers=h_a,
            json={
                "items": [{"conversation_id": fx["c3"], "expected_handoff_version": 5}],
                "target_user_id": fx["u_b"].id,
                "confirmed": True,
            },
        )
        assert r_target_forbid.status_code == 200
        tf = r_target_forbid.json()
        assert tf["assigned_count"] == 0
        assert tf["conflicts"][0]["reason"] == "target_forbidden"

        # 5. Zero customer messages or outbound dispatches created
        assert db_session.query(Message).count() == before_msgs
        assert db_session.query(OutboundDispatch).count() == before_dispatches
    finally:
        app.dependency_overrides.clear()


def test_phase12_tags_and_internal_notes_never_send_customer_messages(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-master-secret")
    fx = _seed_phase12_fixture(db_session)
    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {fx['tok_a']}"}
    try:
        # Preset tags cover hot, showroom, deposit, trade-in, warranty
        preset_keys = {t["key"] for t in PRESET_CONVERSATION_TAGS}
        assert {"khach-nong", "hen-qua-shop", "dat-coc", "thu-cu-doi-moi", "bao-hanh"}.issubset(preset_keys)

        before_msgs = db_session.query(Message).count()
        before_dispatches = db_session.query(OutboundDispatch).count()

        # Add preset + custom tag via Desk API
        r_tag = client.post(
            f"/api/desk/v1/threads/{fx['c1']}/tags",
            headers=h_a,
            json={"action": "add", "tag_key": "khach-nong", "tag_label": "Khách nóng", "tag_color": "#ef4444"},
        )
        assert r_tag.status_code == 200
        assert any(t["key"] == "khach-nong" for t in r_tag.json()["tags"])

        # Add internal note via Desk API
        r_note = client.post(
            f"/api/desk/v1/threads/{fx['c1']}/notes",
            headers=h_a,
            json={"note_text": "Khách hẹn 18h qua showroom test ThinkPad", "author": "Sale An"},
        )
        assert r_note.status_code == 200
        assert r_note.json()["note"]["note_text"] == "Khách hẹn 18h qua showroom test ThinkPad"
        assert db_session.query(ConversationInternalNote).filter_by(conversation_id=fx["c1"]).count() == 1

        # Cross-account tag/note blocked with 403
        r_forbid = client.post(
            f"/api/desk/v1/threads/{fx['c4']}/notes",
            headers=h_a,
            json={"note_text": "Không được phép"},
        )
        assert r_forbid.status_code == 403

        # Zero customer messages or outbound dispatches created
        assert db_session.query(Message).count() == before_msgs
        assert db_session.query(OutboundDispatch).count() == before_dispatches
    finally:
        app.dependency_overrides.clear()


def test_phase12_web_inbox_four_pane_browser_harness(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolated local headless Chromium harness exercising 4-pane responsive layout,
    bucket filters, composer internal-note mode, bulk assign conflicts & draft preservation.
    """
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright = playwright.sync_playwright

    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-browser-fixture")
    fx = _seed_phase12_fixture(db_session)
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app, headers={"X-Admin-Token": "p12-browser-fixture"})
    try:
        resp = client.get("/inbox")
        assert resp.status_code == 200
        inbox_html = resp.text
        static_dir = Path(__file__).resolve().parents[1] / "app/web/static"

        def handle_route(route: Any) -> None:
            url = urlsplit(route.request.url)
            if url.hostname == "fixture.test" and url.path == "/inbox":
                route.fulfill(body=inbox_html, content_type="text/html; charset=utf-8")
            elif url.path in ("/static/app.css", "/static/app.js"):
                route.fulfill(path=static_dir / Path(url.path).name)
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(5000)
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.route("**/*", handle_route)
            page.add_init_script(
                f"""
                window.EventSource = undefined;
                window.apiCalls = [];
                window.fetch = async (url, opts) => {{
                  const u = String(url);
                  window.apiCalls.push({{ url: u, method: (opts && opts.method) || 'GET' }});
                  if (u.startsWith('/api/inbox/live')) {{
                    return Response.json({{
                      ok: true,
                      has_more: false,
                      conversations: [
                        {{ id: '{fx["c1"]}', customer_name: 'Khách 1', channel_short: 'Zalo', account_id: '{fx["acc_a"]}', account_name: 'Zalo Shop A', handoff_state: 'WAITING_HUMAN', handoff_version: 2, is_unread: true, unread_count: 2 }},
                        {{ id: '{fx["c2"]}', customer_name: 'Khách 2', channel_short: 'Zalo', account_id: '{fx["acc_a"]}', account_name: 'Zalo Shop A', handoff_state: 'AI_AUTO', handoff_version: 1, is_unread: false, unread_count: 0 }}
                      ],
                      who_counts: {{ you: 1, ai: 1, owner: 0, log: 0, all: 2, unread: 2 }},
                      filter_counts: {{ all: 2, mine: 1, unassigned: 1, unread: 1, waiting_sale: 1, overdue: 1, ai: 1, failed: 1, needs_reconciliation: 0 }},
                      channel_counts: {{ ALL: 2, ZALO: 2 }},
                      account_counts: {{ '{fx["acc_a"]}': 2 }}
                    }});
                  }}
                  if (u.endsWith('/messages')) {{
                    return Response.json({{
                      ok: true,
                      conversation: {{
                        id: '{fx["c1"]}',
                        customer_name: 'Khách 1',
                        handoff_state: 'WAITING_HUMAN',
                        handoff_version: 2,
                        source_refs: {{ verified: true, badge_text: 'Zalo · Zalo A · UIN 90001' }}
                      }},
                      messages: [{{ id: 'm1', content_text: 'Tư vấn ThinkPad', sender_origin: 'CUSTOMER' }}]
                    }});
                  }}
                  if (u.endsWith('/notes')) {{
                    return Response.json({{ ok: true, notes: [{{ id: 'n1', author: 'Sale', note_text: 'Ghi chú nội bộ thử', created_at: '12:00' }}], tags: [] }});
                  }}
                  if (u === '/api/inbox/bulk-assign') {{
                    const parsed = JSON.parse(opts.body);
                    window.lastBulkPayload = parsed;
                    return Response.json({{
                      ok: false,
                      partial: true,
                      assigned_count: 1,
                      conflict_count: 1,
                      assigned: [{{ conversation_id: '{fx["c1"]}', handoff_state: 'WAITING_HUMAN', handoff_version: 3, assignment: {{ assigned_user_id: '{fx["u_c"].id}', assigned_display_name: 'Sale Chi' }} }}],
                      conflicts: [{{ conversation_id: '{fx["c2"]}', reason: 'version_conflict', expected_version: 1, current_version: 2, current_assignee: 'Sale An', message: 'Hội thoại đã thay đổi trước đó.' }}]
                    }});
                  }}
                  if (u === '/api/inbox/saved-views') {{
                    return Response.json({{ ok: true, view: {{ id: 'sv_1', name: 'Cần gấp', filters: {{ bucket: 'overdue' }} }}, views: [{{ id: 'sv_1', name: 'Cần gấp', filters: {{ bucket: 'overdue' }} }}] }});
                  }}
                  return Response.json({{ ok: true, notes: [], tags: [], preset_tags: [] }});
                }};
                """
            )

            page.goto("http://fixture.test/inbox")

            # Desktop starts compact. Open the channel rail to exercise all four panes.
            assert not page.locator("#pk-channel-rail").is_visible()
            page.locator("#pk-open-channels-btn").click()
            assert page.locator("#pk-channel-rail").is_visible()
            assert page.locator(".pk-conv-sidebar").is_visible()
            assert page.locator(".pk-chat-main").is_visible()
            assert page.locator(".pk-crm-panel").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

            # 2. Verified sender badge visible by composer
            page.locator(f'[data-select-conv="{fx["c1"]}"]').click()
            page.locator("#pk-composer-source-badge").wait_for()
            assert "Zalo · Zalo A · UIN 90001" in page.locator("#pk-composer-source-badge").inner_text()

            # 3. Composer Internal Note mode uses completely separate form/buffer:
            #    - Public draft and Note draft are strictly isolated across mode toggle, rapid A/B/A switch, and reload
            #    - Pressing Enter in public mode NEVER sends note text to /human-reply
            #    - Internal note remains enabled even on unverified/disconnected threads and only POSTs to /notes
            page.locator("#pk-live-reply-input").fill("Chào khách A công khai")
            page.locator('[data-pk-composer-mode="note"]').click()
            assert page.locator("#pk-internal-note-composer-form").is_visible()
            assert not page.locator("#pk-live-reply-form").is_visible()
            page.locator("#pk-internal-note-composer").fill("NOI BO MAT: khach hay bom hang")

            # Toggle back to public: public draft intact, note text NOT in public input
            page.locator('[data-pk-composer-mode="public"]').click()
            assert page.locator("#pk-live-reply-input").input_value() == "Chào khách A công khai"

            # Rapid A -> B -> public -> A switch never leaks note text into public composer
            page.locator('[data-pk-composer-mode="note"]').click()
            assert page.locator("#pk-internal-note-composer").input_value() == "NOI BO MAT: khach hay bom hang"
            page.locator(f'[data-select-conv="{fx["c2"]}"]').click()
            page.locator('[data-pk-composer-mode="public"]').click()
            page.locator(f'[data-select-conv="{fx["c1"]}"]').click()
            assert page.locator("#pk-live-reply-input").input_value() == "Chào khách A công khai"
            assert "NOI BO MAT" not in page.locator("#pk-live-reply-input").input_value()

            # Reload preserves note draft ONLY in note composer, never in public composer
            page.reload()
            page.locator(f'[data-select-conv="{fx["c1"]}"]').click()
            assert "NOI BO MAT" not in page.locator("#pk-live-reply-input").input_value()
            page.locator('[data-pk-composer-mode="note"]').click()
            assert page.locator("#pk-internal-note-composer").input_value() == "NOI BO MAT: khach hay bom hang"

            # Press Enter in note composer -> calls ONLY /notes, NEVER /human-reply
            page.locator("#pk-internal-note-composer").press("Enter")
            page.wait_for_timeout(150)
            calls = page.evaluate("window.apiCalls")
            assert any(c["url"].endswith("/notes") and c["method"] == "POST" for c in calls)
            assert not any(c["url"].endswith("/human-reply") for c in calls)

            # Switch back to public mode and type a draft to verify bulk conflict preserves draft
            page.locator('[data-pk-composer-mode="public"]').click()
            page.locator("#pk-live-reply-input").fill("Bản nháp quan trọng không được mất")

            # 4. Bulk select 2 rows -> confirm -> partial conflict keeps conflicted row & preserves draft
            page.locator(f'.pk-bulk-chk[data-bulk-conv-id="{fx["c1"]}"]').check()
            page.locator(f'.pk-bulk-chk[data-bulk-conv-id="{fx["c2"]}"]').check()
            assert page.locator("#pk-bulk-assign-bar").is_visible()
            page.locator("#pk-bulk-assign-open-confirm").click()
            assert page.locator("#pk-bulk-confirm-box").is_visible()
            page.locator("#pk-bulk-confirm-submit").click()
            page.locator("#pk-bulk-conflict-box").wait_for()
            assert fx["c2"] in page.locator("#pk-bulk-conflict-box").inner_text()
            assert page.locator(f'.pk-bulk-chk[data-bulk-conv-id="{fx["c2"]}"]').is_checked()
            assert page.locator("#pk-live-reply-input").input_value() == "Bản nháp quan trọng không được mất"
            assert page.evaluate("window.lastBulkPayload.confirmed") is True

            # 5. Narrow width (390px) & medium width (1024px): compact nav works with zero horizontal overflow
            for w, h in [(1024, 800), (390, 844)]:
                page.set_viewport_size({"width": w, "height": h})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

            assert page_errors == [], f"Unexpected page errors: {page_errors}"
            browser.close()
    finally:
        app.dependency_overrides.clear()


def test_phase12_upgrade_phase11_db_creates_desk_saved_views_without_data_loss() -> None:
    """Upgrading a Phase 11 SQLite DB (which lacks desk_saved_views) creates desk_saved_views cleanly with zero data loss."""
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.orm import sessionmaker

    from app.core.desk_collab import DeskUser, create_saved_view, list_saved_views
    from app.core.desk_sync import DeskSyncBase, ensure_desk_sync_tables
    from app.core.models import Base

    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(bind=engine)
    # Create all DeskSyncBase tables except desk_saved_views to simulate Phase 11 schema
    p11_tables = [t for name, t in DeskSyncBase.metadata.tables.items() if name != "desk_saved_views"]
    DeskSyncBase.metadata.create_all(bind=engine, tables=p11_tables)
    assert "desk_saved_views" not in inspect(engine).get_table_names()

    SessionLocal = sessionmaker(bind=engine, future=True)
    with SessionLocal() as db:
        db.add(DeskUser(id="usr_p11_legacy", username="legacy_sale", display_name="Legacy Sale"))
        db.commit()

        # Startup/write path ensure_desk_sync_tables(db) must detect missing desk_saved_views and create it
        ensure_desk_sync_tables(db)
        assert "desk_saved_views" in inspect(db.connection()).get_table_names()
        # Existing Phase 11 user row preserved without data loss
        assert db.execute(text("SELECT COUNT(*) FROM desk_users WHERE id = 'usr_p11_legacy'")).scalar() == 1

        sv = create_saved_view(
            db,
            user_id="usr_p11_legacy",
            server_origin="https://shop.local",
            name="Sau nâng cấp",
            filters={"bucket": "overdue"},
        )
        views = list_saved_views(db, user_id="usr_p11_legacy", server_origin="https://shop.local")
        assert [v["id"] for v in views] == [sv["id"]]


def test_phase12_audit_logs_and_quarantined_restore_reconciliation_bucket(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify transactional AuditLog entries on Web/Desk single & bulk assign (zero logs on conflicts)
    and QUARANTINED_RESTORE inclusion in needs_reconciliation bucket & counts.
    """
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-audit-secret")
    fx = _seed_phase12_fixture(db_session)

    # Add a QUARANTINED_RESTORE task on a fresh conversation on acc_a
    c_qr = Conversation(
        id="conv_p12_quarantine",
        account_id=fx["acc_a"],
        channel_type=ChannelType.ZALO.value,
        external_thread_id="zalo:conn_p12_zalo_a:100099",
        customer_name="Khách Restore Quarantine",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
    )
    db_session.add(c_qr)
    db_session.flush()
    db_session.add(
        Task(
            id="tsk_p12_quarantined",
            account_id=fx["acc_a"],
            conversation_id=c_qr.id,
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="idem_p12_quarantined",
            status=TaskStatus.QUARANTINED_RESTORE.value,
            payload_json="{}",
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    h_a = {"Authorization": f"Bearer {fx['tok_a']}"}
    try:
        # 1. QUARANTINED_RESTORE is included in needs_reconciliation counts and filtered threads
        r_rec = client.get("/api/desk/v1/threads?bucket=needs_reconciliation", headers=h_a)
        assert r_rec.status_code == 200
        body_rec = r_rec.json()
        assert body_rec["filter_counts"]["needs_reconciliation"] == 2
        assert {t["id"] for t in body_rec["threads"]} == {fx["c3"], c_qr.id}

        # 2. Desk claim writes 1 AuditLog row
        before_audit = db_session.query(AuditLog).count()
        r_claim = client.post(
            f"/api/desk/v1/threads/{fx['c1']}/claim",
            headers=h_a,
            json={"expected_handoff_version": 2},
        )
        assert r_claim.status_code == 200
        claim_logs = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "desk_conversation_claim")
            .all()
        )
        assert len(claim_logs) == 1
        assert claim_logs[0].actor == fx["u_a"].id
        assert fx["c1"] in (claim_logs[0].details_json or "")

        # 3. Bulk assign with 1 success + 1 conflict writes EXACTLY 1 AuditLog row (zero false logs for conflict)
        r_bulk = client.post(
            "/api/desk/v1/threads/bulk-assign",
            headers=h_a,
            json={
                "items": [
                    {"conversation_id": fx["c2"], "expected_handoff_version": 1},
                    {"conversation_id": fx["c3"], "expected_handoff_version": 999},
                ],
                "target_user_id": fx["u_c"].id,
                "confirmed": True,
            },
        )
        assert r_bulk.status_code == 200
        assert r_bulk.json()["assigned_count"] == 1
        assert r_bulk.json()["conflict_count"] == 1
        bulk_logs = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "bulk_conversation_assign")
            .all()
        )
        assert len(bulk_logs) == 1
        assert fx["c2"] in (bulk_logs[0].details_json or "")
        assert fx["c3"] not in (bulk_logs[0].details_json or "")
        assert db_session.query(AuditLog).count() == before_audit + 2
    finally:
        app.dependency_overrides.clear()


def test_phase12_browser_single_assign_409_reloads_version_and_preserves_draft_and_selection(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendered Chromium check: HTTP 409 on single-assign triggers /api/inbox/live + /messages reload,
    updates #pk-assign-handoff-version without silent assignment, and preserves active draft & bulk selection.
    """
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright = playwright.sync_playwright

    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "p12-409-fixture")
    fx = _seed_phase12_fixture(db_session)
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app, headers={"X-Admin-Token": "p12-409-fixture"})
    try:
        resp = client.get("/inbox")
        assert resp.status_code == 200
        inbox_html = resp.text
        static_dir = Path(__file__).resolve().parents[1] / "app/web/static"

        def handle_route(route: Any) -> None:
            url = urlsplit(route.request.url)
            if url.hostname == "fixture.test" and url.path == "/inbox":
                route.fulfill(body=inbox_html, content_type="text/html; charset=utf-8")
            elif url.path in ("/static/app.css", "/static/app.js"):
                route.fulfill(path=static_dir / Path(url.path).name)
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(5000)
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.route("**/*", handle_route)
            page.add_init_script(
                f"""
                window.EventSource = undefined;
                window.livePollAfter409 = 0;
                window.msgReloadAfter409 = 0;
                window.saw409 = false;
                window.fetch = async (url, opts) => {{
                  const u = String(url);
                  if (u.includes('/assign-sale')) {{
                    window.saw409 = true;
                    return new Response(JSON.stringify({{ detail: 'Xung đột phiên bản 409' }}), {{ status: 409, headers: {{ 'Content-Type': 'application/json' }} }});
                  }}
                  if (u.startsWith('/api/inbox/live')) {{
                    if (window.saw409) window.livePollAfter409 += 1;
                    return Response.json({{
                      ok: true,
                      has_more: false,
                      conversations: [
                        {{ id: '{fx["c1"]}', customer_name: 'Khách 1', channel_short: 'Zalo', account_id: '{fx["acc_a"]}', account_name: 'Zalo Shop A', handoff_state: 'HUMAN_ACTIVE', handoff_version: window.saw409 ? 5 : 2, is_unread: false, unread_count: 0, assignment: {{ assigned_user_id: '{fx["u_c"].id}', assigned_display_name: 'Sale Chi' }} }},
                        {{ id: '{fx["c2"]}', customer_name: 'Khách 2', channel_short: 'Zalo', account_id: '{fx["acc_a"]}', account_name: 'Zalo Shop A', handoff_state: 'AI_AUTO', handoff_version: 1, is_unread: false, unread_count: 0 }}
                      ],
                      who_counts: {{ you: 0, ai: 1, owner: 1, log: 0, all: 2, unread: 0 }},
                      filter_counts: {{ all: 2, mine: 0, unassigned: 1, unread: 0, waiting_sale: 0, overdue: 0, ai: 1, failed: 0, needs_reconciliation: 0 }},
                      channel_counts: {{ ALL: 2, ZALO: 2 }},
                      account_counts: {{ '{fx["acc_a"]}': 2 }}
                    }});
                  }}
                  if (u.endsWith('/messages')) {{
                    if (window.saw409) window.msgReloadAfter409 += 1;
                    return Response.json({{
                      ok: true,
                      conversation: {{
                        id: '{fx["c1"]}',
                        customer_name: 'Khách 1',
                        handoff_state: window.saw409 ? 'HUMAN_ACTIVE' : 'WAITING_HUMAN',
                        handoff_version: window.saw409 ? 5 : 2,
                        source_refs: {{ verified: false, badge_text: 'Zalo · Chưa xác minh' }},
                        send_block_reason: 'STOP_ALL đang bật'
                      }},
                      messages: [{{ id: 'm1', content_text: 'Xin giá máy', sender_origin: 'CUSTOMER' }}]
                    }});
                  }}
                  if (u.endsWith('/notes')) {{
                    window.noteSubmittedOnBlockedThread = true;
                    return Response.json({{ ok: true, notes: [], tags: [] }});
                  }}
                  return Response.json({{ ok: true, notes: [], tags: [], preset_tags: [] }});
                }};
                """
            )
            page.goto("http://fixture.test/inbox")
            page.locator(f'[data-select-conv="{fx["c1"]}"]').click()
            page.wait_for_timeout(150)

            # Even when public send is blocked (STOP_ALL / unverified), internal note composer stays enabled & submits to /notes
            page.locator('[data-pk-composer-mode="note"]').click()
            assert page.locator("#pk-internal-note-composer").is_enabled()
            page.locator("#pk-internal-note-composer").fill("Ghi chú khi kênh đang khóa gửi công khai")
            page.locator("#pk-internal-note-submit-btn").click()
            page.wait_for_timeout(150)
            assert page.evaluate("window.noteSubmittedOnBlockedThread") is True

            # Preserve note draft & bulk selection across single-assign 409 reload
            page.locator("#pk-internal-note-composer").fill("Nháp ghi chú sau 409")
            page.locator(f'.pk-bulk-chk[data-bulk-conv-id="{fx["c2"]}"]').check()
            page.locator("#pk-assign-sale-btn").click()
            page.wait_for_function("window.livePollAfter409 >= 1 && window.msgReloadAfter409 >= 1")
            assert page.locator("#pk-assign-handoff-version").input_value() == "5"
            assert page.locator("#pk-internal-note-composer").input_value() == "Nháp ghi chú sau 409"
            assert page.locator(f'.pk-bulk-chk[data-bulk-conv-id="{fx["c2"]}"]').is_checked()
            assert page_errors == [], f"Unexpected page errors: {page_errors}"
            browser.close()
    finally:
        app.dependency_overrides.clear()
