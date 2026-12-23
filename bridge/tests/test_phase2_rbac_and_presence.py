"""Phase 2 offline tests: Per-Sale RBAC, SHA-256 session tokens, Live Presence & AI typing yield."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator
from app.api import app
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    DeskSession,
    bump_ai_cancel_token,
    get_conversation_presence,
    hash_desk_token,
    reset_presence_for_test,
)
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    utcnow,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _seed_conv(db_session: Session, account_id: str, conv_id: str) -> Conversation:
    acc = Account(
        id=account_id,
        name=f"Acc {account_id}",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conv = Conversation(
        id=conv_id,
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id=f"meta_msg:{conv_id}",
        customer_name="Khách Hàng Test",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
        handoff_version=1,
        context_version=1,
    )
    msg = Message(
        id=f"msg_{conv_id}_1",
        conversation_id=conv.id,
        channel_type=acc.channel_type,
        account_id=acc.id,
        external_msg_id=f"ext_{conv_id}_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="Shop ơi tư vấn ThinkPad tầm 15tr",
        created_at=utcnow(),
    )
    db_session.add_all([acc, conv, msg])
    db_session.commit()
    return conv


def test_per_sale_rbac_token_hashing_and_revocation(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "master-owner-secret")
    _seed_conv(db_session, "acc_a", "conv_a")
    _seed_conv(db_session, "acc_b", "conv_b")

    client = _make_client(db_session)
    master_h = {"Authorization": "Bearer master-owner-secret"}
    try:
        # Owner creates Sale Minh restricted to acc_a
        r_create = client.post(
            "/api/desk/v1/admin/users",
            headers=master_h,
            json={
                "username": "sale_minh",
                "display_name": "Sale Minh",
                "role": "SALE",
                "allowed_account_ids": ["acc_a"],
                "device_label": "PC-Quay-01",
            },
        )
        assert r_create.status_code == 200
        body = r_create.json()
        raw_tok = body["token"]
        sess_id = body["session_id"]
        assert raw_tok.startswith("ctk_")

        # Raw token is never stored in DB — only SHA-256
        sess_row = db_session.get(DeskSession, sess_id)
        assert sess_row is not None
        assert sess_row.token_sha256 == hash_desk_token(raw_tok)
        assert raw_tok not in sess_row.token_sha256

        sale_h = {"Authorization": f"Bearer {raw_tok}"}

        # /me & /bootstrap report Sale Minh
        r_me = client.get("/api/desk/v1/me", headers=sale_h)
        assert r_me.status_code == 200
        assert r_me.json()["user"]["display_name"] == "Sale Minh"
        assert r_me.json()["user"]["role"] == "SALE"

        # Sale is forbidden from admin & uncertain resolution
        assert client.get("/api/desk/v1/admin/users", headers=sale_h).status_code == 403
        assert client.get("/api/desk/v1/kpi/team", headers=sale_h).status_code == 403
        assert (
            client.post(
                "/api/desk/v1/threads/conv_a/resolve-uncertain",
                headers=sale_h,
                json={"task_id": "tsk_fake", "expected_status": "UNCERTAIN", "resolution": "FAILED"},
            ).status_code
            == 403
        )

        # Account scoping blocks acc_b while allowing acc_a
        assert client.get("/api/desk/v1/threads/conv_a/messages", headers=sale_h).status_code == 200
        assert client.get("/api/desk/v1/threads/conv_b/messages", headers=sale_h).status_code == 403

        # /notes enforces server-authoritative author name (spoofed payload ignored)
        r_note = client.post(
            "/api/desk/v1/threads/conv_a/notes",
            headers=sale_h,
            json={"note_text": "Khách hẹn chiều qua xem máy", "author": "Chủ Shop Giả Mạo"},
        )
        assert r_note.status_code == 200
        assert r_note.json()["note"]["author"] == "Sale Minh"

        # 1-click session revocation immediately denies access
        r_rev = client.post(f"/api/desk/v1/admin/sessions/{sess_id}/revoke", headers=master_h)
        assert r_rev.status_code == 200
        assert client.get("/api/desk/v1/me", headers=sale_h).status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_live_presence_ttl_and_typing_yield_cancels_in_flight_ai(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    monkeypatch.setattr(settings, "admin_api_token", "master-owner-secret")
    conv = _seed_conv(db_session, "acc_race", "conv_race")

    client = _make_client(db_session)
    master_h = {"Authorization": "Bearer master-owner-secret"}
    try:
        r_p = client.post(
            f"/api/desk/v1/threads/{conv.id}/presence",
            headers=master_h,
            json={"state": "typing"},
        )
        assert r_p.status_code == 200
        assert r_p.json()["ai_yield_triggered"] is True
        active = get_conversation_presence(conv.id)
        assert len(active) == 1 and active[0]["state"] == "typing"

        # Pre-LLM yield check skips AI_AUTO while Sale is typing
        cat = CatalogAdapter()
        consultant = MessengerAIConsultant(catalog_adapter=cat)
        res_skip = consultant.handle_customer_turn(
            db_session,
            conversation_id=conv.id,
            customer_text="Có sẵn hàng không shop?",
        )
        assert res_skip["action"] == "SKIPPED_HUMAN_TYPING_YIELD"
        assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0
    finally:
        app.dependency_overrides.clear()

    # In-flight race: Sale starts typing *during* AI LLM call -> saves AI_DRAFT instead of sending
    reset_presence_for_test()
    conv2 = _seed_conv(db_session, "acc_race2", "conv_race2")

    class _RacingAI(StatelessAIOrchestrator):
        def execute_stateless_workflow(self, *args, **kwargs):
            # Simulate colleague hitting a key mid-generation
            bump_ai_cancel_token(conv2.id)
            return (
                True,
                {
                    "need_handoff": False,
                    "handoff_reason": "",
                    "template_id": "",
                    "slots": {"greeting": "Dạ em chào anh"},
                    "referenced_skus": [],
                },
                "ok",
            )

    monkeypatch.setattr(
        "app.core.kpi.get_allowed_template_ids",
        lambda session, persona_id, task_type: {"tpl_test"},
    )

    class _PassRender:
        passed = True
        rendered_text = "Dạ em chào anh ạ, em gửi thông tin tham khảo."
        referenced_skus = ()
        catalog_snapshot_map = {}
        failure_reason = None

    monkeypatch.setattr(
        "app.core.kpi.render_and_validate_ai_output",
        lambda **kwargs: _PassRender(),
    )

    consultant2 = MessengerAIConsultant(
        catalog_adapter=CatalogAdapter(),
        ai_orchestrator=_RacingAI(mode="heuristic_fallback"),
    )
    res_yield = consultant2.handle_customer_turn(
        db_session,
        conversation_id=conv2.id,
        customer_text="Tư vấn giúp em máy văn phòng",
    )
    assert res_yield["action"] == "YIELDED_TO_HUMAN_TYPING_SAVED_DRAFT"
    assert db_session.query(Task).filter_by(conversation_id=conv2.id).count() == 0
    inbox_state = db_session.get(ConversationInboxState, conv2.id)
    assert inbox_state is not None
    assert "Dạ em chào anh" in (inbox_state.ai_draft_text or "")
