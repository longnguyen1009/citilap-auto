"""P0.4D offline SQLite regressions for connection-scoped inventory and resumable metadata backfill."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.core.desk_reads import StaffRead
from app.core.desk_sync import DeskSyncEvent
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
)
from app.core.models import (
    AIAgentDecision,
    Account,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    MessageContent,
    OutboundDispatch,
    PageInboundReceipt,
    SyncCheckpoint,
    SyncState,
    Task,
)

BASE_STAMP = datetime(2026, 12, 22, 9, 0, 0, tzinfo=UTC)


def _seed_zalo_conn(db: Session, suffix: str, uin: str) -> tuple[Account, ExternalConnection]:
    acc = Account(id=f"acc_d_{suffix}", name=f"Zalo Nick {suffix}", channel_type=ChannelType.ZALO.value)
    conn = ExternalConnection(
        id=f"conn_d_{suffix}",
        connector_type="zalo_ctdozlite",
        label=f"Zalo {suffix}",
        external_id=uin,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"own_id": uin, "version": "0.2.0", "supports_v2_api": True}),
    )
    db.add_all([acc, conn])
    db.flush()
    return acc, conn


def _snapshot_side_effect_tables(db: Session) -> dict[str, object]:
    """Capture invariant tables from a separate read-only session so caller session stays clean."""
    with Session(bind=db.get_bind()) as snap:
        return {
            "message_ids": sorted(r[0] for r in snap.query(Message.id).all()),
            "conv_invariants": sorted(
                (c.id, c.handoff_state, c.handoff_version, c.context_version, c.sync_state)
                for c in snap.query(Conversation).all()
            ),
            "inbox_states": sorted(
                (s.conversation_id, s.is_unread, s.unread_count, s.last_read_at, s.ai_draft_text)
                for s in snap.query(ConversationInboxState).all()
            ),
            "staff_reads": snap.query(StaffRead).count(),
            "tasks": snap.query(Task).count(),
            "dispatches": snap.query(OutboundDispatch).count(),
            "receipts": snap.query(PageInboundReceipt).count(),
            "sync_events": snap.query(DeskSyncEvent).count(),
            "ai_decisions": snap.query(AIAgentDecision).count(),
        }


def _snapshot_metadata_tables(db: Session) -> dict[str, object]:
    with Session(bind=db.get_bind()) as snap:
        return {
            "conv_names": sorted((c.id, c.customer_name) for c in snap.query(Conversation).all()),
            "contexts": sorted(
                (x.conversation_id, x.peer_kind, x.native_thread_id, x.display_name, x.provider, x.evidence_json)
                for x in snap.query(ConversationContext).all()
            ),
            "message_contents": sorted(
                (mc.message_id, mc.content_kind, mc.sender_id, mc.metadata_json)
                for mc in snap.query(MessageContent).all()
            ),
            "checkpoints": sorted(
                (cp.id, cp.target_id, cp.status, cp.last_cursor, cp.conversations_synced, cp.messages_synced)
                for cp in snap.query(SyncCheckpoint).all()
            ),
        }


def test_p04d_inventory_is_read_only_bounded_pii_free_and_isolated_across_connections(
    db_session: Session, tmp_path: Path,
):
    acc_a, conn_a = _seed_zalo_conn(db_session, "inv_a", "88001")
    acc_b, conn_b = _seed_zalo_conn(db_session, "inv_b", "88002")

    # Seed one valid MediaAsset in DB + one existing local inbound file in tmp_path.
    folder = MediaFolder(id="fld_d1", name="Test", slug="test")
    db_session.add(folder)
    db_session.flush()
    asset = MediaAsset(
        id="asset_ok_1", folder_id=folder.id, file_name="ok.png",
        mime_type="image/png", sha256_hex="a" * 64,
    )
    db_session.add(asset)
    existing_inb = "inb_" + "1" * 16 + ".jpg"
    missing_inb = "inb_" + "2" * 16 + ".jpg"
    (tmp_path / existing_inb).write_bytes(b"fakeimg")

    # Connection A: group with placeholder name, missing count/avatar, incomplete album, missing/unknown files, dup cli_msg_id, foreign row.
    conv_a1 = Conversation(
        id="conv_a1", account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:77001", customer_name="Nhóm 77001",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add(conv_a1)
    db_session.flush()
    db_session.add(ConversationContext(
        conversation_id=conv_a1.id, peer_kind="GROUP", thread_type="1",
        native_thread_id="77001", display_name="Nhóm 77001", provider="ctdozlite", evidence_json="{}",
    ))
    db_session.add(ConversationInboxState(conversation_id=conv_a1.id, is_unread=True, unread_count=3))

    # Album with total=4, only slots 0 and 1 present (2 missing slots) + 1 invalid album_layout.
    m1 = Message(
        id="ma_1", account_id=acc_a.id, conversation_id=conv_a1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_1",
        content_text="secret customer phone 0901234567", created_at=BASE_STAMP,
    )
    m2 = Message(
        id="ma_2", account_id=acc_a.id, conversation_id=conv_a1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_2",
        content_text="[Hình ảnh]", created_at=BASE_STAMP + timedelta(seconds=1),
    )
    m3 = Message(
        id="ma_3", account_id=acc_a.id, conversation_id=conv_a1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_3",
        content_text="[Hình ảnh]", created_at=BASE_STAMP + timedelta(seconds=2),
    )
    # Corrupted foreign-account message pointing at conv_a1.
    m_foreign = Message(
        id="ma_foreign", account_id=acc_b.id, conversation_id=conv_a1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_foreign",
        content_text="must not leak", created_at=BASE_STAMP + timedelta(seconds=3),
    )
    db_session.add_all([m1, m2, m3, m_foreign])
    db_session.flush()
    db_session.add_all([
        MessageContent(
            message_id=m1.id, content_kind="IMAGE",
            media_urls_json=json.dumps([
                "/api/media/files/asset_ok_1",           # exists
                "/api/media/files/asset_missing_99",     # known missing
                f"/api/desk/v1/media/inbound/{existing_inb}",  # exists in tmp_path
                f"/api/desk/v1/media/inbound/{missing_inb}",   # known missing in tmp_path
                "https://cdn.example.org/ext.jpg",       # unknown external
            ]),
            metadata_json=json.dumps({
                "cli_msg_id": "dup_cli_1",
                "media_metadata": {"album_layout": {"id": "alb_1", "index": 0, "total": 4}},
            }),
        ),
        MessageContent(
            message_id=m2.id, content_kind="IMAGE",
            media_urls_json=json.dumps(["https://cdn.example.org/expired.jpg"]),
            metadata_json=json.dumps({
                "cli_msg_id": "dup_cli_1",  # duplicate cli_msg_id in same thread!
                "mirror_status": "expired",  # known missing
                "media_metadata": {"album_layout": {"id": "alb_1", "index": 1, "total": 4}},
            }),
        ),
        MessageContent(
            message_id=m3.id, content_kind="IMAGE",
            media_urls_json="[]",
            metadata_json=json.dumps({
                "media_metadata": {"album_layout": {"id": "bad", "index": 9, "total": 2}},  # invalid slot
            }),
        ),
    ])

    # Connection B shares identical threadId="77001" and external_msg_id="ext_1": must NOT mix into A!
    conv_b1 = Conversation(
        id="conv_b1", account_id=acc_b.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_b.id}:77001", customer_name="Nhóm Nick B Chính Thức",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add(conv_b1)
    db_session.flush()
    db_session.add(ConversationContext(
        conversation_id=conv_b1.id, peer_kind="GROUP", thread_type="1",
        native_thread_id="77001", display_name="Nhóm Nick B Chính Thức", provider="ctdozlite",
        evidence_json=json.dumps({"memberCount": 18}),
    ))
    db_session.add(Message(
        id="mb_1", account_id=acc_b.id, conversation_id=conv_b1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="ext_1",
        content_text="Nick B message", created_at=BASE_STAMP,
    ))
    db_session.commit()

    before_side = _snapshot_side_effect_tables(db_session)
    before_meta = _snapshot_metadata_tables(db_session)

    # Also prove no_autoflush: stage a transient object and verify inventory does not flush it.
    inv_a = inventory_connection_inbox_metadata(
        db_session, conn_a.id, batch_size=2, media_root=tmp_path,
    )
    d = inv_a.to_dict()
    assert d["connection_id"] == conn_a.id
    assert d["account_id"] == acc_a.id
    assert d["conversations_scanned"] == 1 and d["conversations_truncated"] is False
    assert d["messages_scanned"] == 3 and d["messages_truncated"] is False
    assert d["generated_placeholder_titles"] == 1
    assert d["groups_total"] == 1
    assert d["groups_missing_official_count"] == 1
    assert d["groups_missing_source_title"] == 1
    assert d["groups_missing_avatar"] == 1
    assert d["album_messages_scanned"] == 3
    assert d["album_slots_missing_or_invalid"] == 3  # 1 invalid + 2 missing slots (2,3 of 4)
    assert d["media_files_known_missing"] == 3  # asset_missing_99 + missing_inb + expired
    assert d["media_files_unknown_status"] == 1  # external https URL
    assert d["duplicate_source_ids"] == 1  # dup_cli_1
    assert d["foreign_account_message_rows"] == 1

    # Without media_root, local inbound paths are classified as unknown (never silently assumed missing).
    inv_no_fs = inventory_connection_inbox_metadata(db_session, conn_a.id, batch_size=2)
    assert inv_no_fs.media_files_known_missing == 2  # asset_missing_99 + expired
    assert inv_no_fs.media_files_unknown_status == 3  # existing_inb + missing_inb + external https

    # Truncation check when max_messages=2.
    inv_trunc = inventory_connection_inbox_metadata(db_session, conn_a.id, batch_size=2, max_messages=2)
    assert inv_trunc.messages_scanned == 2 and inv_trunc.messages_truncated is True

    # Zero PII and zero raw filesystem paths in serialized report.
    dumped = json.dumps(d)
    for forbidden in ("0901234567", str(tmp_path), existing_inb, missing_inb, "Nhóm 77001", "must not leak"):
        assert forbidden not in dumped

    # Connection B inventory is completely isolated from A.
    inv_b = inventory_connection_inbox_metadata(db_session, conn_b.id)
    assert inv_b.conversations_scanned == 1
    assert inv_b.groups_missing_official_count == 0
    assert inv_b.generated_placeholder_titles == 0
    assert inv_b.duplicate_source_ids == 0

    assert _snapshot_side_effect_tables(db_session) == before_side
    assert _snapshot_metadata_tables(db_session) == before_meta


def test_p04d_backfill_dry_run_default_repairs_groups_and_albums_preserves_crm_alias_and_invariants(
    db_session: Session,
):
    acc_a, conn_a = _seed_zalo_conn(db_session, "bf_a", "88010")
    acc_b, conn_b = _seed_zalo_conn(db_session, "bf_b", "88011")

    # Group 1: ZERO messages, placeholder customer_name -> should still be repaired!
    conv_g1 = Conversation(
        id="conv_g1", account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:90001", customer_name="Nhóm 90001",
        handoff_state=HandoffState.AI_DRAFT.value, handoff_version=3, context_version=7,
        sync_state=SyncState.READY.value,
    )
    # Group 2: Operator CRM alias set -> source title/count/avatar repaired, CRM alias preserved!
    conv_g2 = Conversation(
        id="conv_g2", account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_a.id}:90002", customer_name="Biệt danh CRM VIP",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, handoff_version=2, context_version=4,
        sync_state=SyncState.READY.value,
    )
    # Connection B shares same threadId="90001": must NEVER be touched by conn_a backfill!
    conv_b_same = Conversation(
        id="conv_b_same", account_id=acc_b.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn_b.id}:90001", customer_name="Nhóm B Riêng",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add_all([conv_g1, conv_g2, conv_b_same])
    db_session.flush()
    db_session.add_all([
        ConversationContext(
            conversation_id=conv_g1.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="90001", display_name="Nhóm 90001", provider="ctdozlite",
            evidence_json="{}", updated_at=BASE_STAMP,
        ),
        ConversationContext(
            conversation_id=conv_g2.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="90002", display_name="Nhóm Nguồn Cũ", provider="ctdozlite",
            evidence_json=json.dumps({"memberCount": 20, "backfillObservedAtMs": int(BASE_STAMP.timestamp() * 1000)}),
            updated_at=BASE_STAMP,
        ),
        ConversationInboxState(
            conversation_id=conv_g2.id, is_unread=True, unread_count=5, ai_draft_text="Nháp AI đang chờ",
        ),
    ])

    # Messages in conv_g2: 2 album photos missing album_layout/sender_id + 1 recalled photo (must NOT be touched).
    m_alb0 = Message(
        id="m_alb0", account_id=acc_a.id, conversation_id=conv_g2.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="5001",
        content_text="[Hình ảnh]", created_at=BASE_STAMP,
    )
    m_alb1 = Message(
        id="m_alb1", account_id=acc_a.id, conversation_id=conv_g2.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="5002",
        content_text="[Hình ảnh]", created_at=BASE_STAMP + timedelta(seconds=1),
    )
    m_rec = Message(
        id="m_rec", account_id=acc_a.id, conversation_id=conv_g2.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="5003",
        content_text="[Tin nhắn đã thu hồi]", created_at=BASE_STAMP + timedelta(seconds=2),
    )
    db_session.add_all([m_alb0, m_alb1, m_rec])
    db_session.flush()
    db_session.add_all([
        MessageContent(message_id=m_alb0.id, content_kind="IMAGE", media_urls_json="[]", metadata_json="{}"),
        MessageContent(message_id=m_alb1.id, content_kind="IMAGE", sender_id="existing_uid", media_urls_json="[]", metadata_json="{}"),
        MessageContent(
            message_id=m_rec.id, content_kind="RECALLED", media_urls_json="[]",
            metadata_json=json.dumps({"is_recalled": True}),
        ),
    ])
    db_session.commit()

    avatar_1 = "https://s120-ava-talk.zadn.vn/group/90001.jpg"
    avatar_2 = "https://s120-ava-talk.zadn.vn/group/90002.jpg"
    stale_ms = int((BASE_STAMP - timedelta(hours=1)).timestamp() * 1000)
    fresh_ms = int((BASE_STAMP + timedelta(hours=1)).timestamp() * 1000)
    pages = {
        None: BackfillPage(
            items=[
                # Valid group repair with zero messages
                {"kind": "group", "thread_id": "90001", "thread_name": "Nhóm Chính Thức 1", "member_count": 25, "group_avatar": avatar_1, "observed_at_ms": fresh_ms},
                # Stale group repair (observed_at_ms < existing) -> skipped_stale!
                {"kind": "group", "thread_id": "90002", "thread_name": "Tên Cũ Stale", "member_count": 9, "observed_at_ms": stale_ms},
                # Newer group repair on conv_g2 -> updates source title/count/avatar, preserves CRM alias!
                {"kind": "group", "thread_id": "90002", "thread_name": "Nhóm Nguồn Mới", "member_count": 30, "group_avatar": avatar_2, "observed_at_ms": fresh_ms},
                # Foreign connection_id -> rejected!
                {"kind": "group", "connection_id": conn_b.id, "thread_id": "90001", "thread_name": "Hijack"},
                # Malformed member_count -> rejected!
                {"kind": "group", "thread_id": "90001", "member_count": -5},
            ],
            next_cursor="p2",
            has_more=True,
        ),
        "p2": BackfillPage(
            items=[
                # Album slot 0: repairs album_layout and fills missing sender_id
                {"kind": "album", "thread_id": "90002", "external_msg_id": "5001", "sender_id": "uid_member_1", "album_layout": {"id": "alb_500", "index": 0, "total": 2}, "observed_at_ms": fresh_ms},
                # Album slot 1: repairs album_layout, NEVER overwrites existing_uid!
                {"kind": "album", "thread_id": "90002", "external_msg_id": "5002", "sender_id": "other_uid", "album_layout": {"id": "alb_500", "index": 1, "total": 2}, "observed_at_ms": fresh_ms},
                # Recalled message -> skipped_recalled, NEVER revived!
                {"kind": "album", "thread_id": "90002", "external_msg_id": "5003", "album_layout": {"id": "alb_rec", "index": 0, "total": 2}},
                # Nonexistent message -> rejected (never creates messages!)
                {"kind": "album", "thread_id": "90002", "external_msg_id": "9999", "album_layout": {"id": "alb_x", "index": 0, "total": 2}},
            ],
            next_cursor=None,
            has_more=False,
        ),
    }
    paced_calls: list[tuple[int, float]] = []

    def source(cursor: str | None, size: int) -> BackfillPage:
        return pages[cursor]

    before_side = _snapshot_side_effect_tables(db_session)
    before_meta = _snapshot_metadata_tables(db_session)

    # 1. Default dry_run=True performs ZERO DB writes!
    dry_report = run_connection_metadata_backfill(
        db_session, conn_a.id, source, page_size=10, pace=lambda idx, w: paced_calls.append((idx, w)),
    )
    assert dry_report.dry_run is True
    assert dry_report.status == "DRY_RUN"
    assert dry_report.pages_fetched == 2
    assert dry_report.groups_updated == 2
    assert dry_report.albums_updated == 2
    assert dry_report.skipped_recalled == 1
    assert dry_report.skipped_stale == 1
    assert dry_report.rejected_count == 3
    assert dry_report.rejection_reasons == {
        "FOREIGN_SCOPE": 1,
        "INVALID_MEMBER_COUNT": 1,
        "MESSAGE_NOT_FOUND": 1,
    }
    assert len(paced_calls) == 1
    assert _snapshot_side_effect_tables(db_session) == before_side
    assert _snapshot_metadata_tables(db_session) == before_meta

    # 2. Live offline run (dry_run=False) applies repairs and persists SyncCheckpoint.
    live_report = run_connection_metadata_backfill(
        db_session, conn_a.id, source, dry_run=False, page_size=10,
    )
    assert live_report.status == "COMPLETED"
    assert live_report.groups_updated == 2
    assert live_report.albums_updated == 2
    assert live_report.skipped_recalled == 1
    assert live_report.skipped_stale == 1
    assert live_report.next_cursor is None and live_report.has_more is False

    # Verify repaired group 1 (placeholder upgraded + auto-copied so crm_alias == "").
    db_session.expire_all()
    g1 = db_session.get(Conversation, conv_g1.id)
    ctx1 = db_session.get(ConversationContext, conv_g1.id)
    assert g1 is not None and ctx1 is not None
    assert native_group_title(ctx1) == "Nhóm Chính Thức 1"
    assert native_group_count(ctx1) == 25
    assert native_group_avatar(ctx1) == avatar_1
    assert native_group_crm_alias(g1, ctx1) == ""

    # Verify repaired group 2 (source title updated, CRM alias preserved!).
    g2 = db_session.get(Conversation, conv_g2.id)
    ctx2 = db_session.get(ConversationContext, conv_g2.id)
    assert g2 is not None and ctx2 is not None
    assert g2.customer_name == "Biệt danh CRM VIP"
    assert native_group_title(ctx2) == "Nhóm Nguồn Mới"
    assert native_group_count(ctx2) == 30
    assert native_group_avatar(ctx2) == avatar_2
    assert native_group_crm_alias(g2, ctx2) == "Biệt danh CRM VIP"

    # Verify connection B was completely untouched.
    gb = db_session.get(Conversation, conv_b_same.id)
    assert gb is not None and gb.customer_name == "Nhóm B Riêng"

    # Verify album metadata repaired & recalled untouched.
    mc0 = db_session.get(MessageContent, m_alb0.id)
    mc1 = db_session.get(MessageContent, m_alb1.id)
    mc_rec = db_session.get(MessageContent, m_rec.id)
    assert mc0 is not None and mc0.sender_id == "uid_member_1"
    assert json.loads(mc0.metadata_json)["media_metadata"]["album_layout"] == {"id": "alb_500", "index": 0, "total": 2}
    assert mc1 is not None and mc1.sender_id == "existing_uid"  # never overwritten!
    assert json.loads(mc1.metadata_json)["media_metadata"]["album_layout"] == {"id": "alb_500", "index": 1, "total": 2}
    assert mc_rec is not None and "media_metadata" not in json.loads(mc_rec.metadata_json)

    # Verify ALL side-effect invariants unchanged (no messages, unread, AI, tasks, drafts, etc.).
    assert _snapshot_side_effect_tables(db_session) == before_side
    db_session.rollback()  # end inspection SELECT tx before next dedicated write run

    # 3. Same-page replay idempotence: re-running from start updates 0 groups and 0 albums!
    after_live_meta = _snapshot_metadata_tables(db_session)
    replay_report = run_connection_metadata_backfill(
        db_session, conn_a.id, source, dry_run=False, page_size=10, resume=False, start_cursor=None,
    )
    assert replay_report.groups_updated == 0
    assert replay_report.albums_updated == 0
    assert replay_report.groups_unchanged == 2
    assert replay_report.albums_unchanged == 2
    assert _snapshot_metadata_tables(db_session) == after_live_meta
    assert _snapshot_side_effect_tables(db_session) == before_side


def test_p04d_stop_limits_failure_rollback_durable_resume_and_checkpoint_scope(
    db_session: Session,
):
    acc, conn = _seed_zalo_conn(db_session, "res", "88020")
    for idx in range(1, 4):
        conv = Conversation(
            id=f"conv_res_{idx}", account_id=acc.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=f"zalo:{conn.id}:9500{idx}", customer_name=f"Nhóm 9500{idx}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        )
        db_session.add(conv)
        db_session.flush()
        db_session.add(ConversationContext(
            conversation_id=conv.id, peer_kind="GROUP", thread_type="1",
            native_thread_id=f"9500{idx}", display_name=f"Nhóm 9500{idx}", provider="ctdozlite", evidence_json="{}",
        ))
    db_session.commit()

    fetched_cursors: list[str | None] = []
    fail_on_p2 = {"boom": True}

    def source(cursor: str | None, size: int) -> BackfillPage:
        fetched_cursors.append(cursor)
        if cursor is None:
            return BackfillPage(
                items=[{"kind": "group", "thread_id": "95001", "thread_name": "Nhóm 1 OK", "member_count": 11}],
                next_cursor="cur_2",
                has_more=True,
            )
        if cursor == "cur_2":
            if fail_on_p2["boom"]:
                fail_on_p2["boom"] = False
                raise RuntimeError("Simulated mid-backfill crash on page 2")
            return BackfillPage(
                items=[{"kind": "group", "thread_id": "95002", "thread_name": "Nhóm 2 OK", "member_count": 22}],
                next_cursor="cur_3",
                has_more=True,
            )
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "95003", "thread_name": "Nhóm 3 OK", "member_count": 33}],
            next_cursor=None,
            has_more=False,
        )

    # 1. Crash on page 2: page 1 stays committed with checkpoint="cur_2", page 2 rolls back cleanly!
    with pytest.raises(RuntimeError, match="Simulated mid-backfill crash"):
        run_connection_metadata_backfill(db_session, conn.id, source, scope="groups", dry_run=False, page_size=5)

    # Open a brand-new SQLAlchemy session against the same engine to prove durable cross-session resume.
    with Session(bind=db_session.get_bind()) as fresh_db:
        cp = fresh_db.get(SyncCheckpoint, f"p04d_backfill:{conn.id}:groups")
        assert cp is not None
        assert cp.last_cursor == "cur_2"
        assert cp.status == "RUNNING"
        assert native_group_count(fresh_db.get(ConversationContext, "conv_res_1")) == 11
        assert native_group_count(fresh_db.get(ConversationContext, "conv_res_2")) is None
        fresh_db.rollback()  # keep dedicated session clean before write run

        # 2. Resume with should_stop after 1 page (before fetching cur_3)!
        fetched_cursors.clear()
        calls = {"n": 0}

        def stop_after_one() -> bool:
            calls["n"] += 1
            return calls["n"] > 2  # pre-check + post-pace check on page 0 -> stop before page 1

        r_stop = run_connection_metadata_backfill(
            fresh_db, conn.id, source, scope="groups", dry_run=False, page_size=5, should_stop=stop_after_one,
        )
        assert r_stop.status == "STOPPED"
        assert fetched_cursors == ["cur_2"]  # halted BEFORE fetching cur_3!
        assert r_stop.next_cursor == "cur_3"
        assert native_group_count(fresh_db.get(ConversationContext, "conv_res_2")) == 22
        assert native_group_count(fresh_db.get(ConversationContext, "conv_res_3")) is None
        fresh_db.rollback()

        # 3. Resume again -> fetches only cur_3 and completes!
        fetched_cursors.clear()
        r_done = run_connection_metadata_backfill(
            fresh_db, conn.id, source, scope="groups", dry_run=False, page_size=5,
        )
        assert r_done.status == "COMPLETED"
        assert fetched_cursors == ["cur_3"]
        assert r_done.next_cursor is None and r_done.has_more is False
        assert native_group_count(fresh_db.get(ConversationContext, "conv_res_3")) == 33

        # 4. Checkpoint scope mismatch (if connection switched account) fails closed!
        cp_row = fresh_db.get(SyncCheckpoint, f"p04d_backfill:{conn.id}:groups")
        assert cp_row is not None
        cp_row.target_id = f"{conn.id}:other_account"
        fresh_db.commit()
        with pytest.raises(BackfillScopeError, match="CHECKPOINT_SCOPE_MISMATCH"):
            run_connection_metadata_backfill(fresh_db, conn.id, source, scope="groups", dry_run=True)

        # 5. Bounds & malformed page guards.
        with pytest.raises(BackfillScopeError, match="INVALID_SCOPE"):
            run_connection_metadata_backfill(fresh_db, conn.id, source, scope="bad")
        with pytest.raises(BackfillScopeError, match="PAGE_EXCEEDS_REQUESTED_SIZE"):
            run_connection_metadata_backfill(
                fresh_db, conn.id,
                lambda _c, _s: BackfillPage(items=[{"kind": "group"}, {"kind": "group"}], has_more=False),
                scope="albums", page_size=1,
            )
        with pytest.raises(BackfillScopeError, match="INVALID_NEXT_CURSOR"):
            run_connection_metadata_backfill(
                fresh_db, conn.id,
                lambda c, _s: BackfillPage(items=[], next_cursor=c, has_more=True),
                scope="albums", start_cursor="stuck",
            )


def test_p04d_no_autoflush_limits_ambiguous_message_and_mid_page_rollback(
    db_session: Session, monkeypatch: pytest.MonkeyPatch,
):
    acc, conn = _seed_zalo_conn(db_session, "edge", "88030")
    conv = Conversation(
        id="conv_edge_1", account_id=acc.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:96001", customer_name="Nhóm 96001",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(ConversationContext(
        conversation_id=conv.id, peer_kind="GROUP", thread_type="1",
        native_thread_id="96001", display_name="Nhóm 96001", provider="ctdozlite", evidence_json="{}",
    ))
    # Two rows with the same external_msg_id (e.g. legacy channel_type drift) in the same conversation -> AMBIGUOUS_MESSAGE.
    db_session.add_all([
        Message(
            id="m_amb_1", account_id=acc.id, conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value, external_msg_id="dup_ext_96",
            content_text="[Hình ảnh]", created_at=BASE_STAMP,
        ),
        Message(
            id="m_amb_2", account_id=acc.id, conversation_id=conv.id,
            channel_type="ZALO_LEGACY", external_msg_id="dup_ext_96",
            content_text="[Hình ảnh]", created_at=BASE_STAMP + timedelta(seconds=1),
        ),
    ])
    db_session.commit()

    # 1. Prove no_autoflush on both inventory and dry_run backfill:
    # Stage an intentionally invalid transient object (missing required slug) — any autoflush would raise IntegrityError.
    bad_pending = MediaFolder(id="fld_unflushed", name="Unflushed", slug=None)  # type: ignore[arg-type]
    db_session.add(bad_pending)
    try:
        inv = inventory_connection_inbox_metadata(db_session, conn.id)
        assert inv.duplicate_source_ids == 1
        assert bad_pending in db_session.new

        dry = run_connection_metadata_backfill(
            db_session,
            conn.id,
            lambda _c, _s: BackfillPage(
                items=[
                    {"kind": "group", "thread_id": "96001", "thread_name": "Nhóm Edge", "member_count": 12},
                    {"kind": "album", "thread_id": "96001", "external_msg_id": "dup_ext_96", "album_layout": {"id": "alb_amb", "index": 0, "total": 2}},
                ],
                has_more=False,
            ),
            dry_run=True,
        )
        assert dry.groups_updated == 1
        assert dry.rejection_reasons.get("AMBIGUOUS_MESSAGE") == 1
        assert bad_pending in db_session.new
    finally:
        db_session.expunge(bad_pending)

    # 2. Prove max_pages=1 and max_items=1 return LIMIT_REACHED without over-fetching.
    fetched: list[tuple[str | None, int]] = []

    def multi_page_source(cursor: str | None, size: int) -> BackfillPage:
        fetched.append((cursor, size))
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "96001", "member_count": 12}],
            next_cursor=f"next_{len(fetched)}",
            has_more=True,
        )

    r_max_pages = run_connection_metadata_backfill(
        db_session, conn.id, multi_page_source, scope="groups", dry_run=False, page_size=5, max_pages=1, max_items=10,
    )
    assert r_max_pages.status == "LIMIT_REACHED"
    assert r_max_pages.pages_fetched == 1 and r_max_pages.next_cursor == "next_1"

    fetched.clear()
    r_max_items = run_connection_metadata_backfill(
        db_session, conn.id, multi_page_source, scope="groups", dry_run=False, page_size=5, max_pages=5, max_items=1,
        resume=False, start_cursor="cur_limit",
    )
    assert r_max_items.status == "LIMIT_REACHED"
    assert fetched == [("cur_limit", 1)]

    # 3. Prove mid-page rollback: mutate conv_edge_1 in page, then fail commit -> mutation & checkpoint roll back!
    real_commit = db_session.commit

    def boom_commit() -> None:
        raise RuntimeError("Simulated DB commit failure")

    monkeypatch.setattr(db_session, "commit", boom_commit)
    with pytest.raises(RuntimeError, match="Simulated DB commit failure"):
        run_connection_metadata_backfill(
            db_session,
            conn.id,
            lambda _c, _s: BackfillPage(
                items=[{"kind": "group", "thread_id": "96001", "thread_name": "Should Roll Back", "member_count": 99}],
                next_cursor="never_committed",
                has_more=True,
            ),
            scope="groups",
            dry_run=False,
            resume=False,
            start_cursor="cur_before_fail",
        )
    monkeypatch.setattr(db_session, "commit", real_commit)

    db_session.expire_all()
    ctx_after = db_session.get(ConversationContext, conv.id)
    cp_after = db_session.get(SyncCheckpoint, f"p04d_backfill:{conn.id}:groups")
    assert ctx_after is not None and native_group_count(ctx_after) == 12
    assert native_group_title(ctx_after) == ""
    assert cp_after is not None and cp_after.last_cursor == "next_1"


def test_p04d_h1_rejects_dirty_pending_flushed_deleted_caller_sessions_without_commit_or_rollback(
    db_session: Session,
):
    """H1: Write mode rejects dirty/pending/flushed/deleted caller state without committing or rolling back."""
    acc, conn = _seed_zalo_conn(db_session, "h1", "88101")
    conv = Conversation(
        id="conv_h1", account_id=acc.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:91001", customer_name="Nhóm 91001",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(ConversationContext(
        conversation_id=conv.id, peer_kind="GROUP", thread_type="1",
        native_thread_id="91001", display_name="Nhóm 91001", provider="ctdozlite", evidence_json="{}",
    ))
    db_session.commit()

    def one_page(_c: str | None, _s: int) -> BackfillPage:
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "91001", "member_count": 15}],
            has_more=False,
        )

    # 1A: Pending insert in caller session -> rejected, NOT committed, NOT rolled back.
    pending_acc = Account(id="acc_h1_pending", name="Pending Caller", channel_type=ChannelType.ZALO.value)
    db_session.add(pending_acc)
    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(db_session, conn.id, one_page, dry_run=False)
    assert pending_acc in db_session.new
    with Session(bind=db_session.get_bind()) as check_db:
        assert check_db.get(Account, "acc_h1_pending") is None
    db_session.rollback()

    # 1B: Pending insert + should_stop=lambda: True -> still rejected without committing caller state!
    pending_stop = Account(id="acc_h1_stop", name="Pending On Stop", channel_type=ChannelType.ZALO.value)
    db_session.add(pending_stop)
    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(
            db_session, conn.id, one_page, dry_run=False, should_stop=lambda: True,
        )
    assert pending_stop in db_session.new
    with Session(bind=db_session.get_bind()) as check_db:
        assert check_db.get(Account, "acc_h1_stop") is None
    db_session.rollback()

    # 1C: Dirty modification in caller session -> rejected, caller edit survives intact!
    acc_obj = db_session.get(Account, acc.id)
    assert acc_obj is not None
    acc_obj.name = "Dirty Caller Edit"
    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(db_session, conn.id, one_page, dry_run=False)
    assert acc_obj.name == "Dirty Caller Edit"
    assert acc_obj in db_session.dirty
    db_session.rollback()

    # 1D: Flushed uncommitted insert in caller session -> rejected without committing or rolling back!
    flushed_acc = Account(id="acc_h1_flushed", name="Flushed Uncommitted", channel_type=ChannelType.ZALO.value)
    db_session.add(flushed_acc)
    db_session.flush()
    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(db_session, conn.id, one_page, dry_run=False)
    assert db_session.get(Account, "acc_h1_flushed") is not None
    with Session(bind=db_session.get_bind()) as check_db:
        assert check_db.get(Account, "acc_h1_flushed") is None
    db_session.rollback()

    # 1E: Pending delete in caller session -> rejected without deleting!
    del_acc = Account(id="acc_h1_del", name="To Delete", channel_type=ChannelType.ZALO.value)
    db_session.add(del_acc)
    db_session.commit()
    db_session.delete(del_acc)
    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(db_session, conn.id, one_page, dry_run=False)
    assert del_acc in db_session.deleted
    with Session(bind=db_session.get_bind()) as check_db:
        assert check_db.get(Account, "acc_h1_del") is not None
    db_session.rollback()

    # 1F: Callback dirtying session mid-run -> rejected before write tx!
    def dirtying_source(_c: str | None, _s: int) -> BackfillPage:
        db_session.add(Account(id="acc_h1_cb", name="Callback Dirty", channel_type=ChannelType.ZALO.value))
        return one_page(_c, _s)

    with pytest.raises(BackfillScopeError, match="DIRTY_CALLER_SESSION"):
        run_connection_metadata_backfill(db_session, conn.id, dirtying_source, dry_run=False)
    with Session(bind=db_session.get_bind()) as check_db:
        assert check_db.get(Account, "acc_h1_cb") is None
    db_session.rollback()


def test_p04d_h2_connection_rebound_between_pages_fails_closed_and_rolls_back(
    db_session: Session,
):
    """H2: Rebinding ExternalConnection.account_id between pages must NEVER mutate the new account."""
    acc_a, conn = _seed_zalo_conn(db_session, "h2a", "88201")
    acc_b = Account(id="acc_d_h2b", name="Account B", channel_type=ChannelType.ZALO.value)
    db_session.add(acc_b)
    db_session.flush()

    conv_a = Conversation(
        id="conv_h2a", account_id=acc_a.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:92001", customer_name="Nhóm 92001",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    conv_b = Conversation(
        id="conv_h2b", account_id=acc_b.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:92002", customer_name="Nhóm B Gốc",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add_all([conv_a, conv_b])
    db_session.flush()
    db_session.add_all([
        ConversationContext(
            conversation_id=conv_a.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="92001", display_name="Nhóm 92001", provider="ctdozlite", evidence_json="{}",
        ),
        ConversationContext(
            conversation_id=conv_b.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="92002", display_name="Nhóm B Gốc", provider="ctdozlite",
            evidence_json=json.dumps({"memberCount": 10}),
        ),
    ])
    db_session.commit()

    def rebinding_source(cursor: str | None, _size: int) -> BackfillPage:
        if cursor is None:
            return BackfillPage(
                items=[{"kind": "group", "thread_id": "92001", "thread_name": "Nhóm A OK", "member_count": 21}],
                next_cursor="p2",
                has_more=True,
            )
        # Simulate external rebind of conn.account_id from acc_a -> acc_b between page 1 and page 2!
        with Session(bind=db_session.get_bind()) as other_db:
            c_row = other_db.get(ExternalConnection, conn.id)
            assert c_row is not None
            c_row.account_id = acc_b.id
            other_db.commit()
        return BackfillPage(
            items=[{"kind": "group", "thread_id": "92002", "thread_name": "HIJACKED_REBOUND", "member_count": 99}],
            next_cursor=None,
            has_more=False,
        )

    with pytest.raises(BackfillScopeError, match="CONNECTION_BINDING_CHANGED"):
        run_connection_metadata_backfill(
            db_session, conn.id, rebinding_source, scope="groups", dry_run=False,
        )

    with Session(bind=db_session.get_bind()) as check_db:
        ctx_b = check_db.get(ConversationContext, conv_b.id)
        cp = check_db.get(SyncCheckpoint, f"p04d_backfill:{conn.id}:groups")
        assert ctx_b is not None
        assert native_group_title(ctx_b) == "Nhóm B Gốc"
        assert native_group_count(ctx_b) == 10
        assert cp is not None
        assert cp.target_id == f"{conn.id}:{acc_a.id}"
        assert cp.last_cursor == "p2"
        assert cp.status == "RUNNING"


def test_p04d_h3_exact_ownership_blocks_case_colon_and_wildcard_collisions(
    db_session: Session,
):
    """H3: Case-colliding, colon-colliding, and wildcard-containing connection IDs never leak."""
    acc = Account(id="acc_h3_shared", name="Shared Account", channel_type=ChannelType.ZALO.value)
    db_session.add(acc)
    db_session.flush()

    conns = [
        ExternalConnection(id="conn_case", connector_type="zalo_ctdozlite", label="lower", external_id="1", account_id=acc.id, enabled=True, status="CONNECTED"),
        ExternalConnection(id="CONN_CASE", connector_type="zalo_ctdozlite", label="UPPER", external_id="2", account_id=acc.id, enabled=True, status="CONNECTED"),
        ExternalConnection(id="c1", connector_type="zalo_ctdozlite", label="c1", external_id="3", account_id=acc.id, enabled=True, status="CONNECTED"),
        ExternalConnection(id="c1:sub", connector_type="zalo_ctdozlite", label="c1sub", external_id="4", account_id=acc.id, enabled=True, status="CONNECTED"),
        ExternalConnection(id="conn_%_w", connector_type="zalo_ctdozlite", label="wild", external_id="5", account_id=acc.id, enabled=True, status="CONNECTED"),
    ]
    db_session.add_all(conns)
    db_session.flush()

    # Seed conversations owned by CONN_CASE, c1:sub, and conn_X_w (none for conn_case, c1, conn_%_w).
    for cid, ext_tid in [
        ("conv_upper", "zalo:CONN_CASE:77001"),
        ("conv_sub", "zalo:c1:sub:77002"),
        ("conv_wild_other", "zalo:conn_X_w:77003"),
    ]:
        db_session.add(Conversation(
            id=cid, account_id=acc.id, channel_type=ChannelType.ZALO.value,
            external_thread_id=ext_tid, customer_name="Nhóm 77001",
            handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
        ))
    db_session.commit()

    assert inventory_connection_inbox_metadata(db_session, "conn_case").conversations_scanned == 0
    assert inventory_connection_inbox_metadata(db_session, "CONN_CASE").conversations_scanned == 1
    assert inventory_connection_inbox_metadata(db_session, "c1").conversations_scanned == 0
    assert inventory_connection_inbox_metadata(db_session, "c1:sub").conversations_scanned == 1
    assert inventory_connection_inbox_metadata(db_session, "conn_%_w").conversations_scanned == 0

    # Write mode must reject colon-injected thread_id ("sub:77002") on c1!
    res = run_connection_metadata_backfill(
        db_session,
        "c1",
        lambda _c, _s: BackfillPage(
            items=[{"kind": "group", "thread_id": "sub:77002", "thread_name": "Hijack Sub", "member_count": 99}],
            has_more=False,
        ),
        dry_run=False,
    )
    assert res.groups_updated == 0
    assert res.rejection_reasons == {"INVALID_THREAD_ID": 1}


def test_p04d_m1_m2_page_validation_and_stop_after_pacing(
    db_session: Session,
):
    """M1: Typed BackfillPage & Mapping validated identically; M2: should_stop rechecked after pacing."""
    _acc, conn = _seed_zalo_conn(db_session, "m12", "88301")
    db_session.commit()

    # M1: Typed BackfillPage & Mapping reject >512 cursor, int cursor, str items, non-bool has_more, bool sizes, NaN interval.
    for bad_page in (
        BackfillPage(items=[], next_cursor="x" * 600, has_more=True),
        {"items": [], "next_cursor": "x" * 600, "has_more": True},
        BackfillPage(items=[], next_cursor=12345, has_more=True),  # type: ignore[arg-type]
        {"items": [], "next_cursor": 12345, "has_more": True},
    ):
        with pytest.raises(BackfillScopeError, match="INVALID_NEXT_CURSOR"):
            run_connection_metadata_backfill(db_session, conn.id, lambda _c, _s, bp=bad_page: bp)

    for bad_items in (
        BackfillPage(items="abc", has_more=False),  # type: ignore[arg-type]
        {"items": "abc", "has_more": False},
    ):
        with pytest.raises(BackfillScopeError, match="INVALID_PAGE_ITEMS"):
            run_connection_metadata_backfill(db_session, conn.id, lambda _c, _s, bp=bad_items: bp)

    for bad_more in (
        BackfillPage(items=[], has_more="yes"),  # type: ignore[arg-type]
        {"items": [], "has_more": "yes"},
    ):
        with pytest.raises(BackfillScopeError, match="INVALID_HAS_MORE"):
            run_connection_metadata_backfill(db_session, conn.id, lambda _c, _s, bp=bad_more: bp)

    with pytest.raises(BackfillScopeError, match="INVALID_PAGE_SIZE"):
        run_connection_metadata_backfill(db_session, conn.id, lambda _c, _s: BackfillPage(items=[]), page_size=True)
    with pytest.raises(BackfillScopeError, match="INVALID_MIN_INTERVAL"):
        run_connection_metadata_backfill(
            db_session, conn.id, lambda _c, _s: BackfillPage(items=[]), min_interval_seconds=float("nan"),
        )

    # M2: should_stop flipped inside pace() must prevent fetching page 2!
    fetched: list[str | None] = []
    stop_flag = {"stop": False}

    def source(cursor: str | None, _size: int) -> BackfillPage:
        fetched.append(cursor)
        return BackfillPage(items=[], next_cursor="p2", has_more=True)

    def flip_stop_in_pace(_idx: int, _wait: float) -> None:
        stop_flag["stop"] = True

    res = run_connection_metadata_backfill(
        db_session,
        conn.id,
        source,
        dry_run=False,
        max_pages=5,
        should_stop=lambda: stop_flag["stop"],
        pace=flip_stop_in_pace,
    )
    assert res.status == "STOPPED"
    assert fetched == [None]  # page 2 was NEVER fetched after stop inside pace()!


def test_p04d_m3_m4_l1_media_url_forms_live_freshness_and_empty_conv_truncation(
    db_session: Session, tmp_path: Path,
):
    """M3: Actual Bridge media URL forms; M4: live freshness & safe missing-field fill; L1: truncation across empty convs."""
    acc, conn = _seed_zalo_conn(db_session, "m34", "88401")

    folder = MediaFolder(id="fld_m3", name="M3", slug="m3")
    db_session.add(folder)
    db_session.flush()
    db_session.add(MediaAsset(
        id="asset_desk_ok", folder_id=folder.id, file_name="a.jpg",
        mime_type="image/jpeg", sha256_hex="b" * 64,
    ))
    ok_inb = "inb_" + "a" * 16 + ".jpg"
    miss_inb = "inb_" + "b" * 16 + ".jpg"
    (tmp_path / ok_inb).write_bytes(b"img")

    # L1: 3 conversations: c1 (2 msgs), c2 (0 msgs), c3 (1 msg)
    c1 = Conversation(
        id="conv_m34_1", account_id=acc.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:94001", customer_name="Nhóm Live Mới",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    c2 = Conversation(
        id="conv_m34_2", account_id=acc.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:94002", customer_name="Nhóm Thiếu Count",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    c3 = Conversation(
        id="conv_m34_3", account_id=acc.id, channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:94003", customer_name="Nhóm 94003",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, sync_state=SyncState.READY.value,
    )
    db_session.add_all([c1, c2, c3])
    db_session.flush()

    live_time = BASE_STAMP + timedelta(hours=5)
    db_session.add_all([
        # c1: live C context with display_name + memberCount, NO backfillObservedAtMs!
        ConversationContext(
            conversation_id=c1.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="94001", display_name="Nhóm Live Mới", provider="ctdozlite",
            evidence_json=json.dumps({"memberCount": 50}), updated_at=live_time,
        ),
        # c2: live C context with valid display_name, MISSING memberCount!
        ConversationContext(
            conversation_id=c2.id, peer_kind="GROUP", thread_type="1",
            native_thread_id="94002", display_name="Nhóm Live Đủ Tên", provider="ctdozlite",
            evidence_json="{}", updated_at=live_time,
        ),
    ])

    m1 = Message(
        id="m34_1", account_id=acc.id, conversation_id=c1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="e34_1",
        content_text="[Hình ảnh]", created_at=live_time,
    )
    m2 = Message(
        id="m34_2", account_id=acc.id, conversation_id=c1.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="e34_2",
        content_text="[Hình ảnh]", created_at=live_time + timedelta(seconds=1),
    )
    m3 = Message(
        id="m34_3", account_id=acc.id, conversation_id=c3.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="e34_3",
        content_text="later conv msg", created_at=live_time + timedelta(seconds=2),
    )
    db_session.add_all([m1, m2, m3])
    db_session.flush()
    db_session.add_all([
        MessageContent(
            message_id=m1.id, content_kind="IMAGE",
            media_urls_json=json.dumps([
                f"/api/media/inbound/{ok_inb}",
                f"/api/media/inbound/{miss_inb}",
                "/api/desk/v1/media/asset_desk_ok/bytes?variant=thumb",
                "/api/desk/v1/media/asset_desk_missing/bytes?variant=original",
            ]),
            metadata_json=json.dumps({
                "cli_msg_ids": ["cli_alias_1"],
                "media_metadata": {"album_layout": {"id": "alb_live", "index": 0, "total": 2}},
            }),
        ),
        MessageContent(
            message_id=m2.id, content_kind="IMAGE",
            media_urls_json="[]",
            metadata_json=json.dumps({"cli_msg_id": "cli_alias_1"}),  # dup via cli_msg_ids!
        ),
    ])
    db_session.commit()

    # M3: Actual Bridge media URL forms (with media_root -> 2 known_missing, 0 unknown_status).
    inv_fs = inventory_connection_inbox_metadata(db_session, conn.id, media_root=tmp_path)
    assert inv_fs.media_files_known_missing == 2
    assert inv_fs.media_files_unknown_status == 0
    assert inv_fs.duplicate_source_ids == 1  # cli_alias_1 matched across cli_msg_ids & cli_msg_id

    # M3 DB-only (no media_root): missing Desk asset is known_missing=1, inbound local files are unknown_status=2.
    inv_db_only = inventory_connection_inbox_metadata(db_session, conn.id)
    assert inv_db_only.media_files_known_missing == 1
    assert inv_db_only.media_files_unknown_status == 2

    # L1: max_messages=2 across c1 (2), c2 (0), c3 (1) MUST report messages_truncated=True!
    inv_l1 = inventory_connection_inbox_metadata(db_session, conn.id, max_messages=2)
    assert inv_l1.messages_scanned == 2
    assert inv_l1.messages_truncated is True

    # M4: Older backfill & untimestamped backfill cannot overwrite fresher live C metadata or live album,
    # while untimestamped backfill CAN safely repair strictly missing memberCount on c2!
    older_ms = int((live_time - timedelta(hours=2)).timestamp() * 1000)
    res = run_connection_metadata_backfill(
        db_session,
        conn.id,
        lambda _c, _s: BackfillPage(
            items=[
                # Older than live C ctx.updated_at -> SKIP:STALE
                {"kind": "group", "thread_id": "94001", "thread_name": "Nhóm Cũ Hơn Live", "member_count": 10, "observed_at_ms": older_ms},
                # Untimestamped against live C -> SKIP:STALE
                {"kind": "group", "thread_id": "94001", "thread_name": "Nhóm Không Timestamp", "member_count": 5},
                # Untimestamped on c2: preserves live title "Nhóm Live Đủ Tên", safely repairs missing memberCount=28!
                {"kind": "group", "thread_id": "94002", "thread_name": "Tên Đè Sai", "member_count": 28},
                # Untimestamped album cannot overwrite existing live album_layout on m1!
                {"kind": "album", "thread_id": "94001", "external_msg_id": "e34_1", "album_layout": {"id": "alb_overwrite", "index": 1, "total": 4}},
            ],
            has_more=False,
        ),
        dry_run=False,
    )
    assert res.skipped_stale == 3
    assert res.groups_updated == 1
    assert res.albums_updated == 0

    with Session(bind=db_session.get_bind()) as check_db:
        ctx1 = check_db.get(ConversationContext, c1.id)
        ctx2 = check_db.get(ConversationContext, c2.id)
        mc1 = check_db.get(MessageContent, m1.id)
        assert ctx1 is not None and native_group_title(ctx1) == "Nhóm Live Mới"
        assert native_group_count(ctx1) == 50
        assert ctx2 is not None and native_group_title(ctx2) == "Nhóm Live Đủ Tên"
        assert native_group_count(ctx2) == 28
        assert mc1 is not None and json.loads(mc1.metadata_json)["media_metadata"]["album_layout"] == {
            "id": "alb_live", "index": 0, "total": 2,
        }


