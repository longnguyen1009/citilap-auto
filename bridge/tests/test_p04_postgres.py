"""Real PostgreSQL 16 verification suite for P0.4 A-E (uses temporary schema via pg_session_factory)."""
from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.api import app
from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
)
from app.autosale.inbox_pro import get_inbound_media_cache_dir, mark_conversation_unread
from app.config import settings
from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.desk_media import save_durable_media_blob
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import mark_crashed_sending_tasks_uncertain
from app.core.inbox_backfill import (
    BackfillPage,
    BackfillScopeError,
    inventory_connection_inbox_metadata,
    run_connection_metadata_backfill,
)
from app.core.message_semantics import (
    native_group_avatar,
    native_group_count,
    native_group_crm_alias,
    native_group_title,
    upsert_conversation_context,
)
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncCheckpoint,
    SyncState,
    Task,
    TaskStatus,
)
from app.db import get_db

BASE_STAMP = datetime(2026, 12, 25, 9, 0, 0, tzinfo=UTC)


def _assert_real_postgres16(engine: Any, factory: sessionmaker[Session]) -> None:
    assert engine.dialect.name == "postgresql", f"Expected postgresql dialect, got {engine.dialect.name}"
    with factory() as db:
        ver = str(db.execute(text("SHOW server_version")).scalar_one())
        schema = str(db.execute(text("SELECT current_schema()")).scalar_one())
        assert ver.startswith("16."), f"Expected PostgreSQL 16.x, got {ver}"
        assert schema.startswith("citilap_pgtest_"), f"Expected temporary schema, got {schema}"


def _override_pg_db(factory: sessionmaker[Session]):
    def _dep():
        with factory() as db:
            yield db

    return _dep


def _sale_web_cookies_and_csrf(session_id: str) -> tuple[dict[str, str], dict[str, str]]:
    csrf = issue_csrf_token(settings.admin_api_token)
    cookies = {
        SALE_SESSION_COOKIE_NAME: issue_sale_session_cookie_value(session_id, settings.admin_api_token),
        CSRF_COOKIE_NAME: csrf,
    }
    return cookies, {"X-CSRF-Token": csrf}


