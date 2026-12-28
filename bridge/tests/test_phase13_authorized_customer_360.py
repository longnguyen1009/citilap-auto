"""Phase 13 offline proofs: Authorized Customer 360 & Identity Links."""
from __future__ import annotations

import json
import re
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.api import app as bridge_app
from app.autosale.identity_links import (
    collect_verified_linked_conversations,
    create_manual_identity_link,
)
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    create_desk_user,
    revoke_all_user_sessions,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    CustomerPhoneIdentity,
    CustomerProfile,
    DealPipelineItem,
    ExternalConnection,
    HandoffState,
    Message,
    SenderOrigin,
    Task,
)
from app.db import get_db


def _make_client(db_session) -> TestClient:
    bridge_app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(bridge_app)


def _auth_hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def _seed_phase13_world(db):
    ensure_desk_sync_tables(db)
    set_stop_all(db, False, actor="test")
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)

    acc_a = Account(
        id="acc_p13_a",
        name="Fanpage CitiLap A",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
    )
    acc_b = Account(
        id="acc_p13_b",
        name="Zalo Shop B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    acc_c = Account(
        id="acc_p13_c",
        name="Zalo Shop C",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
    )
    db.add_all([acc_a, acc_b, acc_c])
    db.flush()

    db.add_all(
        [
            ExternalConnection(
                id="conn_p13_a",
                connector_type="meta_page",
                label="Fanpage A",
                account_id=acc_a.id,
                external_id="page_p13_a",
                perm_level="safe",
                enabled=True,
                status="CONNECTED",
            ),
            ExternalConnection(
                id="conn_p13_b",
                connector_type="zalo_ctdozlite",
                label="Zalo Shop B",
                account_id=acc_b.id,
                external_id="910001",
                perm_level="safe",
                enabled=True,
                status="CONNECTED",
            ),
            ExternalConnection(
                id="conn_p13_c",
                connector_type="zalo_ctdozlite",
                label="Zalo Shop C",
                account_id=acc_c.id,
                external_id="910002",
                perm_level="safe",
                enabled=True,
                status="CONNECTED",
            ),
        ]
    )

    conv_a = Conversation(
        id="conv_p13_a",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_a.id,
        external_thread_id="meta_msg:conn_p13_a:psid_alpha",
        customer_name="Khach Trung Ten",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        order_code="CL-P13-001",
        created_at=now + timedelta(minutes=3),
    )
    conv_b = Conversation(
        id="conv_p13_b",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_thread_id="zalo:conn_p13_b:700001",
        customer_name="Khach Zalo B",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=now + timedelta(minutes=2),
    )
    conv_c = Conversation(
        id="conv_p13_c",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_c.id,
        external_thread_id="zalo:conn_p13_c:700002",
        customer_name="Khach Zalo C",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        order_code="CL-P13-002",
        created_at=now + timedelta(minutes=1),
    )
    # Same customer name & avatar-like profile as conv_a, NO hard evidence
    conv_dup_name = Conversation(
        id="conv_p13_dup_name",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_a.id,
        external_thread_id="meta_msg:conn_p13_a:psid_dup_name",
        customer_name="Khach Trung Ten",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=now,
    )
    # Empty conversation to prove empty data stays unavailable
    conv_empty = Conversation(
        id="conv_p13_empty",
        channel_type=ChannelType.FANPAGE.value,
        account_id=acc_a.id,
        external_thread_id="meta_msg:conn_p13_a:psid_empty",
        customer_name="Khach Trong",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        created_at=now - timedelta(minutes=1),
    )
    db.add_all([conv_a, conv_b, conv_c, conv_dup_name, conv_empty])
    db.flush()

    # Messages carrying needs, budget, and synthetic phone
    db.add_all(
        [
            Message(
                id="msg_p13_a1",
                conversation_id=conv_a.id,
                channel_type=conv_a.channel_type,
                account_id=conv_a.account_id,
                external_msg_id="ext_p13_a1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Em can mua laptop van phong tam 15 trieu, SDT 0912345678",
                created_at=now + timedelta(minutes=4),
            ),
            Message(
                id="msg_p13_b1",
                conversation_id=conv_b.id,
                channel_type=conv_b.channel_type,
                account_id=conv_b.account_id,
                external_msg_id="ext_p13_b1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Anh dung code lap trinh, ngan sach toi da 20 trieu, goi 0912345678",
                created_at=now + timedelta(minutes=5),
            ),
            Message(
                id="msg_p13_c1",
                conversation_id=conv_c.id,
                channel_type=conv_c.channel_type,
                account_id=conv_c.account_id,
                external_msg_id="ext_p13_c1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Shop gui anh may do hoa 3D nhe, sdt 0987654321",
                created_at=now + timedelta(minutes=6),
            ),
            Message(
                id="msg_p13_dup1",
                conversation_id=conv_dup_name.id,
                channel_type=conv_dup_name.channel_type,
                account_id=conv_dup_name.account_id,
                external_msg_id="ext_p13_dup1",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text="Chao shop, minh hoi ThinkPad",
                created_at=now + timedelta(minutes=1),
            ),
        ]
    )

    # Candidate phone identities: conv_a & conv_b share 0912345678 (UNVERIFIED candidate only!)
    db.add_all(
        [
            CustomerPhoneIdentity(
                id="cpi_p13_a",
                phone_norm="0912345678",
                conversation_id=conv_a.id,
                channel_type=ChannelType.FANPAGE.value,
                customer_name="Khach Trung Ten",
            ),
            CustomerPhoneIdentity(
                id="cpi_p13_b",
                phone_norm="0912345678",
                conversation_id=conv_b.id,
                channel_type=ChannelType.ZALO.value,
                customer_name="Khach Zalo B",
            ),
            CustomerPhoneIdentity(
                id="cpi_p13_c",
                phone_norm="0987654321",
                conversation_id=conv_c.id,
                channel_type=ChannelType.ZALO.value,
                customer_name="Khach Zalo C",
            ),
        ]
    )

    # Distilled profiles & deals
    db.add_all(
        [
            CustomerProfile(
                conversation_id=conv_b.id,
                account_id=acc_b.id,
                customer_name="Khach Zalo B",
                profile_text="Can may lap trinh, SDT 0912345678, hen qua showroom B",
                version=1,
                updated_by="auto",
                created_at=now,
                updated_at=now,
            ),
            CustomerProfile(
                conversation_id=conv_c.id,
                account_id=acc_c.id,
                customer_name="Khach Zalo C",
                profile_text="Can may do hoa C, SDT 0987654321",
                version=1,
                updated_by="auto",
                created_at=now,
                updated_at=now,
            ),
            DealPipelineItem(
                id="deal_p13_b",
                conversation_id=conv_b.id,
                account_id=acc_b.id,
                customer_name="Khach Zalo B",
                stage_key="QUOTED",
                sku="CL-T14-G3",
                deal_value_vnd=16_500_000,
                created_at=now,
                updated_at=now,
            ),
            DealPipelineItem(
                id="deal_p13_c",
                conversation_id=conv_c.id,
                account_id=acc_c.id,
                customer_name="Khach Zalo C",
                stage_key="DEPOSIT_BOOKED",
                sku="CL-P15-G2",
                deal_value_vnd=21_000_000,
                created_at=now,
                updated_at=now,
            ),
        ]
    )

    # Owners
    db.add_all(
        [
            ConversationAssignment(
                conversation_id=conv_b.id,
                assigned_user_id="usr_owner_b",
                assigned_display_name="Sale Phu Trach B",
                assignment_reason="MANUAL",
                assigned_at=now,
                updated_at=now,
            ),
            ConversationAssignment(
                conversation_id=conv_c.id,
                assigned_user_id="usr_owner_c",
                assigned_display_name="Sale Phu Trach C",
                assignment_reason="MANUAL",
                assigned_at=now,
                updated_at=now,
            ),
        ]
    )

    # Users with scoped permissions
    u_all, _, tok_all = create_desk_user(
        db,
        username="sale_all_p13",
        display_name="Sale Full P13",
        role="SALE",
        allowed_account_ids=[acc_a.id, acc_b.id, acc_c.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True, "assign": True, "ai": True},
        device_label="p13_all",
    )

    u_only_a, _, tok_only_a = create_desk_user(
        db,
        username="sale_only_a_p13",
        display_name="Sale Only A",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "assign": True, "ai": False},
        device_label="p13_only_a",
    )

    # Sale with access to A and C ONLY (NOT B) -> tests indirect permission barrier A -> B -> C
    u_ac, _, tok_ac = create_desk_user(
        db,
        username="sale_ac_p13",
        display_name="Sale AC Only",
        role="SALE",
        allowed_account_ids=[acc_a.id, acc_c.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "assign": True, "ai": False},
        device_label="p13_ac",
    )
    assert tok_all and tok_only_a and tok_ac

    db.commit()
    return {
        "accounts": (acc_a, acc_b, acc_c),
        "convs": (conv_a, conv_b, conv_c, conv_dup_name, conv_empty),
        "users": {"all": (u_all, tok_all), "only_a": (u_only_a, tok_only_a), "ac": (u_ac, tok_ac)},
    }


