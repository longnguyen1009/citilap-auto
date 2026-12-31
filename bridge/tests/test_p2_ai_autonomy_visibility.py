"""P2 offline tests: strictly read-only, account-scoped AI autonomy & decision visibility.

Verifies all 5 hardening invariants + baseline isolation:
1. Web Inbox ordinary polling revocation (`ai_visibility_allowed=false`), explicit
   `authorized_account_ids=[]` drop, 403 on `/api/inbox/live` or `/messages`, handoff/STOP_ALL
   refresh, and in-flight `sales-context` invalidation so late responses cannot resurrect the card.
2. Two Sales / two accounts strict isolation, explicit empty scope, `view`-only vs `view+ai` vs
   `view+admin`, global `account_id=None` exclusion, PII/body redaction, and `/ai-hub` +
   `/api/ai-director/*` denial for Sale.
3. Provider metadata: zero secret decryption, zero filesystem `mkdir`/writes, zero network calls;
   separates non-sensitive config mode from `provider_operational_verified=False` and never claims
   `AUTO_ELIGIBLE` from configured-only data.
4. Full dispatch gates: `warranty` profile blocks (`BLOCKED`), plus `CUSTOMER_OPT_OUT`,
   `HUMAN_TYPING`, `HUMAN_YIELDING`, `PEER_OWNER_ACTIVE`, `CONVERSATION_CLOSED`, `STOP_ALL`,
   `ACCOUNT_STOPPED`, `HUMAN_ACTIVE`, `WAITING_HUMAN`, `HUMAN_ONLY`, `GROUP_THREAD_UNSUPPORTED`,
   `UNSUPPORTED_OR_DISABLED_SOURCE`, and source identity kept distinct from `STOP_ALL`/writable.
5. Single conditional aggregation query for scoped `AIAgentDecision` counts, composite index
   present, and zero duplicate `Account`/`STOP_ALL` reads in `get_authorized_sales_context`.
6. Zero `Task`, `OutboundDispatch`, or `Message` side effects across all scenarios.
"""
from __future__ import annotations

import io
import json
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session
from test_p11_read_copy_browser import _chromium_executable

from app.api import app
from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
)
from app.autosale.ai_visibility import build_ai_autonomy_visibility
from app.autosale.identity_links import CustomerIdentityLink
from app.autosale.inbox_control import configure as configure_inbox_control
from app.autosale.inbox_control import effective_ai_policy
from app.autosale.inbox_pro import (
    clear_conversation_yield_window,
    get_conversation_yield_until,
    is_conversation_human_yielding,
    record_human_yield_window,
)
from app.autosale.sales_tools import get_authorized_sales_context
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.desk_collab import (
    DeskUserPolicy,
    build_principal_from_user,
    create_desk_user,
    reset_presence_for_test,
    set_conversation_presence,
    update_desk_user_policy,
)
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.engine import set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    AIAgentDecision,
    ChannelType,
    Conversation,
    ConversationContext,
    ConversationTagAssignment,
    ExternalConnection,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SyncState,
    SystemFlag,
    Task,
    utcnow,
)
from app.db import get_db, make_engine

STATIC = Path(__file__).parents[1] / "app/web/static"
ORIGIN = "https://inbox.test"


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _web_sale_headers(session_id: str) -> dict[str, str]:
    sale_cookie = issue_sale_session_cookie_value(session_id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)
    return {
        "Cookie": f"{SALE_SESSION_COOKIE_NAME}={sale_cookie}; {CSRF_COOKIE_NAME}={csrf_tok}",
        "Accept": "application/json",
    }