def _tiny_png_bytes(color: tuple[int, int, int] = (30, 120, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (6, 6), color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_pg_p04a_search_around_ties_acl_masking_and_non_marking(
    pg_session_factory, monkeypatch: pytest.MonkeyPatch,
):
    """P0.4A on real PG16: >10 pages continuation, equal-timestamp ties, Vietnamese folding, ACL masking, around-ID, no mark-read."""
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    monkeypatch.setattr(settings, "admin_api_token", "pg16-p04a-secret")

    with factory() as db:
        ensure_desk_sync_tables(db)
        acc_a = Account(id="acc_pg_a1", name="PG Zalo A", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value)
        acc_b = Account(id="acc_pg_a2", name="PG Zalo B", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value)
        conn_a = ExternalConnection(
            id="conn_pg_a1", connector_type="zalo_ctdozlite", label="PG A",
            account_id=acc_a.id, external_id="610001", enabled=True, status="CONNECTED",
        )
        conn_b = ExternalConnection(
            id="conn_pg_a2", connector_type="zalo_ctdozlite", label="PG B",
            account_id=acc_b.id, external_id="610002", enabled=True, status="CONNECTED",
        )
        db.add_all([acc_a, acc_b, conn_a, conn_b])
        db.flush()

        conv_a = Conversation(
            id="conv_pg_a1", account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn_a.id}:55001", customer_name="Khach PG A 0911222333",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        conv_b = Conversation(
            id="conv_pg_a2", account_id=acc_b.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn_b.id}:55001", customer_name="Khach PG B",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        db.add_all([conv_a, conv_b])
        db.flush()

        # Seed 155 messages with equal-timestamp tie cluster + 2 valid "điện thoại" hits + 1 recalled hit + 1 phone/file msg.
        msgs: list[Message] = []
        mcs: list[MessageContent] = []
        for idx in range(155):
            mid = f"mpg_{idx:04d}"
            # Create equal-timestamp tie block for indices 40..49
            ts = BASE_STAMP + timedelta(seconds=40 if 40 <= idx <= 49 else idx)
            if idx == 5:
                txt = "Khách hỏi điện thoại đầu trang 0911222333"
            elif idx == 45:
                txt = "Tin giữa có điện thoại đã thu hồi"
            elif idx == 150:
                txt = "Khách hỏi điện thoại cuối trang"
            else:
                txt = f"Tin thường số {idx}"
            msgs.append(Message(
                id=mid, account_id=acc_a.id, conversation_id=conv_a.id,
                channel_type=ChannelType.ZALO.value, external_msg_id=f"ext_pg_{idx}",
                sender_origin=SenderOrigin.CUSTOMER.value, content_text=txt, created_at=ts,
            ))
            if idx == 45:
                mcs.append(MessageContent(
                    message_id=mid, content_kind="RECALLED", media_urls_json="[]",
                    metadata_json=json.dumps({"is_recalled": True}),
                ))
            elif idx == 5:
                mcs.append(MessageContent(
                    message_id=mid, content_kind="FILE",
                    media_urls_json=json.dumps(["/api/media/files/denied_pg_doc"]),
                    metadata_json=json.dumps({"file_name": "secret_invoice_pg.pdf"}),
                ))
        msgs.append(Message(
            id="mpg_other_b", account_id=acc_b.id, conversation_id=conv_b.id,
            channel_type=ChannelType.ZALO.value, external_msg_id="ext_pg_b",
            sender_origin=SenderOrigin.CUSTOMER.value, content_text="điện thoại Nick B",
            created_at=BASE_STAMP + timedelta(seconds=200),
        ))
        db.add_all(msgs)
        db.flush()
        db.add_all(mcs)
        mark_conversation_unread(db, conv_a.id, commit=False)

        _sale, sess, tok = create_desk_user(
            db, username="pg_sale_a", display_name="PG Sale Restricted", role="SALE",
            allowed_account_ids=[acc_a.id], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": False, "view_phone": False},
        )
        db.commit()
        sess_id = sess.id
        sale_tok = tok

    app.dependency_overrides[get_db] = _override_pg_db(factory)
    sale_cookies, sale_csrf = _sale_web_cookies_and_csrf(sess_id)
    sale_web = TestClient(app, cookies=sale_cookies)
    sale_desk = TestClient(app, headers={"Authorization": f"Bearer {sale_tok}"})
    try:
        # Paginated search across >10 pages (scan_limit=12 forces multiple continuation calls incl empty scan pages!)
        found_ids: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            pages += 1
            assert pages <= 30
            resp = sale_web.post(
                "/api/chat/conv_pg_a1/messages/search",
                json={"query": "dien thoai", "cursor": cursor, "limit": 10, "scan_limit": 12},
                headers=sale_csrf,
            )
            assert resp.status_code == 200, resp.text
            assert "no-store" in resp.headers.get("cache-control", "").lower()
            assert "0911222333" not in resp.text
            assert "secret_invoice_pg.pdf" not in resp.text
            body = resp.json()
            found_ids.extend(m["id"] for m in body["messages"])
            if not body["has_more"]:
                break
            cursor = body["next_cursor"]
            assert cursor
        assert pages > 10
        assert found_ids == ["mpg_0150", "mpg_0005"]  # recalled mpg_0045 excluded!

        # Hidden phone and denied filename MUST return 0 matches!
        for forbidden_q in ("0911222333", "secret_invoice_pg.pdf"):
            r_forb = sale_web.post(
                "/api/chat/conv_pg_a1/messages/search",
                json={"query": forbidden_q, "scan_limit": 200},
                headers=sale_csrf,
            )
            assert r_forb.status_code == 200 and r_forb.json()["messages"] == []

        # Around-ID inside equal-timestamp tie cluster returns bounded chronological window + compatible cursors.
        r_around = sale_web.get("/api/chat/conv_pg_a1/messages/around/mpg_0044?before_limit=5&after_limit=5")
        assert r_around.status_code == 200, r_around.text
        aj = r_around.json()
        assert aj["around_message_id"] == "mpg_0044"
        assert [m["id"] for m in aj["messages"]] == [f"mpg_{i:04d}" for i in range(39, 50)]
        assert aj["has_more"] is True and aj["next_cursor"]

        # Wrong conversation target ID returns 404; out-of-scope conversation returns 403.
        assert sale_web.get("/api/chat/conv_pg_a1/messages/around/mpg_other_b").status_code == 404
        assert sale_web.get("/api/chat/conv_pg_a2/messages").status_code == 403

        # Non-marking invariant: search & around MUST NOT mark unread conversation as read!
        assert sale_desk.get("/api/desk/v1/threads/conv_pg_a1/messages").json()["conversation"]["is_unread"] is True
    finally:
        sale_web.close()
        sale_desk.close()
        app.dependency_overrides.pop(get_db, None)


def test_pg_p04c_group_rename_crm_alias_and_album_identity(
    pg_session_factory, monkeypatch: pytest.MonkeyPatch,
):
    """P0.4C on real PG16: group placeholder -> rename A -> B -> C with CRM alias preserved, 4-photo album order & UIDs."""
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    monkeypatch.setattr(settings, "admin_api_token", "pg16-p04c-secret")

    with factory() as db:
        ensure_desk_sync_tables(db)
        acc = Account(id="acc_pg_c", name="PG Zalo C", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value)
        conn = ExternalConnection(
            id="conn_pg_c", connector_type="zalo_ctdozlite", label="PG C",
            account_id=acc.id, external_id="620001", enabled=True, status="CONNECTED",
        )
        db.add_all([acc, conn])
        db.flush()

        # Group 1: auto-copied placeholder -> rename A -> B -> C (no fake CRM alias!)
        conv_auto = Conversation(
            id="conv_pg_c_auto", account_id=acc.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn.id}:72001", customer_name="Nhóm 72001",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        # Group 2: genuine operator CRM alias preserved across renames!
        conv_crm = Conversation(
            id="conv_pg_c_crm", account_id=acc.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn.id}:72002", customer_name="Khách VIP Laptop PG",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        db.add_all([conv_auto, conv_crm])
        db.flush()

        upsert_conversation_context(
            db, conversation_id=conv_auto.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="72001", display_name="Nhóm Nguồn A", provider="ctdozlite",
            evidence={"threadType": "1", "threadName": "Nhóm Nguồn A", "autoCopiedCustomerName": "Nhóm Nguồn A"},
        )
        conv_auto.customer_name = "Nhóm Nguồn A"
        upsert_conversation_context(
            db, conversation_id=conv_crm.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="72002", display_name="Nhóm Nguồn Cũ", provider="ctdozlite",
            evidence={"threadType": "1", "threadName": "Nhóm Nguồn Cũ", "memberCount": 25},
        )
        db.flush()

        # Rename conv_auto A -> B -> C across separate flushes: autoCopiedCustomerName prevents fake CRM alias.
        for title in ("Nhóm Nguồn B", "Nhóm Nguồn C"):
            upsert_conversation_context(
                db, conversation_id=conv_auto.id, peer_kind="GROUP", thread_type="1",
                native_thread_id="72001", display_name=title, provider="ctdozlite",
                evidence={"threadType": "1", "threadName": title, "memberCount": 25, "autoCopiedCustomerName": "Nhóm Nguồn A"},
            )
            db.flush()

        # Rename conv_crm -> new source title while keeping operator CRM alias!
        upsert_conversation_context(
            db, conversation_id=conv_crm.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="72002", display_name="Nhóm Nguồn Mới PG", provider="ctdozlite",
            evidence={"threadType": "1", "threadName": "Nhóm Nguồn Mới PG", "memberCount": 25},
        )
        db.flush()

        # Seed 4-photo album in out-of-order slots (3, 1, 0, 2) with explicit sender_id.
        for order_i, slot in enumerate((3, 1, 0, 2)):
            m = Message(
                id=f"mpg_alb_{order_i}", account_id=acc.id, conversation_id=conv_crm.id,
                channel_type=ChannelType.ZALO.value, external_msg_id=f"ext_alb_{slot}",
                sender_origin=SenderOrigin.CUSTOMER.value, content_text="[Hình ảnh]",
                created_at=BASE_STAMP + timedelta(seconds=order_i),
            )
            db.add(m)
            db.flush()
            db.add(MessageContent(
                message_id=m.id, content_kind="IMAGE", sender_id="uid_same_author_pg",
                media_urls_json=json.dumps([f"https://s120-ava-talk.zadn.vn/pg_{slot}.jpg"]),
                metadata_json=json.dumps({
                    "sender_name": "Minh",
                    "media_metadata": {"album_layout": {"id": "alb_pg_4", "index": slot, "total": 4}},
                }),
            ))

        _sale, _sess, tok = create_desk_user(
            db, username="pg_sale_c", display_name="PG Sale C", role="SALE",
            allowed_account_ids=[acc.id], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True},
        )
        db.commit()

        assert native_group_title(db.get(ConversationContext, conv_auto.id)) == "Nhóm Nguồn C"
        assert native_group_count(db.get(ConversationContext, conv_auto.id)) == 25
        assert native_group_crm_alias(db.get(Conversation, conv_auto.id), db.get(ConversationContext, conv_auto.id)) == ""

        assert native_group_title(db.get(ConversationContext, conv_crm.id)) == "Nhóm Nguồn Mới PG"
        assert native_group_crm_alias(db.get(Conversation, conv_crm.id), db.get(ConversationContext, conv_crm.id)) == "Khách VIP Laptop PG"
        sale_tok = tok

    app.dependency_overrides[get_db] = _override_pg_db(factory)
    desk = TestClient(app, headers={"Authorization": f"Bearer {sale_tok}"})
    try:
        r = desk.get("/api/desk/v1/threads/conv_pg_c_crm/messages")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["conversation"]["customer_name"] == "Nhóm Nguồn Mới PG"
        assert body["conversation"]["crm_alias"] == "Khách VIP Laptop PG"
        assert body["conversation"]["member_count"] == 25
        slots = [m["media_metadata"]["album_layout"]["index"] for m in body["messages"]]
        assert slots == [3, 1, 0, 2]
        assert all(m["sender_id"] == "uid_same_author_pg" for m in body["messages"])
    finally:
        desk.close()
        app.dependency_overrides.pop(get_db, None)