def test_phase13_duplicate_name_same_phone_candidate_unverified_and_empty_never_merge(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_api_token", "p13-master-token")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, _conv_c, conv_dup_name, conv_empty = world["convs"]
    _, tok_all = world["users"]["all"]

    client = _make_client(db_session)
    try:
        # 1. Empty conversation keeps unavailable fields cleanly empty/None
        r_empty = client.get(f"/api/desk/v1/threads/{conv_empty.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_empty.status_code == 200
        b_empty = r_empty.json()
        assert b_empty["is_combined"] is False
        assert b_empty["current_needs"] == []
        assert b_empty["budget"] is None
        assert b_empty["owner"] is None
        assert b_empty["linked_conversations"] == []
        assert b_empty["linked_orders"] == []
        assert b_empty["phones"] == []

        # 2. Before explicit verification: same-phone candidate (conv_a <-> conv_b) & duplicate name (conv_dup_name)
        # MUST NOT merge into Customer 360.
        r_before = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_before.status_code == 200
        b_before = r_before.json()
        assert b_before["is_combined"] is False
        assert b_before["verified_link_count"] == 0
        assert b_before["linked_conversations"] == []
        assert b_before["linked_profiles"] == []
        assert b_before["deals"] == []
        assert all(o["conversation_id"] == conv_a.id for o in b_before["linked_orders"])

        # 3. Propose evidence -> creates PROPOSED link for conv_b ONLY (NEVER conv_dup_name!)
        r_prop = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_all),
            json={"actor": "SpoofedActor"},
        )
        assert r_prop.status_code == 200, r_prop.text
        links = r_prop.json()["links"]
        assert len(links) == 1
        assert links[0]["peer_conversation_id"] == conv_b.id
        assert links[0]["status"] == "PROPOSED"
        assert all(lnk["peer_conversation_id"] != conv_dup_name.id for lnk in links)

        # Server-side actor enforced for Sale token (SpoofedActor ignored in AuditLog)
        audit = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "IDENTITY_LINK_PROPOSE")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert audit is not None
        assert audit.actor == "Sale Full P13"

        # 4. PROPOSED link STILL does not feed combined Customer 360
        r_prop_360 = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_prop_360.status_code == 200
        assert r_prop_360.json()["is_combined"] is False
        assert r_prop_360.json()["proposed_link_count"] == 1
        assert r_prop_360.json()["linked_conversations"] == []

        # 5. REJECTED link also does not feed combined Customer 360
        link_id = links[0]["id"]
        r_rej = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "REJECTED", "expected_status": "PROPOSED"},
        )
        assert r_rej.status_code == 200
        r_rej_360 = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_rej_360.json()["is_combined"] is False
        assert r_rej_360.json()["rejected_link_count"] == 1
        assert r_rej_360.json()["linked_conversations"] == []
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase13_connect_unlink_relink_stale_repeated_self_and_source_preservation(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_api_token", "p13-master-token")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, _conv_c, _conv_dup, _conv_empty = world["convs"]
    _, tok_all = world["users"]["all"]

    client = _make_client(db_session)
    try:
        # 1. Self-link rejected (422)
        r_self = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_all),
            json={"target_conversation_id": conv_a.id, "evidence_note": "self", "verified": True},
        )
        assert r_self.status_code == 422

        # 2. Explicit manual connect (VERIFIED)
        r_conn = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_all),
            json={
                "target_conversation_id": conv_b.id,
                "evidence_note": "Khach xac nhan dung don CL-P13-001",
                "verified": True,
            },
        )
        assert r_conn.status_code == 200, r_conn.text
        lnk = r_conn.json()["link"]
        assert lnk["status"] == "VERIFIED"
        link_id = lnk["id"]
        v1_updated = lnk["updated_at"]

        # Combined Customer 360 now includes conv_b's profile, owner, deals, history
        r_360_v = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_360_v.status_code == 200
        body_v = r_360_v.json()
        assert body_v["is_combined"] is True
        assert body_v["verified_link_count"] == 1
        assert any(lc["conversation_id"] == conv_b.id for lc in body_v["linked_conversations"])
        assert any(d["id"] == "deal_p13_b" for d in body_v["deals"])
        assert any(o["assigned_display_name"] == "Sale Phu Trach B" for o in body_v["linked_owners"])
        assert any(
            h["conversation_id"] == conv_b.id and h["account_id"] == conv_b.account_id
            for h in body_v["visible_history"]
        )

        # 3. Repeated identical status update is idempotent (changed=False, still VERIFIED)
        r_rep = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "VERIFIED", "expected_status": "VERIFIED", "expected_updated_at": v1_updated},
        )
        assert r_rep.status_code == 200
        assert r_rep.json()["changed"] is False
        assert r_rep.json()["operation"] == "NOOP"

        # 4. Stale expected_status rejected with 409
        r_stale_st = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "REJECTED", "expected_status": "PROPOSED"},
        )
        assert r_stale_st.status_code == 409

        # 5. Reversible UNLINK (VERIFIED -> REJECTED) immediately clears combined 360
        r_un = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "REJECTED", "expected_status": "VERIFIED", "expected_updated_at": v1_updated},
        )
        assert r_un.status_code == 200
        assert r_un.json()["operation"] == "UNLINK"
        v2_updated = r_un.json()["link"]["updated_at"]

        r_360_un = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_360_un.json()["is_combined"] is False
        assert r_360_un.json()["linked_conversations"] == []
        assert r_360_un.json()["deals"] == []

        # 6. Stale expected_updated_at rejected with 409
        r_stale_ver = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "VERIFIED", "expected_status": "REJECTED", "expected_updated_at": "2020-01-01T00:00:00Z"},
        )
        assert r_stale_ver.status_code == 409

        # 7. Reversible RELINK (REJECTED -> VERIFIED) restores combined 360
        r_rel = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "VERIFIED", "expected_status": "REJECTED", "expected_updated_at": v2_updated},
        )
        assert r_rel.status_code == 200
        assert r_rel.json()["operation"] == "RELINK"
        r_360_rel = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_360_rel.json()["is_combined"] is True
        assert any(lc["conversation_id"] == conv_b.id for lc in r_360_rel.json()["linked_conversations"])

        # 8. Preserved source, participant/account, per-thread messages, and outbound identity
        db_session.expire_all()
        a_after = db_session.get(Conversation, conv_a.id)
        b_after = db_session.get(Conversation, conv_b.id)
        assert a_after.account_id == "acc_p13_a"
        assert a_after.external_thread_id == "meta_msg:conn_p13_a:psid_alpha"
        assert b_after.account_id == "acc_p13_b"
        assert b_after.external_thread_id == "zalo:conn_p13_b:700001"

        r_send_a = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/send",
            headers=_auth_hdr("p13-master-token"),
            json={"text": "Gui Fanpage A", "client_request_id": "p13_send_a_1"},
        )
        r_send_b = client.post(
            f"/api/desk/v1/threads/{conv_b.id}/send",
            headers=_auth_hdr("p13-master-token"),
            json={"text": "Gui Zalo B", "client_request_id": "p13_send_b_1"},
        )
        assert r_send_a.status_code == 200 and r_send_b.status_code == 200
        task_a = db_session.get(Task, r_send_a.json()["created_task_id"])
        task_b = db_session.get(Task, r_send_b.json()["created_task_id"])
        assert task_a.account_id == "acc_p13_a" and task_a.conversation_id == conv_a.id
        assert task_b.account_id == "acc_p13_b" and task_b.conversation_id == conv_b.id
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase13_abc_indirect_links_cycles_one_sided_acl_phone_mask_and_revocation(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_api_token", "p13-master-token")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, conv_c, _, _ = world["convs"]
    _, tok_all = world["users"]["all"]
    u_only_a, tok_only_a = world["users"]["only_a"]
    _, tok_ac = world["users"]["ac"]

    client = _make_client(db_session)
    try:
        # Create A <-> B and B <-> C (VERIFIED)
        r_ab = create_manual_identity_link(
            db_session, conv_a.id, conv_b.id, evidence_note="Xac minh A-B", actor="owner", verified=True
        )
        r_bc = create_manual_identity_link(
            db_session, conv_b.id, conv_c.id, evidence_note="Xac minh B-C", actor="owner", verified=True
        )
        assert r_ab["link"]["status"] == "VERIFIED"
        assert r_bc["link"]["status"] == "VERIFIED"

        # 1. Full-access Sale sees A, B (hop 1), and C (hop 2) in combined Customer 360
        r_full = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_full.status_code == 200
        full_ids = {lc["conversation_id"] for lc in r_full.json()["linked_conversations"]}
        assert full_ids == {conv_b.id, conv_c.id}
        assert {d["id"] for d in r_full.json()["deals"]} == {"deal_p13_b", "deal_p13_c"}

        # 2. One-sided access (Sale ONLY A): cannot see B or C, phone masked, cannot mutate A-B link (403)
        r_only_a = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_only_a))
        assert r_only_a.status_code == 200
        only_a_body = r_only_a.json()
        assert only_a_body["is_combined"] is False
        assert only_a_body["linked_conversations"] == []
        assert only_a_body["linked_profiles"] == []
        assert only_a_body["deals"] == []
        assert only_a_body["links"] == []
        assert only_a_body["phone_masked"] is True
        assert "0912345678" not in json.dumps(only_a_body)
        assert "***5678" in only_a_body["phones"]

        # Sale ONLY A cannot propose manual link to unauthorized B or toggle A-B link
        assert (
            client.post(
                f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
                headers=_auth_hdr(tok_only_a),
                json={"target_conversation_id": conv_b.id, "evidence_note": "try", "verified": True},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/desk/v1/identity-links/{r_ab['link']['id']}/status",
                headers=_auth_hdr(tok_only_a),
                json={"status": "REJECTED"},
            ).status_code
            == 403
        )

        # 3. Indirect permission barrier: Sale with A and C ONLY (NO B) MUST NOT traverse through B to C!
        r_ac = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_ac))
        assert r_ac.status_code == 200
        ac_body = r_ac.json()
        assert ac_body["is_combined"] is False
        assert ac_body["linked_conversations"] == []
        assert "deal_p13_b" not in json.dumps(ac_body)
        assert "deal_p13_c" not in json.dumps(ac_body)

        # 4. Now add C <-> A creating cycle A <-> B <-> C <-> A (VERIFIED):
        # - Full-access Sale terminates cleanly with {B, C} (no duplicates/infinite loop)
        # - Sale AC now sees C directly (hop 1) but STILL NEVER sees B!
        create_manual_identity_link(
            db_session, conv_c.id, conv_a.id, evidence_note="Xac minh C-A", actor="owner", verified=True
        )
        peers_full, _, _ = collect_verified_linked_conversations(db_session, conv_a.id)
        assert {p.id for p in peers_full} == {conv_b.id, conv_c.id}
        assert len(peers_full) == 2

        r_ac_cycle = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_ac))
        assert r_ac_cycle.status_code == 200
        ac_cycle = r_ac_cycle.json()
        assert ac_cycle["is_combined"] is True
        assert [lc["conversation_id"] for lc in ac_cycle["linked_conversations"]] == [conv_c.id]
        assert "conv_p13_b" not in json.dumps(ac_cycle)
        assert "0987654321" not in json.dumps(ac_cycle)  # phone mask enforced for Sale AC

        # 5. Search & SSE events never leak unauthorized B to Sale AC
        r_search = client.get("/api/desk/v1/threads", params={"q": "Khach Zalo B"}, headers=_auth_hdr(tok_ac))
        assert r_search.status_code == 200
        assert r_search.json()["threads"] == []

        # Trigger unlink on A-B by full-access Sale -> SSE events for Sale AC only include A/C, NEVER B
        r_un_ab = client.post(
            f"/api/desk/v1/identity-links/{r_ab['link']['id']}/status",
            headers=_auth_hdr(tok_all),
            json={"status": "REJECTED"},
        )
        assert r_un_ab.status_code == 200
        r_ev_ac = client.get("/api/desk/v1/events", params={"after_cursor": 0}, headers=_auth_hdr(tok_ac))
        assert r_ev_ac.status_code == 200
        ev_dump = json.dumps(r_ev_ac.json()["events"])
        assert "acc_p13_b" not in ev_dump
        assert "conv_p13_b" not in ev_dump

        # 6. Revoking Sale ONLY A immediately blocks access (401)
        revoke_all_user_sessions(db_session, u_only_a.id)
        db_session.commit()
        assert (
            client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_only_a)).status_code
            == 401
        )
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase13_web_csrf_and_browser_harness(db_session, monkeypatch):
    """Isolated local headless Chromium harness exercising Web /inbox Customer 360
    across 360, 390, 1024, and 1440 px viewports with zero real profiles or network calls.
    """
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright = playwright.sync_playwright

    monkeypatch.setattr(settings, "admin_api_token", "p13-web-token")
    monkeypatch.setattr(settings, "admin_username", "owner_p13")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, _, _, _ = world["convs"]

    # Verify CSRF rejection on Web identity-link mutation endpoints
    from sqlalchemy.orm import sessionmaker

    bind = db_session.get_bind()
    session_factory = sessionmaker(bind=bind, autoflush=False, autocommit=False)

    def _override_get_db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    bridge_app.dependency_overrides[get_db] = _override_get_db
    tc = TestClient(bridge_app)
    try:
        r_login = tc.post(
            "/login",
            data={"username": "owner_p13", "password": "p13-web-token", "next": "/inbox"},
            follow_redirects=False,
        )
        assert r_login.status_code in (302, 303)
        assert tc.post(f"/api/chat/{conv_a.id}/identity-links/propose", data={"csrf_token": "bad"}).status_code == 403

        # Start isolated ephemeral local server bound strictly to 127.0.0.1
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        config = uvicorn.Config(bridge_app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        deadline = time.time() + 10.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started

        page_errors: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                # Log into Web UI
                page.goto(f"http://127.0.0.1:{port}/login", wait_until="domcontentloaded")
                page.fill('input[name="username"]', "owner_p13")
                page.fill('input[name="password"]', "p13-web-token")
                page.click('button[type="submit"]')
                page.wait_for_url(re.compile(r"/inbox|/"), timeout=8000)

                # Open /inbox, explicitly select conv_a, and switch right-panel work tab to history (where 360 lives)
                page.goto(f"http://127.0.0.1:{port}/inbox", wait_until="networkidle")
                conv_row = page.locator(f'[data-pk-conv-item="{conv_a.id}"]')
                conv_row.wait_for(state="visible", timeout=8000)
                conv_row.click()
                hist_tab = page.locator("#pk-tab-history")
                if hist_tab.count():
                    hist_tab.click()

                box = page.locator("#pk-customer-360-box")
                box.wait_for(state="visible", timeout=8000)
                page.locator("#pk-360-scan-btn").wait_for(state="visible", timeout=8000)
                # Initially unmerged (same-phone candidate does NOT merge)
                assert "Hồ sơ độc lập" in box.inner_text()

                # 1. Click "Quét bằng chứng" -> proposes conv_b
                page.locator("#pk-360-scan-btn").click()
                page.locator('.pk-360-link-row[data-link-status="PROPOSED"]').wait_for(state="visible", timeout=6000)
                assert "Hồ sơ độc lập" in box.inner_text()

                # 2. Click "Xác nhận liên kết" -> transitions to VERIFIED & combined 360 renders conv_b
                page.locator('.pk-360-link-row[data-link-status="PROPOSED"] button:has-text("Xác nhận liên kết")').click()
                page.locator('.pk-360-link-row[data-link-status="VERIFIED"]').wait_for(state="visible", timeout=6000)
                txt_verified = box.inner_text()
                assert "360 đã xác minh" in txt_verified
                assert "Khach Zalo B" in txt_verified

                # 3. Click "Gỡ liên kết" -> immediately clears combined 360
                page.locator('.pk-360-link-row[data-link-status="VERIFIED"] button:has-text("Gỡ liên kết")').click()
                page.locator('.pk-360-link-row[data-link-status="REJECTED"]').wait_for(state="visible", timeout=6000)
                assert "Hồ sơ độc lập" in box.inner_text()

                # 4. Click "Liên kết lại" -> restores VERIFIED combined 360
                page.locator('.pk-360-link-row[data-link-status="REJECTED"] button:has-text("Liên kết lại")').click()
                page.locator('.pk-360-link-row[data-link-status="VERIFIED"]').wait_for(state="visible", timeout=6000)
                assert "360 đã xác minh" in box.inner_text()

                # 5. Responsive width checks: 360, 390, 1024, 1440 px -> zero horizontal overflow
                for w, h in ((360, 780), (390, 844), (1024, 768), (1440, 900)):
                    page.set_viewport_size({"width": w, "height": h})
                    page.wait_for_timeout(120)
                    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                    assert overflow <= 2, f"Horizontal overflow {overflow}px at width {w}"

                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)

        assert page_errors == [], f"Unexpected browser page errors: {page_errors}"
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase13_remediation_masking_group_posts_audit_both_sides_and_master_actor(
    db_session, monkeypatch
):
    """Covers Remediation Items 1, 2, 4:
    - Centralized view_phone=False masking on order_code, link mutation res['link']/res['links'],
      thread list/detail, and note echo while preserving stored DB values and non-PII IDs.
    - Unverified candidate phone NEVER merges DiscoveredPost into linked_group_posts.
    - Transactional AuditLog written for BOTH accounts + per-account invalidation on auto-propose.
    - Master token NEVER takes actor from client payload.
    """
    from app.core.models import ConversationInternalNote, DiscoveredPost, FacebookGroup

    monkeypatch.setattr(settings, "admin_api_token", "p13-master-token")
    monkeypatch.setattr(settings, "admin_username", "shop_owner_srv")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, _conv_c, _, _ = world["convs"]

    # Put phone digits in conv_a.order_code and conv_b.customer_name
    conv_a.order_code = "CL-0912345678"
    conv_b.customer_name = "Trần Thị Phương Thảo 0987654321"

    # Seed a DiscoveredPost sharing candidate phone 0912345678
    grp = FacebookGroup(
        id="grp_p13_1",
        fb_group_id="fb_grp_p13_1",
        name="Group P13",
        assigned_account_id="acc_p13_a",
    )
    post = DiscoveredPost(
        id="post_p13_cand",
        fb_post_id="fb_post_p13_1",
        group_id=grp.id,
        author_name="Khach Group",
        content_text="Can mua laptop lien he 0912345678",
        assigned_account_id="acc_p13_a",
    )
    db_session.add(grp)
    db_session.flush()
    db_session.add(post)
    db_session.flush()
    db_session.add(
        CustomerPhoneIdentity(
            id="cpi_p13_post",
            phone_norm="0912345678",
            discovered_post_id=post.id,
            channel_type=ChannelType.PERSONAL.value,
            customer_name="Khach Group",
        )
    )

    # Restricted Sale with access to A, B, C and view_phone=False
    _u_mask, _, tok_mask = create_desk_user(
        db_session,
        username="sale_mask_p13",
        display_name="Nguyễn Sale Ẩn SĐT",
        role="SALE",
        allowed_account_ids=["acc_p13_a", "acc_p13_b", "acc_p13_c"],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "assign": True, "ai": False},
        device_label="p13_mask",
    )
    assert tok_mask
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 1. Thread list & detail mask order_code, preserve exact non-PII IDs
        r_list = client.get("/api/desk/v1/threads", headers=_auth_hdr(tok_mask))
        assert r_list.status_code == 200
        row_a = next(t for t in r_list.json()["threads"] if t["id"] == conv_a.id)
        assert row_a["external_thread_id"] == "meta_msg:conn_p13_a:psid_alpha"
        assert "0912345678" not in json.dumps(row_a)

        r_msg = client.get(f"/api/desk/v1/threads/{conv_a.id}/messages", headers=_auth_hdr(tok_mask))
        assert r_msg.status_code == 200
        assert "0912345678" not in json.dumps(r_msg.json())
        assert r_msg.json()["conversation"]["id"] == conv_a.id

        # 2. Unverified candidate phone MUST NOT merge DiscoveredPost into linked_group_posts
        r_360_unv = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_mask))
        assert r_360_unv.status_code == 200
        b_unv = r_360_unv.json()
        assert b_unv["is_combined"] is False
        assert b_unv["linked_group_posts"] == []
        assert "0912345678" not in json.dumps(b_unv)

        # 3. Note echo masks phone for view_phone=False, while DB keeps authoritative note_text
        r_note = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/notes",
            headers=_auth_hdr(tok_mask),
            json={"note_text": "Khach hen goi lai so 0912345678 luc 19h"},
        )
        assert r_note.status_code == 200
        assert "0912345678" not in json.dumps(r_note.json())
        stored_note = db_session.get(ConversationInternalNote, r_note.json()["note"]["id"])
        assert stored_note is not None and "0912345678" in stored_note.note_text

        # 4. Auto-propose emits per-account thread.updated invalidation for BOTH conv_a AND newly proposed peer conv_b
        r_auto = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_mask),
            json={"actor": "SpoofedSale"},
        )
        assert r_auto.status_code == 200
        assert "0987654321" not in json.dumps(r_auto.json())
        assert "0912345678" not in json.dumps(r_auto.json())
        r_ev_all = client.get("/api/desk/v1/events", params={"after_cursor": 0}, headers=_auth_hdr(tok_mask))
        ev_convs = {e.get("conversation_id") for e in r_ev_all.json()["events"] if e.get("source") == "desk_identity_link"}
        assert {conv_a.id, conv_b.id}.issubset(ev_convs)

        # 5. Manual link & status responses mask res['link'] and res['links'] AND audit BOTH accounts
        r_man = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_mask),
            json={
                "target_conversation_id": conv_b.id,
                "evidence_note": "Khach xac nhan dung don",
                "verified": True,
            },
        )
        assert r_man.status_code == 200
        assert "0987654321" not in json.dumps(r_man.json())
        assert "0912345678" not in json.dumps(r_man.json())
        link_id = r_man.json()["link"]["id"]

        man_audits = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == "IDENTITY_LINK_MANUAL_CREATE")
            .all()
        )
        assert {"acc_p13_a", "acc_p13_b"}.issubset({a.account_id for a in man_audits})

        r_st = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr(tok_mask),
            json={"status": "REJECTED"},
        )
        assert r_st.status_code == 200
        assert "0987654321" not in json.dumps(r_st.json())
        st_audits = db_session.query(AuditLog).filter(AuditLog.action == "IDENTITY_LINK_STATUS").all()
        assert {"acc_p13_a", "acc_p13_b"}.issubset({a.account_id for a in st_audits})

        # 6. Master token NEVER accepts client-supplied actor field
        r_master = client.post(
            f"/api/desk/v1/identity-links/{link_id}/status",
            headers=_auth_hdr("p13-master-token"),
            json={"status": "VERIFIED", "actor": "SpoofedMasterClient"},
        )
        assert r_master.status_code == 200
        assert r_master.json()["link"]["verified_by"] == "shop_owner_srv"
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_phase13_browser_delayed_stale_response_and_unlink_clears_indirect_peers(
    db_session, monkeypatch
):
    """Isolated local Chromium test proving:
    1. Delayed/late pre-unlink crm-extras response cannot overwrite a newer unlink state.
    2. Unlinking A-B removes both direct peer B and indirect peer C from 360 and Sales Coach.
    3. Switching threads immediately clears #pk-customer-360-box without residue.
    """
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright = playwright.sync_playwright
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(settings, "admin_api_token", "p13-web-token")
    monkeypatch.setattr(settings, "admin_username", "owner_p13")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, conv_c, _, conv_empty = world["convs"]

    # Seed verified A <-> B <-> C chain
    create_manual_identity_link(
        db_session, conv_a.id, conv_b.id, evidence_note="Xac minh A-B", actor="owner_p13", verified=True
    )
    create_manual_identity_link(
        db_session, conv_b.id, conv_c.id, evidence_note="Xac minh B-C", actor="owner_p13", verified=True
    )
    db_session.commit()

    bind = db_session.get_bind()
    session_factory = sessionmaker(bind=bind, autoflush=False, autocommit=False)

    def _override_get_db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    bridge_app.dependency_overrides[get_db] = _override_get_db
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(bridge_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started

    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{port}/login", wait_until="domcontentloaded")
            page.fill('input[name="username"]', "owner_p13")
            page.fill('input[name="password"]', "p13-web-token")
            page.click('button[type="submit"]')
            page.wait_for_url(re.compile(r"/inbox|/"), timeout=8000)

            page.goto(f"http://127.0.0.1:{port}/inbox", wait_until="networkidle")
            page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
            hist_tab = page.locator("#pk-tab-history")
            if hist_tab.count():
                hist_tab.click()

            box = page.locator("#pk-customer-360-box")
            page.locator('.pk-360-link-row[data-link-status="VERIFIED"]').wait_for(state="visible", timeout=8000)
            initial_txt = box.inner_text()
            assert "Khach Zalo B" in initial_txt
            assert "Khach Zalo C" in initial_txt

            # Install controlled delayed interceptor on next crm-extras fetch
            held_routes: list[object] = []

            def _hold_crm_extras(route):
                if not held_routes:
                    resp = route.fetch()
                    held_routes.append((route, resp.status, resp.headers, resp.body()))
                else:
                    route.continue_()

            page.route(f"**/api/chat/{conv_a.id}/crm-extras*", _hold_crm_extras)

            # Re-select conv_a (triggers an in-flight pre-unlink crm-extras request that we hold)
            page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
            wait_start = time.time()
            while not held_routes and time.time() - wait_start < 5.0:
                page.wait_for_timeout(50)
            assert len(held_routes) == 1

            # Now click "Gỡ liên kết" on A-B while the old pre-unlink crm-extras is still pending
            page.locator('.pk-360-link-row[data-link-status="VERIFIED"] button:has-text("Gỡ liên kết")').click()
            page.locator('.pk-360-link-row[data-link-status="REJECTED"]').wait_for(state="visible", timeout=6000)
            unlinked_txt = box.inner_text()
            assert "Hồ sơ độc lập" in unlinked_txt
            assert "Khach Zalo C" not in unlinked_txt

            # Release the stale pre-unlink crm-extras response -> MUST NOT overwrite unlinked state!
            route_obj, st_code, hdrs, body_bytes = held_routes[0]
            route_obj.fulfill(status=st_code, headers=hdrs, body=body_bytes)
            page.wait_for_timeout(300)
            after_late_txt = box.inner_text()
            assert "Hồ sơ độc lập" in after_late_txt
            assert "Khach Zalo C" not in after_late_txt

            # Switch to conv_empty -> 360 box clears and shows empty state with zero residue from conv_a
            page.locator(f'[data-pk-conv-item="{conv_empty.id}"]').click()
            page.wait_for_timeout(300)
            empty_txt = box.inner_text()
            assert "Khach Zalo B" not in empty_txt
            assert "Khach Zalo C" not in empty_txt

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        bridge_app.dependency_overrides.pop(get_db, None)

    assert page_errors == [], f"Unexpected browser page errors: {page_errors}"


def test_phase13_exact_verified_phone_group_posts_never_conflate_candidates_or_suffix(
    db_session, monkeypatch
):
    """Proves verified group-post matching resolves ONLY exact authorized phone_norm values
    backed by valid phone_identity_ids for BOTH endpoints of a VERIFIED link:
    - Coexisting candidate with same masked suffix (0988885678 -> ***5678) NEVER merges.
    - Coexisting candidate with different suffix (0999888777) NEVER merges.
    - Unauthorized-account post for the verified phone NEVER appears.
    - Direct authorized DealPipelineItem.discovered_post_id still appears.
    - Malformed/single-sided/stale evidence on a VERIFIED link never promotes any phone.
    - Unlinking immediately drops the verified phone post while preserving masked outputs.
    """
    from app.core.models import CustomerIdentityLink, DiscoveredPost, FacebookGroup

    monkeypatch.setattr(settings, "admin_api_token", "p13-master-token")
    world = _seed_phase13_world(db_session)
    conv_a, conv_b, conv_c, _, _ = world["convs"]

    # Add two extra unverified candidate phones on conv_a:
    # - 0988885678 shares masked suffix ***5678 with verified 0912345678
    # - 0999888777 has a different suffix
    db_session.add_all(
        [
            CustomerPhoneIdentity(
                id="cpi_p13_same_suffix",
                phone_norm="0988885678",
                conversation_id=conv_a.id,
                channel_type=ChannelType.FANPAGE.value,
                customer_name="Candidate Same Suffix",
            ),
            CustomerPhoneIdentity(
                id="cpi_p13_other_cand",
                phone_norm="0999888777",
                conversation_id=conv_a.id,
                channel_type=ChannelType.FANPAGE.value,
                customer_name="Candidate Other",
            ),
        ]
    )

    grp_a = FacebookGroup(
        id="grp_p13_exact_a",
        fb_group_id="fb_grp_exact_a",
        name="Group Exact A",
        assigned_account_id="acc_p13_a",
    )
    grp_c = FacebookGroup(
        id="grp_p13_exact_c",
        fb_group_id="fb_grp_exact_c",
        name="Group Exact C",
        assigned_account_id="acc_p13_c",
    )
    db_session.add_all([grp_a, grp_c])
    db_session.flush()

    post_verified = DiscoveredPost(
        id="post_verified_exact",
        fb_post_id="fb_post_ver_1",
        group_id=grp_a.id,
        author_name="Khach Chuan",
        content_text="Can mua laptop goi 0912345678",
        assigned_account_id="acc_p13_a",
    )
    post_verified_unauth = DiscoveredPost(
        id="post_verified_unauth_acc",
        fb_post_id="fb_post_ver_unauth",
        group_id=grp_c.id,
        author_name="Khach Acc C",
        content_text="Bai tren acc C 0912345678",
        assigned_account_id="acc_p13_c",
    )
    post_same_suffix = DiscoveredPost(
        id="post_same_suffix",
        fb_post_id="fb_post_suffix_1",
        group_id=grp_a.id,
        author_name="Khach Trung Duoi",
        content_text="Can mua may goi 0988885678",
        assigned_account_id="acc_p13_a",
    )
    post_other_cand = DiscoveredPost(
        id="post_other_cand",
        fb_post_id="fb_post_other_1",
        group_id=grp_a.id,
        author_name="Khach Khac",
        content_text="Can mua may goi 0999888777",
        assigned_account_id="acc_p13_a",
    )
    post_direct_deal = DiscoveredPost(
        id="post_direct_deal",
        fb_post_id="fb_post_deal_1",
        group_id=grp_a.id,
        author_name="Khach Deal Truc Tiep",
        content_text="Bai deal truc tiep 0912345678",
        assigned_account_id="acc_p13_a",
    )
    db_session.add_all(
        [post_verified, post_verified_unauth, post_same_suffix, post_other_cand, post_direct_deal]
    )
    db_session.flush()

    # Link posts to their respective phones
    db_session.add_all(
        [
            CustomerPhoneIdentity(
                id="cpi_post_ver",
                phone_norm="0912345678",
                discovered_post_id=post_verified.id,
                channel_type=ChannelType.PERSONAL.value,
            ),
            CustomerPhoneIdentity(
                id="cpi_post_ver_unauth",
                phone_norm="0912345678",
                discovered_post_id=post_verified_unauth.id,
                channel_type=ChannelType.PERSONAL.value,
            ),
            CustomerPhoneIdentity(
                id="cpi_post_suffix",
                phone_norm="0988885678",
                discovered_post_id=post_same_suffix.id,
                channel_type=ChannelType.PERSONAL.value,
            ),
            CustomerPhoneIdentity(
                id="cpi_post_other",
                phone_norm="0999888777",
                discovered_post_id=post_other_cand.id,
                channel_type=ChannelType.PERSONAL.value,
            ),
            DealPipelineItem(
                id="deal_p13_direct_post",
                conversation_id=conv_a.id,
                discovered_post_id=post_direct_deal.id,
                account_id="acc_p13_a",
                customer_name="Khach Deal",
                stage_key="NEW_LEAD",
                sku="CL-X1-G9",
                deal_value_vnd=18_000_000,
            ),
        ]
    )

    # Restricted Sale with access to acc_p13_a and acc_p13_b ONLY (NOT acc_p13_c), view_phone=False
    _u_ab_mask, _, tok_ab_mask = create_desk_user(
        db_session,
        username="sale_ab_mask_exact",
        display_name="Sale AB Mask Exact",
        role="SALE",
        allowed_account_ids=["acc_p13_a", "acc_p13_b"],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": False, "assign": True, "ai": False},
        device_label="p13_ab_mask",
    )
    assert tok_ab_mask
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 1. Before verifying any link: ONLY direct authorized deal post appears; zero phone-matched posts
        r0 = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_ab_mask))
        assert r0.status_code == 200
        assert [p["post_id"] for p in r0.json()["linked_group_posts"]] == ["post_direct_deal"]
        assert "0912345678" not in json.dumps(r0.json())

        # 2. Propose + Verify conv_a <-> conv_b on exact phone 0912345678 (backed by cpi_p13_a & cpi_p13_b)
        r_prop = client.post(
            f"/api/desk/v1/threads/{conv_a.id}/identity-links/propose",
            headers=_auth_hdr(tok_ab_mask),
            json={},
        )
        assert r_prop.status_code == 200
        ab_link = next(lnk for lnk in r_prop.json()["links"] if lnk["peer_conversation_id"] == conv_b.id)
        r_ver = client.post(
            f"/api/desk/v1/identity-links/{ab_link['id']}/status",
            headers=_auth_hdr(tok_ab_mask),
            json={"status": "VERIFIED", "expected_status": "PROPOSED"},
        )
        assert r_ver.status_code == 200

        # 3. After verify: ONLY post_direct_deal + post_verified_exact appear!
        #    NEVER post_same_suffix (***5678), NEVER post_other_cand, NEVER post_verified_unauth_acc!
        r_after = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_ab_mask))
        assert r_after.status_code == 200
        post_ids = {p["post_id"] for p in r_after.json()["linked_group_posts"]}
        assert post_ids == {"post_direct_deal", "post_verified_exact"}
        assert "post_same_suffix" not in post_ids
        assert "post_other_cand" not in post_ids
        assert "post_verified_unauth_acc" not in post_ids
        # Masked outputs preserved for view_phone=False
        dump_after = json.dumps(r_after.json())
        assert "0912345678" not in dump_after
        assert "0988885678" not in dump_after
        assert "0999888777" not in dump_after

        # 4. Unlink A-B -> post_verified_exact immediately drops; direct deal post remains
        r_un = client.post(
            f"/api/desk/v1/identity-links/{ab_link['id']}/status",
            headers=_auth_hdr(tok_ab_mask),
            json={"status": "REJECTED", "expected_status": "VERIFIED"},
        )
        assert r_un.status_code == 200
        r_unlinked = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_ab_mask))
        assert [p["post_id"] for p in r_unlinked.json()["linked_group_posts"]] == ["post_direct_deal"]

        # 5. Malformed / single-sided / stale phone_identity_ids on a VERIFIED link must NOT promote any phone
        bad_link = CustomerIdentityLink(
            id="idlink_bad_ev_p13",
            source_conversation_id=conv_a.id,
            target_conversation_id=conv_c.id,
            canonical_pair_key=f"{conv_a.id}|{conv_c.id}",
            method="PHONE_MATCH",
            confidence=0.92,
            evidence_json=json.dumps(
                {
                    "masked_phones": ["***5678"],
                    "phone_identity_ids": ["cpi_p13_same_suffix", "cpi_missing_stale"],
                }
            ),
            status="VERIFIED",
            verified_by="owner",
        )
        db_session.add(bad_link)
        db_session.commit()
        _, tok_all = world["users"]["all"]
        r_bad = client.get(f"/api/desk/v1/threads/{conv_a.id}/customer-360", headers=_auth_hdr(tok_all))
        assert r_bad.status_code == 200
        bad_post_ids = {p["post_id"] for p in r_bad.json()["linked_group_posts"]}
        assert bad_post_ids == {"post_direct_deal"}
    finally:
        bridge_app.dependency_overrides.pop(get_db, None)


