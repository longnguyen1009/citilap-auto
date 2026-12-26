"""Stage 3A offline tests: unified Inbox/Desk projection & CustomerIdentityLink."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_inbox_r1_status import (
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationInboxState,
    ConversationTagAssignment,
    CustomerIdentityLink,
    CustomerPhoneIdentity,
    ExternalConnection,
    HandoffState,
    Message,
    SenderOrigin,
    Task,
)


def _seed_multichannel_contract_fixtures(db_session):
    base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    acc_fp = Account(id="acc_s3_fp", name="FP Main", channel_type=ChannelType.FANPAGE.value, status=AccountStatus.ACTIVE.value)
    acc_zl = Account(id="acc_s3_zl", name="Zalo RO", channel_type=ChannelType.ZALO.value, status=AccountStatus.ACTIVE.value)
    acc_tt = Account(id="acc_s3_tt", name="TikTok Shop", channel_type=ChannelType.TIKTOK.value, status=AccountStatus.ACTIVE.value)
    db_session.add_all([acc_fp, acc_zl, acc_tt])
    db_session.flush()

    db_session.add_all([
        ExternalConnection(
            id="conn_s3_fp", connector_type="meta_page", label="Page S3",
            account_id=acc_fp.id, external_id="page_s3", perm_level="safe", enabled=True, status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_s3_zl", connector_type="zalo_ctdozlite", label="Zalo S3",
            account_id=acc_zl.id, external_id="90001", perm_level="readonly", enabled=True, status="CONNECTED",
        ),
        ExternalConnection(
            id="conn_s3_tt", connector_type="tiktok_business", label="TT S3",
            account_id=acc_tt.id, external_id="tt_s3", perm_level="readonly", enabled=True, status="CONNECTED",
        ),
    ])

    c_fp = Conversation(
        id="conv_s3_fp", channel_type=ChannelType.FANPAGE.value, account_id=acc_fp.id,
        external_thread_id="meta_msg:conn_s3_fp:psid_1", customer_name="Nguyen Van Test",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, order_code="CL-2026-888", created_at=base + timedelta(minutes=3),
    )
    c_zl = Conversation(
        id="conv_s3_zl", channel_type=ChannelType.ZALO.value, account_id=acc_zl.id,
        external_thread_id="zalo:conn_s3_zl:777888", customer_name="Nguyen Van Test",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, created_at=base + timedelta(minutes=2),
    )
    c_tt = Conversation(
        id="conv_s3_tt", channel_type=ChannelType.TIKTOK.value, account_id=acc_tt.id,
        external_thread_id="tiktok:conn_s3_tt:user_1", customer_name="TikTok Khach",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, created_at=base + timedelta(minutes=1),
    )
    db_session.add_all([c_fp, c_zl, c_tt])
    db_session.flush()
    db_session.add(
        ConversationContext(
            conversation_id=c_zl.id, peer_kind="GROUP", thread_type="group",
            native_thread_id="777888", display_name="Nhom Zalo", provider="ctdozlite",
        )
    )
    db_session.commit()
    return c_fp, c_zl, c_tt


def test_desk_web_history_and_delivery_parity(api_client, admin_headers, db_session):
    from app.core.models import MessageContent

    _, conv, _ = _seed_multichannel_contract_fixtures(db_session)
    for i in range(5):
        db_session.add(Message(
            id=f"same_stamp_{i}", account_id=conv.account_id, conversation_id=conv.id,
            channel_type=conv.channel_type, sender_origin="CUSTOMER", external_msg_id=str(8000 + i),
            content_text="Album", created_at=datetime(2026, 12, 10, tzinfo=UTC),
        ))
    db_session.flush()
    db_session.add(MessageContent(
        message_id="same_stamp_4", content_kind="IMAGE_LIST",
        media_urls_json='["https://cdn.example.org/a.jpg","javascript:bad","https://cdn.example.org/b.jpg"]',
        metadata_json="broken",
    ))
    db_session.add(Task(
        id="parity_unknown", account_id=conv.account_id, conversation_id=conv.id, origin="HUMAN",
        type="MESSENGER_SEND", status="UNCERTAIN", idempotency_key="parity_unknown",
    ))
    db_session.commit()
    paths = [f"/api/chat/{conv.id}/messages", f"/api/desk/v1/threads/{conv.id}/messages"]
    params = {"limit": 2}
    ids = []
    for _ in range(3):
        web, desk = [api_client.get(p, headers=admin_headers, params=params).json() for p in paths]
        for key in ("next_cursor", "has_more", "latest_cursor", "delivery_updates"):
            assert web[key] == desk[key]
        for key in ("last_message_id", "is_unread", "unread_version", "capabilities", "previous_send_uncertain"):
            assert web["conversation"][key] == desk["conversation"][key]
        assert web["conversation"]["previous_send_uncertain"]
        assert not web["conversation"]["capabilities"]["send_text"]
        for a, b in zip(web["messages"], desk["messages"], strict=True):
            for k in ("id", "created_at", "content_kind", "media_urls", "delivery_status", "delivery_error"):
                assert a[k] == b[k]
            if a["id"] == "same_stamp_4":
                assert len(a["attachments"]) == 2 and a["attachments"] == b["attachments"]
            ids.append(a["id"])
        params["before"] = web["next_cursor"]
    assert sorted(ids) == [f"same_stamp_{i}" for i in range(5)]


def test_inbox_live_unread_first_cursor_no_underfill_and_parity(
    api_client, admin_headers, db_session
):
    c_fp, c_zl, c_tt = _seed_multichannel_contract_fixtures(db_session)
    base = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    # Seed 72 extra AI_AUTO read rows + 3 WAITING_HUMAN rows strictly OLDER than the first 60 rows.
    for i in range(72):
        cid = f"conv_s3_ai_{i:03d}"
        db_session.add(
            Conversation(
                id=cid, channel_type=ChannelType.FANPAGE.value, account_id=c_fp.account_id,
                external_thread_id=f"meta_msg:conn_s3_fp:ai_{i}", customer_name=f"AI {i:03d}",
                handoff_state=HandoffState.AI_AUTO.value,
                created_at=base + timedelta(minutes=i + 100),
            )
        )
    for i in range(3):
        cid = f"conv_s3_you_old_{i}"
        db_session.add(
            Conversation(
                id=cid, channel_type=ChannelType.FANPAGE.value, account_id=c_fp.account_id,
                external_thread_id=f"meta_msg:conn_s3_fp:you_old_{i}", customer_name=f"You Old {i}",
                handoff_state=HandoffState.WAITING_HUMAN.value,
                created_at=base - timedelta(days=5, minutes=i),
            )
        )
        db_session.flush()
        db_session.add(
            ConversationTagAssignment(
                id=f"tag_s3_{i}", conversation_id=cid, tag_key="vip-old", tag_label="VIP Old", tag_color="#f59e0b"
            )
        )
    # Mark two older rows unread so unread_first=True puts them strictly at the top across pages.
    db_session.add_all([
        ConversationInboxState(conversation_id="conv_s3_you_old_2", is_unread=True, unread_count=2),
        ConversationInboxState(conversation_id=c_tt.id, is_unread=True, unread_count=1),
    ])
    db_session.commit()

    # 1. Walk ALL 78 rows via /api/inbox/live cursor (limit=25) with zero duplicates/omissions.
    seen_ids: list[str] = []
    seen_unread_flags: list[bool] = []
    cursor = ""
    page_count = 0
    while True:
        params = {"limit": 25, "order": "unread"}
        if cursor:
            params["cursor"] = cursor
        res = api_client.get("/api/inbox/live", params=params, headers=admin_headers)
        assert res.status_code == 200, res.text
        body = res.json()
        page_count += 1
        assert body["total"] == 78
        assert body["who_counts"]["all"] == 78
        # 3 WAITING_HUMAN rows + unread HUMAN_ACTIVE c_tt = 4 "you" rows.
        assert body["who_counts"]["you"] == 4
        assert body["who_counts"]["unread"] == 3
        for row in body["conversations"]:
            seen_ids.append(row["id"])
            seen_unread_flags.append(bool(row["is_unread"]))
        if body["has_more"]:
            nc = body["next_cursor"]
            assert isinstance(nc, str) and len(nc.split("|")) == 3
            assert nc.split("|")[0] in ("0", "1")
            cursor = nc
        else:
            assert body["next_cursor"] is None
            break
    assert page_count == 4
    assert len(seen_ids) == 78 and len(set(seen_ids)) == 78
    # Unread strictly before read.
    assert seen_unread_flags[:2] == [True, True]
    assert not any(seen_unread_flags[2:])

    # 2. Filter who=you beyond row 60 (fixes post-slice underfill bug!).
    r_you = api_client.get("/api/inbox/live", params={"who": "you", "limit": 60, "order": "unread"}, headers=admin_headers)
    assert r_you.status_code == 200
    you_body = r_you.json()
    assert you_body["total"] == 4
    assert [r["id"] for r in you_body["conversations"]] == [
        c_tt.id, "conv_s3_you_old_2", "conv_s3_you_old_0", "conv_s3_you_old_1",
    ]

    # 3. Filter tag & unread_only accurately before limit.
    r_tag = api_client.get("/api/inbox/live", params={"tag": "vip-old", "limit": 2}, headers=admin_headers)
    assert r_tag.status_code == 200
    assert r_tag.json()["total"] == 3
    assert r_tag.json()["has_more"] is True
    assert len(r_tag.json()["conversations"]) == 2

    r_un = api_client.get("/api/inbox/live", params={"unread_only": True}, headers=admin_headers)
    assert r_un.status_code == 200
    assert r_un.json()["total"] == 2
    assert {r["id"] for r in r_un.json()["conversations"]} == {"conv_s3_you_old_2", c_tt.id}

    # 4. Shared contract parity between /api/inbox/live and /api/desk/v1/threads.
    live_rows = {
        r["id"]: r
        for r in api_client.get("/api/inbox/live", params={"limit": 100}, headers=admin_headers).json()["conversations"]
    }
    desk_rows = {
        r["id"]: r
        for r in api_client.get("/api/desk/v1/threads", params={"limit": 100}, headers=admin_headers).json()["threads"]
    }
    assert list(live_rows) == list(desk_rows)
    for cid in (c_fp.id, c_zl.id, c_tt.id):
        for field in ("capabilities", "source_refs", "send_block_reason", "thread_type", "peer_kind"):
            assert live_rows[cid][field] == desk_rows[cid][field], f"Mismatch on {cid}.{field}"
    assert live_rows[c_fp.id]["capabilities"]["send_text"] is True
    assert live_rows[c_zl.id]["capabilities"]["send_text"] is True
    assert live_rows[c_zl.id]["thread_type"] == "group"
    assert live_rows[c_tt.id]["capabilities"]["send_text"] is False


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "bad",
        "2|2026-12-01T10:00:00+00:00|conv_s3_fp",
        "2026-12-01T10:00:00+00:00|conv_s3_fp",
        "0|not-a-date|conv_s3_fp",
        "0|2026-12-01T10:00:00+00:00|",
    ],
)
def test_inbox_live_malformed_cursor_returns_400(
    api_client, admin_headers, db_session, bad_cursor
):
    _seed_multichannel_contract_fixtures(db_session)
    res = api_client.get("/api/inbox/live", params={"cursor": bad_cursor, "order": "unread"}, headers=admin_headers)
    assert res.status_code == 400


def test_identity_links_hard_evidence_audit_readonly_and_routing_isolation(
    api_client, admin_headers, db_session
):
    set_stop_all(db_session, False, actor="test")
    c_fp, c_zl, _c_tt = _seed_multichannel_contract_fixtures(db_session)

    # Extra conversation sharing identical customer_name & message text with phone digits (NO hard evidence).
    c_name_only = Conversation(
        id="conv_s3_name_only", channel_type=ChannelType.FANPAGE.value, account_id=c_fp.account_id,
        external_thread_id="meta_msg:conn_s3_fp:psid_name_only", customer_name="Nguyen Van Test",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, order_code=None,
    )
    # Extra conversation sharing exact order_code with c_fp.
    c_order = Conversation(
        id="conv_s3_order", channel_type=ChannelType.ZALO.value, account_id=c_zl.account_id,
        external_thread_id="zalo:conn_s3_zl:999000", customer_name="Khac Ten Hoan Toan",
        handoff_state=HandoffState.HUMAN_ACTIVE.value, order_code="CL-2026-888",
    )
    db_session.add_all([c_name_only, c_order])
    db_session.flush()
    # Messages with identical text & raw phone string (must NOT trigger match without CustomerPhoneIdentity).
    db_session.add_all([
        Message(
            id="m_s3_1", conversation_id=c_fp.id, channel_type=c_fp.channel_type, account_id=c_fp.account_id,
            external_msg_id="ext_s3_1", sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Em o Ha Noi SDT 0988776655 mua may CL-2026-888",
        ),
        Message(
            id="m_s3_2", conversation_id=c_name_only.id, channel_type=c_name_only.channel_type,
            account_id=c_name_only.account_id, external_msg_id="ext_s3_2",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Em o Ha Noi SDT 0988776655 mua may CL-2026-888",
        ),
    ])
    # Verifiable phone evidence linking c_fp <-> c_zl ONLY.
    db_session.add_all([
        CustomerPhoneIdentity(id="cpi_s3_1", phone_norm="0988776655", conversation_id=c_fp.id, channel_type="FANPAGE"),
        CustomerPhoneIdentity(id="cpi_s3_2", phone_norm="0988776655", conversation_id=c_zl.id, channel_type="ZALO"),
    ])
    db_session.commit()

    # 1. Missing conversation returns 404.
    assert api_client.get("/api/desk/v1/threads/does-not-exist/identity-links", headers=admin_headers).status_code == 404

    # 2. Strictly read-only GET never mutates DB even when unproposed evidence exists.
    r_get_before = api_client.get(f"/api/desk/v1/threads/{c_fp.id}/identity-links", headers=admin_headers)
    assert r_get_before.status_code == 200
    assert r_get_before.json()["links"] == []
    assert db_session.query(CustomerIdentityLink).count() == 0
    assert db_session.query(AuditLog).filter(AuditLog.action.like("IDENTITY_LINK_%")).count() == 0

    # 3. Auto-propose scans phone_norm & order_code ONLY (no false match on customer_name / text!).
    r_prop = api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"actor": "Sale A"},
    )
    assert r_prop.status_code == 200, r_prop.text
    prop_body = r_prop.json()
    assert prop_body["created_count"] == 2
    by_peer = {lnk["peer_conversation_id"]: lnk for lnk in prop_body["links"]}
    assert set(by_peer.keys()) == {c_zl.id, c_order.id}
    assert c_name_only.id not in by_peer

    phone_link = by_peer[c_zl.id]
    assert phone_link["status"] == "PROPOSED"
    assert phone_link["method"] == "PHONE_MATCH"
    assert phone_link["confidence"] == pytest.approx(0.92)
    assert phone_link["evidence"]["masked_phones"] == ["***6655"]
    assert "0988776655" not in str(phone_link["evidence"])
    assert sorted(phone_link["evidence"]["phone_identity_ids"]) == ["cpi_s3_1", "cpi_s3_2"]

    order_link = by_peer[c_order.id]
    assert order_link["status"] == "PROPOSED"
    assert order_link["method"] == "ORDER_CODE"
    assert order_link["confidence"] == pytest.approx(0.95)
    assert order_link["evidence"]["order_code"] == "CL-2026-888"

    # 4. VERIFIED & REJECTED persist across re-propose and write AuditLog.
    r_ver = api_client.post(
        f"/api/desk/v1/identity-links/{phone_link['id']}/status",
        headers=admin_headers,
        json={"status": "VERIFIED", "actor": "Owner", "note": "Khach xac nhan qua SDT 0988776655"},
    )
    assert r_ver.status_code == 200
    assert r_ver.json()["link"]["status"] == "VERIFIED"
    # Server-authoritative actor enforced even for master token (client-supplied actor ignored).
    assert r_ver.json()["link"]["verified_by"] == "admin"
    assert r_ver.json()["link"]["verified_at"] is not None
    assert "0988776655" not in r_ver.json()["link"]["evidence"].get("review_note", "")

    r_rej = api_client.post(
        f"/api/desk/v1/identity-links/{order_link['id']}/status",
        headers=admin_headers,
        json={"status": "REJECTED", "actor": "Owner", "note": "Nhap nham ma don"},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["link"]["status"] == "REJECTED"

    # Re-run propose -> MUST NOT overwrite VERIFIED or REJECTED back to PROPOSED.
    r_reprop = api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"actor": "system"},
    )
    assert r_reprop.status_code == 200
    assert r_reprop.json()["created_count"] == 0
    re_by_peer = {lnk["peer_conversation_id"]: lnk for lnk in r_reprop.json()["links"]}
    assert re_by_peer[c_zl.id]["status"] == "VERIFIED"
    assert re_by_peer[c_order.id]["status"] == "REJECTED"

    # 5. Manual proposal validations: self-link 422, empty note 422, secret 422, missing conv 404, valid ok.
    assert api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"target_conversation_id": c_fp.id, "evidence_note": "tu noi", "actor": "Sale A"},
    ).status_code == 422
    assert api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"target_conversation_id": c_name_only.id, "evidence_note": "   ", "actor": "Sale A"},
    ).status_code == 422
    assert api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"target_conversation_id": c_name_only.id, "evidence_note": "token sk-1234567890abcdefghijklmnop", "actor": "Sale A"},
    ).status_code == 422
    assert api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={"target_conversation_id": "missing_conv", "evidence_note": "ok", "actor": "Sale A"},
    ).status_code == 404

    r_manual = api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/identity-links/propose",
        headers=admin_headers,
        json={
            "target_conversation_id": c_name_only.id,
            "evidence_note": "Khach gui hoa don co SDT 0911222333",
            "actor": "Sale A",
        },
    )
    assert r_manual.status_code == 200
    man_link = r_manual.json()["link"]
    assert man_link["method"] == "MANUAL_SALE"
    assert man_link["status"] == "PROPOSED"
    assert "0911222333" not in man_link["evidence"]["note"]

    # AuditLog recorded for both accounts on each cross-account status transition & manual link creation.
    audit_actions = [a.action for a in db_session.query(AuditLog).all()]
    assert audit_actions.count("IDENTITY_LINK_STATUS") == 4
    assert "IDENTITY_LINK_MANUAL_CREATE" in audit_actions
    assert "IDENTITY_LINK_PROPOSE" in audit_actions

    # 6. Routing invariance proof: verified cross-channel link NEVER merges routing.
    db_session.expire_all()
    fp_after = db_session.get(Conversation, c_fp.id)
    zl_after = db_session.get(Conversation, c_zl.id)
    assert fp_after.external_thread_id == "meta_msg:conn_s3_fp:psid_1"
    assert fp_after.account_id == c_fp.account_id
    assert zl_after.external_thread_id == "zalo:conn_s3_zl:777888"
    assert zl_after.account_id == c_zl.account_id

    # Upgrade Zalo connection to safe so both conversations can route independently.
    zl_conn = db_session.get(ExternalConnection, "conn_s3_zl")
    zl_conn.perm_level = "safe"
    db_session.commit()

    r_send_fp = api_client.post(
        f"/api/desk/v1/threads/{c_fp.id}/send",
        headers=admin_headers,
        json={"text": "Tin gui Fanpage", "client_request_id": "s3_fp_send_1"},
    )
    r_send_zl = api_client.post(
        f"/api/desk/v1/threads/{c_zl.id}/send",
        headers=admin_headers,
        json={"text": "Tin gui Zalo", "client_request_id": "s3_zl_send_1"},
    )
    assert r_send_fp.status_code == 200, r_send_fp.text
    assert r_send_zl.status_code == 200, r_send_zl.text
    t_fp = db_session.get(Task, r_send_fp.json()["created_task_id"])
    t_zl = db_session.get(Task, r_send_zl.json()["created_task_id"])
    assert t_fp.account_id == c_fp.account_id and t_fp.conversation_id == c_fp.id
    assert t_zl.account_id == c_zl.account_id and t_zl.conversation_id == c_zl.id
    assert "meta_msg:conn_s3_fp:psid_1" in t_fp.payload_json
    assert "zalo:conn_s3_zl:777888" in t_zl.payload_json