def test_pg_p04d_inventory_backfill_dirty_session_rollback_rebind_stop_resume_and_replay(
    pg_session_factory,
):
    """P0.4D on real PG16: inventory, non-SQLite DIRTY_CALLER_SESSION, String(512) cursor, durable page commit, rollback, rebind drift, stop/resume across fresh sessions, idempotent replay."""
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)

    with factory() as db:
        acc_a = Account(id="acc_pg_d1", name="PG D1", channel_type=ChannelType.ZALO.value)
        acc_b = Account(id="acc_pg_d2", name="PG D2", channel_type=ChannelType.ZALO.value)
        conn_a = ExternalConnection(
            id="conn_pg_d1", connector_type="zalo_ctdozlite", label="PG D1",
            account_id=acc_a.id, external_id="630001", enabled=True, status="CONNECTED",
        )
        # Case-colliding sibling connection on same account (PG LIKE is case-sensitive, still verify exact isolation!)
        conn_upper = ExternalConnection(
            id="CONN_PG_D1", connector_type="zalo_ctdozlite", label="PG D1 UPPER",
            account_id=acc_a.id, external_id="630002", enabled=True, status="CONNECTED",
        )
        conn_colon = ExternalConnection(
            id="conn_pg_d1:sub", connector_type="zalo_ctdozlite", label="PG D1 SUB",
            account_id=acc_a.id, external_id="630003", enabled=True, status="CONNECTED",
        )
        db.add_all([acc_a, acc_b, conn_a, conn_upper, conn_colon])
        db.flush()

        for cid, ext_tid, name, tid in (
            ("conv_pg_d_g1", f"zalo:{conn_a.id}:83001", "Nhóm 83001", "83001"),
            ("conv_pg_d_g2", f"zalo:{conn_a.id}:83002", "Biệt danh CRM PG", "83002"),
            ("conv_pg_d_up", f"zalo:{conn_upper.id}:83001", "Nhóm UPPER", "83001"),
            ("conv_pg_d_sub", f"zalo:{conn_colon.id}:83001", "Nhóm SUB", "83001"),
        ):
            db.add(Conversation(
                id=cid, account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
                external_thread_id=ext_tid, customer_name=name,
                handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
            ))
            db.flush()
            db.add(ConversationContext(
                conversation_id=cid, peer_kind="GROUP", thread_type="1",
                native_thread_id=tid, display_name=name if cid != "conv_pg_d_g2" else "Nhóm Nguồn Cũ",
                provider="ctdozlite", evidence_json="{}", updated_at=BASE_STAMP,
            ))
        db.add(Conversation(
            id="conv_pg_d_b", account_id=acc_b.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn_a.id}:83009", customer_name="Nhóm Acc B",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        ))
        db.commit()

    # 1. Read-only inventory on real PG16 isolates conn_a from CONN_PG_D1 and conn_pg_d1:sub.
    with factory() as db:
        inv = inventory_connection_inbox_metadata(db, "conn_pg_d1")
        assert inv.conversations_scanned == 2
        assert inv.groups_missing_official_count == 2
        assert inv.generated_placeholder_titles == 1

    # 2. Non-SQLite DIRTY_CALLER_SESSION check on PostgreSQL:
    # Even a SELECT-opened transaction or pending object on PostgreSQL MUST fail closed with DIRTY_CALLER_SESSION!
    with factory() as db:
        _ = db.get(Account, "acc_pg_d1")  # starts PG transaction!
        assert db.in_transaction() is True
        with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
            run_connection_metadata_backfill(
                db, "conn_pg_d1", lambda _c, _s: BackfillPage(items=[]), dry_run=False,
            )
        db.rollback()

        pending = Account(id="acc_pg_pending", name="Pending PG", channel_type=ChannelType.ZALO.value)
        db.add(pending)
        with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
            run_connection_metadata_backfill(
                db, "conn_pg_d1", lambda _c, _s: BackfillPage(items=[]), dry_run=False,
                should_stop=lambda: True,
            )
        assert pending in db.new
        db.rollback()

    # 3. Durable page 1 commit with exact 512-char cursor (PG String(512) boundary!), crash on page 2 rolls back, fresh session resumes & completes!
    fresh_ms = int((BASE_STAMP + timedelta(hours=3)).timestamp() * 1000)
    cursor_512 = "c" * 512
    avatar_1 = "https://s120-ava-talk.zadn.vn/group/83001.jpg"
    boom = {"once": True}

    def pg_pages(cursor: str | None, _size: int) -> BackfillPage:
        if cursor is None:
            return BackfillPage(
                items=[{"kind": "group", "thread_id": "83001", "thread_name": "Nhóm PG 1", "member_count": 25, "group_avatar": avatar_1, "observed_at_ms": fresh_ms}],
                next_cursor=cursor_512,
                has_more=True,
            )
        if boom["once"]:
            boom["once"] = False
            raise RuntimeError("Simulated PG page-2 crash")
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "83002", "thread_name": "Nhóm PG 2 Mới", "member_count": 30, "observed_at_ms": fresh_ms}],
            next_cursor=None,
            has_more=False,
        )

    # >512 cursor rejected BEFORE touching PG!
    with factory() as db:
        with pytest.raises(BackfillScopeError, match="INVALID_NEXT_CURSOR"):
            run_connection_metadata_backfill(
                db, "conn_pg_d1",
                lambda _c, _s: BackfillPage(items=[], next_cursor="x" * 513, has_more=True),
                dry_run=False,
            )

    with factory() as db:
        with pytest.raises(RuntimeError, match="Simulated PG page-2 crash"):
            run_connection_metadata_backfill(db, "conn_pg_d1", pg_pages, scope="groups", dry_run=False)

    # Fresh PG session sees page 1 committed with 512-char checkpoint cursor, page 2 untouched!
    with factory() as db:
        cp = db.get(SyncCheckpoint, "p04d_backfill:conn_pg_d1:groups")
        assert cp is not None and cp.last_cursor == cursor_512 and cp.status == "RUNNING"
        assert native_group_count(db.get(ConversationContext, "conv_pg_d_g1")) == 25
        assert native_group_avatar(db.get(ConversationContext, "conv_pg_d_g1")) == avatar_1
        assert native_group_count(db.get(ConversationContext, "conv_pg_d_g2")) is None

    # Resume from a clean fresh PG session with stop after pacing -> completes on next clean session!
    stop_flag = {"s": True}
    with factory() as db:
        r_stop = run_connection_metadata_backfill(
            db, "conn_pg_d1", pg_pages, scope="groups", dry_run=False, should_stop=lambda: stop_flag["s"],
        )
        assert r_stop.status == "STOPPED" and r_stop.pages_fetched == 0

    with factory() as db:
        r_done = run_connection_metadata_backfill(db, "conn_pg_d1", pg_pages, scope="groups", dry_run=False)
        assert r_done.status == "COMPLETED" and r_done.groups_updated == 1

    # Idempotent replay from start updates 0 groups and preserves CRM alias!
    with factory() as db:
        r_replay = run_connection_metadata_backfill(
            db, "conn_pg_d1", pg_pages, scope="groups", dry_run=False, resume=False, start_cursor=None,
        )
        assert r_replay.groups_updated == 0 and r_replay.groups_unchanged == 2
        g2 = db.get(Conversation, "conv_pg_d_g2")
        ctx2 = db.get(ConversationContext, "conv_pg_d_g2")
        assert g2 is not None and ctx2 is not None
        assert native_group_title(ctx2) == "Nhóm PG 2 Mới"
        assert native_group_crm_alias(g2, ctx2) == "Biệt danh CRM PG"

    # Connection binding drift from another PG session between pages fails closed!
    def rebinding_pg_source(cursor: str | None, _size: int) -> BackfillPage:
        if cursor is None:
            return BackfillPage(items=[], next_cursor="p2_rebind", has_more=True)
        with factory() as other:
            c_row = other.get(ExternalConnection, "conn_pg_d1")
            assert c_row is not None
            c_row.account_id = "acc_pg_d2"
            other.commit()
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "83009", "thread_name": "HIJACK_PG", "member_count": 99}],
            has_more=False,
        )

    with factory() as db:
        with pytest.raises(BackfillScopeError, match="CONNECTION_BINDING_CHANGED"):
            run_connection_metadata_backfill(
                db, "conn_pg_d1", rebinding_pg_source, scope="groups", dry_run=False, resume=False,
            )
    with factory() as db:
        assert db.get(Conversation, "conv_pg_d_b").customer_name == "Nhóm Acc B"


