"""Phase 14 offline regression tests: Connector-specific AI policy & one responsible Sale per verified customer."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.autosale.identity_links import create_manual_identity_link
from app.autosale.inbox_control import (
    configure,
    configure_connector_policy,
    dispatch_block,
    effective_ai_policy,
)
from app.autosale.inbox_pro import (
    build_living_customer_memory,
    trigger_ai_for_inbound_conversation,
)
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    ConversationAssignment,
    DeskPrincipal,
    assign_waiting_human_conversation,
    bump_ai_cancel_token,
    claim_conversation_for_principal,
    create_desk_user,
    escalate_overdue_waiting_conversations,
    reset_presence_for_test,
    revoke_all_user_sessions,
    set_conversation_presence,
    set_user_availability,
    set_user_expertise,
    update_desk_user_policy,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    lease_next_task,
    set_stop_all,
)
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationInboxState,
    CustomerIdentityLink,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.worker import AccountWorkerOrchestrator


def _seed_account(
    db: Session,
    acc_id: str,
    *,
    name: str | None = None,
    channel_type: str = ChannelType.ZALO.value,
    messenger_mode: str = MessengerMode.AI_AUTO.value,
) -> Account:
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=name or f"Kênh {acc_id}",
            persona_id="sale_1",
            channel_type=channel_type,
            status=AccountStatus.ACTIVE.value,
            messenger_mode=messenger_mode,
            stop_flag=False,
        )
        db.add(acc)
        db.flush()
    else:
        acc.messenger_mode = messenger_mode
        acc.status = AccountStatus.ACTIVE.value
        acc.stop_flag = False
        db.flush()
    return acc


def _seed_conv_with_msg(
    db: Session,
    acc_id: str,
    conv_id: str,
    *,
    customer_text: str = "Còn Dell Latitude 7420 không shop?",
    handoff_state: str = HandoffState.AI_AUTO.value,
    channel_type: str = ChannelType.ZALO.value,
    ext_msg_id: str | None = None,
) -> tuple[Conversation, Message]:
    conv = Conversation(
        id=conv_id,
        account_id=acc_id,
        channel_type=channel_type,
        external_thread_id=f"zalo:{acc_id}:{conv_id}",
        customer_name=f"Khách {conv_id}",
        handoff_state=handoff_state,
        sync_state=SyncState.READY.value,
        handoff_version=1,
        context_version=1,
    )
    msg = Message(
        id=f"msg_{conv_id}_1",
        conversation_id=conv_id,
        channel_type=channel_type,
        account_id=acc_id,
        external_msg_id=ext_msg_id or f"ext_{conv_id}_1",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text=customer_text,
        created_at=utcnow(),
    )
    db.add_all([conv, msg])
    db.commit()
    return conv, msg


def test_connector_ai_profiles_draft_suggest_warranty_and_manual_sale_preserved(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
) -> None:
    reset_presence_for_test()
    set_stop_all(db_session, enabled=False, actor="test")

    acc_pilot = _seed_account(db_session, "acc_p14_pilot", name="Shop Pilot")
    acc_tech = _seed_account(db_session, "acc_p14_tech", name="Kỹ thuật")
    acc_warr = _seed_account(db_session, "acc_p14_warr", name="Bảo hành")

    conn_pilot = ExternalConnection(
        id="conn_p14_pilot", connector_type="zalo_ctdozlite", label="Zalo Pilot",
        account_id=acc_pilot.id, enabled=True, status="CONNECTED",
    )
    conn_tech = ExternalConnection(
        id="conn_p14_tech", connector_type="zalo_ctdozlite", label="Zalo Kỹ thuật",
        account_id=acc_tech.id, enabled=True, status="CONNECTED",
    )
    conn_warr = ExternalConnection(
        id="conn_p14_warr", connector_type="zalo_ctdozlite", label="Zalo Bảo hành",
        account_id=acc_warr.id, enabled=True, status="CONNECTED",
    )
    db_session.add_all([conn_pilot, conn_tech, conn_warr])
    db_session.commit()

    # Defaults preserve existing behavior without automatic widening.
    assert effective_ai_policy(db_session, acc_pilot.id).profile == "inherit"
    assert effective_ai_policy(db_session, acc_pilot.id).mode == "inherit"

    # Configure connector-specific AI profiles with actor audit & version.
    configure_connector_policy(
        db_session, conn_pilot.id, mode="inherit", profile="sales_pilot", expected="default", actor="owner_1"
    )
    configure_connector_policy(
        db_session, conn_tech.id, mode="pilot", profile="tech_support", expected="default", actor="owner_1"
    )
    configure_connector_policy(
        db_session, conn_warr.id, mode="pilot", profile="warranty", expected="default", actor="owner_1"
    )
    db_session.commit()

    # Verify policy resolution:
    pol_pilot = effective_ai_policy(db_session, acc_pilot.id)
    assert pol_pilot.allow_auto_send is False and pol_pilot.allow_draft is True
    assert pol_pilot.block_reason == "INBOX_V5_PILOT_DRAFT_ONLY"

    pol_tech = effective_ai_policy(db_session, acc_tech.id)
    assert pol_tech.allow_auto_send is False and pol_tech.allow_draft is True
    assert pol_tech.block_reason == "INBOX_V5_TECH_SUGGEST_ONLY"

    pol_warr = effective_ai_policy(db_session, acc_warr.id)
    assert pol_warr.allow_auto_send is False and pol_warr.allow_draft is False
    assert pol_warr.block_reason == "INBOX_V5_WARRANTY_NO_AUTO"

    # Inbound on sales_pilot -> downgraded to draft, ZERO AI_AUTO tasks queued.
    c_pilot, _ = _seed_conv_with_msg(db_session, acc_pilot.id, "conv_p14_pilot")
    res_pilot = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c_pilot.id,
        customer_text="Còn Dell Latitude 7420 không shop?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_pilot["ok"] is True
    assert res_pilot.get("downgraded_from_auto") is True
    assert db_session.query(Task).filter_by(conversation_id=c_pilot.id, origin=TaskOrigin.AI.value).count() == 0
    st_pilot = db_session.get(ConversationInboxState, c_pilot.id)
    assert st_pilot is not None and bool((st_pilot.ai_draft_text or "").strip())

    # Inbound on tech_support -> suggestions/draft only, NEVER auto-sends.
    c_tech, _ = _seed_conv_with_msg(db_session, acc_tech.id, "conv_p14_tech")
    res_tech = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c_tech.id,
        customer_text="Máy bị lỗi driver wifi thì xử lý sao ạ?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_tech["ok"] is True
    assert res_tech.get("downgraded_from_auto") is True
    assert db_session.query(Task).filter_by(conversation_id=c_tech.id, origin=TaskOrigin.AI.value).count() == 0

    # Inbound on warranty -> strictly NO auto-send & NO AI task.
    c_warr, _ = _seed_conv_with_msg(db_session, acc_warr.id, "conv_p14_warr")
    res_warr = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c_warr.id,
        customer_text="Em gửi máy bảo hành tuần trước",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_warr["ok"] is False
    assert "WARRANTY_NO_AUTO" in res_warr["action"]
    assert db_session.query(Task).filter_by(conversation_id=c_warr.id, origin=TaskOrigin.AI.value).count() == 0

    # Manual Sale send (TaskOrigin.HUMAN) on warranty channel MUST still authorize cleanly!
    human_task = Task(
        id="tsk_p14_human_warr",
        account_id=acc_warr.id,
        conversation_id=c_warr.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=10,
        idempotency_key="human:warr:1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"text": "Dạ máy bảo hành của anh đã xong ạ", "external_thread_id": c_warr.external_thread_id}),
        created_at=utcnow() + timedelta(seconds=2),
    )
    db_session.add(human_task)
    db_session.commit()
    lock_res = acquire_account_lock(db_session, acc_warr.id, "worker_human")
    assert lock_res is not None and lock_res.lock_generation > 0
    leased = lease_next_task(db_session, acc_warr.id, "worker_human")
    assert leased is not None and leased.task_id == human_task.id
    ok_auth, auth_reason = authorize_dispatch(
        db_session,
        task_id=leased.task_id,
        worker_id="worker_human",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock_res.lock_generation,
    )
    assert ok_auth is True and auth_reason == "AUTHORIZED_SENDING"


def test_authenticated_authorized_policy_api_audit_and_stale_version(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import app
    from app.db import get_db

    ensure_desk_sync_tables(db_session)
    monkeypatch.setattr(settings, "admin_api_token", "p14_master_secret")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)

    acc = _seed_account(db_session, "acc_p14_api", name="Zalo API")
    conn = ExternalConnection(
        id="conn_p14_api", connector_type="zalo_ctdozlite", label="Zalo API Conn",
        account_id=acc.id, enabled=True, status="CONNECTED",
    )
    db_session.add(conn)
    db_session.commit()

    # Non-admin Sale cannot read or mutate AI policy.
    _sale_u, _, sale_tok = create_desk_user(db_session, username="sale_p14_no_adm", display_name="Sale Thường", role="SALE")
    _adm_u, _, adm_tok = create_desk_user(db_session, username="adm_p14_ok", display_name="Admin P14", role="ADMIN")

    with TestClient(app, follow_redirects=False) as client:
        # Unauthenticated rejected
        assert client.get("/api/desk/v1/ai-policy").status_code == 401
        assert client.post("/api/desk/v1/ai-policy", json={"account_id": acc.id, "mode": "review", "expected": "default"}).status_code == 401

        # Sale without admin permission -> 403
        assert client.get("/api/desk/v1/ai-policy", headers={"Authorization": f"Bearer {sale_tok}"}).status_code == 403
        assert client.post(
            "/api/desk/v1/ai-policy",
            headers={"Authorization": f"Bearer {sale_tok}"},
            json={"account_id": acc.id, "mode": "review", "expected": "default"},
        ).status_code == 403

        # Admin reads and updates with optimistic version
        r_get = client.get("/api/desk/v1/ai-policy", headers={"Authorization": f"Bearer {adm_tok}"})
        assert r_get.status_code == 200
        row = next(r for r in r_get.json()["rows"] if r["account_id"] == acc.id)
        assert row["expected"] == "default"

        r_upd = client.post(
            "/api/desk/v1/ai-policy",
            headers={"Authorization": f"Bearer {adm_tok}"},
            json={"connection_id": conn.id, "mode": "review", "profile": "tech_support", "expected": "default"},
        )
        assert r_upd.status_code == 200
        body = r_upd.json()
        assert body["changed"] is True
        assert body["effective"]["profile"] == "tech_support"
        assert body["effective"]["allow_auto_send"] is False

        # Stale expected version returns 409
        r_stale = client.post(
            "/api/desk/v1/ai-policy",
            headers={"Authorization": f"Bearer {adm_tok}"},
            json={"connection_id": conn.id, "mode": "inherit", "profile": "inherit", "expected": "default"},
        )
        assert r_stale.status_code == 409

        # Audited by exact actor and version
        audit = (
            db_session.query(AuditLog)
            .filter_by(action="CONNECTOR_AI_POLICY", account_id=acc.id)
            .one()
        )
        assert audit.actor == _adm_u.id
        details = json.loads(audit.details_json)
        assert details["after_profile"] == "tech_support"
        assert details["expected_version"] == "default"
        assert details["new_version"] == body["version"]

        # Web UI /brain?tab=sales renders Vietnamese profile & connector policy forms
        web_page = client.get("/brain?tab=sales", headers={"Authorization": "Bearer p14_master_secret"})
        assert web_page.status_code == 200
        assert "Hồ sơ kênh AI" in web_page.text
        assert "Bán hàng thử nghiệm (Nháp trước)" in web_page.text
        assert "Kỹ thuật (Chỉ gợi ý)" in web_page.text
        assert "Bảo hành (Tắt tự gửi)" in web_page.text
        assert "/api/brain/sales/connector-control" in web_page.text


def test_event_identity_dedup_vs_distinct_same_text_and_cross_channel_single_owner(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
) -> None:
    reset_presence_for_test()
    set_stop_all(db_session, enabled=False, actor="test")

    acc1 = _seed_account(db_session, "acc_p14_a")
    acc2 = _seed_account(db_session, "acc_p14_b")
    c1, _ = _seed_conv_with_msg(db_session, acc1.id, "conv_p14_a", customer_text="Còn máy không?")
    c2, _ = _seed_conv_with_msg(db_session, acc2.id, "conv_p14_b", customer_text="Còn máy không?")

    # Verify link between c1 and c2
    create_manual_identity_link(db_session, c1.id, c2.id, actor="sale_owner", evidence_note="cùng SĐT xác minh", verified=True)
    db_session.commit()

    # 1. First inbound event on c1 queues AI_AUTO task
    r1 = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c1.id,
        customer_text="Còn máy không?",
        catalog_adapter=catalog_fixture,
        event_id="ev_001",
        commit=True,
        background_draft=False,
    )
    assert r1["ok"] is True and r1["action"] == "AI_AUTO_TASK_QUEUED"

    # 2. Duplicate webhook with SAME (source, customer, event_id) is idempotent
    r1_dup = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c1.id,
        customer_text="Còn máy không?",
        catalog_adapter=catalog_fixture,
        event_id="ev_001",
        commit=True,
        background_draft=False,
    )
    assert r1_dup["ok"] is True and r1_dup["action"] == "AI_AUTO_DUPLICATE_EVENT"
    assert r1_dup["task_id"] == r1["task_id"]

    # 3. Same customer sends same text on VERIFIED linked c2 (distinct source/event) ->
    #    NOT dropped as duplicate, but downgraded to DRAFT because c1 already owns active AI!
    r2 = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c2.id,
        customer_text="Còn máy không?",
        catalog_adapter=catalog_fixture,
        event_id="ev_002",
        commit=True,
        background_draft=False,
    )
    assert r2["ok"] is True
    assert r2.get("downgraded_from_auto") is True
    assert "PEER_AI_ACTIVE" in str(r2.get("downgrade_reason") or "")
    assert db_session.query(Task).filter_by(conversation_id=c2.id, origin=TaskOrigin.AI.value).count() == 0
    st2 = db_session.get(ConversationInboxState, c2.id)
    assert st2 is not None and bool((st2.ai_draft_text or "").strip())

    # 4. Distinct new event on c1 with identical text (after c1's first task finished) is NOT dropped by text equality!
    t_first = db_session.get(Task, r1["task_id"])
    assert t_first is not None
    t_first.status = TaskStatus.SUCCEEDED.value
    c1.context_version += 1
    db_session.add(
        Message(
            id="msg_conv_p14_a_2",
            conversation_id=c1.id,
            channel_type=acc1.channel_type,
            account_id=acc1.id,
            external_msg_id="ev_003",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Còn máy không?",
            created_at=utcnow() + timedelta(seconds=5),
        )
    )
    db_session.commit()

    r1_new = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c1.id,
        customer_text="Còn máy không?",
        catalog_adapter=catalog_fixture,
        event_id="ev_003",
        commit=True,
        background_draft=False,
    )
    assert r1_new["ok"] is True and r1_new["action"] == "AI_AUTO_TASK_QUEUED"
    assert r1_new["task_id"] != r1["task_id"]


def test_verified_context_only_no_cross_source_leakage(db_session: Session) -> None:
    acc1 = _seed_account(db_session, "acc_p14_ctx1")
    acc2 = _seed_account(db_session, "acc_p14_ctx2")
    acc3 = _seed_account(db_session, "acc_p14_ctx3")

    c1, _ = _seed_conv_with_msg(db_session, acc1.id, "conv_ctx_1", customer_text="Hỏi ThinkPad X1")
    c2, _ = _seed_conv_with_msg(db_session, acc2.id, "conv_ctx_2", customer_text="Bí mật kênh 2: 0912345678")
    c3, _ = _seed_conv_with_msg(db_session, acc3.id, "conv_ctx_3", customer_text="Chưa xác minh kênh 3")

    # Verified link c1 <-> c2
    create_manual_identity_link(db_session, c1.id, c2.id, actor="sale_1", evidence_note="verified", verified=True)
    # Proposed (unverified) link c1 <-> c3
    db_session.add(
        CustomerIdentityLink(
            id="lnk_prop_13",
            source_conversation_id=c1.id,
            target_conversation_id=c3.id,
            canonical_pair_key=f"{c1.id}|{c3.id}",
            method="PHONE_MATCH",
            confidence=0.8,
            status="PROPOSED",
            evidence_json="{}",
        )
    )
    db_session.commit()

    # Without explicit cross-account permission, c2 MUST NOT leak into c1's memory!
    mem_default = build_living_customer_memory(db_session, c1)
    assert mem_default["verified_linked_context"] == []

    # With explicit permission for acc1 + acc2 + acc3:
    # - c2 (VERIFIED + permitted) IS included with PII redacted
    # - c3 (PROPOSED, not VERIFIED) NEVER leaks!
    mem_permitted = build_living_customer_memory(
        db_session, c1, allowed_account_ids={acc1.id, acc2.id, acc3.id}
    )
    linked_ids = [item["conversation_id"] for item in mem_permitted["verified_linked_context"]]
    assert linked_ids == [c2.id]
    assert "0912345678" not in mem_permitted["verified_linked_context"][0]["latest_customer_snippet"]


def test_sticky_30d_expertise_load_revoked_skip_and_180s_rotation_competing_guard(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_presence_for_test()
    ensure_desk_sync_tables(db_session)
    monkeypatch.setattr(settings, "night_shift_autopilot_enabled", False)
    monkeypatch.setattr(settings, "shop_work_start_hour_vn", 0)
    monkeypatch.setattr(settings, "shop_work_end_hour_vn", 24)
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)

    acc_tech = _seed_account(db_session, "acc_p14_rt_tech")
    acc_sales = _seed_account(db_session, "acc_p14_rt_sales")
    configure(db_session, acc_tech.id, "review", "default", profile="tech_support", actor="admin")
    db_session.commit()

    u_general, s_gen, _ = create_desk_user(db_session, username="sale_gen_p14", display_name="Sale Chung")
    u_tech, s_tech, _ = create_desk_user(db_session, username="sale_tech_p14", display_name="Sale Kỹ Thuật")
    u_revoked, _, _ = create_desk_user(db_session, username="sale_rev_p14", display_name="Sale Bị Thu Hồi")
    set_user_expertise(db_session, u_tech.id, ["tech_support"])
    set_user_expertise(db_session, u_general.id, ["sales"])
    revoke_all_user_sessions(db_session, u_revoked.id, deactivate_user=True)

    t0 = utcnow()
    c_tech, _ = _seed_conv_with_msg(
        db_session, acc_tech.id, "conv_rt_tech", handoff_state=HandoffState.WAITING_HUMAN.value
    )
    asgn_tech = assign_waiting_human_conversation(db_session, c_tech, handoff_reason="tech_q", now=t0)
    # Expertise match picks u_tech over u_general, skipping revoked user
    assert asgn_tech.assigned_user_id == u_tech.id

    # Simulate 5 days later with both Sales online in their active shift:
    # Verified linked thread on acc_sales within 30 days prefers sticky prior Sale u_tech (if eligible)
    t_5d = t0 + timedelta(days=5)
    s_gen.last_seen_at = t_5d
    s_tech.last_seen_at = t_5d
    c_sales, sales_msg = _seed_conv_with_msg(
        db_session, acc_sales.id, "conv_rt_sales", handoff_state=HandoffState.WAITING_HUMAN.value
    )
    sales_msg.created_at = t_5d
    create_manual_identity_link(db_session, c_tech.id, c_sales.id, actor="admin", evidence_note="verified", verified=True)
    db_session.commit()

    asgn_sales = assign_waiting_human_conversation(
        db_session, c_sales, handoff_reason="follow_up", now=t_5d
    )
    assert asgn_sales.assigned_user_id == u_tech.id
    assert asgn_sales.assignment_reason == "sticky_history"

    # If u_tech loses account access to acc_sales, routing does NOT assign u_tech there
    update_desk_user_policy(
        db_session,
        u_tech.id,
        explicit_account_scope=True,
        allowed_account_ids=[acc_tech.id],
    )
    c_sales_2, _ = _seed_conv_with_msg(
        db_session, acc_sales.id, "conv_rt_sales_2", handoff_state=HandoffState.WAITING_HUMAN.value
    )
    create_manual_identity_link(db_session, c_tech.id, c_sales_2.id, actor="admin", evidence_note="verified", verified=True)
    db_session.commit()
    asgn_sales_2 = assign_waiting_human_conversation(
        db_session, c_sales_2, handoff_reason="follow_up_2", now=t_5d
    )
    assert asgn_sales_2.assigned_user_id == u_general.id

    # Restore eligibility so the timer is tested independently of immediate ACL revocation.
    update_desk_user_policy(
        db_session, u_tech.id, explicit_account_scope=True, allowed_account_ids=[acc_tech.id, acc_sales.id]
    )
    # 180s rotation on c_sales: before 180s c_sales does NOT rotate; after 180s rotates to u_general
    s_gen.last_seen_at = s_tech.last_seen_at = t_5d + timedelta(seconds=105)
    db_session.commit()
    assert c_sales.id not in escalate_overdue_waiting_conversations(db_session, now=t_5d + timedelta(seconds=120))
    s_gen.last_seen_at = s_tech.last_seen_at = t_5d + timedelta(seconds=180)
    db_session.commit()
    rotated = escalate_overdue_waiting_conversations(db_session, now=t_5d + timedelta(seconds=181))
    assert c_sales.id in rotated
    refreshed_sales = db_session.get(ConversationAssignment, c_sales.id)
    assert refreshed_sales is not None and refreshed_sales.assigned_user_id == u_general.id

    # Competing update guard: once Sale claims c_sales_2 to HUMAN_ACTIVE, overdue escalation NEVER clobbers it
    p_gen = DeskPrincipal(
        user_id=u_general.id,
        username=u_general.username,
        display_name=u_general.display_name,
        role="SALE",
        auth_kind="desk_bearer_token",
    )
    claim_conversation_for_principal(db_session, c_sales_2, p_gen, expected_handoff_version=1, now=t_5d + timedelta(seconds=10))
    rotated_after_claim = escalate_overdue_waiting_conversations(
        db_session, now=t_5d + timedelta(seconds=400)
    )
    assert c_sales_2.id not in rotated_after_claim
    set_user_availability(db_session, u_general.id, "ONLINE")


def test_typing_cancel_token_and_worker_valid_ai_turn_guards(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
) -> None:
    reset_presence_for_test()
    set_stop_all(db_session, enabled=False, actor="test")

    acc = _seed_account(db_session, "acc_p14_guard")
    conv, _ = _seed_conv_with_msg(db_session, acc.id, "conv_p14_guard")

    # Typing presence blocks both inbound trigger and dispatch_block
    set_conversation_presence(conv.id, user_id="sale_typing", display_name="Sale Đang Gõ", state="typing")
    res_typing = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=conv.id,
        customer_text="Còn Dell Latitude 7420 không shop?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_typing["ok"] is False and res_typing["action"] == "SKIPPED_HUMAN_TYPING"

    t_ai = Task(
        id="tsk_p14_typing",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="ai:typing:1",
        status=TaskStatus.LEASED.value,
        lease_owner="worker_1",
        lease_generation=1,
        lease_until=utcnow() + timedelta(seconds=60),
        expected_context_v=1,
        expected_handoff_v=1,
        expected_policy_v=settings.current_policy_version,
        payload_json=json.dumps({"text": "Dạ còn ạ", "customer_text": "Còn Dell Latitude 7420 không shop?"}),
        created_at=utcnow(),
    )
    db_session.add(t_ai)
    db_session.commit()

    assert dispatch_block(db_session, t_ai, conv) == "INBOX_V5_TYPING"
    assert (
        AccountWorkerOrchestrator._valid_ai_turn(
            db_session, acc.id, t_ai.id, conv.id, "worker_1", 1, (1, 1)
        )
        is False
    )
    db_session.refresh(t_ai)
    assert t_ai.status == TaskStatus.CANCELLED_STALE.value

    # Cancel token bump cancels in-flight worker turn even after typing clears
    reset_presence_for_test()
    t_cancel = Task(
        id="tsk_p14_cancel",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.AI.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=5,
        idempotency_key="ai:cancel:1",
        status=TaskStatus.LEASED.value,
        lease_owner="worker_1",
        lease_generation=1,
        lease_until=utcnow() + timedelta(seconds=60),
        expected_context_v=1,
        expected_handoff_v=1,
        expected_policy_v=settings.current_policy_version,
        payload_json=json.dumps({"text": "Dạ còn ạ"}),
        created_at=utcnow(),
    )
    db_session.add(t_cancel)
    db_session.commit()
    tok0 = bump_ai_cancel_token(conv.id)
    bump_ai_cancel_token(conv.id)
    assert (
        AccountWorkerOrchestrator._valid_ai_turn(
            db_session,
            acc.id,
            t_cancel.id,
            conv.id,
            "worker_1",
            1,
            (1, 1),
            expected_cancel_token=tok0,
        )
        is False
    )


def test_queued_human_send_blocked_after_handoff_or_takeover_zero_network(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1 regression: queued Sale send checks submitted_handoff_version and live HUMAN_ACTIVE owner."""
    from app.api.routes_ops import change_inbox_handoff
    from app.core.engine import release_account_lock

    reset_presence_for_test()
    ensure_desk_sync_tables(db_session)
    set_stop_all(db_session, enabled=False, actor="test")

    acc = _seed_account(db_session, "acc_p14_ho", name="Zalo Handoff")
    conv, _ = _seed_conv_with_msg(
        db_session, acc.id, "conv_p14_ho", handoff_state=HandoffState.AI_AUTO.value
    )
    u_a, s_a, _ = create_desk_user(db_session, username="sale_ho_a", display_name="Sale A", role="SALE")
    u_b, _s_b, _ = create_desk_user(db_session, username="sale_ho_b", display_name="Sale B", role="SALE")

    p_a = DeskPrincipal(
        user_id=u_a.id,
        username=u_a.username,
        display_name=u_a.display_name,
        role="SALE",
        auth_kind="desk_bearer_token",
        session_id=s_a.id,
    )
    p_b = DeskPrincipal(
        user_id=u_b.id,
        username=u_b.username,
        display_name=u_b.display_name,
        role="SALE",
        auth_kind="desk_bearer_token",
    )

    # 1. Sale A claims conv (hv=1 -> hv=2) and queues a HUMAN send
    claim_conversation_for_principal(db_session, conv, p_a, expected_handoff_version=1)
    assert conv.handoff_state == HandoffState.HUMAN_ACTIVE.value and conv.handoff_version == 2

    sent_calls: list[str] = []
    monkeypatch.setattr(
        "app.connectors.zalo_mcp.zalo_send_message",
        lambda *args, **kwargs: sent_calls.append("CALLED") or {"ok": True, "msg_id": "z_1"},
    )

    t_ho = Task(
        id="tsk_p14_ho_ai",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=10,
        idempotency_key="human:ho:1",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(
            {
                "text": "Tin Sale A trước khi chuyển về AI",
                "external_thread_id": conv.external_thread_id,
                "submitted_by_user_id": u_a.id,
                "submitted_by_session_id": s_a.id,
                "submitted_handoff_version": 2,
            },
            ensure_ascii=False,
        ),
        created_at=utcnow(),
    )
    db_session.add(t_ho)
    db_session.commit()

    # Transfer back to AI_AUTO (hv=2 -> hv=3): must invalidate stale assignment and block queued Sale A task!
    change_inbox_handoff(db_session, conv.id, HandoffState.AI_AUTO.value, 2)
    stale_asgn = db_session.get(ConversationAssignment, conv.id, populate_existing=True)
    assert stale_asgn is not None and stale_asgn.assigned_user_id is None

    lock_res = acquire_account_lock(db_session, acc.id, "worker_ho_1")
    assert lock_res is not None
    leased = lease_next_task(db_session, acc.id, "worker_ho_1")
    assert leased is not None and leased.task_id == t_ho.id
    orch = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    ok_exec, exec_reason = orch._execute_connector_outbound_task(
        db_session,
        acc=acc,
        task=db_session.get(Task, t_ho.id),
        worker_id="worker_ho_1",
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock_res.lock_generation,
    )
    release_account_lock(db_session, acc.id, "worker_ho_1", lock_res.lock_generation, fence_callback=lambda *_: True)
    assert ok_exec is False
    assert exec_reason == "DESK_HANDOFF_VERSION_MISMATCH"
    assert sent_calls == []
    db_session.refresh(t_ho)
    assert t_ho.status == TaskStatus.CANCELLED_STALE.value

    # 2. Sale A claims again (hv=3 -> hv=4), queues task, then Sale B takes over (hv=4 -> hv=5): blocked too!
    db_session.refresh(conv)
    claim_conversation_for_principal(db_session, conv, p_a, expected_handoff_version=3)
    t_takeover = Task(
        id="tsk_p14_ho_takeover",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        priority=10,
        idempotency_key="human:ho:2",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps(
            {
                "text": "Tin Sale A trước khi Sale B tiếp quản",
                "external_thread_id": conv.external_thread_id,
                "submitted_by_user_id": u_a.id,
                "submitted_by_session_id": s_a.id,
                "submitted_handoff_version": 4,
            },
            ensure_ascii=False,
        ),
        created_at=utcnow(),
    )
    db_session.add(t_takeover)
    db_session.commit()

    claim_conversation_for_principal(db_session, conv, p_b, expected_handoff_version=4)
    lock_res2 = acquire_account_lock(db_session, acc.id, "worker_ho_2")
    assert lock_res2 is not None
    leased2 = lease_next_task(db_session, acc.id, "worker_ho_2")
    assert leased2 is not None and leased2.task_id == t_takeover.id
    ok_auth2, reason2 = authorize_dispatch(
        db_session,
        task_id=leased2.task_id,
        worker_id="worker_ho_2",
        task_lease_generation=leased2.lease_generation,
        account_lock_generation=lock_res2.lock_generation,
    )
    release_account_lock(db_session, acc.id, "worker_ho_2", lock_res2.lock_generation, fence_callback=lambda *_: True)
    assert ok_auth2 is False
    assert reason2 == "DESK_HANDOFF_VERSION_MISMATCH"
    assert sent_calls == []