def _desk_hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def _seed_ai_visibility_fixture(db: Session) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    reset_presence_for_test()
    now = utcnow()
    acc_a = Account(
        id="acc_p2_ai_a",
        name="Zalo Shop A",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    acc_b = Account(
        id="acc_p2_ai_b",
        name="Zalo Shop B",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn_a = ExternalConnection(
        id="conn_p2_ai_a",
        connector_type="zalo_ctdozlite",
        label="Shop A",
        account_id=acc_a.id,
        external_id="220001",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
    )
    conn_b = ExternalConnection(
        id="conn_p2_ai_b",
        connector_type="zalo_ctdozlite",
        label="Shop B",
        account_id=acc_b.id,
        external_id="220002",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
    )
    conv_a = Conversation(
        id="conv_p2_ai_a",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="zalo:conn_p2_ai_a:220011",
        customer_name="Khach Synthetic A",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    conv_a2 = Conversation(
        id="conv_p2_ai_a2",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_a.id,
        external_thread_id="zalo:conn_p2_ai_a:220012",
        customer_name="Khach Synthetic A2",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    conv_b = Conversation(
        id="conv_p2_ai_b",
        channel_type=ChannelType.ZALO.value,
        account_id=acc_b.id,
        external_thread_id="zalo:conn_p2_ai_b:220022",
        customer_name="Khach Synthetic B",
        handoff_state=HandoffState.AI_DRAFT.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=now,
    )
    db.add_all([acc_a, acc_b, conn_a, conn_b, conv_a, conv_a2, conv_b])
    db.flush()

    db.add_all(
        [
            ConversationContext(
                conversation_id=conv_a.id,
                provider="ctdozlite",
                peer_kind="PERSON",
                thread_type="user",
                native_thread_id="220011",
                updated_at=now,
            ),
            ConversationContext(
                conversation_id=conv_a2.id,
                provider="ctdozlite",
                peer_kind="PERSON",
                thread_type="user",
                native_thread_id="220012",
                updated_at=now,
            ),
            ConversationContext(
                conversation_id=conv_b.id,
                provider="ctdozlite",
                peer_kind="PERSON",
                thread_type="user",
                native_thread_id="220022",
                updated_at=now,
            ),
        ]
    )

    sale_a, sess_a, tok_a = create_desk_user(
        db,
        username="sale_p2_ai_a",
        display_name="Sale AI A",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": True, "admin": False},
    )
    sale_b, sess_b, tok_b = create_desk_user(
        db,
        username="sale_p2_ai_b",
        display_name="Sale AI B",
        role="SALE",
        allowed_account_ids=[acc_b.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": True, "admin": False},
    )
    sale_view_only, sess_view, tok_view = create_desk_user(
        db,
        username="sale_p2_view_only",
        display_name="Sale View Only",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "ai": False, "admin": False},
    )
    sale_admin, sess_admin, tok_admin = create_desk_user(
        db,
        username="sale_p2_admin_grant",
        display_name="Sale Admin Grant",
        role="ADMIN",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "ai": False, "admin": True},
    )
    sale_empty, sess_empty, tok_empty = create_desk_user(
        db,
        username="sale_p2_empty_scope",
        display_name="Sale Empty Scope",
        role="SALE",
        allowed_account_ids=[],
        explicit_account_scope=True,
        permissions={"view": True, "ai": True, "admin": False},
    )
    assert sess_a and sess_b and sess_view and sess_admin and sess_empty
    assert tok_a and tok_b and tok_view and tok_admin and tok_empty
    db.commit()

    return {
        "acc_a": acc_a,
        "acc_b": acc_b,
        "conn_a": conn_a,
        "conn_b": conn_b,
        "conv_a": conv_a,
        "conv_a2": conv_a2,
        "conv_b": conv_b,
        "sale_a": sale_a,
        "sale_b": sale_b,
        "sale_view_only": sale_view_only,
        "sale_admin": sale_admin,
        "sale_empty": sale_empty,
        "sess_a": sess_a.id,
        "sess_b": sess_b.id,
        "sess_view": sess_view.id,
        "sess_admin": sess_admin.id,
        "sess_empty": sess_empty.id,
        "tok_a": tok_a,
        "tok_b": tok_b,
        "tok_view": tok_view,
        "tok_admin": tok_admin,
        "tok_empty": tok_empty,
    }


def test_two_sales_two_accounts_isolation_and_no_pii_leak(db_session: Session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "test-master-token-p2-ai")
    seed = _seed_ai_visibility_fixture(db_session)
    now = utcnow()

    db_session.add_all(
        [
            AIAgentDecision(
                id="dec_a_1",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a"].id,
                account_id=seed["acc_a"].id,
                reasoning="SECRET_BODY_ALPHA sdt khach 0901999888",
                payload_json=json.dumps({"phone": "0901999888", "body": "SECRET_BODY_ALPHA"}),
                execution_mode="ADVISORY",
                status="PROPOSED",
                result_json=json.dumps({"note": "SECRET_RESULT_ALPHA"}),
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_a_2",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a2"].id,
                account_id=seed["acc_a"].id,
                reasoning="SECRET_BODY_ALPHA_2",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_a_done",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a"].id,
                account_id=seed["acc_a"].id,
                reasoning="already approved",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="APPROVED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_a_rej",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a"].id,
                account_id=seed["acc_a"].id,
                reasoning="already rejected",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="REJECTED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_b_1",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_b"].id,
                account_id=seed["acc_b"].id,
                reasoning="SECRET_BODY_BETA 0988777666",
                payload_json=json.dumps({"secret": "SECRET_BODY_BETA"}),
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_b_2",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id="conv_other_b",
                account_id=seed["acc_b"].id,
                reasoning="SECRET_BODY_BETA_2",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_b_3",
                cycle_id="cyc_1",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id="conv_other_b2",
                account_id=seed["acc_b"].id,
                reasoning="SECRET_BODY_BETA_3",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_global_1",
                cycle_id="cyc_1",
                tool_name="optimize_group_roi",
                decision_type="PROPOSED_ACTION",
                target_entity_id=None,
                account_id=None,
                reasoning="SECRET_GLOBAL_PROPOSAL",
                payload_json=json.dumps({"secret": "SECRET_GLOBAL_PROPOSAL"}),
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
        ]
    )
    db_session.commit()

    client = _make_client(db_session)
    web_hdr_a = _web_sale_headers(seed["sess_a"])
    web_hdr_b = _web_sale_headers(seed["sess_b"])
    web_hdr_view = _web_sale_headers(seed["sess_view"])
    web_hdr_admin = _web_sale_headers(seed["sess_admin"])
    web_hdr_empty = _web_sale_headers(seed["sess_empty"])
    try:
        web_a = client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr_a)
        desk_a = client.get(
            f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
            headers=_desk_hdr(seed["tok_a"]),
        )
        assert web_a.status_code == 200
        assert desk_a.status_code == 200
        assert "no-store" in web_a.headers.get("cache-control", "").lower()
        assert "no-store" in desk_a.headers.get("cache-control", "").lower()

        for resp in (web_a, desk_a):
            raw_text = resp.text
            for secret in (
                "0901999888",
                "0988777666",
                "SECRET_BODY_ALPHA",
                "SECRET_RESULT_ALPHA",
                "SECRET_BODY_BETA",
                "SECRET_GLOBAL_PROPOSAL",
                "/api/ai-director",
                "/ai-hub",
            ):
                assert secret not in raw_text, f"Leaked sensitive or forbidden string: {secret}"
            ai = resp.json()["ai_autonomy"]
            assert ai["visible"] is True
            assert ai["read_only"] is True
            assert ai["approval_route_exposed"] is False
            assert ai["account_id"] == seed["acc_a"].id
            assert ai["conversation_id"] == seed["conv_a"].id
            assert ai["pending_decisions_count"] == 2
            assert ai["pending_conversation_decisions_count"] == 1
            assert ai["provider_operational_verified"] is False
            assert ai["unsupported_capabilities"] == {
                "group_admin": False,
                "add_friend": False,
                "call": False,
                "translate": False,
                "inbox_decision_approval": False,
            }

        assert client.get(f"/api/chat/{seed['conv_b'].id}/sales-context", headers=web_hdr_a).status_code == 403
        assert (
            client.get(
                f"/api/desk/v1/threads/{seed['conv_b'].id}/sales-context",
                headers=_desk_hdr(seed["tok_a"]),
            ).status_code
            == 403
        )

        web_b = client.get(f"/api/chat/{seed['conv_b'].id}/sales-context", headers=web_hdr_b)
        desk_b = client.get(
            f"/api/desk/v1/threads/{seed['conv_b'].id}/sales-context",
            headers=_desk_hdr(seed["tok_b"]),
        )
        assert web_b.status_code == 200
        assert desk_b.status_code == 200
        for resp in (web_b, desk_b):
            ai_b = resp.json()["ai_autonomy"]
            assert ai_b["visible"] is True
            assert ai_b["account_id"] == seed["acc_b"].id
            assert ai_b["pending_decisions_count"] == 3
            assert ai_b["pending_conversation_decisions_count"] == 1
        assert client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr_b).status_code == 403

        for resp in (
            client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr_view),
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_view"]),
            ),
        ):
            assert resp.status_code == 200
            ai_v = resp.json()["ai_autonomy"]
            assert ai_v == {
                "visible": False,
                "read_only": True,
                "approval_route_exposed": False,
                "conversation_id": seed["conv_a"].id,
                "account_id": seed["acc_a"].id,
            }

        for resp in (
            client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr_admin),
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_admin"]),
            ),
        ):
            assert resp.status_code == 200
            ai_m = resp.json()["ai_autonomy"]
            assert ai_m["visible"] is True
            assert ai_m["pending_decisions_count"] == 2

        assert client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr_empty).status_code == 403
        assert (
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_empty"]),
            ).status_code
            == 403
        )

        for web_h, tok in ((web_hdr_a, seed["tok_a"]), (web_hdr_admin, seed["tok_admin"])):
            assert client.get("/ai-hub", headers=web_h, follow_redirects=False).status_code in (302, 303, 401, 403)
            assert client.post("/api/ai-director/run", headers=web_h).status_code in (401, 403)
            assert client.post("/api/ai-director/decisions/dec_a_1/approve", headers=web_h).status_code in (401, 403)
            assert client.post("/api/ai-director/decisions/dec_a_1/reject", headers=web_h).status_code in (401, 403)
            assert client.post("/api/ai-director/decisions-bulk", headers=web_h).status_code in (401, 403)
            assert (
                client.post(
                    "/api/ai-director/decisions/dec_a_1/approve",
                    headers=_desk_hdr(tok),
                ).status_code
                in (401, 403)
            )

        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
        assert db_session.query(Message).count() == 0
        assert db_session.get(AIAgentDecision, "dec_a_1").status == "PROPOSED"
    finally:
        app.dependency_overrides.clear()


