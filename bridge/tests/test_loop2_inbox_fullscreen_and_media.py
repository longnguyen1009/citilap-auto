"""Verification tests for Loop 2 (/inbox 100dvh lock, zero duplicate buttons, SQL optimization & pagination)."""
from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.autosale.inbox_pro import fetch_latest_messages_and_counts, inbox_window_metadata
from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ConversationSlaState,
    ConversationTagAssignment,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import get_db


@pytest.fixture
def inbox_client(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, dict[str, str]], None, None]:
    monkeypatch.setattr(settings, "admin_api_token", "tok_loop2_inbox_qa")

    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client, {"Authorization": "Bearer tok_loop2_inbox_qa"}
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def test_loop2_inbox_viewport_lock_and_zero_duplicate_controls(
    inbox_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = inbox_client
    r = client.get("/inbox", headers=headers)
    assert r.status_code == 200
    html = r.text

    # 1. Locked 100dvh viewport shell & core interactive containers
    assert "is-viewport-locked" in html
    assert 'id="pancake-inbox-root"' in html
    assert 'id="pk-toggle-crm-btn"' in html
    assert 'id="pk-jump-latest-btn"' in html
    assert 'id="pk-lightbox-zoom"' in html
    assert 'id="pk-load-more-convs-btn"' in html

    # 2. Removed duplicate bars/buttons (topbar, bottom drawer, duplicate handoff buttons in Col 3)
    assert '<section class="pk-topbar' not in html
    assert '<details class="minimal-drawer"' not in html
    assert 'id="pk-handoff-controls"' not in html
    assert 'href="/inbox?handoff=WAITING_HUMAN" class="pk-filter-chip' not in html

    # 3. Single source of truth mode bar + consolidated tech dialog + preserved contracts
    assert 'class="pk-javis-mode-seg"' in html
    assert html.count('data-pk-set-handoff="HUMAN_ACTIVE"') == 1
    assert html.count('data-pk-set-handoff="AI_DRAFT"') == 1
    assert html.count('data-pk-set-handoff="AI_AUTO"') == 1
    assert 'id="inbox-tech-config-dialog"' in html
    assert 'id="copilot-root"' in html
    assert 'id="conv-messages-dialog"' in html
    assert 'id="chatwoot-hub-heading"' in html


def test_fetch_latest_messages_and_counts_handles_multi_and_null_timestamps(
    db_session: Session,
) -> None:
    now = utcnow()
    acc = Account(
        id="acc_sql_opt_1",
        name="Fanpage CitiLap SQL",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db_session.add(acc)
    c1 = Conversation(
        id="conv_sql_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="t_sql_1",
        customer_name="Khach 1",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(hours=2),
    )
    c2 = Conversation(
        id="conv_sql_2",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="t_sql_2",
        customer_name="Khach 2",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(hours=1),
    )
    c3 = Conversation(
        id="conv_sql_3_empty",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc.id,
        external_thread_id="t_sql_3",
        customer_name="Khach Empty",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    db_session.add_all([c1, c2, c3])
    db_session.add_all(
        [
            Message(
                id="m_s1_old",
                conversation_id=c1.id,
                channel_type=c1.channel_type,
                account_id=acc.id,
                external_msg_id="e1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tin cu nhat",
                created_at=now - timedelta(minutes=30),
            ),
            Message(
                id="m_s1_mid",
                conversation_id=c1.id,
                channel_type=c1.channel_type,
                account_id=acc.id,
                external_msg_id="e2",
                sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                content_text="Tin giua",
                created_at=now - timedelta(minutes=1),  # Same timestamp, smaller id.
            ),
            Message(
                id="m_s1_new",
                conversation_id=c1.id,
                channel_type=c1.channel_type,
                account_id=acc.id,
                external_msg_id="e3",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Tin moi nhat cua c1",
                created_at=now - timedelta(minutes=1),
            ),
            Message(
                id="m_s2_null_1",
                conversation_id=c2.id,
                channel_type=c2.channel_type,
                account_id=acc.id,
                external_msg_id="e4",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Null ts fallback",
                created_at=None,
            ),
        ]
    )
    db_session.commit()

    last_map, count_map = fetch_latest_messages_and_counts(db_session, [c1.id, c2.id, c3.id])
    assert count_map[c1.id] == 3
    assert last_map[c1.id].id == "m_s1_new"
    assert last_map[c1.id].content_text == "Tin moi nhat cua c1"
    assert count_map[c2.id] == 1
    assert last_map[c2.id].id == "m_s2_null_1"
    assert count_map.get(c3.id, 0) == 0
    assert c3.id not in last_map

    db_session.add_all([
        ConversationInboxState(conversation_id=c1.id, is_unread=True, unread_count=2, ai_draft_text=" Nháp "),
        ConversationSlaState(conversation_id=c1.id, account_id=acc.id, last_response_seconds=42),
        *(ConversationTagAssignment(id=k, conversation_id=c1.id, tag_key=k, tag_label=k) for k in ("A", "B")),
    ])
    db_session.flush()
    states, slas, tags = inbox_window_metadata(db_session, [c1.id, c3.id])
    assert states.keys() == slas.keys() == tags.keys() == {c1.id}
    assert states[c1.id]["unread_count"] == 2
    assert states[c1.id]["ai_draft_text"] == "Nháp"
    assert slas[c1.id]["last_response_seconds"] == 42
    assert sorted(t["key"] for t in tags[c1.id]) == ["A", "B"]


def test_inbox_live_pagination_beyond_60_and_ssr_who_parity(
    inbox_client: tuple[TestClient, dict[str, str]],
    db_session: Session,
) -> None:
    client, headers = inbox_client
    now = utcnow()
    acc = Account(
        id="acc_pag_1",
        name="Fanpage Pagination",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    db_session.add(acc)
    convs: list[Conversation] = []
    for i in range(75):
        convs.append(
            Conversation(
                id=f"conv_pag_{i:03d}",
                channel_type=ChannelType.FANPAGE.value,
                account_id=acc.id,
                external_thread_id=f"meta_msg:pag:u{i}",
                customer_name=f"Khach Pag {i:03d}",
                handoff_state=(
                    HandoffState.WAITING_HUMAN.value if i < 5 else HandoffState.AI_AUTO.value
                ),
                sync_state=SyncState.READY.value,
                created_at=now - timedelta(minutes=i),
            )
        )
    db_session.add_all(convs)
    db_session.commit()

    r_default = client.get("/api/inbox/live", headers=headers)
    assert r_default.status_code == 200
    d_def = r_default.json()
    assert len(d_def["conversations"]) == 60
    assert d_def["has_more"] is True
    assert d_def["limit"] == 60

    r_more = client.get("/api/inbox/live?limit=120", headers=headers)
    assert r_more.status_code == 200
    d_more = r_more.json()
    assert len(d_more["conversations"]) == 75
    assert d_more["has_more"] is False

    # SSR /inbox?who=you matches /api/inbox/live?who=you while preserving global who_counts
    r_who_api = client.get("/api/inbox/live?who=you", headers=headers).json()
    assert len(r_who_api["conversations"]) == 5
    assert r_who_api["who_counts"]["you"] == 5

    r_who_html = client.get("/inbox?who=you", headers=headers)
    assert r_who_html.status_code == 200
    assert "conv_pag_000" in r_who_html.text
    assert "conv_pag_010" not in r_who_html.text
    assert 'id="pk-load-more-convs-wrap"' in r_who_html.text