def test_connector_event_id_distinct_same_text_duplicate_webhook_and_review_inherit_draft(
    db_session: Session,
    catalog_fixture: CatalogAdapter,
) -> None:
    """Findings #2 & #3 regression:
    - Real Meta webhook ingress passes scoped external_msg_id so two distinct events with identical
      text produce two distinct tasks while a duplicate webhook is idempotent.
    - Default inherit profile + mode=review creates a visible draft and queues ZERO AI_AUTO tasks,
      so verified linked peers are not spuriously suppressed.
    """
    from app.connectors.meta_graph import ingest_meta_webhook_payload

    reset_presence_for_test()
    set_stop_all(db_session, enabled=False, actor="test")

    page_id = "pg_p14_ev"
    acc_meta = _seed_account(db_session, f"acc_meta_{page_id}", channel_type=ChannelType.FANPAGE.value)
    conn_meta = ExternalConnection(
        id="conn_p14_meta_ev",
        connector_type="meta_page",
        label="Fanpage P14",
        external_id=page_id,
        account_id=acc_meta.id,
        enabled=True,
        status="CONNECTED",
    )
    db_session.add(conn_meta)
    db_session.commit()

    def _meta_payload(mid: str, ts_ms: int) -> dict[str, object]:
        return {
            "object": "page",
            "entry": [
                {
                    "id": page_id,
                    "time": ts_ms,
                    "messaging": [
                        {
                            "sender": {"id": "psid_cust_p14"},
                            "recipient": {"id": page_id},
                            "timestamp": ts_ms,
                            "message": {"mid": mid, "text": "Còn máy không?"},
                        }
                    ],
                }
            ],
        }

    now_ms = int(utcnow().timestamp() * 1000)
    # Event 1 -> queues task 1 with msg_ev: key
    ingest_meta_webhook_payload(db_session, _meta_payload("mid_p14_001", now_ms))
    tasks_1 = db_session.query(Task).filter_by(account_id=acc_meta.id, origin=TaskOrigin.AI.value).all()
    assert len(tasks_1) == 1
    assert tasks_1[0].idempotency_key.startswith(f"msg_ev:{acc_meta.id}:")
    assert "mid_p14_001" in tasks_1[0].idempotency_key

    # Duplicate webhook for mid_p14_001 -> idempotent, still 1 task
    ingest_meta_webhook_payload(db_session, _meta_payload("mid_p14_001", now_ms))
    assert db_session.query(Task).filter_by(account_id=acc_meta.id, origin=TaskOrigin.AI.value).count() == 1

    # Distinct event mid_p14_002 with IDENTICAL text -> NOT dropped by text equality!
    ingest_meta_webhook_payload(db_session, _meta_payload("mid_p14_002", now_ms + 2000))
    tasks_2 = db_session.query(Task).filter_by(account_id=acc_meta.id, origin=TaskOrigin.AI.value).all()
    assert len(tasks_2) == 2
    assert any("mid_p14_002" in t.idempotency_key for t in tasks_2)

    # Direct call without explicit event_id also falls back to latest Message.external_msg_id
    # even if context_version did not increment!
    conv_ev = db_session.query(Conversation).filter_by(account_id=acc_meta.id).one()
    db_session.add(
        Message(
            id="msg_direct_ev_3",
            conversation_id=conv_ev.id,
            channel_type=ChannelType.FANPAGE.value,
            account_id=acc_meta.id,
            external_msg_id="mid_p14_003",
            sender_origin=SenderOrigin.CUSTOMER.value,
            content_text="Còn máy không?",
            created_at=utcnow() + timedelta(seconds=10),
        )
    )
    db_session.commit()
    res_3 = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=conv_ev.id,
        customer_text="Còn máy không?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_3["ok"] is True and res_3["action"] == "AI_AUTO_TASK_QUEUED"
    t3 = db_session.get(Task, res_3["task_id"])
    assert t3 is not None and "mid_p14_003" in t3.idempotency_key

    # Finding #3: mode=review + default profile=inherit creates visible draft, 0 AI_AUTO tasks,
    # and does NOT block a verified linked peer that IS allowed to auto-send!
    acc_rev = _seed_account(db_session, "acc_p14_rev_inh", name="Kênh Review")
    acc_ok = _seed_account(db_session, "acc_p14_ok_peer", name="Kênh Auto Peer")
    configure(db_session, acc_rev.id, "review", "default", actor="admin")
    db_session.commit()

    c_rev, _ = _seed_conv_with_msg(db_session, acc_rev.id, "conv_p14_rev_inh")
    c_ok, _ = _seed_conv_with_msg(db_session, acc_ok.id, "conv_p14_ok_peer")
    create_manual_identity_link(
        db_session, c_rev.id, c_ok.id, actor="admin", evidence_note="verified_rev_peer", verified=True
    )
    db_session.commit()

    res_rev = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c_rev.id,
        customer_text="Còn Dell Latitude 7420 không shop?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_rev["ok"] is True
    assert res_rev.get("downgraded_from_auto") is True
    assert db_session.query(Task).filter_by(conversation_id=c_rev.id, origin=TaskOrigin.AI.value).count() == 0
    draft_rev = db_session.get(ConversationInboxState, c_rev.id)
    assert draft_rev is not None and bool((draft_rev.ai_draft_text or "").strip())

    # Verified peer on acc_ok can still queue AI_AUTO cleanly because c_rev has NO AI_AUTO task!
    res_ok = trigger_ai_for_inbound_conversation(
        db_session,
        conversation_id=c_ok.id,
        customer_text="Còn Dell Latitude 7420 không shop?",
        catalog_adapter=catalog_fixture,
        commit=True,
        background_draft=False,
    )
    assert res_ok["ok"] is True and res_ok["action"] == "AI_AUTO_TASK_QUEUED"


