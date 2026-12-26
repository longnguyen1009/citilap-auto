"""Focused offline regression tests for P0 Zalo sync lock & profile refresh isolation.

Verifies that:
- `sync_zalo_messages_to_inbox` commits and releases the `ExternalConnection` lock BEFORE
  any post-sync `refresh_customer_profile` work runs.
- Neither live native Zalo pushes nor historical/REST imports ever invoke remote 9Router /
  Cloud AI / HTTP calls, even when `settings.ai_provider_mode` is `"direct_9router"` or `"cloud_ai"`.
- `history=True` explicitly skips profile generation altogether.
- Live native incoming (`history=False`) preserves local deterministic `CustomerProfile`
  extraction and owner-pinned notes, without hidden commit/rollback under the sync lock.
- Existing history ordering, unread state, and duplicate-suppression semantics are preserved.
- Explicit `refresh_customer_profile` (non-local_only) still uses the AI summarizer in online mode.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from app.brain import customer_profiles
from app.brain.customer_profiles import (
    OWNER_NOTE_HEADER,
    refresh_customer_profile,
    save_manual_customer_profile,
)
from app.config import settings
from app.connectors import ctdozlite, zalo_mcp
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
)


def _seed_native_zalo_connection(
    db: Session,
    *,
    conn_id: str = "conn_zalo_p0_1",
    account_id: str = "acc_zalo_9001001",
    uin: str = "9001001",
) -> ExternalConnection:
    acc = Account(
        id=account_id,
        name="Zalo Sale P0",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
    )
    conn = ExternalConnection(
        id=conn_id,
        connector_type="zalo_ctdozlite",
        label="Zalo Native P0",
        external_id=uin,
        account_id=account_id,
        enabled=True,
        meta_json='{"api_port": 17901, "relay_mode": false}',
    )
    db.add_all([acc, conn])
    db.commit()
    return conn


@pytest.mark.parametrize("ai_mode", ["direct_9router", "cloud_ai"])
def test_native_live_zalo_push_commits_before_local_profile_and_makes_no_external_calls(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    ai_mode: str,
) -> None:
    conn = _seed_native_zalo_connection(
        db_session,
        conn_id=f"conn_zalo_live_{ai_mode}",
        account_id=f"acc_zalo_live_{ai_mode}",
        uin="9001002" if ai_mode == "direct_9router" else "9001003",
    )

    monkeypatch.setattr(settings, "ai_provider_mode", ai_mode)
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-online-key")

    def _forbid_network(*args, **kwargs):
        raise AssertionError("External AI/HTTP call must NOT happen during Zalo sync")

    monkeypatch.setattr(customer_profiles, "_summarize_profile_via_9router", _forbid_network)
    monkeypatch.setattr(httpx, "Client", _forbid_network)

    events: list[str] = []
    real_commit = db_session.commit
    real_refresh = zalo_mcp.refresh_customer_profile

    def _tracked_commit():
        events.append("commit")
        return real_commit()

    def _tracked_refresh(*args, **kwargs):
        events.append(f"refresh:local_only={kwargs.get('local_only')}:on_sync={kwargs.get('on_sync')}")
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(db_session, "commit", _tracked_commit)
    monkeypatch.setattr(zalo_mcp, "refresh_customer_profile", _tracked_refresh)

    res = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "88001122",
                "msgId": "500001",
                "senderName": "Anh Minh",
                "content": "Shop còn ThinkPad X1 tầm 15 triệu cho lập trình không?",
                "timestamp": int(datetime(2026, 6, 1, 10, 0, tzinfo=UTC).timestamp() * 1000),
            }
        ],
        history=False,
        allow_desk_push=True,
    )

    assert res["ok"] is True
    assert res["imported_messages"] == 1
    assert res["deduped_messages"] == 0
    assert res["conversations_updated"] == 1

    # Sync transaction commit MUST occur before profile refresh so ExternalConnection lock is released first.
    assert "commit" in events
    first_commit_idx = events.index("commit")
    refresh_indices = [i for i, e in enumerate(events) if e.startswith("refresh:")]
    assert len(refresh_indices) == 1
    assert first_commit_idx < refresh_indices[0]
    assert events[refresh_indices[0]] == "refresh:local_only=True:on_sync=True"

    conv = db_session.query(Conversation).filter_by(account_id=conn.account_id).one()
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 1

    # Unread state preserved for live incoming customer message.
    inbox_state = db_session.get(ConversationInboxState, conv.id)
    assert inbox_state is not None
    assert inbox_state.is_unread is True
    assert inbox_state.unread_count == 1

    # Local deterministic CustomerProfile was populated without any remote AI call.
    prof = db_session.get(CustomerProfile, conv.id)
    assert prof is not None
    assert "ThinkPad" in prof.profile_text
    assert "Lập trình" in prof.profile_text

    # Re-ingesting the exact same message is deduped and does not re-trigger profile refresh.
    events.clear()
    dup_res = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "88001122",
                "msgId": "500001",
                "senderName": "Anh Minh",
                "content": "Shop còn ThinkPad X1 tầm 15 triệu cho lập trình không?",
                "timestamp": int(datetime(2026, 6, 1, 10, 0, tzinfo=UTC).timestamp() * 1000),
            }
        ],
        history=False,
        allow_desk_push=True,
    )
    assert dup_res["ok"] is True
    assert dup_res["imported_messages"] == 0
    assert dup_res["deduped_messages"] == 1
    assert not any(e.startswith("refresh:") for e in events)
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 1


def test_native_live_zalo_push_preserves_owner_note_and_survives_profile_failure(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _seed_native_zalo_connection(
        db_session,
        conn_id="conn_zalo_owner_note",
        account_id="acc_zalo_owner_note",
        uin="9001004",
    )
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-online-key")
    monkeypatch.setattr(
        customer_profiles,
        "_summarize_profile_via_9router",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No remote AI call")),
    )

    first = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "77001122",
                "msgId": "600001",
                "senderName": "Chị Lan",
                "content": "Em cần Dell Latitude văn phòng",
                "timestamp": int(datetime(2026, 6, 1, 11, 0, tzinfo=UTC).timestamp() * 1000),
            }
        ],
        history=False,
        allow_desk_push=True,
    )
    assert first["ok"] is True
    conv = db_session.query(Conversation).filter_by(account_id=conn.account_id).one()

    saved = save_manual_customer_profile(
        db_session,
        conversation_id=conv.id,
        profile_text="Khách VIP quen từ 2024, ưu tiên máy mỏng nhẹ",
    )
    assert saved["ok"] is True

    second = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "77001122",
                "msgId": "600002",
                "senderName": "Chị Lan",
                "content": "Cho chị hỏi thêm gói trả góp nhé",
                "timestamp": int(datetime(2026, 6, 1, 11, 5, tzinfo=UTC).timestamp() * 1000),
            }
        ],
        history=False,
        allow_desk_push=True,
    )
    assert second["ok"] is True
    prof = db_session.get(CustomerProfile, conv.id, populate_existing=True)
    assert prof is not None
    assert OWNER_NOTE_HEADER in prof.profile_text
    assert "Khách VIP quen từ 2024" in prof.profile_text
    assert "Hỏi trả góp" in prof.profile_text

    # Even if post-commit profile refresh raises, already-committed Zalo messages must survive.
    monkeypatch.setattr(
        zalo_mcp,
        "refresh_customer_profile",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Simulated profile lock timeout")),
    )
    third = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "77001122",
                "msgId": "600003",
                "senderName": "Chị Lan",
                "content": "Chiều chị ghé showroom xem máy",
                "timestamp": int(datetime(2026, 6, 1, 11, 10, tzinfo=UTC).timestamp() * 1000),
            }
        ],
        history=False,
        allow_desk_push=True,
    )
    assert third["ok"] is True
    assert third["imported_messages"] == 1
    db_session.expire_all()
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 3
    refreshed_conn = db_session.get(ExternalConnection, conn.id)
    assert refreshed_conn is not None and refreshed_conn.last_synced_at is not None


def test_historical_zalo_push_skips_profile_generation_and_preserves_latest_and_unread(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _seed_native_zalo_connection(
        db_session,
        conn_id="conn_zalo_hist",
        account_id="acc_zalo_hist",
        uin="9001005",
    )
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-online-key")

    refresh_calls: list[dict] = []

    def _forbid_refresh(*args, **kwargs):
        refresh_calls.append(kwargs)
        raise AssertionError("history=True must skip refresh_customer_profile completely")

    monkeypatch.setattr(zalo_mcp, "refresh_customer_profile", _forbid_refresh)
    monkeypatch.setattr(
        customer_profiles,
        "_summarize_profile_via_9router",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No remote AI call")),
    )

    # First ingest a newer historical message with explicit timestamp.
    newer_ts = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    res1 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "66001122",
                "msgId": "700002",
                "senderName": "Khách Lịch Sử",
                "content": "Tin mới hơn trong lịch sử",
                "timestamp": int(newer_ts.timestamp() * 1000),
            }
        ],
        history=True,
        allow_desk_push=True,
    )
    assert res1["ok"] is True
    assert res1["imported_messages"] == 1

    # Then backfill a timestamp-less older message; it must not displace the newer message as latest.
    res2 = zalo_mcp.sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        raw_messages=[
            {
                "threadId": "66001122",
                "msgId": "700001",
                "senderName": "Khách Lịch Sử",
                "content": "Tin cũ không có timestamp",
            }
        ],
        history=True,
        allow_desk_push=True,
    )
    assert res2["ok"] is True
    assert res2["imported_messages"] == 1
    assert refresh_calls == []

    conv = db_session.query(Conversation).filter_by(account_id=conn.account_id).one()
    assert db_session.get(CustomerProfile, conv.id) is None

    # Historical import must NOT mark conversation unread.
    inbox_state = db_session.get(ConversationInboxState, conv.id)
    assert inbox_state is None or inbox_state.is_unread is False

    latest = (
        db_session.query(Message)
        .filter_by(conversation_id=conv.id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    assert latest is not None
    assert latest.external_msg_id == "700002"
    older = db_session.query(Message).filter_by(conversation_id=conv.id, external_msg_id="700001").one()
    assert older.created_at < latest.created_at


def test_native_rest_poll_skips_profile_and_preserves_unread_watermark_and_ack_order(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _seed_native_zalo_connection(
        db_session,
        conn_id="conn_zalo_rest",
        account_id="acc_zalo_rest",
        uin="9001006",
    )
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-online-key")
    monkeypatch.setattr(
        customer_profiles,
        "_summarize_profile_via_9router",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No remote AI call")),
    )
    monkeypatch.setattr(
        zalo_mcp,
        "refresh_customer_profile",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("REST history poll must skip profile refresh")),
    )

    acked: list[bool] = []
    monkeypatch.setattr(
        ctdozlite,
        "poll_messages",
        lambda _conn, history=False: {
            "ok": True,
            "alive": True,
            "messages": [
                {
                    "threadId": "55001122",
                    "msgId": "800010",
                    "senderName": "Anh Hùng",
                    "content": "Shop báo giá MacBook Air M2",
                    "timestamp": int((datetime.now(UTC) - timedelta(minutes=2)).timestamp() * 1000),
                }
            ],
            "unread_watermarks": {"55001122": "800005"},
            "acknowledge": lambda: acked.append(True),
        },
    )

    res = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id, history=False)
    assert res["ok"] is True
    assert res["imported_messages"] == 1
    assert acked == [True]

    conv = db_session.query(Conversation).filter_by(account_id=conn.account_id).one()
    assert db_session.get(CustomerProfile, conv.id) is None
    inbox_state = db_session.get(ConversationInboxState, conv.id)
    assert inbox_state is not None
    assert inbox_state.is_unread is True
    assert inbox_state.unread_count == 1


def test_explicit_refresh_customer_profile_still_uses_online_ai_when_not_local_only(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _seed_native_zalo_connection(
        db_session,
        conn_id="conn_zalo_explicit",
        account_id="acc_zalo_explicit",
        uin="9001007",
    )
    conv = Conversation(
        id="conv_explicit_ref_1",
        channel_type=ChannelType.ZALO.value,
        account_id=conn.account_id,
        external_thread_id=f"zalo:{conn.id}:44001122",
        customer_name="Anh Nam",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        handoff_version=1,
        context_version=1,
    )
    msg = Message(
        id="msg_explicit_ref_1",
        conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value,
        account_id=conn.account_id,
        external_msg_id="900001",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Mình tìm ThinkPad T14s pin trâu",
    )
    db_session.add_all([conv, msg])
    db_session.commit()

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "sk-test-online-key")

    ai_calls: list[str] = []

    def _fake_ai_summary(c, msgs, existing):
        ai_calls.append(c.id)
        return "Nhu cầu: ThinkPad T14s ưu tiên pin bền (AI summary)"

    monkeypatch.setattr(customer_profiles, "_summarize_profile_via_9router", _fake_ai_summary)

    res = refresh_customer_profile(db_session, conversation_id=conv.id)
    assert res["ok"] is True
    assert res["status"] == "updated"
    assert ai_calls == [conv.id]
    prof = db_session.get(CustomerProfile, conv.id)
    assert prof is not None
    assert "AI summary" in prof.profile_text
