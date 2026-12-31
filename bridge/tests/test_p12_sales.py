"""Offline checks for scoped sales data and catalog safety."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client
from test_phase17b_and_p1_serial_deposit import _seed_accounts_and_convs, _write_test_catalog_csv

from app.api.routes_desk import desk_export_threads_endpoint, desk_team_kpi_endpoint
from app.autosale.sales_tools import (
    SalesOrderDraft,
    SalesSerialReservation,
    SalesToolError,
    cancel_sales_order_draft,
    reserve_serial_for_conversation,
    update_sales_order_draft,
)
from app.core.desk_collab import ConversationAssignment, DeskDraftLearningCandidate, compute_team_kpi_report
from app.core.models import Conversation, KBExample


def draft_for(conv):
    return SalesOrderDraft(
        id="draft_" + conv.id,
        conversation_id=conv.id,
        account_id=conv.account_id,
        customer_name="Test",
        sku="DL-7430",
        model_name="Test",
        specs_summary="Test",
        quoted_price_vnd=12_500_000,
        quantity=1,
        deposit_vnd=0,
        status="DRAFT",
        version=1,
    )


def test_price_change_blocks_hold(db_session, tmp_path):
    seed = _seed_accounts_and_convs(db_session)
    conv = seed["conv_a1"]
    draft = draft_for(conv)
    db_session.add(draft)
    db_session.commit()
    with pytest.raises(SalesToolError) as caught:
        reserve_serial_for_conversation(
            db_session,
            conv=conv,
            principal=seed["principal_a"],
            catalog_adapter=_write_test_catalog_csv(tmp_path, price_vnd=13_000_000),
            sku=draft.sku,
            order_draft_id=draft.id,
            serial_no="SN-P12",
        )
    assert caught.value.code == "QUOTE_CHANGED"
    assert db_session.query(SalesSerialReservation).count() == 0


def test_active_serial_prevents_sku_switch(db_session, tmp_path):
    seed = _seed_accounts_and_convs(db_session)
    conv = seed["conv_a1"]
    draft = draft_for(conv)
    db_session.add(draft)
    db_session.commit()
    args = dict(conv=conv, principal=seed["principal_a"], catalog_adapter=_write_test_catalog_csv(tmp_path))
    reserve_serial_for_conversation(
        db_session,
        **args,
        sku=draft.sku,
        order_draft_id=draft.id,
        serial_no="SN-P12",
    )
    with pytest.raises(SalesToolError) as caught:
        update_sales_order_draft(db_session, **args, draft_id=draft.id, expected_version=1, sku="OTHER")
    assert caught.value.code == "DRAFT_SERIAL_RESERVED"
    assert draft.version == 1 and draft.sku == "DL-7430"


def test_draft_edit_and_cancel_guards(db_session, tmp_path):
    seed = _seed_accounts_and_convs(db_session)
    conv = seed["conv_a1"]
    draft = draft_for(conv)
    db_session.add(draft)
    db_session.commit()
    args = dict(conv=conv, principal=seed["principal_a"], draft_id=draft.id, expected_version=1)
    catalog = _write_test_catalog_csv(tmp_path, sku="NEW", price_vnd=14_000_000)
    with pytest.raises(SalesToolError) as err:
        update_sales_order_draft(db_session, **args, catalog_adapter=catalog, sku="NEW")
    assert err.value.code == "EXPECTED_PRICE_REQUIRED"
    assert draft.version == 1 and draft.sku == "DL-7430"
    draft.status = "CONFIRMED_LOCAL"
    db_session.commit()
    with pytest.raises(SalesToolError) as err:
        cancel_sales_order_draft(db_session, **args)
    assert err.value.code == "DRAFT_NOT_EDITABLE"
    assert draft.status == "CONFIRMED_LOCAL" and draft.version == 1


def test_scoped_kpi_and_export(db_session, api_client, admin_headers):
    db = db_session
    seed = _seed_accounts_and_convs(db)
    a, b = seed["conv_a1"], seed["conv_b1"]
    user = seed["sale_a_user"]
    user.availability_status = "ONLINE"
    other = Conversation(
        id="conv_p12_a2",
        external_thread_id="ext_p12_a2",
        account_id=a.account_id,
        channel_type=a.channel_type,
        customer_name="Test",
        created_at=a.created_at,
    )
    db.add(other)
    for conv, seconds in [(a, 10), (other, 40), (b, 120)]:
        conv.order_code = "Test 0901234567"
        db.add(
            ConversationAssignment(
                conversation_id=conv.id,
                assigned_user_id=user.id,
                assigned_at=a.created_at,
                first_human_response_at=a.created_at + timedelta(seconds=seconds),
            )
        )
        db.add(
            KBExample(
                id=conv.id,
                category="DRAFT_EDIT_WON",
                is_approved=False,
                customer_question="?",
                sale_answer="ok",
            )
        )
        db.add(
            DeskDraftLearningCandidate(
                id=conv.id,
                conversation_id=conv.id,
                sale_user_id=user.id,
                staged_kb_example_id=conv.id,
            )
        )
    db.commit()
    scoped = replace(
        seed["principal_a"],
        role="ADMIN",
        permissions={"view": True, "export": True, "admin": True},
    )
    report = desk_team_kpi_endpoint(db=db, principal=scoped, account_id=a.account_id)
    assert report["pending_won_exemplar_candidates_count"] == 2
    assert report["sales"][0]["median_response_seconds"] == 25
    assert report["sales"][0]["p95_response_seconds"] == 40
    empty = compute_team_kpi_report(db, allowed_account_ids=())
    assert empty["online_sales_count"] == empty["pending_won_exemplar_candidates_count"] == 0
    assert empty["sales"] == []
    assert report["online_sales_count"] > 0
    assert (
        report["online_sales_count"]
        > compute_team_kpi_report(
            db,
            allowed_account_ids=(b.account_id,),
        )["online_sales_count"]
    )
    first = desk_export_threads_endpoint(db=db, principal=scoped, limit=1)
    assert first["next_before_id"] == first["rows"][0]["id"]
    last = desk_export_threads_endpoint(db=db, principal=scoped, limit=1, before_id=first["next_before_id"])
    assert last["next_before_id"] is None
    rows = first["rows"] + last["rows"]
    assert {row["id"] for row in rows} == {a.id, other.id}
    assert "0901234567" not in str(rows)
    for cursor in (b.id, "missing"):
        with pytest.raises(HTTPException) as err:
            desk_export_threads_endpoint(db=db, principal=scoped, limit=1, before_id=cursor)
        assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err:
        desk_team_kpi_endpoint(db=db, principal=scoped, account_id=b.account_id)
    assert err.value.status_code == 403

    # One UTC day, expressed in two offsets. The upper bound is exclusive.
    a.created_at = datetime(2026, 12, 1, tzinfo=UTC)
    other.created_at = a.created_at + timedelta(days=1)
    b.created_at = a.created_at
    db.commit()
    params = dict(
        account_id=a.account_id,
        created_from="2026-12-01T07:00:00+07:00",
        created_before="2026-12-02T00:00:00Z",
    )

    def get(path, **overrides):
        return api_client.get("/api/desk/v1/" + path, headers=admin_headers, params={**params, **overrides})

    export = get("export/threads")
    assert export.status_code == 200, export.text
    assert [row["id"] for row in export.json()["rows"]] == [a.id]
    assert get("export/threads", before_id=other.id).status_code == 404
    kpi = get("kpi/team").json()
    assert kpi["pending_won_exemplar_candidates_count"] == 1
    assert kpi["sales"][0]["assigned_count"] == kpi["sales"][0]["ai_drafts_edited"] == 1
    assert kpi["sales"][0]["median_response_seconds"] == 10
    for path in ("kpi/team", "export/threads"):
        assert get(path, created_from="2026-12-01T00:00:00").status_code == 422
        assert get(path, created_from=params["created_before"]).status_code == 422