def test_consecutive_same_sale_sends_timed_yield_and_switch_away_back_protection(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify valid consecutive same-Sale manual sends (HUMAN_ACTIVE & timed yield_min > 0)
    both dispatch cleanly, while owner switch away-and-back (A -> B -> A), handoff to AI,
    and Relay pre-takeover leases remain strictly blocked.
    """
    from app.api import app
    from app.autosale.inbox_pro import set_account_yield_minutes
    from app.core.engine import complete_task_dispatch, release_account_lock
    from app.db import get_db

    reset_presence_for_test()
    ensure_desk_sync_tables(db_session)
    set_stop_all(db_session, enabled=False, actor="test")
    monkeypatch.setattr(settings, "admin_api_token", "p14_manual_tok")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)

    # 1. HUMAN_ACTIVE consecutive sends by same Sale via real Desk send endpoint
    # Production auto-bind uses the canonical account ID for this UIN.
    acc_h = _seed_account(db_session, "acc_zalo_990001234567", name="Zalo Consec")
    db_session.add(
        ExternalConnection(
            id="conn_p14_consec",
            connector_type="zalo_ctdozlite",
            label="Zalo Consec",
            external_id="990001234567",
            account_id=acc_h.id,
            enabled=True,
            status="CONNECTED",
            meta_json=json.dumps({"relay_mode": True}),
        )
    )
    conv_h, _ = _seed_conv_with_msg(
        db_session, acc_h.id, "conv_p14_consec", handoff_state=HandoffState.AI_AUTO.value
    )
    conv_h.external_thread_id = "zalo:conn_p14_consec:1234567890123456"
    db_session.commit()
    u_a, _, tok_a = create_desk_user(db_session, username="sale_consec_a", display_name="Sale A", role="SALE")
    u_b, _, _tok_b = create_desk_user(db_session, username="sale_consec_b", display_name="Sale B", role="SALE")
    p_a = DeskPrincipal(
        user_id=u_a.id, username=u_a.username, display_name=u_a.display_name, role="SALE", auth_kind="desk_bearer_token"
    )
    p_b = DeskPrincipal(
        user_id=u_b.id, username=u_b.username, display_name=u_b.display_name, role="SALE", auth_kind="desk_bearer_token"
    )
    claim_conversation_for_principal(db_session, conv_h, p_a, expected_handoff_version=1)
    assert conv_h.handoff_state == HandoffState.HUMAN_ACTIVE.value and conv_h.handoff_version == 2

    with TestClient(app) as client:
        headers_a = {"Authorization": f"Bearer {tok_a}"}
        r1 = client.post(
            f"/api/desk/v1/threads/{conv_h.id}/send",
            headers=headers_a,
            json={"text": "Tin nhắn 1 của Sale A", "client_request_id": "req_consec_1"},
        )
        assert r1.status_code == 200, r1.text
        r2 = client.post(
            f"/api/desk/v1/threads/{conv_h.id}/send",
            headers=headers_a,
            json={"text": "Tin nhắn 2 của Sale A", "client_request_id": "req_consec_2"},
        )
        assert r2.status_code == 200, r2.text
        t1_id = r1.json()["created_task_id"]
        t2_id = r2.json()["created_task_id"]
        assert t1_id != t2_id

        # Both queued consecutive messages MUST authorize & dispatch cleanly (even in Relay mode)!
        for tid, ext_receipt in ((t1_id, "z_rcpt_1"), (t2_id, "z_rcpt_2")):
            lock_r = acquire_account_lock(db_session, acc_h.id, "worker_consec")
            assert lock_r is not None
            leased = lease_next_task(db_session, acc_h.id, "worker_consec")
            assert leased is not None and leased.task_id == tid
            ok_auth, reason = authorize_dispatch(
                db_session,
                task_id=leased.task_id,
                worker_id="worker_consec",
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock_r.lock_generation,
            )
            assert ok_auth is True and reason == "AUTHORIZED_SENDING", (tid, ok_auth, reason)
            complete_task_dispatch(
                db_session,
                task_id=leased.task_id,
                outcome=TaskStatus.SUCCEEDED,
                external_msg_id=ext_receipt,
                worker_id="worker_consec",
                task_lease_generation=leased.lease_generation,
                account_lock_generation=lock_r.lock_generation,
            )
            release_account_lock(
                db_session, acc_h.id, "worker_consec", lock_r.lock_generation, fence_callback=lambda *_: True
            )

        # 2. Switch away and back (Sale A -> Sale B -> Sale A): pre-switch queued task MUST NOT bypass by same username!
        r3 = client.post(
            f"/api/desk/v1/threads/{conv_h.id}/send",
            headers=headers_a,
            json={"text": "Tin trước khi đổi chủ A->B->A", "client_request_id": "req_consec_3"},
        )
        assert r3.status_code == 200, r3.text
        t3_id = r3.json()["created_task_id"]
        db_session.refresh(conv_h)
        hv_before_switch = conv_h.handoff_version
        claim_conversation_for_principal(db_session, conv_h, p_b, expected_handoff_version=hv_before_switch)
        claim_conversation_for_principal(db_session, conv_h, p_a, expected_handoff_version=hv_before_switch + 1)
        assert conv_h.handoff_version == hv_before_switch + 2

        # A corrupted noncanonical binding must fail before leasing anything.
        # Restore the canonical binding to exercise the original stale-owner check.
        conn_h = db_session.get(ExternalConnection, "conn_p14_consec")
        wrong_acc = _seed_account(db_session, "acc_p14_consec_misbound", name="Wrong binding")
        conn_h.account_id = wrong_acc.id
        db_session.commit()
        blocked = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": "Bearer p14_manual_tok"},
            json={"uin": "990001234567"},
        )
        assert blocked.status_code == 200
        assert blocked.json() == {"ok": True, "leased": None, "reason": "RELAY_ACCOUNT_AMBIGUOUS"}
        assert db_session.get(Task, t3_id, populate_existing=True).status == TaskStatus.PENDING.value
        conn_h.account_id = acc_h.id
        db_session.commit()

        # Relay lease endpoint MUST NOT lease stale task t3 even though Sale A is owner again!
        relay_res = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers={"Authorization": "Bearer p14_manual_tok"},
            json={"uin": "990001234567"},
        )
        assert relay_res.status_code == 200, relay_res.text
        assert relay_res.json().get("leased") is None
        t3_after = db_session.get(Task, t3_id, populate_existing=True)
        assert t3_after is not None and t3_after.status == TaskStatus.CANCELLED_STALE.value
        assert t3_after.error_message is not None

        # 3. Steady timed-yield (yield_min > 0 with AI_AUTO and AI_DRAFT): 2 consecutive same-Sale sends both authorize!
        for idx, initial_state in enumerate((HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value), start=1):
            acc_y = _seed_account(db_session, f"acc_p14_yield_{idx}", name=f"Zalo Yield {idx}")
            db_session.add(
                ExternalConnection(
                    id=f"conn_p14_yield_{idx}",
                    connector_type="zalo_ctdozlite",
                    label=f"Zalo Yield {idx}",
                    external_id=f"uin_yield_{idx}",
                    account_id=acc_y.id,
                    enabled=True,
                    status="CONNECTED",
                )
            )
            set_account_yield_minutes(db_session, acc_y.id, 10, commit=True)
            conv_y, _ = _seed_conv_with_msg(
                db_session, acc_y.id, f"conv_p14_yield_{idx}", handoff_state=initial_state
            )
            conv_y.external_thread_id = f"zalo:conn_p14_yield_{idx}:223456789012345{idx}"
            db_session.commit()
            ry1 = client.post(
                f"/api/desk/v1/threads/{conv_y.id}/send",
                headers=headers_a,
                json={"text": "Chào anh ạ", "client_request_id": f"req_y_{idx}_1"},
            )
            assert ry1.status_code == 200, ry1.text
            ry2 = client.post(
                f"/api/desk/v1/threads/{conv_y.id}/send",
                headers=headers_a,
                json={"text": "Em gửi cấu hình chi tiết nhé", "client_request_id": f"req_y_{idx}_2"},
            )
            assert ry2.status_code == 200, ry2.text
            db_session.refresh(conv_y)
            assert conv_y.handoff_state == initial_state

            for ytid, yrcpt in (
                (ry1.json()["created_task_id"], f"yr_{idx}_1"),
                (ry2.json()["created_task_id"], f"yr_{idx}_2"),
            ):
                lock_y = acquire_account_lock(db_session, acc_y.id, "worker_yield")
                assert lock_y is not None
                leased_y = lease_next_task(db_session, acc_y.id, "worker_yield")
                assert leased_y is not None and leased_y.task_id == ytid
                ok_y, reason_y = authorize_dispatch(
                    db_session,
                    task_id=leased_y.task_id,
                    worker_id="worker_yield",
                    task_lease_generation=leased_y.lease_generation,
                    account_lock_generation=lock_y.lock_generation,
                )
                assert ok_y is True and reason_y == "AUTHORIZED_SENDING", (initial_state, ytid, ok_y, reason_y)
                complete_task_dispatch(
                    db_session,
                    task_id=leased_y.task_id,
                    outcome=TaskStatus.SUCCEEDED,
                    external_msg_id=yrcpt,
                    worker_id="worker_yield",
                    task_lease_generation=leased_y.lease_generation,
                    account_lock_generation=lock_y.lock_generation,
                )
                release_account_lock(
                    db_session, acc_y.id, "worker_yield", lock_y.lock_generation, fence_callback=lambda *_: True
                )