def test_live_revocation_of_ai_grant_and_account_scope(db_session: Session, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "test-master-token-p2-ai")
    seed = _seed_ai_visibility_fixture(db_session)
    db_session.add(
        AIAgentDecision(
            id="dec_rev_1",
            cycle_id="cyc_rev",
            tool_name="draft_proactive_outreach",
            decision_type="PROPOSED_ACTION",
            target_entity_id=seed["conv_a"].id,
            account_id=seed["acc_a"].id,
            reasoning="synthetic pending",
            payload_json="{}",
            execution_mode="ADVISORY",
            status="PROPOSED",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    web_hdr = _web_sale_headers(seed["sess_a"])
    try:
        assert (
            client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr).json()["ai_autonomy"]["visible"]
            is True
        )
        assert (
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_a"]),
            ).json()["ai_autonomy"]["visible"]
            is True
        )

        update_desk_user_policy(
            db_session,
            seed["sale_a"].id,
            permissions={"view": True, "send": True, "ai": False, "admin": False},
        )
        db_session.commit()

        for resp in (
            client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr),
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_a"]),
            ),
        ):
            assert resp.status_code == 200
            ai = resp.json()["ai_autonomy"]
            assert ai["visible"] is False
            assert "pending_decisions_count" not in ai
            assert "blocked_reasons" not in ai

        update_desk_user_policy(
            db_session,
            seed["sale_a"].id,
            permissions={"view": True, "send": True, "ai": True},
            allowed_account_ids=[],
            explicit_account_scope=True,
        )
        db_session.commit()

        assert client.get(f"/api/chat/{seed['conv_a'].id}/sales-context", headers=web_hdr).status_code == 403
        assert (
            client.get(
                f"/api/desk/v1/threads/{seed['conv_a'].id}/sales-context",
                headers=_desk_hdr(seed["tok_a"]),
            ).status_code
            == 403
        )
        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
    finally:
        app.dependency_overrides.clear()


