"""F10 on disposable PostgreSQL only, with two independent sales sessions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import text

import pytest
from test_phase17b_and_p1_serial_deposit import _seed_accounts_and_convs, _write_test_catalog_csv
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.autosale.sales_tools import SalesSerialReservation, SalesToolError, reserve_serial_for_conversation
from app.core.desk_collab import DeskUserPolicy, build_principal_from_user, create_desk_user
from app.core.desk_sync import DeskSyncEvent
from app.core.models import Conversation
from test_p12_sales import draft_for


def test_claim_and_private_note_during_generation(pg_session_factory, monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from test_phase2_rbac_and_presence import _seed_conv

    from app.ai.client import StatelessAIOrchestrator
    from app.api.routes_desk import (
        DeskClaimRequest,
        DeskNoteRequest,
        desk_add_note_endpoint,
        desk_claim_thread_endpoint,
    )
    from app.catalog.adapter import CatalogAdapter
    from app.core.desk_collab import ConversationAssignment
    from app.core.kpi import MessengerAIConsultant
    from app.core.models import ConversationInboxState, ConversationInternalNote, Message, OutboundDispatch, Task

    _, sessions = pg_session_factory
    cid = "conv_f08"
    principals = []
    with sessions() as db:
        _seed_conv(db, "account_f08", cid)
        for name in ("sale_f08_a", "sale_f08_b"):
            user, _, _ = create_desk_user(
                db,
                username=name,
                display_name=name,
                role="SALE",
                allowed_account_ids=["account_f08"],
                permissions={"view": True, "send": True, "assign": True},
            )
            principals.append(
                build_principal_from_user(user, db.get(DeskUserPolicy, user.id), auth_kind="desk_token")
            )

    gate = Barrier(2, timeout=15)
    winners = []

    def claim(who):
        with sessions() as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            version = db.get(Conversation, cid).handoff_version
            gate.wait()
            try:
                desk_claim_thread_endpoint(cid, DeskClaimRequest(expected_handoff_version=version), who, db)
            except HTTPException as exc:
                return exc.status_code
            desk_add_note_endpoint(cid, DeskNoteRequest(note_text="private fixture"), who, db)
            winners.append(who.user_id)
            return 200

    class RacingAI(StatelessAIOrchestrator):
        def execute_stateless_workflow(self, *args, **kwargs):
            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(claim, principals)) == [200, 409]
            return True, {"need_handoff": False}, "ok"

    monkeypatch.setattr("app.core.kpi.get_allowed_template_ids", lambda *a, **kw: {"tpl_test"})
    monkeypatch.setattr(
        "app.core.kpi.render_and_validate_ai_output",
        lambda **kw: SimpleNamespace(
            passed=True,
            rendered_text="stale fixture",
            referenced_skus=(),
            catalog_snapshot_map={},
        ),
    )
    ai = MessengerAIConsultant(
        catalog_adapter=CatalogAdapter(), ai_orchestrator=RacingAI(mode="heuristic_fallback")
    )
    with sessions() as db:
        result = ai.handle_customer_turn(db, conversation_id=cid, customer_text="fixture")
    with sessions() as db:
        assert winners == [db.get(ConversationAssignment, cid).assigned_user_id]
        assert db.get(Conversation, cid).handoff_state == "HUMAN_ACTIVE"
        assert (
            db.query(ConversationInternalNote).filter_by(conversation_id=cid).one().note_text
            == "private fixture"
        )
        assert db.query(Message).filter_by(conversation_id=cid).count() == 1
        assert result["action"] == "STALE_CONTEXT"
        state = db.get(ConversationInboxState, cid)
        assert state is None or not state.ai_draft_text
        assert db.query(Task).filter_by(conversation_id=cid).count() == 0
        assert db.query(OutboundDispatch).count() == 0


@pytest.mark.parametrize("expired", [False, True])
def test_two_orders_one_serial(pg_session_factory, tmp_path, expired):
    from datetime import timedelta

    _, sessions = pg_session_factory
    catalog = _write_test_catalog_csv(tmp_path)
    with sessions() as db:
        seed = _seed_accounts_and_convs(db)
        a, b = seed["conv_a1"], seed["conv_b1"]
        user, _, _ = create_desk_user(
            db,
            username="sale_p12_b",
            display_name="Sale B",
            role="SALE",
            allowed_account_ids=[b.account_id],
        )
        second = build_principal_from_user(user, db.get(DeskUserPolicy, user.id), auth_kind="desk_token")
        db.add_all([draft_for(a), draft_for(b)])
        db.commit()
        if expired:
            old = reserve_serial_for_conversation(
                db,
                conv=a,
                principal=seed["principal_a"],
                catalog_adapter=catalog,
                serial_no="SN-P12",
                sku="DL-7430",
            )
            row = db.get(SalesSerialReservation, old["id"])
            row.expires_at = row.created_at - timedelta(seconds=1)
            db.commit()
        pairs = [(a.id, seed["principal_a"], "sn-p12"), (b.id, second, " SN- P12 ")]

    gate = Barrier(2, timeout=15)

    def attempt(args):
        cid, principal, serial = args
        with sessions() as db:
            conv = db.get(Conversation, cid)
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            gate.wait()
            try:
                return reserve_serial_for_conversation(
                    db,
                    conv=conv,
                    principal=principal,
                    catalog_adapter=catalog,
                    serial_no=serial,
                    sku="DL-7430",
                    order_draft_id="draft_" + cid,
                )["status"]
            except SalesToolError as exc:
                assert exc.status_code == 409 and not exc.extra and "sres_" not in exc.detail
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, pairs)) == ["ACTIVE", "SERIAL_ALREADY_RESERVED"]
    with sessions() as db:
        winner = db.query(SalesSerialReservation).filter_by(status="ACTIVE").one()
        assert winner.serial_no == "SN-P12"
        assert winner.order_draft_id == "draft_" + winner.conversation_id
        assert db.query(SalesSerialReservation).filter_by(status="EXPIRED").count() == int(expired)
        assert db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").count() == (
            3 if expired else 1
        )