def test_history_masks_phone_and_rejects_deal_on_wrong_account(db_session):
    from app.autosale.identity_links import build_authorized_customer_360

    world = _seed_phase13_world(db_session)
    a, b, *_ = world["convs"]
    phone = "0912345678"
    db_session.get(Account, b.account_id).name = f"Shop {phone}"
    deal = db_session.get(DealPipelineItem, "deal_p13_b")
    deal.sku = f"CL {phone}"
    db_session.commit()
    data = build_authorized_customer_360(db_session, b.id, can_view_phone=False)
    row = next(r for r in data["linked_orders"] if r["kind"] == "DEAL")
    assert phone not in row["sku"] and phone not in row["account_name"]
    deal.account_id = a.account_id
    db_session.commit()
    data = build_authorized_customer_360(db_session, b.id)
    assert not any(r["kind"] == "DEAL" for r in data["linked_orders"])


def test_peer_account_name_mask_and_unknown_order_date(db_session):
    from app.autosale.identity_links import build_authorized_customer_360, list_identity_links

    a, b, *_ = _seed_phase13_world(db_session)["convs"]
    phone = "0912345678"
    db_session.get(Account, b.account_id).name = f"Shop {phone}"
    db_session.commit()
    create_manual_identity_link(db_session, a.id, b.id, evidence_note="verified", actor="owner", verified=True)
    masked = list_identity_links(db_session, a.id, can_view_phone=False)
    assert phone not in masked[0]["peer_account_name"]
    assert phone in list_identity_links(db_session, a.id, can_view_phone=True)[0]["peer_account_name"]
    data = build_authorized_customer_360(db_session, a.id, can_view_phone=False)
    assert phone not in data["links"][0]["peer_account_name"]
    codes = [r for r in data["linked_orders"] if r["kind"] == "ORDER_CODE"]
    assert codes and all(r["updated_at"] is None for r in codes)
