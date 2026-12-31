"""D02 appointment reminders stay internal and scoped to a verified source."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from test_phase17b_and_p1_serial_deposit import _seed_accounts_and_convs, _write_test_catalog_csv

from app.api.routes_desk import DeskAppointmentUpdateRequest, desk_update_appointment_endpoint
from app.autosale.sales_tools import (
    SalesAppointment,
    SalesToolError,
    get_authorized_sales_context,
    update_internal_appointment,
)
from app.core.desk_sync import DeskSyncEvent
from app.core.models import AuditLog, OutboundDispatch, Task, utcnow


def check_reminders(db_session, tmp_path):
    db = db_session
    seed = _seed_accounts_and_convs(db)
    a, b = seed["conv_a1"], seed["conv_b1"]
    user = seed["principal_a"]
    catalog = _write_test_catalog_csv(tmp_path)
    now = utcnow()
    phone = "0901234567"

    def add(key, minutes, status="SCHEDULED", account=None):
        db.add(
            SalesAppointment(
                id=key,
                conversation_id=a.id,
                account_id=account or a.account_id,
                location=phone,
                customer_name=phone,
                note=phone,
                created_by_display_name=phone,
                status=status,
                scheduled_at=now + timedelta(minutes=minutes),
            )
        )

    for i in range(36):
        add(f"old_{i}", -3000 - i, "COMPLETED")
    add("next", 20)
    add("missed", -10)
    add("later", 180)
    add("wrong_source", 1, account=b.account_id)
    db.commit()

    def context(principal):
        return get_authorized_sales_context(db, conv=a, principal=principal, catalog_adapter=catalog)

    viewer = replace(user, permissions={"view": True})
    data = context(viewer)
    assert not data["can_manage_appointments"]
    assert not data["can_print_appointments"]
    assert context(replace(viewer, permissions={"view": True, "export": True}))["can_print_appointments"]
    rows = data["appointments"]
    assert len(rows) == 30
    assert [row["id"] for row in rows[:3]] == ["next", "missed", "later"]
    assert all(row["internal_only"] and row["account_id"] == a.account_id for row in rows)
    assert phone not in str(rows)
    assert context(user)["can_manage_appointments"]
    args = dict(conv=a, principal=user, appointment_id="next", expected_version=1)
    assert update_internal_appointment(db, **args, status="CANCELLED")["status"] == "CANCELLED"
    with pytest.raises(SalesToolError) as stale:
        update_internal_appointment(db, **args, status="COMPLETED")
    assert stale.value.code == "APPOINTMENT_VERSION_CONFLICT"
    assert db.get(SalesAppointment, "next").status == "CANCELLED"
    assert db.query(Task).count() == db.query(OutboundDispatch).count() == 0
    seed["acc_a"].stop_flag = True
    db.commit()
    assert not context(user)["can_manage_appointments"]


def test_reminders_survive_history_limit_and_do_not_send(db_session, tmp_path):
    check_reminders(db_session, tmp_path)


def test_sqlite_concurrent_appointment_update_has_one_winner(db_session):
    engine = db_session.get_bind()
    assert engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:")
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    seed = _seed_accounts_and_convs(db_session)
    cid, aid = seed["conv_a1"].id, seed["acc_a"].id
    principal = seed["principal_a"]
    db_session.add(
        SalesAppointment(
            id="race",
            conversation_id=cid,
            account_id=aid,
            scheduled_at=utcnow(),
            version=1,
        )
    )
    db_session.commit()
    both_read = Barrier(2, timeout=10)

    def attempt(status):
        with sessions() as db:

            @event.listens_for(db, "loaded_as_persistent")
            def after_read(session, row):
                if isinstance(row, SalesAppointment):
                    assert row.version == 1
                    both_read.wait()

            payload = DeskAppointmentUpdateRequest(
                expected_version=1,
                expected_account_id=aid,
                status=status,
                note=status,
                location=status,
            )
            try:
                response = desk_update_appointment_endpoint(cid, "race", payload, principal, db)
            except HTTPException as exc:
                assert exc.status_code == 409
                assert exc.detail["code"] == "APPOINTMENT_VERSION_CONFLICT"
                assert exc.detail["current_version"] == 2
                return None
            assert response["appointment"]["version"] == 2
            assert response["appointment"]["status"] == status
            return status

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ("CANCELLED", "COMPLETED")))
    assert results.count(None) == 1, results
    winner = next(status for status in results if status)
    with sessions() as db:
        row = db.get(SalesAppointment, "race")
        assert row.version == 2 and row.status == row.location == row.note == winner
        audit = db.query(AuditLog).filter_by(action="SALES_APPOINTMENT_UPDATED").one()
        sync = db.query(DeskSyncEvent).filter_by(event_type="sales_appointment_updated").one()
        details = json.loads(audit.details_json)
        assert details["entity_id"] == row.id and details["conversation_id"] == cid
        assert details["status"] == winner and details["version"] == 2
        assert sync.conversation_id == cid and sync.account_id == audit.account_id == aid
        assert json.loads(sync.payload_json) == {"appointment_id": row.id, "status": winner, "version": 2}
