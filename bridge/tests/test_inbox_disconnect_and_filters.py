"""Offline regression tests for Inbox disconnected-page filtering, per-page filters, and clean channel tabs."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.api as api_mod
from app.api.auth import CSRF_COOKIE_NAME
from app.config import settings
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import get_db


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "admin_api_token", "test_inbox_filter_tok")
    return {"Authorization": "Bearer test_inbox_filter_tok"}


@pytest.fixture
def api_client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    api_mod.app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(api_mod.app) as client:
            yield client
    finally:
        api_mod.app.dependency_overrides.pop(get_db, None)


def _get_csrf_token(client: TestClient, headers: dict[str, str]) -> str:
    r = client.get("/inbox", headers=headers)
    assert r.status_code == 200
    tok = client.cookies.get(CSRF_COOKIE_NAME) or ""
    assert tok
    return tok


def _seed_two_pages_and_other_channels(db: Session) -> dict[str, str]:
    now = utcnow()
    acc_a = Account(
        id="acc_meta_page_a",
        name="Fanpage CitiLap Ultrabook",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    acc_b = Account(
        id="acc_meta_page_b",
        name="Fanpage Shop Phu",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_orphan = Account(
        id="acc_meta_page_orphan",
        name="Fanpage Da Go Truoc Do",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_pk = Account(
        id="acc_pancake_pk1",
        name="Pancake CitiLap",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    acc_zl = Account(
        id="acc_zalo_zl1",
        name="Zalo Long Citilap",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    db.add_all([acc_a, acc_b, acc_orphan, acc_pk, acc_zl])

    conn_a = ExternalConnection(
        id="conn_mp_a",
        connector_type="meta_page",
        label="CitiLap Ultrabook",
        external_id="page_a",
        account_id=acc_a.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conn_b = ExternalConnection(
        id="conn_mp_b",
        connector_type="meta_page",
        label="Shop Phu",
        external_id="page_b",
        account_id=acc_b.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conn_pk = ExternalConnection(
        id="conn_pk_1",
        connector_type="pancake_chat",
        label="Pancake CitiLap",
        external_id="pk1",
        account_id=acc_pk.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    conn_zl = ExternalConnection(
        id="conn_zl_1",
        connector_type="zalo_personal",
        label="Zalo Long",
        external_id="zl1",
        account_id=acc_zl.id,
        enabled=True,
        status="CONNECTED",
        credentials_encrypted="",
    )
    db.add_all([conn_a, conn_b, conn_pk, conn_zl])

    c_a = Conversation(
        id="conv_page_a",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_a.id,
        external_thread_id="meta_msg:page_a:cust_1",
        customer_name="Long Nguyen",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=2),
    )
    c_b = Conversation(
        id="conv_page_b",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_b.id,
        external_thread_id="meta_msg:page_b:cust_2",
        customer_name="Khach Page Phu",
        handoff_state=HandoffState.WAITING_HUMAN.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=3),
    )
    c_orphan = Conversation(
        id="conv_page_orphan",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_orphan.id,
        external_thread_id="meta_msg:page_orphan:cust_3",
        customer_name="Khach Page Cu Da Xoa",
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=1),
    )
    c_pk = Conversation(
        id="conv_pk_1",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_pk.id,
        external_thread_id="pancake:pk1:cust_4",
        customer_name="Khach Pancake",
        handoff_state=HandoffState.AI_DRAFT.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=4),
    )
    c_zl = Conversation(
        id="conv_zl_1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_zl.id,
        external_thread_id="zalo:zl1:cust_5",
        customer_name="Yen Nhi",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
        created_at=now - timedelta(minutes=5),
    )
    db.add_all([c_a, c_b, c_orphan, c_pk, c_zl])
    db.add_all(
        [
            Message(
                id="m_a",
                conversation_id=c_a.id,
                account_id=acc_a.id,
                channel_type=ChannelType.FANPAGE.value,
                external_msg_id="ext_a",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Con ThinkPad T14 khong em",
                created_at=now - timedelta(minutes=2),
            ),
            Message(
                id="m_b",
                conversation_id=c_b.id,
                account_id=acc_b.id,
                channel_type=ChannelType.FANPAGE.value,
                external_msg_id="ext_b",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Anh xem may cu",
                created_at=now - timedelta(minutes=3),
            ),
        ]
    )
    db.commit()
    return {
        "conn_a": conn_a.id,
        "conn_b": conn_b.id,
        "acc_a": acc_a.id,
        "acc_b": acc_b.id,
        "c_a": c_a.id,
        "c_b": c_b.id,
        "c_orphan": c_orphan.id,
        "c_pk": c_pk.id,
        "c_zl": c_zl.id,
    }


def test_disconnected_and_deleted_pages_are_hidden_from_inbox_and_live_api(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    ids = _seed_two_pages_and_other_channels(db_session)
    csrf = _get_csrf_token(api_client, admin_headers)

    # 1. Initially, active Page A, Page B, Pancake, Zalo show; already-orphaned Page is hidden!
    live_0 = api_client.get("/api/inbox/live", headers=admin_headers).json()
    conv_ids_0 = {c["id"] for c in live_0["conversations"]}
    assert ids["c_a"] in conv_ids_0
    assert ids["c_b"] in conv_ids_0
    assert ids["c_pk"] in conv_ids_0
    assert ids["c_zl"] in conv_ids_0
    assert ids["c_orphan"] not in conv_ids_0

    # 2. Toggle Page B OFF -> immediately disappears from /inbox and /api/inbox/live
    r_off = api_client.post(
        f"/api/connections/{ids['conn_b']}/toggle",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_off.status_code == 200
    assert r_off.json()["enabled"] is False
    db_session.expire_all()
    acc_b_after_off = db_session.get(Account, ids["acc_b"])
    assert acc_b_after_off is not None and acc_b_after_off.status == AccountStatus.PAUSED.value

    live_off = api_client.get("/api/inbox/live", headers=admin_headers).json()
    conv_ids_off = {c["id"] for c in live_off["conversations"]}
    assert ids["c_b"] not in conv_ids_off
    assert ids["c_a"] in conv_ids_off

    ssr_off = api_client.get("/inbox", headers=admin_headers)
    assert ssr_off.status_code == 200
    assert ids["c_b"] not in ssr_off.text
    assert ids["c_a"] in ssr_off.text

    # 3. Toggle Page B back ON -> reappears
    r_on = api_client.post(
        f"/api/connections/{ids['conn_b']}/toggle",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_on.status_code == 200
    assert r_on.json()["enabled"] is True
    live_on = api_client.get("/api/inbox/live", headers=admin_headers).json()
    assert ids["c_b"] in {c["id"] for c in live_on["conversations"]}

    # 4. Delete Page B -> permanently hidden even when connection row is gone
    r_del = api_client.post(
        f"/api/connections/{ids['conn_b']}/delete",
        data={"csrf_token": csrf},
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert r_del.status_code == 200
    live_del = api_client.get("/api/inbox/live", headers=admin_headers).json()
    conv_ids_del = {c["id"] for c in live_del["conversations"]}
    assert ids["c_b"] not in conv_ids_del
    assert ids["c_a"] in conv_ids_del


def test_inbox_channel_separation_per_page_filter_and_clean_tabs(
    api_client: TestClient,
    admin_headers: dict[str, str],
    db_session: Session,
) -> None:
    ids = _seed_two_pages_and_other_channels(db_session)

    # Channel=FANPAGE includes Meta Pages A & B, excludes Pancake & Zalo & Orphan
    res_fp = api_client.get("/api/inbox/live?channel=FANPAGE", headers=admin_headers).json()
    fp_ids = {c["id"] for c in res_fp["conversations"]}
    assert fp_ids == {ids["c_a"], ids["c_b"]}

    # Channel=PANCAKE isolates Pancake threads
    res_pk = api_client.get("/api/inbox/live?channel=PANCAKE", headers=admin_headers).json()
    assert {c["id"] for c in res_pk["conversations"]} == {ids["c_pk"]}

    # account_id isolates a single Fanpage
    res_acc_a = api_client.get(f"/api/inbox/live?account_id={ids['acc_a']}", headers=admin_headers).json()
    assert [c["id"] for c in res_acc_a["conversations"]] == [ids["c_a"]]

    # SSR /inbox renders clean channel tabs, Page dropdown, and selected_conv matching active filter
    ssr = api_client.get(f"/inbox?channel=FANPAGE&account_id={ids['acc_a']}", headers=admin_headers)
    assert ssr.status_code == 200
    html = ssr.text
    for tab_label in ("Fanpage", "Zalo", "Pancake", "FB cá nhân"):
        assert tab_label in html
    assert 'id="pk-filter-account"' in html
    assert f'value="{ids["acc_a"]}"' in html
    assert f'data-selected-conv="{ids["c_a"]}"' in html
    assert "Khach Page Phu" not in html
    assert "Yen Nhi" not in html