def test_provider_metadata_no_secret_decrypt_no_mkdir_no_false_auto_eligible(
    db_session: Session, monkeypatch, tmp_path: Path
):
    """Defect 3: read hot path must never decrypt credentials, mkdir, or claim AUTO_ELIGIBLE."""
    seed = _seed_ai_visibility_fixture(db_session)
    policy_a = db_session.get(DeskUserPolicy, seed["sale_a"].id)
    principal = build_principal_from_user(seed["sale_a"], policy_a, auth_kind="desk_token")

    forbidden_dir = tmp_path / "must_not_create_connectors_state"
    monkeypatch.setattr(settings, "connectors_state_dir", str(forbidden_dir))
    monkeypatch.setattr(settings, "ai_autonomy_level", "FULL_AUTO")

    def _fail_decrypt(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("decrypt_secret must NOT be called on read-only AI visibility hot path")

    import app.ai.providers as providers_mod
    import app.connectors.secrets_store as secrets_mod

    monkeypatch.setattr(secrets_mod, "decrypt_secret", _fail_decrypt)
    monkeypatch.setattr(providers_mod, "decrypt_secret", _fail_decrypt)
    monkeypatch.setattr(
        providers_mod,
        "has_any_configured_cloud_provider",
        lambda: (_ for _ in ()).throw(AssertionError("has_any_configured_cloud_provider must NOT be called")),
    )

    # 1. heuristic_fallback -> OFFLINE_FALLBACK + PROVIDER_UNAVAILABLE + BLOCKED
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    vis = build_ai_autonomy_visibility(db_session, conv=seed["conv_a"], principal=principal)
    assert vis["provider_config_status"] == "OFFLINE_FALLBACK"
    assert vis["provider_operational_verified"] is False
    assert vis["provider_available"] is False
    assert vis["effective_status"] == "BLOCKED"
    assert "PROVIDER_UNAVAILABLE" in {r["code"] for r in vis["blocked_reasons"]}
    assert not forbidden_dir.exists()

    # 2. External modes (direct_9router / cloud_ai / dify_workflow) with placeholder or dummy key:
    # NEVER claim AUTO_ELIGIBLE or provider_operational_verified=True; NEVER mkdir or decrypt!
    for mode in ("direct_9router", "cloud_ai", "dify_workflow"):
        monkeypatch.setattr(settings, "ai_provider_mode", mode)
        monkeypatch.setattr(settings, "ninerouter_api_key", "internal_9router_key")
        vis_ext = build_ai_autonomy_visibility(db_session, conv=seed["conv_a"], principal=principal)
        assert vis_ext["provider_config_status"] == "CONFIGURED_UNVERIFIED"
        assert vis_ext["provider_operational_verified"] is False
        assert vis_ext["provider_available"] is False
        assert vis_ext["effective_status"] == "UNVERIFIED_READ_ONLY"
        assert "AUTO_ELIGIBLE" not in vis_ext["effective_status"]
        codes = {r["code"] for r in vis_ext["blocked_reasons"]}
        assert "PROVIDER_STATUS_UNVERIFIED" in codes
        assert "PROVIDER_UNAVAILABLE" not in codes
        assert not forbidden_dir.exists()

    # 3. Unknown/empty mode -> UNKNOWN + PROVIDER_UNAVAILABLE + BLOCKED
    monkeypatch.setattr(settings, "ai_provider_mode", "")
    vis_unk = build_ai_autonomy_visibility(db_session, conv=seed["conv_a"], principal=principal)
    assert vis_unk["provider_config_status"] == "UNKNOWN"
    assert vis_unk["provider_operational_verified"] is False
    assert vis_unk["effective_status"] == "BLOCKED"
    assert "PROVIDER_UNAVAILABLE" in {r["code"] for r in vis_unk["blocked_reasons"]}
    assert not forbidden_dir.exists()


def test_visibility_requires_explicit_scope_and_isolates_linked_accounts(db_session, monkeypatch):
    from dataclasses import replace

    seed = _seed_ai_visibility_fixture(db_session)
    policy = db_session.get(DeskUserPolicy, seed["sale_a"].id)
    principal = build_principal_from_user(seed["sale_a"], policy, auth_kind="desk_token")
    conv, peer = seed["conv_a"], seed["conv_b"]
    legacy = replace(principal, account_scope_restricted=False, allowed_account_ids=())
    hidden = build_ai_autonomy_visibility(db_session, conv=conv, principal=legacy)
    assert hidden["visible"] is False and "pending_decisions_count" not in hidden

    peer.handoff_state = HandoffState.HUMAN_ACTIVE.value
    db_session.add(CustomerIdentityLink(
        id="linked_outside_scope", source_conversation_id=conv.id,
        target_conversation_id=peer.id, canonical_pair_key=f"{conv.id}::{peer.id}",
        method="PHONE_MATCH", confidence=1.0, status="VERIFIED", created_at=utcnow(),
    ))
    db_session.commit()
    monkeypatch.setattr(settings, "ai_provider_mode", "unknown-sensitive-marker")
    result = build_ai_autonomy_visibility(db_session, conv=conv, principal=principal)
    assert result["provider_mode"] == "unknown" and "unknown-sensitive-marker" not in str(result)
    assert "PEER_OWNER_ACTIVE" not in {r["code"] for r in result["blocked_reasons"]}


def test_blocked_reasons_warranty_dispatch_gates_and_source_identity_vs_stop_all(
    db_session: Session, monkeypatch
):
    """Defect 4: warranty MUST block, all dispatch gates reflected, source identity distinct from STOP_ALL."""
    seed = _seed_ai_visibility_fixture(db_session)
    policy_a = db_session.get(DeskUserPolicy, seed["sale_a"].id)
    principal = build_principal_from_user(seed["sale_a"], policy_a, auth_kind="desk_token")
    acc_a = seed["acc_a"]
    conv_a = seed["conv_a"]
    conn_a = seed["conn_a"]

    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ai_autonomy_level", "FULL_AUTO")

    def _vis(conv: Conversation, *, channel_policy: dict[str, Any] | None = None) -> tuple[dict[str, Any], set[str]]:
        vis = build_ai_autonomy_visibility(
            db_session,
            conv=conv,
            principal=principal,
            channel_policy=channel_policy,
        )
        assert vis["visible"] is True
        assert vis["read_only"] is True
        assert vis["approval_route_exposed"] is False
        return vis, {r["code"] for r in vis["blocked_reasons"]}

    # Baseline clean healthy route -> UNVERIFIED_READ_ONLY (never AUTO_ELIGIBLE), source_identity_verified=True
    vis, codes = _vis(conv_a)
    assert vis["effective_status"] == "UNVERIFIED_READ_ONLY"
    assert vis["source_identity_verified"] is True
    assert vis["source_writable"] is True
    assert codes == {"PROVIDER_STATUS_UNVERIFIED"}

    # 1. Source identity distinct from STOP_ALL / writable:
    # 1a. Healthy connected route + STOP_ALL=True -> identity STILL verified, writable=False, STOP_ALL only
    set_stop_all(db_session, True)
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert vis["stop_all"] is True
    assert vis["source_identity_verified"] is True
    assert vis["source_writable"] is False
    assert "STOP_ALL" in codes
    assert "UNSUPPORTED_OR_DISABLED_SOURCE" not in codes
    assert vis["effective_status"] == "BLOCKED"

    # 1b. Disconnected route + STOP_ALL=True -> BOTH STOP_ALL AND UNSUPPORTED_OR_DISABLED_SOURCE reported!
    conn_a.status = "DISCONNECTED"
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert vis["source_identity_verified"] is False
    assert vis["source_writable"] is False
    assert "STOP_ALL" in codes
    assert "UNSUPPORTED_OR_DISABLED_SOURCE" in codes
    conn_a.status = "CONNECTED"
    set_stop_all(db_session, False)
    db_session.commit()

    # 2. Warranty profile (no draft / no auto) MUST BLOCK (effective_status == "BLOCKED")
    configure_inbox_control(
        db_session,
        acc_a.id,
        "review",
        effective_ai_policy(db_session, acc_a.id).version,
        profile="warranty",
    )
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert "INBOX_POLICY_WARRANTY_BLOCKED" in codes
    assert vis["effective_status"] == "BLOCKED"

    # 2b. tech_support / review profile (draft allowed, no auto) -> DRAFT_OR_ADVISORY
    configure_inbox_control(
        db_session,
        acc_a.id,
        "review",
        effective_ai_policy(db_session, acc_a.id).version,
        profile="tech_support",
    )
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert "INBOX_POLICY_RESTRICTED" in codes
    assert vis["effective_status"] == "DRAFT_OR_ADVISORY"
    configure_inbox_control(
        db_session,
        acc_a.id,
        "inherit",
        effective_ai_policy(db_session, acc_a.id).version,
        profile="inherit",
    )
    db_session.commit()

    # 3. CUSTOMER_OPT_OUT
    opt_tag = ConversationTagAssignment(
        id="tag_p2_opt_out_1",
        conversation_id=conv_a.id,
        tag_key="opt-out",
        tag_label="Opt out",
        tag_color="#ef4444",
    )
    db_session.add(opt_tag)
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert "CUSTOMER_OPT_OUT" in codes
    assert vis["effective_status"] == "BLOCKED"
    db_session.delete(opt_tag)
    db_session.commit()

    # 4. HUMAN_TYPING
    set_conversation_presence(
        conv_a.id,
        user_id=principal.user_id,
        display_name=principal.display_name,
        state="typing",
        client_id="tab_typing_test",
    )
    vis, codes = _vis(conv_a)
    assert "HUMAN_TYPING" in codes
    assert vis["effective_status"] == "BLOCKED"
    reset_presence_for_test()

    # 5. HUMAN_YIELDING
    record_human_yield_window(db_session, conv_a.id, minutes=15, commit=True)
    vis, codes = _vis(conv_a)
    assert "HUMAN_YIELDING" in codes
    assert vis["effective_status"] == "BLOCKED"
    clear_conversation_yield_window(db_session, conv_a.id, commit=True)

    # 6. PEER_OWNER_ACTIVE (verified linked peer in HUMAN_ACTIVE)
    seed["conv_a2"].handoff_state = HandoffState.HUMAN_ACTIVE.value
    link = CustomerIdentityLink(
        id="lnk_p2_ai_1",
        source_conversation_id=conv_a.id,
        target_conversation_id=seed["conv_a2"].id,
        canonical_pair_key=f"{conv_a.id}::{seed['conv_a2'].id}",
        method="PHONE_MATCH",
        confidence=1.0,
        status="VERIFIED",
        created_at=utcnow(),
    )
    db_session.add(link)
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert "PEER_OWNER_ACTIVE" in codes
    assert vis["effective_status"] == "BLOCKED"
    db_session.delete(link)
    seed["conv_a2"].handoff_state = HandoffState.AI_DRAFT.value
    db_session.commit()

    # 7. CONVERSATION_CLOSED (WON / LOST)
    conv_a.lead_outcome = "WON"
    db_session.commit()
    vis, codes = _vis(conv_a)
    assert "CONVERSATION_CLOSED" in codes
    assert vis["effective_status"] == "BLOCKED"
    conv_a.lead_outcome = "QUALIFIED"
    db_session.commit()

    # 8. HUMAN_ACTIVE, WAITING_HUMAN, HUMAN_ONLY, ACCOUNT_STOPPED, GROUP, TIKTOK, ADVISORY
    conv_a.handoff_state = HandoffState.HUMAN_ACTIVE.value
    db_session.commit()
    assert "HUMAN_ACTIVE" in _vis(conv_a)[1]
    conv_a.handoff_state = HandoffState.WAITING_HUMAN.value
    db_session.commit()
    assert "WAITING_HUMAN" in _vis(conv_a)[1]
    conv_a.handoff_state = HandoffState.AI_AUTO.value
    acc_a.messenger_mode = MessengerMode.HUMAN_ONLY.value
    db_session.commit()
    assert "HUMAN_ONLY" in _vis(conv_a)[1]
    acc_a.messenger_mode = MessengerMode.AI_AUTO.value
    acc_a.stop_flag = True
    db_session.commit()
    assert "ACCOUNT_STOPPED" in _vis(conv_a)[1]
    acc_a.stop_flag = False
    ctx_a = db_session.get(ConversationContext, conv_a.id)
    assert ctx_a is not None
    ctx_a.peer_kind = "GROUP"
    db_session.commit()
    assert "GROUP_THREAD_UNSUPPORTED" in _vis(conv_a)[1]
    ctx_a.peer_kind = "PERSON"
    monkeypatch.setattr(settings, "ai_autonomy_level", "ADVISORY")
    db_session.commit()
    assert "ADVISORY_MODE_ONLY" in _vis(conv_a)[1]

    conv_tiktok = Conversation(
        id="conv_p2_tiktok",
        channel_type=ChannelType.TIKTOK.value,
        account_id=acc_a.id,
        external_thread_id="tiktok:tt1:999",
        customer_name="Khach TikTok",
        handoff_state=HandoffState.AI_AUTO.value,
        handoff_version=1,
        context_version=1,
        sync_state=SyncState.READY.value,
        created_at=utcnow(),
    )
    db_session.add(conv_tiktok)
    db_session.commit()
    vis_tt, codes_tt = _vis(
        conv_tiktok,
        channel_policy={
            "can_send_outbound": False,
            "policy_label": "TikTok: chỉ nhận (chưa mở quyền gửi)",
        },
    )
    assert vis_tt["source_writable"] is False
    assert "UNSUPPORTED_OR_DISABLED_SOURCE" in codes_tt

    assert db_session.query(Task).count() == 0
    assert db_session.query(OutboundDispatch).count() == 0
    assert db_session.query(Message).count() == 0


def test_single_conditional_aggregation_query_and_no_duplicate_reads(db_session: Session, tmp_path: Path):
    """Defect 5: one conditional aggregation query, composite index present, no duplicate Account/STOP_ALL."""
    seed = _seed_ai_visibility_fixture(db_session)
    now = utcnow()
    db_session.add_all(
        [
            AIAgentDecision(
                id="dec_q_1",
                cycle_id="cyc_q",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a"].id,
                account_id=seed["acc_a"].id,
                reasoning="r1",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
            AIAgentDecision(
                id="dec_q_2",
                cycle_id="cyc_q",
                tool_name="draft_proactive_outreach",
                decision_type="PROPOSED_ACTION",
                target_entity_id=seed["conv_a2"].id,
                account_id=seed["acc_a"].id,
                reasoning="r2",
                payload_json="{}",
                execution_mode="ADVISORY",
                status="PROPOSED",
                created_at=now,
            ),
        ]
    )
    db_session.commit()

    # Verify composite index exists in SQLite schema
    idx_names = {
        row[1]
        for row in db_session.execute(text("PRAGMA index_list('ai_agent_decisions')")).fetchall()
    }
    assert "ix_ai_agent_decisions_status_account_target" in idx_names

    csv_path = tmp_path / "catalog.csv"
    csv_path.write_text(
        "sku,model_name,specs_summary,price_vnd,status,battery_test,warranty_note,image_urls\n"
        "CL-T14,ThinkPad T14,i5/16/512,12000000,CON_HANG,Pin 90%,BH 6T,\n",
        encoding="utf-8",
    )
    catalog = CatalogAdapter(csv_path=str(csv_path))
    policy_a = db_session.get(DeskUserPolicy, seed["sale_a"].id)
    principal = build_principal_from_user(seed["sale_a"], policy_a, auth_kind="desk_token")

    executed_sql: list[str] = []

    def _capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(str(statement))

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        ctx = get_authorized_sales_context(
            db_session,
            conv=seed["conv_a"],
            principal=principal,
            catalog_adapter=catalog,
        )
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert ctx["ai_autonomy"]["pending_decisions_count"] == 2
    assert ctx["ai_autonomy"]["pending_conversation_decisions_count"] == 1

    ai_dec_queries = [s for s in executed_sql if "ai_agent_decisions" in s.lower()]
    account_queries = [s for s in executed_sql if "from accounts" in s.lower()]
    stop_flag_queries = [
        s for s in executed_sql if "from system_flags" in s.lower() and "key = ?" in s.lower()
    ]
    assert len(ai_dec_queries) == 1, f"Expected 1 conditional aggregation query, got {len(ai_dec_queries)}"
    assert len(account_queries) == 1, f"Expected 1 Account query, got {len(account_queries)}"
    # system_flags key=? is queried once for stop_all, once for inbox_control account flag, once for yield_until
    assert len(stop_flag_queries) <= 3, f"Unexpected duplicate system_flags reads: {len(stop_flag_queries)}"


def test_web_browser_ordinary_polling_revocation_empty_scope_and_late_response_guard(
    db_session: Session, monkeypatch
):
    """Defect 1: ordinary polling (no manual click) clears card on revocation/403/empty-scope,
    blocks late in-flight sales-context from resurrecting it, and refreshes on handoff/STOP_ALL."""
    monkeypatch.setattr(settings, "admin_api_token", "test-master-token-p2-ai")
    seed = _seed_ai_visibility_fixture(db_session)
    set_stop_all(db_session, False)
    db_session.add(
        AIAgentDecision(
            id="dec_ui_1",
            cycle_id="cyc_ui",
            tool_name="draft_proactive_outreach",
            decision_type="PROPOSED_ACTION",
            target_entity_id=seed["conv_a"].id,
            account_id=seed["acc_a"].id,
            reasoning="UI_SECRET_BODY 0901555666",
            payload_json=json.dumps({"phone": "0901555666"}),
            execution_mode="ADVISORY",
            status="PROPOSED",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        sale_cookie = issue_sale_session_cookie_value(seed["sess_a"], settings.admin_api_token)
        csrf_tok = issue_csrf_token(settings.admin_api_token)
        requests_log: list[tuple[str, str]] = []
        state = {
            "force_live_403": False,
            "hold_next_sales_ctx": False,
            "sales_ctx_held_event": threading.Event(),
            "sales_ctx_release_event": threading.Event(),
            "live_polls": 0,
        }

        def _cookie_headers(accept: str = "application/json") -> dict[str, str]:
            return {
                "Cookie": f"{SALE_SESSION_COOKIE_NAME}={sale_cookie}; {CSRF_COOKIE_NAME}={csrf_tok}",
                "Accept": accept,
            }

        def handle_route(route):
            req = route.request
            if not req.url.startswith(ORIGIN + "/"):
                return route.abort()
            u = urlsplit(req.url)
            path_q = f"{u.path}?{u.query}" if u.query else u.path
            requests_log.append((req.method, u.path))

            if u.path in ("/static/app.js", "/static/app.css"):
                return route.fulfill(path=STATIC / Path(u.path).name)
            if u.path == "/inbox":
                res = client.get(path_q, headers=_cookie_headers("text/html"))
                return route.fulfill(status=res.status_code, body=res.content, content_type="text/html")
            if u.path == "/api/inbox/live":
                state["live_polls"] += 1
                if state["force_live_403"]:
                    return route.fulfill(
                        status=403,
                        headers={"Cache-Control": "no-store, private"},
                        json={"detail": "Forbidden"},
                    )
                res = client.get(path_q, headers=_cookie_headers())
                return route.fulfill(
                    status=res.status_code,
                    headers={"Cache-Control": res.headers.get("cache-control", "no-store, private")},
                    body=res.content,
                    content_type="application/json",
                )
            if u.path.startswith("/api/chat/") and req.method == "GET":
                res = client.get(path_q, headers=_cookie_headers())
                if u.path.endswith("/sales-context") and state["hold_next_sales_ctx"]:
                    state["hold_next_sales_ctx"] = False
                    state["sales_ctx_held_event"].set()
                    state["sales_ctx_release_event"].wait(timeout=5.0)
                return route.fulfill(
                    status=res.status_code,
                    headers={"Cache-Control": res.headers.get("cache-control", "no-store, private")},
                    body=res.content,
                    content_type="application/json",
                )
            return route.abort()

        # Accelerate ordinary inbox polling timers (only in this isolated synthetic test)
        # so real periodic `/api/inbox/live` polling runs rapidly without manual UI clicks.
        fast_poll_init = """
        const __origSetInterval = window.setInterval.bind(window);
        window.setInterval = (fn, ms, ...args) => {
            const clamped = (typeof ms === 'number' && ms >= 1000) ? 140 : ms;
            return __origSetInterval(fn, clamped, ...args);
        };
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=_chromium_executable())
            context = browser.new_context()
            context.add_cookies(
                [
                    {"name": SALE_SESSION_COOKIE_NAME, "value": sale_cookie, "url": ORIGIN},
                    {"name": CSRF_COOKIE_NAME, "value": csrf_tok, "url": ORIGIN},
                ]
            )
            page = context.new_page()
            page.add_init_script(fast_poll_init)
            page.route("**/*", handle_route)
            page.goto(f"{ORIGIN}/inbox?focus={seed['conv_a'].id}", wait_until="domcontentloaded")

            page.locator("#pk-tab-advice").click()
            card = page.locator("#pk-ai-autonomy-card")
            expect(card).to_be_visible(timeout=5000)
            card_text = card.inner_text()
            assert "Trạng thái tự chủ AI (chỉ xem)" in card_text
            assert "Đề xuất chờ duyệt (tài khoản này): 1" in card_text
            assert "UI_SECRET_BODY" not in card_text
            assert "0901555666" not in card_text
            assert card.locator("button, a, form, input, select").count() == 0
            assert "/ai-hub" not in card.inner_html()
            assert "/api/ai-director" not in card.inner_html()

            # A. Ordinary polling refresh when handoff changes to HUMAN_ACTIVE (NO click!)
            seed["conv_a"].handoff_state = HandoffState.HUMAN_ACTIVE.value
            seed["conv_a"].handoff_version = 2
            db_session.commit()
            expect(card).to_contain_text("HUMAN_ACTIVE", timeout=5000)

            # B. Ordinary polling refresh when STOP_ALL turns ON (NO click!)
            set_stop_all(db_session, True)
            db_session.commit()
            expect(card).to_contain_text("STOP_ALL", timeout=5000)

            # C. Ordinary polling clears card immediately when `ai` grant is revoked (NO click!)
            update_desk_user_policy(
                db_session,
                seed["sale_a"].id,
                permissions={"view": True, "send": True, "ai": False, "admin": False},
            )
            db_session.commit()
            expect(card).to_be_hidden(timeout=5000)
            assert card.inner_text().strip() == ""

            # D. Re-grant `ai` -> ordinary polling restores card, then hold an in-flight
            # `/sales-context` response while ordinary polling sees explicit empty
            # `authorized_account_ids=[]` -> late 200 sales-context MUST NOT resurrect card!
            update_desk_user_policy(
                db_session,
                seed["sale_a"].id,
                permissions={"view": True, "send": True, "ai": True, "admin": False},
            )
            db_session.commit()
            expect(card).to_be_visible(timeout=5000)

            # Trigger an in-flight sales-context refresh via STOP_ALL toggle and hold its response
            state["sales_ctx_held_event"].clear()
            state["sales_ctx_release_event"].clear()
            state["hold_next_sales_ctx"] = True
            set_stop_all(db_session, False)
            db_session.commit()
            # Wait briefly for ordinary polling to start the held sales-context fetch
            page.wait_for_timeout(400)

            # Now narrow account scope to explicit empty list -> ordinary polling gets authorized_account_ids=[]
            update_desk_user_policy(
                db_session,
                seed["sale_a"].id,
                allowed_account_ids=[],
                explicit_account_scope=True,
            )
            db_session.commit()
            expect(card).to_be_hidden(timeout=5000)
            # Release the late pre-revocation 200 sales-context response -> card MUST remain hidden!
            state["sales_ctx_release_event"].set()
            page.wait_for_timeout(400)
            expect(card).to_be_hidden(timeout=3000)
            assert card.inner_text().strip() == ""

            # E. Restore scope -> card returns -> `/api/inbox/live` 403 immediately clears card!
            update_desk_user_policy(
                db_session,
                seed["sale_a"].id,
                allowed_account_ids=[seed["acc_a"].id],
                explicit_account_scope=True,
            )
            db_session.commit()
            expect(card).to_be_visible(timeout=5000)

            state["force_live_403"] = True
            expect(card).to_be_hidden(timeout=5000)
            assert card.inner_text().strip() == ""

            assert state["live_polls"] >= 3
            assert not any(
                method != "GET" and not path.endswith("/heartbeat")
                for method, path in requests_log
            )
            assert not any("/ai-director" in path or "/ai-hub" in path for _, path in requests_log)
            browser.close()

        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
        assert db_session.query(Message).count() == 0
    finally:
        app.dependency_overrides.clear()


def test_readonly_ai_visibility_zero_writes_even_with_expired_self_and_peer_yield(
    db_session: Session, monkeypatch
):
    """Blocker 1: GET/build_ai_autonomy_visibility must execute ZERO INSERT/UPDATE/DELETE
    even when both self conversation and verified peer have expired yield_until rows."""
    monkeypatch.setattr(settings, "admin_api_token", "test-master-token-p2-ai")
    seed = _seed_ai_visibility_fixture(db_session)
    conv_a = seed["conv_a"]
    conv_a2 = seed["conv_a2"]

    # Link conv_a <-> conv_a2 as VERIFIED on the same account
    db_session.add(
        CustomerIdentityLink(
            id="lnk_p2_exp_yield",
            source_conversation_id=conv_a.id,
            target_conversation_id=conv_a2.id,
            canonical_pair_key=f"{conv_a.id}::{conv_a2.id}",
            method="PHONE_MATCH",
            confidence=1.0,
            status="VERIFIED",
            created_at=utcnow(),
        )
    )
    # Seed expired yield_until rows for BOTH self (conv_a) and verified peer (conv_a2)
    past_start = utcnow() - timedelta(minutes=30)
    record_human_yield_window(db_session, conv_a.id, minutes=5, now_utc=past_start, commit=False)
    record_human_yield_window(db_session, conv_a2.id, minutes=5, now_utc=past_start, commit=False)
    db_session.commit()

    assert get_conversation_yield_until(db_session, conv_a.id) is not None
    assert get_conversation_yield_until(db_session, conv_a2.id) is not None

    policy_a = db_session.get(DeskUserPolicy, seed["sale_a"].id)
    principal = build_principal_from_user(seed["sale_a"], policy_a, auth_kind="desk_token")

    write_sql: list[str] = []

    def _capture_writes(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql = str(statement).strip()
        verb = sql.split(None, 1)[0].upper() if sql else ""
        if verb in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP"}:
            write_sql.append(sql)

    engine = db_session.get_bind()
    client = _make_client(db_session)
    web_hdr = _web_sale_headers(seed["sess_a"])
    event.listen(engine, "before_cursor_execute", _capture_writes)
    try:
        vis = build_ai_autonomy_visibility(db_session, conv=conv_a, principal=principal)
        assert vis["visible"] is True
        codes = {r["code"] for r in vis["blocked_reasons"]}
        assert "HUMAN_YIELDING" not in codes
        assert "PEER_OWNER_ACTIVE" not in codes

        web_res = client.get(f"/api/chat/{conv_a.id}/sales-context", headers=web_hdr)
        desk_res = client.get(
            f"/api/desk/v1/threads/{conv_a.id}/sales-context",
            headers=_desk_hdr(seed["tok_a"]),
        )
        assert web_res.status_code == 200
        assert desk_res.status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", _capture_writes)
        app.dependency_overrides.clear()

    assert write_sql == [], f"Read-only visibility path executed DB writes: {write_sql}"
    # Both expired rows remain untouched after GETs
    assert get_conversation_yield_until(db_session, conv_a.id) is not None
    assert get_conversation_yield_until(db_session, conv_a2.id) is not None

    # Existing dispatch default (`cleanup_expired=True`) still cleans up expired yield rows
    assert is_conversation_human_yielding(db_session, conv_a.id) is False
    db_session.commit()
    assert get_conversation_yield_until(db_session, conv_a.id) is None
    assert db_session.query(SystemFlag).filter(SystemFlag.key.like("%yield_until%")).count() == 1


def test_web_browser_account_display_name_race_and_secondary_403_invalidation(
    db_session: Session, monkeypatch
):
    """Blocker 2: Web live poll uses data-conv-account-id (NOT display name) when live poll
    arrives before delayed sales-context/messages; secondary 403 denials (search, crm-extras)
    fail closed immediately and block late in-flight sales-context responses."""
    monkeypatch.setattr(settings, "admin_api_token", "test-master-token-p2-ai")
    seed = _seed_ai_visibility_fixture(db_session)
    # Explicitly ensure account display name differs completely from account_id
    seed["acc_a"].name = "Showroom Zalo Display Name"
    db_session.add(
        AIAgentDecision(
            id="dec_race_1",
            cycle_id="cyc_race",
            tool_name="draft_proactive_outreach",
            decision_type="PROPOSED_ACTION",
            target_entity_id=seed["conv_a"].id,
            account_id=seed["acc_a"].id,
            reasoning="SECRET_RACE_BODY 0901888777",
            payload_json="{}",
            execution_mode="ADVISORY",
            status="PROPOSED",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        sale_cookie = issue_sale_session_cookie_value(seed["sess_a"], settings.admin_api_token)
        csrf_tok = issue_csrf_token(settings.admin_api_token)
        state: dict[str, Any] = {
            "hold_initial_sales_and_messages": True,
            "held_initial_routes": [],
            "live_completed_before_sales": False,
            "sales_fulfilled": 0,
            "force_search_403": False,
            "force_crm_extras_403": False,
            "hold_next_sales_ctx": False,
            "held_late_sales": [],
        }

        def _cookie_headers(accept: str = "application/json") -> dict[str, str]:
            return {
                "Cookie": f"{SALE_SESSION_COOKIE_NAME}={sale_cookie}; {CSRF_COOKIE_NAME}={csrf_tok}",
                "Accept": accept,
            }

        def handle_route(route):
            req = route.request
            if not req.url.startswith(ORIGIN + "/"):
                return route.abort()
            u = urlsplit(req.url)
            path_q = f"{u.path}?{u.query}" if u.query else u.path

            if u.path in ("/static/app.js", "/static/app.css"):
                return route.fulfill(path=STATIC / Path(u.path).name)
            if u.path == "/inbox":
                res = client.get(path_q, headers=_cookie_headers("text/html"))
                return route.fulfill(status=res.status_code, body=res.content, content_type="text/html")
            if u.path == "/api/inbox/live":
                res = client.get(path_q, headers=_cookie_headers())
                if state["sales_fulfilled"] == 0:
                    state["live_completed_before_sales"] = True
                return route.fulfill(
                    status=res.status_code,
                    headers={"Cache-Control": "no-store, private"},
                    body=res.content,
                    content_type="application/json",
                )
            if u.path.endswith("/messages/search") and state["force_search_403"]:
                return route.fulfill(
                    status=403,
                    headers={"Cache-Control": "no-store, private"},
                    json={"detail": "Forbidden"},
                )
            if u.path.endswith("/crm-extras") and state["force_crm_extras_403"]:
                return route.fulfill(
                    status=403,
                    headers={"Cache-Control": "no-store, private"},
                    json={"detail": "Forbidden"},
                )
            if u.path.startswith("/api/chat/") and req.method == "GET":
                res = client.get(path_q, headers=_cookie_headers())
                if state["hold_initial_sales_and_messages"] and (
                    u.path.endswith("/sales-context") or u.path.endswith("/messages")
                ):
                    state["held_initial_routes"].append((route, u.path, res))
                    return None
                if u.path.endswith("/sales-context") and state["hold_next_sales_ctx"]:
                    state["hold_next_sales_ctx"] = False
                    state["held_late_sales"].append((route, res))
                    return None
                if u.path.endswith("/sales-context"):
                    state["sales_fulfilled"] += 1
                return route.fulfill(
                    status=res.status_code,
                    headers={"Cache-Control": "no-store, private"},
                    body=res.content,
                    content_type="application/json",
                )
            return route.abort()

        fast_poll_init = """
        const __origSetInterval = window.setInterval.bind(window);
        window.setInterval = (fn, ms, ...args) => {
            const clamped = (typeof ms === 'number' && ms >= 1000) ? 100 : ms;
            return __origSetInterval(fn, clamped, ...args);
        };
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=_chromium_executable())
            context = browser.new_context()
            context.add_cookies(
                [
                    {"name": SALE_SESSION_COOKIE_NAME, "value": sale_cookie, "url": ORIGIN},
                    {"name": CSRF_COOKIE_NAME, "value": csrf_tok, "url": ORIGIN},
                ]
            )
            page = context.new_page()
            page.add_init_script(fast_poll_init)
            page.route("**/*", handle_route)
            page.goto(f"{ORIGIN}/inbox?focus={seed['conv_a'].id}", wait_until="domcontentloaded")

            # Wait until /api/inbox/live has completed BEFORE delayed sales-context & messages resolve
            deadline_checks = 0
            while (
                not state["live_completed_before_sales"]
                or not any(path.endswith("/sales-context") for _, path, _ in state["held_initial_routes"])
            ) and deadline_checks < 40:
                page.wait_for_timeout(100)
                deadline_checks += 1
            assert state["live_completed_before_sales"] is True
            assert any(path.endswith("/sales-context") for _, path, _ in state["held_initial_routes"])

            # Release delayed sales-context and messages AFTER early /api/inbox/live already ran!
            state["hold_initial_sales_and_messages"] = False
            for r_obj, r_path, r_res in list(state["held_initial_routes"]):
                if r_path.endswith("/sales-context"):
                    state["sales_fulfilled"] += 1
                r_obj.fulfill(
                    status=r_res.status_code,
                    headers={"Cache-Control": "no-store, private"},
                    body=r_res.content,
                    content_type="application/json",
                )
            state["held_initial_routes"].clear()

            page.locator("#pk-tab-advice").click()
            card = page.locator("#pk-ai-autonomy-card")
            expect(card).to_be_visible(timeout=5000)
            assert "acc_p2_ai_a" in card.inner_text()
            assert "SECRET_RACE_BODY" not in card.inner_text()

            # Verify row carries true data-conv-account-id distinct from display name
            row_acc_id = page.locator(f".pk-conv-item[data-pk-conv-item='{seed['conv_a'].id}']").get_attribute(
                "data-conv-account-id"
            )
            row_acc_name = page.locator(f".pk-conv-item[data-pk-conv-item='{seed['conv_a'].id}']").get_attribute(
                "data-conv-account"
            )
            assert row_acc_id == seed["acc_a"].id
            assert row_acc_name == "Showroom Zalo Display Name"

            # Secondary denial 1: crm-extras 403 immediately clears card & blocks held late sales-context
            state["held_late_sales"].clear()
            state["hold_next_sales_ctx"] = True
            state["force_crm_extras_403"] = True
            page.locator(f"button[data-select-conv='{seed['conv_a2'].id}']").click()
            expect(card).to_be_hidden(timeout=5000)
            assert len(state["held_late_sales"]) == 1
            for r_obj, r_res in list(state["held_late_sales"]):
                r_obj.fulfill(
                    status=r_res.status_code,
                    headers={"Cache-Control": "no-store, private"},
                    body=r_res.content,
                    content_type="application/json",
                )
            state["held_late_sales"].clear()
            page.wait_for_timeout(250)
            expect(card).to_be_hidden(timeout=3000)
            assert card.inner_text().strip() == ""

            # Restore crm-extras, switch back to conv_a -> card renders cleanly
            state["force_crm_extras_403"] = False
            page.locator(f"button[data-select-conv='{seed['conv_a'].id}']").click()
            expect(card).to_be_visible(timeout=5000)

            # Secondary denial 2: search 403 (handleSearchAccessDenied) immediately clears card & blocks late sales-context
            state["held_late_sales"].clear()
            state["hold_next_sales_ctx"] = True
            set_stop_all(db_session, True)
            db_session.commit()
            wait_tries = 0
            while not state["held_late_sales"] and wait_tries < 30:
                page.wait_for_timeout(100)
                wait_tries += 1
            assert len(state["held_late_sales"]) == 1

            state["force_search_403"] = True
            page.locator("#pk-find-toggle").click()
            page.locator("#pk-find-query").fill("thinkpad")
            page.locator("#pk-find-query").press("Enter")
            expect(card).to_be_hidden(timeout=5000)
            for r_obj, r_res in list(state["held_late_sales"]):
                r_obj.fulfill(
                    status=r_res.status_code,
                    headers={"Cache-Control": "no-store, private"},
                    body=r_res.content,
                    content_type="application/json",
                )
            state["held_late_sales"].clear()
            page.wait_for_timeout(250)
            expect(card).to_be_hidden(timeout=3000)
            assert card.inner_text().strip() == ""

            page.unroute_all(behavior="ignoreErrors")
            browser.close()
    finally:
        app.dependency_overrides.clear()


def test_alembic_0022_ai_agent_decisions_index_upgrade_downgrade_preserves_rows(
    tmp_path: Path, monkeypatch
):
    """Item 3: offline SQLite Alembic 0021 -> 0022 -> 0021 -> 0022 preserves rows + PG SQL compile."""
    bridge_dir = Path(__file__).resolve().parents[1]
    alembic_ini = bridge_dir / "alembic.ini"
    migrations_dir = bridge_dir / "migrations"

    sentinel_db = tmp_path / "must_not_be_touched.sqlite"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{sentinel_db}")

    db_file = tmp_path / "alembic_0022_test.sqlite"
    db_url = f"sqlite:///{db_file}"

    def _cfg(url: str, buf: io.StringIO | None = None) -> Config:
        c = Config(str(alembic_ini), output_buffer=buf)
        c.set_main_option("script_location", str(migrations_dir))
        c.set_main_option("sqlalchemy.url", url)
        return c

    command.upgrade(_cfg(db_url), "0021_inbox_v2_requests")
    assert not sentinel_db.exists()

    eng = make_engine(db_url)
    try:
        idx_before = {i["name"] for i in inspect(eng).get_indexes("ai_agent_decisions")}
        assert "ix_ai_agent_decisions_status_account_target" not in idx_before

        now_iso = utcnow().isoformat()
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO ai_agent_decisions "
                    "(id, cycle_id, tool_name, decision_type, target_entity_id, account_id, "
                    "reasoning, payload_json, execution_mode, status, created_at) "
                    "VALUES (:id, :cyc, :tool, :dtype, :target, :acc, :reason, :payload, :mode, :status, :ts)"
                ),
                [
                    {
                        "id": "dec_mig_1",
                        "cyc": "cyc_1",
                        "tool": "draft_proactive_outreach",
                        "dtype": "PROPOSED_ACTION",
                        "target": "conv_1",
                        "acc": "acc_1",
                        "reason": "keep row 1",
                        "payload": "{}",
                        "mode": "ADVISORY",
                        "status": "PROPOSED",
                        "ts": now_iso,
                    },
                    {
                        "id": "dec_mig_2",
                        "cyc": "cyc_1",
                        "tool": "optimize_group_roi",
                        "dtype": "PROPOSED_ACTION",
                        "target": None,
                        "acc": None,
                        "reason": "keep row 2",
                        "payload": "{}",
                        "mode": "ADVISORY",
                        "status": "PROPOSED",
                        "ts": now_iso,
                    },
                ],
            )

        # Upgrade 0021 -> 0022 (head)
        command.upgrade(_cfg(db_url), "head")
        idx_after = {i["name"]: i["column_names"] for i in inspect(eng).get_indexes("ai_agent_decisions")}
        assert idx_after["ix_ai_agent_decisions_status_account_target"] == [
            "status",
            "account_id",
            "target_entity_id",
        ]
        with eng.connect() as conn:
            ids = {r[0] for r in conn.execute(text("SELECT id FROM ai_agent_decisions")).fetchall()}
            assert ids == {"dec_mig_1", "dec_mig_2"}
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0022_ai_agent_decisions_index"
            )

        # Downgrade 0022 -> 0021 drops index while preserving rows
        command.downgrade(_cfg(db_url), "0021_inbox_v2_requests")
        idx_down = {i["name"] for i in inspect(eng).get_indexes("ai_agent_decisions")}
        assert "ix_ai_agent_decisions_status_account_target" not in idx_down
        with eng.connect() as conn:
            ids = {r[0] for r in conn.execute(text("SELECT id FROM ai_agent_decisions")).fetchall()}
            assert ids == {"dec_mig_1", "dec_mig_2"}

        # Re-upgrade 0021 -> 0022 recreates index cleanly with rows intact
        command.upgrade(_cfg(db_url), "head")
        idx_reup = {i["name"]: i["column_names"] for i in inspect(eng).get_indexes("ai_agent_decisions")}
        assert idx_reup["ix_ai_agent_decisions_status_account_target"] == [
            "status",
            "account_id",
            "target_entity_id",
        ]
        with eng.connect() as conn:
            ids = {r[0] for r in conn.execute(text("SELECT id FROM ai_agent_decisions")).fetchall()}
            assert ids == {"dec_mig_1", "dec_mig_2"}
    finally:
        eng.dispose()

    # Offline PostgreSQL SQL compile for 0021 -> 0022 and 0022 -> 0021 (zero live PG connection)
    pg_url = "postgresql+psycopg://offline_user:offline_pass@127.0.0.1:5432/citilap_test_compile"
    up_buf = io.StringIO()
    command.upgrade(_cfg(pg_url, up_buf), "0021_inbox_v2_requests:0022_ai_agent_decisions_index", sql=True)
    up_sql = up_buf.getvalue()
    assert "CREATE INDEX IF NOT EXISTS ix_ai_agent_decisions_status_account_target" in up_sql
    assert "(status, account_id, target_entity_id)" in up_sql

    down_buf = io.StringIO()
    command.downgrade(_cfg(pg_url, down_buf), "0022_ai_agent_decisions_index:0021_inbox_v2_requests", sql=True)
    down_sql = down_buf.getvalue()
    assert "DROP INDEX IF EXISTS ix_ai_agent_decisions_status_account_target" in down_sql
    assert not sentinel_db.exists()
