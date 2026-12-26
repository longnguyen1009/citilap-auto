"""Focused offline regression tests for WON CRM retention_care & related CRM extras/notes ACL."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import app
from app.autosale import retention_and_qa
from app.autosale.inbox_pro import add_conversation_internal_note, get_conversation_crm_extras
from app.core.desk_collab import create_desk_user
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ConversationInternalNote,
    CustomerProfile,
    HandoffState,
    Message,
    PostPurchaseCareSchedule,
    SenderOrigin,
    utcnow,
)
from app.db import get_db


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, raise_server_exceptions=False) as tc:
        yield tc
    app.dependency_overrides.pop(get_db, None)


def _seed_admin(monkeypatch, token: str = "test-admin-token") -> dict[str, str]:
    from app.config import settings

    monkeypatch.setattr(settings, "admin_api_token", token)
    return {"Authorization": f"Bearer {token}"}


def _seed_won_conversation(db_session):
    """Seed a WON conversation with digit-bearing IDs and sensitive retention_care/notes/profile."""
    acc = Account(
        id="acc_0912345678",
        name="Sale 1",
        status="ACTIVE",
        stop_flag=False,
    )
    conv = Conversation(
        id="conv_0912345678",
        account_id=acc.id,
        channel_type=ChannelType.PERSONAL.value,
        external_thread_id="ext_won_0912345678",
        customer_name="Anh Minh 0912345678 [Ảnh đính kèm: Ava](https://cdn.example.org/secret-ava.jpg)",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        lead_outcome="WON",
        order_code="DH-0987654321",
        created_at=utcnow() - timedelta(days=4),
    )
    msg_cust = Message(
        id="msg_c_0912345678",
        conversation_id=conv.id,
        channel_type=ChannelType.PERSONAL.value,
        account_id=acc.id,
        external_msg_id="ext_msg_c_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Mình chốt đơn ThinkPad, số mình 0912345678",
        created_at=utcnow() - timedelta(days=4),
    )
    msg_sale = Message(
        id="msg_s_0912345678",
        conversation_id=conv.id,
        channel_type=ChannelType.PERSONAL.value,
        account_id=acc.id,
        external_msg_id="ext_msg_s_1",
        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
        content_text="Dạ em gửi bảo hành 1 đổi 1 và ship COD đồng kiểm ạ",
        created_at=utcnow() - timedelta(days=4) + timedelta(minutes=2),
    )
    care = PostPurchaseCareSchedule(
        id="care_0912345678",
        conversation_id=conv.id,
        account_id=acc.id,
        customer_name="Anh Minh 0912345678 [Ảnh đính kèm: Cust](https://cdn.example.org/secret-care-cust.jpg)",
        order_code="DH-0987654321 [Ảnh đính kèm: Ord](/api/media/files/med_ord_99)",
        sku="CL-T14-0912345678",
        milestone_type=retention_and_qa.MILESTONE_DAY_3,
        due_at=utcnow() + timedelta(days=3),
        status="SCHEDULED",
        draft_text=(
            "Chào Anh Minh 0912345678 (Mã đơn: DH-0987654321) "
            "[Ảnh đính kèm: Bill](https://cdn.example.org/secret-care-bill.jpg) "
            "và /api/media/files/med_care_bare"
        ),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    prof = CustomerProfile(
        conversation_id=conv.id,
        account_id=acc.id,
        profile_text="Khách 0912345678 [Ảnh đính kèm: Prof](https://cdn.example.org/secret-prof.jpg)",
        version=1,
        updated_by="Sale 0987654321",
        updated_at=utcnow(),
    )
    note = ConversationInternalNote(
        id="note_0912345678",
        conversation_id=conv.id,
        author="Sale 0987654321",
        note_text="Gọi 0912345678 [Ảnh đính kèm: Note](https://cdn.example.org/secret-note.jpg)",
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv, msg_cust, msg_sale, care, prof, note])
    db_session.commit()
    return acc, conv, care


def test_won_retention_care_acl_across_crm_extras_and_notes_preserves_ids(client, db_session, monkeypatch):
    """Restricted Sale cannot see raw phone/attachments in retention_care, notes, or QA; IDs stay intact; admin unaffected."""
    admin_headers = _seed_admin(monkeypatch)
    acc, conv, care = _seed_won_conversation(db_session)

    # 1. Both view_phone=False and read_attachments=False (with send=True to test POST /api/chat/{id}/notes)
    _u_both, _s_both, tok_both = create_desk_user(
        db_session,
        username="sale_no_phone_no_att",
        display_name="Sale Restricted",
        role="SALE",
        allowed_account_ids=[acc.id],
        permissions={"view": True, "send": True, "view_phone": False, "read_attachments": False, "ai": False},
        explicit_account_scope=True,
        device_label="Test",
    )
    assert tok_both is not None
    # 2. Phone-only restriction (view_phone=False, read_attachments=True)
    _u_phone, _s_phone, tok_phone = create_desk_user(
        db_session,
        username="sale_no_phone",
        display_name="Sale No Phone",
        role="SALE",
        allowed_account_ids=[acc.id],
        permissions={"view": True, "send": False, "view_phone": False, "read_attachments": True, "ai": False},
        explicit_account_scope=True,
        device_label="Test",
    )
    assert tok_phone is not None
    # 3. Attachment-only restriction (view_phone=True, read_attachments=False)
    _u_att, _s_att, tok_att = create_desk_user(
        db_session,
        username="sale_no_att",
        display_name="Sale No Att",
        role="SALE",
        allowed_account_ids=[acc.id],
        permissions={"view": True, "send": False, "view_phone": True, "read_attachments": False, "ai": False},
        explicit_account_scope=True,
        device_label="Test",
    )
    assert tok_att is not None
    db_session.commit()

    # GET /api/chat/{id}/crm-extras with both permissions denied
    r_both = client.get(f"/api/chat/{conv.id}/crm-extras", headers={"Authorization": f"Bearer {tok_both}"})
    assert r_both.status_code == 200, r_both.text
    j_both = r_both.json()
    assert len(j_both["retention_care"]) == 1
    rc = j_both["retention_care"][0]
    # IDs and SKU must NOT be corrupted by phone masking
    assert rc["id"] == care.id
    assert rc["conversation_id"] == conv.id
    assert rc["account_id"] == acc.id
    assert rc["sku"] == "CL-T14-0912345678"
    assert j_both["qa_summary"]["conversation_id"] == conv.id
    assert j_both["qa_summary"]["account_id"] == acc.id
    assert j_both["notes"][0]["id"] == "note_0912345678"

    # Sensitive phone & attachment values must be redacted in retention_care, qa_summary, notes, profile
    for field_name in ("customer_name", "order_code", "draft_text"):
        assert "0912345678" not in rc[field_name]
        assert "0987654321" not in rc[field_name]
    assert "secret-care-cust.jpg" not in rc["customer_name"]
    assert "med_ord_99" not in rc["order_code"]
    assert "secret-care-bill.jpg" not in rc["draft_text"]
    assert "med_care_bare" not in rc["draft_text"]
    assert "0912345678" not in j_both["qa_summary"]["customer_name"]
    assert "secret-ava.jpg" not in j_both["qa_summary"]["customer_name"]
    assert "0987654321" not in j_both["notes"][0]["author"]
    assert "0912345678" not in j_both["notes"][0]["note_text"]
    assert "secret-note.jpg" not in j_both["notes"][0]["note_text"]
    assert "0987654321" not in j_both["customer_profile"]["updated_by"]

    # POST /api/chat/{id}/notes returns refreshed CRM extras respecting both permissions
    from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token

    csrf = issue_csrf_token("test-admin-token")
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    r_note = client.post(
        f"/api/chat/{conv.id}/notes",
        data={
            "note_text": "Note mới 0912345678 [Ảnh đính kèm: New](https://cdn.example.org/secret-new.jpg)",
            "author": "Sale 0987654321",
            "csrf_token": csrf,
        },
        headers={"Authorization": f"Bearer {tok_both}"},
    )
    assert r_note.status_code == 200, r_note.text
    j_note = r_note.json()
    rc_note = j_note["retention_care"][0]
    assert rc_note["id"] == care.id
    assert rc_note["conversation_id"] == conv.id
    assert "0912345678" not in rc_note["draft_text"]
    assert "0987654321" not in rc_note["order_code"]
    assert "secret-care-bill.jpg" not in rc_note["draft_text"]
    assert "secret-new.jpg" not in json.dumps(j_note["notes"], ensure_ascii=False)
    for note_row in j_note["notes"]:
        assert "0912345678" not in note_row["note_text"]
        assert "0987654321" not in note_row["author"]
    assert any(n["id"] == "note_0912345678" for n in j_note["notes"])

    # Phone-only restriction: phones masked, attachment links preserved
    r_phone = client.get(f"/api/chat/{conv.id}/crm-extras", headers={"Authorization": f"Bearer {tok_phone}"})
    assert r_phone.status_code == 200, r_phone.text
    rc_phone = r_phone.json()["retention_care"][0]
    assert rc_phone["id"] == care.id
    assert "0912345678" not in rc_phone["draft_text"]
    assert "0987654321" not in rc_phone["order_code"]
    assert "secret-care-bill.jpg" in rc_phone["draft_text"]

    # Attachment-only restriction: phones preserved, attachment links redacted
    r_att = client.get(f"/api/chat/{conv.id}/crm-extras", headers={"Authorization": f"Bearer {tok_att}"})
    assert r_att.status_code == 200, r_att.text
    rc_att = r_att.json()["retention_care"][0]
    assert rc_att["id"] == care.id
    assert "0912345678" in rc_att["draft_text"]
    assert "0987654321" in rc_att["order_code"]
    assert "secret-care-bill.jpg" not in rc_att["draft_text"]
    assert "med_care_bare" not in rc_att["draft_text"]
    assert "med_ord_99" not in rc_att["order_code"]

    # Authorized admin is completely unaffected
    r_admin = client.get(f"/api/chat/{conv.id}/crm-extras", headers=admin_headers)
    assert r_admin.status_code == 200, r_admin.text
    j_admin = r_admin.json()
    rc_admin = j_admin["retention_care"][0]
    assert rc_admin["id"] == care.id
    assert "0912345678" in rc_admin["customer_name"]
    assert "DH-0987654321" in rc_admin["order_code"]
    assert "secret-care-bill.jpg" in rc_admin["draft_text"]
    assert "med_care_bare" in rc_admin["draft_text"]
    assert "secret-ava.jpg" in j_admin["qa_summary"]["customer_name"]


def test_nested_retention_cross_sale_fields_sanitized_without_corrupting_ids(db_session, monkeypatch):
    """Nested retention/cross-sale dicts & lists respect phone/attachment ACL while preserving IDs and admin view."""
    acc, conv, care = _seed_won_conversation(db_session)

    nested_schedule = [
        {
            "id": care.id,
            "conversation_id": conv.id,
            "account_id": acc.id,
            "customer_name": "Anh Minh 0912345678",
            "order_code": "DH-0987654321",
            "sku": "CL-T14-0912345678",
            "milestone_type": retention_and_qa.MILESTONE_DAY_3,
            "status": "SCHEDULED",
            "draft_text": "Gọi 0912345678 [Ảnh đính kèm: Bill](https://cdn.example.org/bill.jpg)",
            "cross_sale": {
                "offer_id": "xsale_0912345678",
                "headline": "Ưu đãi nâng cấp cho 0912345678 [Ảnh đính kèm: Dock](/api/media/files/med_dock_1)",
                "media_url": "https://cdn.example.org/secret-dock.jpg",
                "attachments": [{"url": "https://cdn.example.org/secret-att.jpg"}],
                "items": [
                    {
                        "item_id": "item_0987654321",
                        "sku": "CL-DOCK-0987654321",
                        "pitch": "Liên hệ 0987654321 xem [Tệp đính kèm: Spec](https://cdn.example.org/spec.pdf)",
                        "thumb_url": "https://cdn.example.org/secret-thumb.jpg",
                    }
                ],
            },
        }
    ]
    monkeypatch.setattr(
        retention_and_qa,
        "list_post_purchase_care_schedules",
        lambda _db, conversation_id="": nested_schedule,
    )

    restricted = add_conversation_internal_note(
        db_session,
        conversation_id=conv.id,
        note_text="Ghi chú 0912345678 [Ảnh đính kèm: N](https://cdn.example.org/n.jpg)",
        author="Sale 0912345678",
        allowed_account_ids={acc.id},
        can_view_phone=False,
        can_read_attachments=False,
    )
    rc = restricted["retention_care"][0]
    assert rc["id"] == care.id
    assert rc["conversation_id"] == conv.id
    assert rc["account_id"] == acc.id
    assert rc["sku"] == "CL-T14-0912345678"
    assert rc["cross_sale"]["offer_id"] == "xsale_0912345678"
    assert rc["cross_sale"]["items"][0]["item_id"] == "item_0987654321"
    assert rc["cross_sale"]["items"][0]["sku"] == "CL-DOCK-0987654321"
    assert rc["cross_sale"]["media_url"] == ""
    assert rc["cross_sale"]["attachments"] == []
    assert rc["cross_sale"]["items"][0]["thumb_url"] == ""
    assert "0912345678" not in rc["cross_sale"]["headline"]
    assert "med_dock_1" not in rc["cross_sale"]["headline"]
    assert "0987654321" not in rc["cross_sale"]["items"][0]["pitch"]
    assert "spec.pdf" not in rc["cross_sale"]["items"][0]["pitch"]

    # Authorized admin receives untouched nested cross-sale payload
    admin_view = get_conversation_crm_extras(
        db_session,
        conv.id,
        can_view_phone=True,
        can_read_attachments=True,
    )
    rc_admin = admin_view["retention_care"][0]
    assert rc_admin["cross_sale"]["media_url"] == "https://cdn.example.org/secret-dock.jpg"
    assert rc_admin["cross_sale"]["attachments"] == [{"url": "https://cdn.example.org/secret-att.jpg"}]
    assert "0912345678" in rc_admin["cross_sale"]["headline"]
    assert "0987654321" in rc_admin["cross_sale"]["items"][0]["pitch"]