def test_pg_p04e_independent_sale_reads_media_no_store_and_real_lease_uncertain(
    pg_session_factory, monkeypatch: pytest.MonkeyPatch,
):
    """P0.4E on real PG16: independent Sale reads, Host+Sale private no-store media, real auto-bind/outbound-lease/complete, crash->UNCERTAIN no re-lease & 409 on distinct send."""
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    monkeypatch.setattr(settings, "admin_api_token", "pg16-p04e-secret")

    uin = "640001"
    aid = f"acc_zalo_{uin}"
    with factory() as db:
        ensure_desk_sync_tables(db)
        acc = Account(
            id=aid, name="PG Zalo E", channel_type=ChannelType.ZALO.value,
            status=AccountStatus.ACTIVE.value, messenger_mode=MessengerMode.HUMAN_ONLY.value,
        )
        conn = ExternalConnection(
            id="conn_pg_e", connector_type="zalo_ctdozlite", label="PG E",
            account_id=aid, external_id=uin, enabled=True, status="CONNECTED",
            meta_json=json.dumps({"own_id": uin, "version": "0.2.0-beta", "relay_mode": True}),
        )
        db.add_all([acc, conn])
        db.flush()
        conv = Conversation(
            id="conv_pg_e1", account_id=aid, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn.id}:99401", customer_name="Khach PG E",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, handoff_version=1, context_version=1,
            sync_state=SyncState.READY.value,
        )
        db.add(conv)
        db.flush()
        inb_name = "inb_" + "f" * 16 + ".png"
        inb_dir = get_inbound_media_cache_dir()
        inb_dir.mkdir(parents=True, exist_ok=True)
        (inb_dir / inb_name).write_bytes(_tiny_png_bytes())
        asset, _, _ = save_durable_media_blob(
            db, raw_bytes=_tiny_png_bytes((90, 90, 210)),
            original_filename="pg_e.png", content_type="image/png", commit=True,
        )
        m1 = Message(
            id="mpg_e1", account_id=aid, conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value, external_msg_id="ext_pg_e1",
            sender_origin=SenderOrigin.CUSTOMER.value, content_text="Ảnh khách gửi 0988777666",
            created_at=BASE_STAMP,
        )
        db.add(m1)
        db.flush()
        db.add(MessageContent(
            message_id=m1.id, content_kind="IMAGE",
            media_urls_json=json.dumps([f"/api/media/inbound/{inb_name}", f"/api/media/files/{asset.id}"]),
            metadata_json="{}",
        ))
        mark_conversation_unread(db, conv.id, commit=False)

        sale_a, sess_a, tok_a = create_desk_user(
            db, username="pg_e_sale_a", display_name="PG Sale A", role="SALE",
            allowed_account_ids=[aid], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True},
        )
        _sale_b, _sess_b, tok_b = create_desk_user(
            db, username="pg_e_sale_b", display_name="PG Sale B", role="SALE",
            allowed_account_ids=[aid], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": False, "view_phone": False},
        )
        _host_u, _host_s, host_tok = create_desk_user(
            db, username="pg_e_host", display_name="PG Host Relay", role="OWNER",
            allowed_account_ids=[aid], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True},
        )
        db.commit()
        asset_id = asset.id
        sale_a_id = sale_a.id
        sess_a_id = sess_a.id

    app.dependency_overrides[get_db] = _override_pg_db(factory)
    sale_a_cookies, _ = _sale_web_cookies_and_csrf(sess_a_id)
    sale_a_desk = TestClient(app, headers={"Authorization": f"Bearer {tok_a}"})
    sale_a_web = TestClient(app, cookies=sale_a_cookies)
    sale_b_desk = TestClient(app, headers={"Authorization": f"Bearer {tok_b}"})
    host_relay = TestClient(app, headers={"Authorization": f"Bearer {host_tok}"})
    host_master = TestClient(app, headers={"Authorization": f"Bearer {settings.admin_api_token}"})
    try:
        # 1. Independent Sale read markers on PG16.
        sa_conv = sale_a_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]
        assert sa_conv["is_unread"] is True
        assert sale_b_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]["is_unread"] is True
        r_read = sale_a_desk.post(
            "/api/desk/v1/threads/conv_pg_e1/read",
            json={
                "expected_context_version": sa_conv["context_version"],
                "expected_unread_version": sa_conv["unread_version"],
                "last_seen_message_id": "mpg_e1",
            },
        )
        assert r_read.status_code == 200, r_read.text
        assert sale_a_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]["is_unread"] is False
        assert sale_b_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]["is_unread"] is True

        # 2. Host + Sale private, no-store on all 3 media routes + mid-session revocation.
        for m_url, sa_c in (
            (f"/api/media/inbound/{inb_name}", sale_a_web),
            (f"/api/media/files/{asset_id}", sale_a_web),
            (f"/api/desk/v1/media/{asset_id}/bytes", sale_a_desk),
        ):
            r_sa = sa_c.get(m_url)
            r_hm = host_master.get(m_url)
            assert r_sa.status_code == 200 and "no-store" in r_sa.headers.get("cache-control", "").lower()
            assert r_hm.status_code == 200 and "no-store" in r_hm.headers.get("cache-control", "").lower()

        with factory() as db:
            update_desk_user_policy(
                db, sale_a_id,
                permissions={"view": True, "send": True, "read_attachments": False, "view_phone": False},
            )
            db.commit()
        assert sale_a_web.get(f"/api/media/inbound/{inb_name}").status_code == 403
        assert sale_a_desk.get(f"/api/desk/v1/media/{asset_id}/bytes").status_code == 403

        # 3. Real auto-bind, idempotent send, outbound-lease/complete, crash -> UNCERTAIN, no re-lease & 409 on distinct send!
        bound = host_relay.post(
            "/api/desk/v1/zalo/auto-bind",
            json={"uin": uin, "api_port": 17892, "relay_mode": True, "display_name": "PG Relay", "version": "0.2.0-beta"},
        )
        assert bound.status_code == 200, bound.text

        send_url = "/api/inbox/v2/conversations/conv_pg_e1/messages"
        cur = sale_a_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]
        req1 = {
            "request_id": "pg_req_001",
            "text": "Tin PG 1",
            "expected_context_version": cur["context_version"],
            "expected_handoff_version": cur["handoff_version"],
        }
        r1a = sale_a_desk.post(send_url, json=req1)
        r1b = sale_a_desk.post(send_url, json=req1)
        assert r1a.status_code == 200 and r1b.status_code == 200
        t1_id = r1a.json()["created_task_id"]
        assert r1b.json()["created_task_id"] == t1_id

        lease1 = host_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin})
        assert lease1.status_code == 200 and lease1.json()["leased"]["task_id"] == t1_id
        cmd1 = lease1.json()["leased"]
        rcpt1 = {
            "uin": uin,
            "task_id": cmd1["task_id"],
            "worker_id": cmd1["worker_id"],
            "task_lease_generation": cmd1["task_lease_generation"],
            "account_lock_generation": cmd1["account_lock_generation"],
            "outcome": "SUCCEEDED",
            "external_msg_id": "pg_fake_ext_1",
        }
        assert host_relay.post("/api/desk/v1/zalo/outbound-complete", json=rcpt1).status_code == 200
        assert host_relay.post("/api/desk/v1/zalo/outbound-complete", json=rcpt1).status_code == 409

        # Second send -> lease -> drop ACK -> real mark_crashed_sending_tasks_uncertain -> UNCERTAIN!
        cur2 = sale_a_desk.get("/api/desk/v1/threads/conv_pg_e1/messages").json()["conversation"]
        req2 = {
            "request_id": "pg_req_002",
            "text": "Tin PG 2 mất ACK",
            "expected_context_version": cur2["context_version"],
            "expected_handoff_version": cur2["handoff_version"],
        }
        t2_id = sale_a_desk.post(send_url, json=req2).json()["created_task_id"]
        lease2 = host_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin})
        assert lease2.status_code == 200 and lease2.json()["leased"]["task_id"] == t2_id
        cmd2 = lease2.json()["leased"]

        with factory() as db:
            assert mark_crashed_sending_tasks_uncertain(db) >= 1
            assert db.get(Task, t2_id, populate_existing=True).status == TaskStatus.UNCERTAIN.value

        # Late complete 409, fresh relay client gets leased=None, distinct request_id blocked 409!
        assert host_relay.post("/api/desk/v1/zalo/outbound-complete", json={
            "uin": uin, "task_id": cmd2["task_id"], "worker_id": cmd2["worker_id"],
            "task_lease_generation": cmd2["task_lease_generation"],
            "account_lock_generation": cmd2["account_lock_generation"],
            "outcome": "SUCCEEDED", "external_msg_id": "pg_fake_ext_2",
        }).status_code == 409
        with TestClient(app, headers={"Authorization": f"Bearer {host_tok}"}) as fresh_relay:
            assert fresh_relay.post("/api/desk/v1/zalo/outbound-lease", json={"uin": uin}).json()["leased"] is None
        assert sale_a_desk.post(send_url, json={**req2, "request_id": "pg_req_003_distinct"}).status_code == 409
    finally:
        for c in (sale_a_desk, sale_a_web, sale_b_desk, host_relay, host_master):
            c.close()
        app.dependency_overrides.pop(get_db, None)
