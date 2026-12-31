"""Only synthetic decisions and mocked tools. No real provider or customer contact."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import sessionmaker
from test_phase17b_and_p1_serial_deposit import _seed_accounts_and_convs, _write_test_catalog_csv

from app.autosale.ai_director import AISalesDirector
from app.core.engine import is_stop_all_enabled, set_stop_all
from app.core.models import (
    Account,
    AIAgentDecision,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    Message,
    OutboundDispatch,
    Task,
)


def proposed(db):
    seed = _seed_accounts_and_convs(db)
    acc, conv = seed["acc_a"], seed["conv_a1"]
    acc.messenger_mode = "AI_DRAFT"
    conv.handoff_state = "AI_DRAFT"
    set_stop_all(db, enabled=False, actor="test")
    db.add(
        AIAgentDecision(
            id="proposal",
            cycle_id="cycle",
            status="PROPOSED",
            decision_type="PROPOSED_ACTION",
            tool_name="draft_proactive_outreach",
            account_id=acc.id,
            target_entity_id=conv.id,
            payload_json=json.dumps(
                {"sku": "DL-7430", "source_id": conv.id, "account_id": acc.id, "customer_name": "Test"}
            ),
        )
    )
    db.commit()
    return acc.id, conv.id


@pytest.mark.parametrize(
    "block", ["HUMAN_ACTIVE", "WAITING_HUMAN", "HUMAN_ONLY", "STOP_ALL", "ACCOUNT_STOPPED", "POST_STOP"]
)
def test_claimed_outreach_rechecks_after_catalog(db_session, tmp_path, block):
    aid, cid = proposed(db_session)
    if block == "POST_STOP":
        db_session.get(Account, aid).channel_type = "PERSONAL"
        db_session.add(FacebookGroup(id="grp", fb_group_id="synthetic"))
        db_session.flush()
        db_session.add(DiscoveredPost(id="post", group_id="grp", assigned_account_id=aid, author_name="Test"))
        decision = db_session.get(AIAgentDecision, "proposal")
        decision.target_entity_id = "post"
        decision.payload_json = json.dumps({**json.loads(decision.payload_json), "source_id": "post"})
        db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    catalog = _write_test_catalog_csv(tmp_path)
    snapshot = catalog.prepare_snapshot()
    adapter = Mock()
    adapter.is_stale.return_value = False

    def changed_while_preparing():
        with factory() as other:
            assert other.get(AIAgentDecision, "proposal").status == "EXECUTING"
            if block in {"STOP_ALL", "POST_STOP"}:
                set_stop_all(other, enabled=True, actor="test")
            elif block == "HUMAN_ONLY":
                other.get(Account, aid).messenger_mode = block
            elif block == "ACCOUNT_STOPPED":
                other.get(Account, aid).stop_flag = True
            else:
                conv = other.get(Conversation, cid)
                conv.handoff_state = block
                conv.handoff_version += 1
            other.commit()
        return snapshot

    adapter.prepare_snapshot.side_effect = changed_while_preparing
    director = AISalesDirector(catalog_adapter=adapter)
    result = director.approve_and_execute_decision(db_session, decision_id="proposal")
    adapter.prepare_snapshot.assert_called_once()
    assert (result["ok"], result["status"]) == (False, "FAILED"), result
    if block == "POST_STOP":
        assert result["result"]["error"] == "STOP_ALL_ACTIVE"
    assert not director.approve_and_execute_decision(db_session, decision_id="proposal")["ok"]
    with factory() as db:
        assert db.get(AIAgentDecision, "proposal").status == "FAILED"
        assert not db.query(Conversation).filter_by(external_thread_id="draft_post:post").count()
        assert not db.query(Message).count()
        assert not db.query(OutboundDispatch).count() and not db.query(Task).count()


def test_sqlite_outreach_final_check_excludes_second_writer(db_session, tmp_path, monkeypatch):
    proposed(db_session)
    observed = []

    def checked(db, *, for_share=False):
        if for_share:
            with closing(sqlite3.connect(db.get_bind().url.database, timeout=0)) as other:
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    other.execute("BEGIN IMMEDIATE")
            observed.append(True)
        return is_stop_all_enabled(db, for_share=for_share)

    monkeypatch.setattr("app.autosale.ai_director.is_stop_all_enabled", checked)
    director = AISalesDirector(catalog_adapter=_write_test_catalog_csv(tmp_path))
    assert director.approve_and_execute_decision(db_session, decision_id="proposal")["ok"]
    assert observed == [True]
    assert db_session.query(Message).count() == 1
    assert not db_session.query(Task).count() and not db_session.query(OutboundDispatch).count()


def test_approve_reject_single_winner(db_session):
    proposed(db_session)
    sessions = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    director = AISalesDirector(catalog_adapter=Mock())
    director.execute_tool = Mock(return_value={"ok": True})
    barrier = Barrier(2, timeout=10)

    def act(operation):
        with sessions() as db:
            stale = db.get(AIAgentDecision, "proposal")
            assert stale.status == "PROPOSED"
            barrier.wait()
            return operation(db, decision_id="proposal")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(act, (director.approve_and_execute_decision, director.reject_decision)))
    assert sum(item["ok"] for item in outcomes) == 1
    with sessions() as db:
        assert db.get(AIAgentDecision, "proposal").status == ("APPROVED" if outcomes[0]["ok"] else "REJECTED")
        assert director.execute_tool.call_count == int(outcomes[0]["ok"])
        assert (
            not db.query(Message).count()
            and not db.query(Task).count()
            and not db.query(OutboundDispatch).count()
        )


@pytest.mark.parametrize("change", ["takeover", "stop", "account", "version"])
def test_outreach_change_after_thread_read_blocks_insert(db_session, tmp_path, monkeypatch, change):
    aid, cid = proposed(db_session)
    sessions = sessionmaker(bind=db_session.get_bind())

    def after_source_read(_db, conversation_id):
        assert conversation_id == cid
        with sessions() as other:
            if change == "stop":
                set_stop_all(other, enabled=True, actor="test")
            elif change == "account":
                other.get(Account, aid).messenger_mode = "HUMAN_ONLY"
            else:
                conv = other.get(Conversation, cid)
                if change == "takeover":
                    conv.handoff_state = "HUMAN_ACTIVE"
                conv.handoff_version += 1
            other.commit()
        return {}

    facts = Mock(side_effect=after_source_read)
    monkeypatch.setattr("app.autosale.inbox_pro.customer_sales_facts", facts)
    director = AISalesDirector(catalog_adapter=_write_test_catalog_csv(tmp_path))
    result = director.approve_and_execute_decision(db_session, decision_id="proposal")
    facts.assert_called_once()
    assert result["status"] == "FAILED"
    assert (
        result["result"]["error"]
        == {
            "stop": "STOP_ALL_ACTIVE",
            "account": "OUTREACH_ACCOUNT_BLOCKED",
            "takeover": "OUTREACH_STALE_CONTEXT",
            "version": "OUTREACH_STALE_CONTEXT",
        }[change]
    )
    with sessions() as db:
        assert (
            not db.query(Message).count()
            and not db.query(Task).count()
            and not db.query(OutboundDispatch).count()
        )


@pytest.mark.parametrize(
    "case,expected_prefix",
    [
        ("WARRANTY", "INBOX_POLICY_WARRANTY_BLOCKED"),
        ("TYPING", "CONVERSATION_HUMAN_TYPING"),
        ("YIELDING", "CONVERSATION_HUMAN_YIELDING"),
        ("PEER_ACTIVE", "CONVERSATION_PEER_OWNER_ACTIVE:"),
        ("GROUP", "GROUP_THREAD_UNSUPPORTED"),
        ("TIKTOK", "CHANNEL_UNSUPPORTED:TIKTOK"),
        ("ACCOUNT_MISMATCH", "DECISION_ACCOUNT_MISMATCH:"),
        ("ACCOUNT_MISSING_DEFAULT_BYPASS", "DECISION_ACCOUNT_MISSING:"),
        ("ACCOUNT_UNSCOPED_ROW", "DECISION_ACCOUNT_UNSCOPED"),
        ("TARGET_MISMATCH", "DECISION_TARGET_MISMATCH:"),
        ("FAN_OUT_POST_MISMATCH", "DECISION_TARGET_MISMATCH:"),
        ("SPEC_CARD_SKU_MISMATCH", "DECISION_TARGET_MISMATCH:"),
        ("CATALOG_STALE", "CATALOG_STALE"),
        ("SKU_OUT_OF_STOCK", "SKU_NOT_SELLABLE:"),
    ],
)
def test_outreach_approval_blocks_safety_gates_truth_guard_and_scope_mismatch(
    db_session, tmp_path, case, expected_prefix
):
    from datetime import timedelta

    from app.autosale.identity_links import CustomerIdentityLink
    from app.autosale.inbox_control import configure as configure_inbox_control
    from app.autosale.inbox_control import effective_ai_policy
    from app.autosale.inbox_pro import record_human_yield_window
    from app.core.desk_collab import reset_presence_for_test, set_conversation_presence
    from app.core.models import ConversationContext, utcnow

    reset_presence_for_test()
    aid, cid = proposed(db_session)
    catalog = _write_test_catalog_csv(tmp_path)

    if case == "WARRANTY":
        configure_inbox_control(
            db_session, aid, "inherit", effective_ai_policy(db_session, aid).version, profile="warranty"
        )
    elif case == "TYPING":
        set_conversation_presence(cid, user_id="u_sale", display_name="Sale", state="typing", client_id="t1")
    elif case == "YIELDING":
        record_human_yield_window(db_session, cid, minutes=10, commit=False)
    elif case == "PEER_ACTIVE":
        peer = Conversation(
            id="conv_peer_active",
            channel_type="ZALO",
            account_id=aid,
            external_thread_id="zalo:peer:999",
            customer_name="Peer",
            handoff_state="HUMAN_ACTIVE",
            handoff_version=1,
            context_version=1,
            sync_state="READY",
            created_at=utcnow() - timedelta(minutes=5),
        )
        db_session.add(peer)
        db_session.flush()
        db_session.add(
            CustomerIdentityLink(
                id="lnk_peer_act",
                source_conversation_id=cid,
                target_conversation_id=peer.id,
                canonical_pair_key=f"{cid}::{peer.id}",
                method="PHONE_MATCH",
                confidence=1.0,
                status="VERIFIED",
                created_at=utcnow(),
            )
        )
    elif case == "GROUP":
        db_session.add(
            ConversationContext(
                conversation_id=cid,
                provider="ctdozlite",
                peer_kind="GROUP",
                thread_type="group",
                native_thread_id="999",
                updated_at=utcnow(),
            )
        )
    elif case == "TIKTOK":
        db_session.get(Conversation, cid).channel_type = "TIKTOK"
    elif case == "ACCOUNT_MISMATCH":
        dec = db_session.get(AIAgentDecision, "proposal")
        dec.payload_json = json.dumps({**json.loads(dec.payload_json), "account_id": "acc_other_tampered"})
    elif case == "ACCOUNT_MISSING_DEFAULT_BYPASS":
        # Omit account_id from payload so Pydantic default ("acc_sale_1") would have bypassed naive check
        dec = db_session.get(AIAgentDecision, "proposal")
        p = json.loads(dec.payload_json)
        p.pop("account_id", None)
        dec.payload_json = json.dumps(p)
    elif case == "ACCOUNT_UNSCOPED_ROW":
        dec = db_session.get(AIAgentDecision, "proposal")
        dec.account_id = None
    elif case == "TARGET_MISMATCH":
        dec = db_session.get(AIAgentDecision, "proposal")
        dec.payload_json = json.dumps({**json.loads(dec.payload_json), "source_id": "conv_other_tampered"})
    elif case == "FAN_OUT_POST_MISMATCH":
        dec = db_session.get(AIAgentDecision, "proposal")
        dec.tool_name = "fan_out_multi_sale_post"
        dec.target_entity_id = "post_real_1"
        dec.payload_json = json.dumps({"post_id": "post_tampered_2"})
    elif case == "SPEC_CARD_SKU_MISMATCH":
        dec = db_session.get(AIAgentDecision, "proposal")
        dec.tool_name = "generate_spec_card"
        dec.target_entity_id = "DL-7430"
        dec.payload_json = json.dumps({"sku": "TAMPERED-SKU"})
    elif case == "SKU_OUT_OF_STOCK":
        oos_path = tmp_path / "catalog_p1.csv"
        oos_path.write_text(
            oos_path.read_text(encoding="utf-8").replace("CON_HANG", "SAP_VE"),
            encoding="utf-8",
        )
        from app.catalog.adapter import CatalogAdapter

        catalog = CatalogAdapter(csv_path=oos_path, source_mode="csv", stale_seconds=600)
        catalog.prepare_snapshot(force_refresh=True)

    db_session.commit()

    adapter = catalog
    if case == "CATALOG_STALE":
        adapter = Mock()
        adapter.prepare_snapshot.return_value = None
        adapter.is_stale.return_value = True
        adapter.last_refresh_error = "stale_test"

    try:
        director = AISalesDirector(catalog_adapter=adapter)
        result = director.approve_and_execute_decision(db_session, decision_id="proposal")
        assert (result["ok"], result["status"]) == (False, "FAILED"), result
        assert str(result["result"].get("error") or "").startswith(expected_prefix), result
        assert db_session.query(Message).count() == 0
        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
    finally:
        reset_presence_for_test()


@pytest.mark.parametrize("post_block", ["POST_ACCOUNT_STOPPED", "POST_HUMAN_ONLY", "POST_WARRANTY"])
def test_discovered_post_outreach_rechecks_account_stop_human_only_and_warranty(
    db_session, tmp_path, post_block
):
    from app.autosale.inbox_control import configure as configure_inbox_control
    from app.autosale.inbox_control import effective_ai_policy

    aid, _ = proposed(db_session)
    db_session.get(Account, aid).channel_type = "PERSONAL"
    db_session.add(FacebookGroup(id="grp_p", fb_group_id="syn_grp"))
    db_session.flush()
    db_session.add(DiscoveredPost(id="post_p", group_id="grp_p", assigned_account_id=aid, author_name="Test"))
    dec = db_session.get(AIAgentDecision, "proposal")
    dec.target_entity_id = "post_p"
    dec.payload_json = json.dumps({**json.loads(dec.payload_json), "source_id": "post_p"})
    db_session.commit()

    factory = sessionmaker(bind=db_session.get_bind())
    snapshot = _write_test_catalog_csv(tmp_path).prepare_snapshot()
    adapter = Mock()
    adapter.is_stale.return_value = False

    def mutate_during_catalog():
        with factory() as other:
            if post_block == "POST_ACCOUNT_STOPPED":
                other.get(Account, aid).stop_flag = True
            elif post_block == "POST_HUMAN_ONLY":
                other.get(Account, aid).messenger_mode = "HUMAN_ONLY"
            elif post_block == "POST_WARRANTY":
                configure_inbox_control(
                    other, aid, "inherit", effective_ai_policy(other, aid).version, profile="warranty"
                )
            other.commit()
        return snapshot

    adapter.prepare_snapshot.side_effect = mutate_during_catalog
    director = AISalesDirector(catalog_adapter=adapter)
    result = director.approve_and_execute_decision(db_session, decision_id="proposal")
    assert (result["ok"], result["status"]) == (False, "FAILED"), result
    with factory() as db:
        assert not db.query(Conversation).filter_by(external_thread_id="draft_post:post_p").count()
        assert db.query(Message).count() == 0
        assert db.query(Task).count() == 0
        assert db.query(OutboundDispatch).count() == 0


@pytest.mark.parametrize("gate", ["WARRANTY", "TECH_SUPPORT", "TYPING", "YIELDING", "PEER_ACTIVE", "GROUP", "TIKTOK"])
def test_followup_approval_never_creates_outbound_dispatch_when_gated(db_session, tmp_path, gate):
    from datetime import timedelta

    from app.autosale.identity_links import CustomerIdentityLink
    from app.autosale.inbox_control import configure as configure_inbox_control
    from app.autosale.inbox_control import effective_ai_policy
    from app.autosale.inbox_pro import record_human_yield_window
    from app.core.desk_collab import reset_presence_for_test, set_conversation_presence
    from app.core.models import ConversationContext, FollowUpSchedule, utcnow

    reset_presence_for_test()
    seed = _seed_accounts_and_convs(db_session)
    acc, conv = seed["acc_a"], seed["conv_a1"]
    acc.messenger_mode = "AI_AUTO"
    conv.handoff_state = "AI_AUTO"
    conv.sync_state = "READY"
    set_stop_all(db_session, enabled=False, actor="test")
    now = utcnow()
    db_session.add(
        FollowUpSchedule(
            id="fup_gate_1",
            conversation_id=conv.id,
            account_id=acc.id,
            step_number=1,
            due_at=now - timedelta(minutes=5),
            status="SCHEDULED",
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
    )
    db_session.add(
        AIAgentDecision(
            id="dec_fup_gate",
            cycle_id="cyc_fup",
            status="PROPOSED",
            decision_type="PROPOSED_ACTION",
            tool_name="schedule_or_run_followups",
            account_id=acc.id,
            payload_json="{}",
        )
    )
    if gate == "WARRANTY":
        configure_inbox_control(
            db_session, acc.id, "inherit", effective_ai_policy(db_session, acc.id).version, profile="warranty"
        )
    elif gate == "TECH_SUPPORT":
        configure_inbox_control(
            db_session, acc.id, "inherit", effective_ai_policy(db_session, acc.id).version, profile="tech_support"
        )
    elif gate == "TYPING":
        set_conversation_presence(conv.id, user_id="u_s", display_name="Sale", state="typing", client_id="t1")
    elif gate == "YIELDING":
        record_human_yield_window(db_session, conv.id, minutes=10, commit=False)
    elif gate == "PEER_ACTIVE":
        peer = Conversation(
            id="conv_fup_peer",
            channel_type="ZALO",
            account_id=acc.id,
            external_thread_id="zalo:peer:fup1",
            customer_name="Peer",
            handoff_state="HUMAN_ACTIVE",
            handoff_version=1,
            context_version=1,
            sync_state="READY",
            created_at=now,
        )
        db_session.add(peer)
        db_session.flush()
        db_session.add(
            CustomerIdentityLink(
                id="lnk_fup_peer",
                source_conversation_id=conv.id,
                target_conversation_id=peer.id,
                canonical_pair_key=f"{conv.id}::{peer.id}",
                method="PHONE_MATCH",
                confidence=1.0,
                status="VERIFIED",
                created_at=now,
            )
        )
    elif gate == "GROUP":
        db_session.add(
            ConversationContext(
                conversation_id=conv.id,
                provider="ctdozlite",
                peer_kind="GROUP",
                thread_type="group",
                native_thread_id="888",
                updated_at=now,
            )
        )
    elif gate == "TIKTOK":
        conv.channel_type = "TIKTOK"
    db_session.commit()

    try:
        director = AISalesDirector(catalog_adapter=_write_test_catalog_csv(tmp_path))
        res = director.approve_and_execute_decision(db_session, decision_id="dec_fup_gate")
        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
        sched = db_session.get(FollowUpSchedule, "fup_gate_1", populate_existing=True)
        assert sched is not None
        if gate in ("WARRANTY", "GROUP", "TIKTOK"):
            # Must NOT get stuck in PROCESSING; must NOT create draft Message; must NOT count as processed
            assert sched.status == "SCHEDULED", f"schedule stuck in {sched.status}"
            assert db_session.query(Message).count() == 0
            assert res["result"]["due_processed"] == 0
    finally:
        reset_presence_for_test()


@pytest.mark.parametrize("gate", ["WARRANTY", "REVIEW", "TYPING", "YIELDING", "PEER_ACTIVE", "GROUP", "TIKTOK"])
def test_retention_approval_never_creates_outbound_dispatch_when_gated(db_session, tmp_path, gate):
    from datetime import timedelta

    from app.autosale.identity_links import CustomerIdentityLink
    from app.autosale.inbox_control import configure as configure_inbox_control
    from app.autosale.inbox_control import effective_ai_policy
    from app.autosale.inbox_pro import record_human_yield_window
    from app.core.desk_collab import reset_presence_for_test, set_conversation_presence
    from app.core.models import ConversationContext, PostPurchaseCareSchedule, utcnow

    reset_presence_for_test()
    seed = _seed_accounts_and_convs(db_session)
    acc, conv = seed["acc_a"], seed["conv_a1"]
    acc.messenger_mode = "AI_AUTO"
    conv.handoff_state = "AI_AUTO"
    conv.sync_state = "READY"
    set_stop_all(db_session, enabled=False, actor="test")
    now = utcnow()
    db_session.add(
        PostPurchaseCareSchedule(
            id="care_gate_1",
            conversation_id=conv.id,
            account_id=acc.id,
            customer_name="Khach",
            sku="DL-7430",
            order_code="ORD-1",
            milestone_type="DAY_3_FEEDBACK",
            due_at=now - timedelta(minutes=5),
            status="SCHEDULED",
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
    )
    db_session.add(
        AIAgentDecision(
            id="dec_care_gate",
            cycle_id="cyc_care",
            status="PROPOSED",
            decision_type="PROPOSED_ACTION",
            tool_name="run_post_purchase_retention",
            account_id=acc.id,
            payload_json="{}",
        )
    )
    if gate == "WARRANTY":
        configure_inbox_control(
            db_session, acc.id, "inherit", effective_ai_policy(db_session, acc.id).version, profile="warranty"
        )
    elif gate == "REVIEW":
        configure_inbox_control(
            db_session, acc.id, "review", effective_ai_policy(db_session, acc.id).version, profile="inherit"
        )
    elif gate == "TYPING":
        set_conversation_presence(conv.id, user_id="u_s", display_name="Sale", state="typing", client_id="t1")
    elif gate == "YIELDING":
        record_human_yield_window(db_session, conv.id, minutes=10, commit=False)
    elif gate == "PEER_ACTIVE":
        peer = Conversation(
            id="conv_care_peer",
            channel_type="ZALO",
            account_id=acc.id,
            external_thread_id="zalo:peer:care1",
            customer_name="Peer",
            handoff_state="HUMAN_ACTIVE",
            handoff_version=1,
            context_version=1,
            sync_state="READY",
            created_at=now,
        )
        db_session.add(peer)
        db_session.flush()
        db_session.add(
            CustomerIdentityLink(
                id="lnk_care_peer",
                source_conversation_id=conv.id,
                target_conversation_id=peer.id,
                canonical_pair_key=f"{conv.id}::{peer.id}",
                method="PHONE_MATCH",
                confidence=1.0,
                status="VERIFIED",
                created_at=now,
            )
        )
    elif gate == "GROUP":
        db_session.add(
            ConversationContext(
                conversation_id=conv.id,
                provider="ctdozlite",
                peer_kind="GROUP",
                thread_type="group",
                native_thread_id="777",
                updated_at=now,
            )
        )
    elif gate == "TIKTOK":
        conv.channel_type = "TIKTOK"
    db_session.commit()

    try:
        director = AISalesDirector(catalog_adapter=_write_test_catalog_csv(tmp_path))
        res = director.approve_and_execute_decision(db_session, decision_id="dec_care_gate")
        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
        sched = db_session.get(PostPurchaseCareSchedule, "care_gate_1", populate_existing=True)
        assert sched is not None
        if gate in ("WARRANTY", "GROUP", "TIKTOK"):
            # Must remain SCHEDULED; must NOT create draft Message; processed_count MUST be 0
            assert sched.status == "SCHEDULED", f"care schedule mutated to {sched.status}"
            assert db_session.query(Message).count() == 0
            assert res["result"]["due_processed"] == 0
    finally:
        reset_presence_for_test()


def test_duplicate_concurrent_approval_has_single_winner_and_desk_draft_blocks_warranty_optout(
    db_session, monkeypatch
):
    from fastapi.testclient import TestClient

    from app.api import app
    from app.autosale.inbox_control import configure as configure_inbox_control
    from app.autosale.inbox_control import effective_ai_policy
    from app.autosale.inbox_pro import save_conversation_ai_draft
    from app.config import settings
    from app.core.desk_collab import create_desk_user, revoke_desk_session
    from app.core.models import ConversationContext, ConversationTagAssignment, ExternalConnection, utcnow
    from app.db import get_db

    # 1. Duplicate concurrent approvals of the same PROPOSED decision -> strictly 1 winner
    proposed(db_session)
    sessions = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    director = AISalesDirector(catalog_adapter=Mock())
    director.execute_tool = Mock(return_value={"ok": True})
    barrier = Barrier(2, timeout=10)

    def approve_once(_idx):
        with sessions() as db:
            assert db.get(AIAgentDecision, "proposal").status == "PROPOSED"
            barrier.wait()
            return director.approve_and_execute_decision(db, decision_id="proposal")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(approve_once, (0, 1)))
    assert sum(item["ok"] for item in outcomes) == 1
    assert director.execute_tool.call_count == 1

    # 2. Desk approve_draft enforces cross-account denial, warranty, opt-out, and revoked session
    monkeypatch.setattr(settings, "admin_api_token", "offline-approval-safety-admin")
    acc_z = Account(
        id="acc_draft_safe_a",
        name="Zalo Safe A",
        channel_type="ZALO",
        status="ACTIVE",
        messenger_mode="AI_DRAFT",
    )
    conn_z = ExternalConnection(
        id="conn_draft_safe_a",
        connector_type="zalo_ctdozlite",
        label="Safe A",
        account_id=acc_z.id,
        external_id="550001",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        meta_json='{"api_port": 17891}',
    )
    conv_z = Conversation(
        id="conv_draft_safe_a",
        channel_type="ZALO",
        account_id=acc_z.id,
        external_thread_id=f"zalo:{conn_z.id}:550099",
        customer_name="Khach Draft",
        handoff_state="AI_DRAFT",
        handoff_version=2,
        context_version=4,
        sync_state="READY",
        created_at=utcnow(),
    )
    ctx_z = ConversationContext(
        conversation_id=conv_z.id,
        provider="ctdozlite",
        peer_kind="PERSON",
        thread_type="user",
        native_thread_id="550099",
        updated_at=utcnow(),
    )
    db_session.add_all([acc_z, conn_z, conv_z, ctx_z])
    db_session.commit()
    save_conversation_ai_draft(db_session, conv_z.id, draft_text="Chao anh a", context_version=4, commit=True)

    _, sess_ok, tok_ok = create_desk_user(
        db_session,
        username="sale_draft_ok",
        display_name="Sale OK",
        allowed_account_ids=[acc_z.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": True},
    )
    _, _, tok_other = create_desk_user(
        db_session,
        username="sale_draft_other",
        display_name="Sale Other",
        allowed_account_ids=["acc_other_only"],
        explicit_account_scope=True,
        permissions={"view": True, "send": True, "ai": True},
    )
    assert sess_ok and tok_ok and tok_other
    payload = {
        "text": "Chao anh a",
        "approve_draft": True,
        "expected_handoff_version": 2,
        "expected_context_version": 4,
        "client_request_id": "req_draft_safety_1",
    }

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        url = f"/api/desk/v1/threads/{conv_z.id}/send"

        # Cross-account Sale denied (403)
        assert client.post(url, headers={"Authorization": f"Bearer {tok_other}"}, json=payload).status_code == 403

        # Warranty profile blocks approve_draft (409)
        configure_inbox_control(
            db_session, acc_z.id, "inherit", effective_ai_policy(db_session, acc_z.id).version, profile="warranty"
        )
        db_session.commit()
        assert client.post(url, headers={"Authorization": f"Bearer {tok_ok}"}, json=payload).status_code == 409
        configure_inbox_control(
            db_session, acc_z.id, "inherit", effective_ai_policy(db_session, acc_z.id).version, profile="inherit"
        )
        db_session.commit()

        # Opt-out blocks approve_draft (409)
        opt = ConversationTagAssignment(
            id="tag_draft_opt",
            conversation_id=conv_z.id,
            tag_key="opt-out",
            tag_label="Opt out",
            tag_color="#ef4444",
        )
        db_session.add(opt)
        db_session.commit()
        assert client.post(url, headers={"Authorization": f"Bearer {tok_ok}"}, json=payload).status_code == 409
        db_session.delete(opt)
        db_session.commit()

        # Revoked session denied (401)
        revoke_desk_session(db_session, sess_ok.id)
        db_session.commit()
        assert client.post(url, headers={"Authorization": f"Bearer {tok_ok}"}, json=payload).status_code == 401

        assert db_session.query(Task).count() == 0
        assert db_session.query(OutboundDispatch).count() == 0
    finally:
        app.dependency_overrides.clear()
