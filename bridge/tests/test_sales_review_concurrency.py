"""Race two independent transactions against one synthetic sales record."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from test_p12_sales import draft_for
from test_phase17b_and_p1_serial_deposit import _seed_accounts_and_convs

from app.autosale.sales_tools import (
    DepositReconciliation,
    SalesSerialReservation,
    SalesShipment,
    SalesToolError,
    _release_active_reservations_for_draft,
    cancel_sales_order_draft,
    expire_stale_serial_reservations,
    ingest_carrier_shipment_event,
    reconcile_shipment_cod,
    release_serial_reservation,
    review_deposit_reconciliation,
)
from app.core.desk_sync import DeskSyncEvent
from app.core.models import AuditLog, Conversation, Message, OutboundDispatch, Task, utcnow


@pytest.mark.parametrize(
    "model,initial,action,event_type,conflict",
    [
        (
            DepositReconciliation,
            "ACCOUNTING_QUEUE",
            "DEPOSIT_REVIEWED",
            "deposit_reconciliation_updated",
            "DEPOSIT_ALREADY_REVIEWED",
        ),
        (
            DepositReconciliation,
            "ACCOUNTING_QUEUE",
            "DEPOSIT_REVIEWED",
            None,  # Unmatched deposit has no source thread to notify.
            "DEPOSIT_ALREADY_REVIEWED",
        ),
        (
            DepositReconciliation,
            "MATCHED_PENDING_REVIEW",
            "DEPOSIT_REVIEWED",
            "deposit_reconciliation_updated",
            "DEPOSIT_ALREADY_REVIEWED",
        ),
        (SalesSerialReservation, "ACTIVE", "SERIAL_RELEASED", "serial_reservation_updated", None),
        (
            SalesShipment,
            "DELIVERED",
            "SHIPMENT_COD_RECONCILED",
            "shipment_updated",
            "COD_NOT_PENDING_RECONCILE",
        ),
    ],
)
def test_sqlite_sales_transition_once(db_session, model, initial, action, event_type, conflict):
    engine = db_session.get_bind()
    assert engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:")
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    seed = _seed_accounts_and_convs(db_session)
    cid, aid = seed["conv_a1"].id, seed["acc_a"].id
    principal = seed["principal_a"]
    if event_type is None:
        cid = aid = None
    source = dict(id="race", conversation_id=cid, account_id=aid, status=initial)
    if model is DepositReconciliation:
        row = model(**source, external_tx_id="test", amount_vnd=100)
    elif model is SalesSerialReservation:
        row = model(**source, serial_no="test", sku="test", expires_at=utcnow() + timedelta(minutes=30))
    else:
        row = model(
            **source,
            order_draft_id="test",
            sku="test",
            cod_status="COLLECTED_PENDING_RECONCILE",
            cod_amount_vnd=100,
            note="original",
        )
    db_session.add(row)
    db_session.commit()
    outbound = (Message, Task, OutboundDispatch)
    before = [db_session.query(table).count() for table in outbound]
    both_read = Barrier(2, timeout=10)
    decisions = {"first": "CONFIRMED", "second": "REJECTED" if initial == "ACCOUNTING_QUEUE" else "CONFIRMED"}

    def attempt(label):
        with sessions() as db:
            get = db.get

            def synchronized_get(entity, ident, **kwargs):
                record = get(entity, ident, **kwargs)
                if entity is model:
                    assert kwargs.get("with_for_update") and record.status == initial
                    both_read.wait()
                return record

            db.get = synchronized_get
            try:
                if model is DepositReconciliation:
                    result = review_deposit_reconciliation(
                        db,
                        reconciliation_id="race",
                        decision=decisions[label],
                        actor=label,
                        note=label,
                    )
                elif model is SalesSerialReservation:
                    result = release_serial_reservation(
                        db,
                        conv=db.get(Conversation, cid),
                        reservation_id="race",
                        principal=principal,
                        expected_account_id=aid,
                        reason=label,
                    )
                else:
                    result = reconcile_shipment_cod(db, shipment_id="race", actor=label, note=label)
            except SalesToolError as exc:
                assert conflict and (exc.status_code, exc.code) == (409, conflict)
                return None
            return result

    labels = ("first", "second")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, labels))
    winners = [(label, result) for label, result in zip(labels, results, strict=True) if result]
    with sessions() as db:
        row = db.get(model, "race")
        audits = db.query(AuditLog).filter_by(action=action).all()
        events = (
            db.query(DeskSyncEvent).filter_by(event_type=event_type or "deposit_reconciliation_updated").all()
        )
        assert (len(winners), len(audits)) == (1 if conflict else 2, 1)
        assert [db.query(table).count() for table in outbound] == before
        details = json.loads(audits[0].details_json)
        assert details["entity_id"] == row.id
        if event_type is None:
            assert not events and audits[0].account_id == "system"
            assert row.account_id is None and row.conversation_id is None
        else:
            assert len(events) == 1
            payload = json.loads(events[0].payload_json)
            assert events[0].conversation_id == cid and events[0].account_id == audits[0].account_id == aid
            assert payload["status"] == row.status
        label, result = winners[0]
        if model is DepositReconciliation:
            assert row.status == result["status"] == details["decision"] == decisions[label]
            assert row.review_note == row.reviewed_by == audits[0].actor == details["review_note"] == label
            assert not row.auto_notified_customer
        elif model is SalesSerialReservation:
            assert results[0] == results[1]
            assert row.status == "RELEASED" and row.version == result["version"] == payload["version"] == 2
            assert row.release_reason == result["release_reason"] == details["reason"] in labels
        else:
            assert row.cod_status == payload["cod_status"] == result["cod_status"] == "RECONCILED"
            assert row.version == result["version"] == 2 and row.cod_reconciled_by == audits[0].actor == label
            assert row.note == f"original | Đối soát COD: {label}"
            assert not row.auto_notified_customer


def test_sqlite_stale_release_cannot_release_newer_active_version(db_session):
    engine = db_session.get_bind()
    assert engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:")
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    seed = _seed_accounts_and_convs(db_session)
    cid, aid = seed["conv_a1"].id, seed["acc_a"].id
    db_session.add(
        SalesSerialReservation(
            id="held",
            serial_no="test",
            sku="test",
            conversation_id=cid,
            account_id=aid,
            expires_at=utcnow() + timedelta(minutes=30),
        )
    )
    db_session.commit()
    with sessions() as db:

        @event.listens_for(db, "loaded_as_persistent")
        def change_version_after_read(session, row):
            if isinstance(row, SalesSerialReservation) and row.version == 1:
                with sessions.begin() as other:
                    newer = other.get(SalesSerialReservation, "held")
                    newer.version = 2
                    newer.note = "newer"

        with pytest.raises(SalesToolError) as caught:
            release_serial_reservation(
                db,
                conv=db.get(Conversation, cid),
                reservation_id="held",
                principal=seed["principal_a"],
                expected_account_id=aid,
                reason="stale",
            )
        assert (caught.value.status_code, caught.value.code) == (409, "RESERVATION_VERSION_CONFLICT")
    with sessions() as db:
        row = db.get(SalesSerialReservation, "held")
        assert (row.status, row.version, row.note) == ("ACTIVE", 2, "newer")
        assert row.released_at is None and not row.release_reason
        assert not db.query(AuditLog).filter_by(action="SERIAL_RELEASED").count()
        assert not db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").count()


@pytest.fixture
def sqlite_sales(db_session):
    engine = db_session.get_bind()
    assert engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:")
    seed = _seed_accounts_and_convs(db_session)
    cid, aid = seed["conv_a1"].id, seed["acc_a"].id
    db_session.commit()
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False), cid, aid, seed["principal_a"]


def interleave(sessions, model, delayed, winner):
    """Consume the first SELECT completely before letting the other transaction commit."""
    read, resume = Event(), Event()

    def paused():
        with sessions() as db:

            @event.listens_for(db, "do_orm_execute", retval=True)
            def pause_after_read(execution):
                if (
                    execution.is_select
                    and execution.bind_mapper is not None
                    and execution.bind_mapper.class_ is model
                    and not read.is_set()
                ):
                    result = execution.invoke_statement().freeze()
                    # Keep a strong reference to exercise the session identity map.
                    db.info["initial_rows"] = result().scalars().all()
                    assert db.info["initial_rows"]
                    read.set()
                    assert resume.wait(10)
                    return result()

            return delayed(db)

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(paused)
        try:
            assert read.wait(10), "expected first read"
            with sessions() as db:
                first = winner(db)
        finally:
            resume.set()
        return first, task.result(timeout=10)


def held_serial(cid, aid, key="held", draft_id=None):
    return SalesSerialReservation(
        id=key,
        serial_no=key,
        sku="DL-7430",
        conversation_id=cid,
        account_id=aid,
        order_draft_id=draft_id,
        expires_at=utcnow() - timedelta(minutes=5),
    )


@pytest.mark.parametrize("first_action", ["release", "expire", "cancel", "renew", "expiry_extension"])
def test_sqlite_stale_expiry_cannot_overwrite_winner(sqlite_sales, first_action):
    sessions, cid, aid, principal = sqlite_sales
    with sessions.begin() as db:
        draft = draft_for(db.get(Conversation, cid))
        db.add_all([draft, held_serial(cid, aid, draft_id=draft.id)])

    def winner(db):
        if first_action == "release":
            release_serial_reservation(
                db,
                conv=db.get(Conversation, cid),
                reservation_id="held",
                principal=principal,
                reason="manual",
            )
        elif first_action == "expire":
            assert expire_stale_serial_reservations(db) == 1
        elif first_action == "cancel":
            cancel_sales_order_draft(
                db, conv=db.get(Conversation, cid), draft_id=draft.id, principal=principal, expected_version=1
            )
        else:
            row = db.get(SalesSerialReservation, "held")
            if first_action == "renew":
                row.version += 1
            row.expires_at = utcnow() + timedelta(hours=2)
            db.commit()

    def delayed(db):
        count = expire_stale_serial_reservations(db)
        return count, db.get(SalesSerialReservation, "held").status

    _, outcome = interleave(sessions, SalesSerialReservation, delayed, winner)
    expected = {"release": "RELEASED", "cancel": "RELEASED", "expire": "EXPIRED"}.get(first_action, "ACTIVE")
    assert outcome == (0, expected)
    with sessions() as db:
        row = db.get(SalesSerialReservation, "held")
        assert row.status == expected and row.version == (1 if first_action == "expiry_extension" else 2)
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.action.in_(["SERIAL_RELEASED", "SERIAL_RESERVATION_EXPIRED"]))
            .all()
        )
        events = db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").all()
        if expected == "ACTIVE":
            assert not events and not audits and row.released_at is None
        else:
            assert len(audits) == len(events) == 1
            payload = json.loads(events[0].payload_json)
            assert payload["status"] == expected and payload["version"] == 2
            if expected == "EXPIRED":
                assert audits[0].action == "SERIAL_RESERVATION_EXPIRED"
                assert row.release_reason == "TTL_EXPIRED" and row.released_by_user_id is None
            else:
                assert audits[0].action == "SERIAL_RELEASED" and row.released_by_user_id == principal.user_id
                assert row.release_reason == (
                    "manual" if first_action == "release" else "ORDER_DRAFT_CANCELLED"
                )


@pytest.mark.parametrize("manual", [True, False])
def test_sqlite_expiry_beats_stale_release(sqlite_sales, manual):
    sessions, cid, aid, principal = sqlite_sales
    with sessions.begin() as db:
        db.add(held_serial(cid, aid, draft_id="draft"))

    def delayed(db):
        if manual:
            result = release_serial_reservation(
                db,
                conv=db.get(Conversation, cid),
                reservation_id="held",
                principal=principal,
                reason="manual",
            )
            assert result["status"] == "EXPIRED" and result["version"] == 2
        else:
            # Normal draft cancellation also takes the SQLite writer lock before
            # reading. Exercise the helper alone to verify its own losing branch.
            assert (
                _release_active_reservations_for_draft(
                    db,
                    draft_id="draft",
                    conversation_id=cid,
                    account_id=aid,
                    actor_user_id=principal.user_id,
                    actor_display_name=principal.display_name,
                    actor_username=principal.username,
                    reason="ORDER_DRAFT_CANCELLED",
                )
                == []
            )
            db.commit()

    count, _ = interleave(sessions, SalesSerialReservation, delayed, expire_stale_serial_reservations)
    assert count == 1
    with sessions() as db:
        held = db.get(SalesSerialReservation, "held")
        assert held.status == "EXPIRED" and held.version == 2 and held.release_reason == "TTL_EXPIRED"
        assert held.released_by_user_id is None and held.released_by_display_name is None
        assert db.query(AuditLog).filter_by(action="SERIAL_RESERVATION_EXPIRED").count() == 1
        assert not db.query(AuditLog).filter_by(action="SERIAL_RELEASED").count()
        assert db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").count() == 1


def test_sqlite_mixed_expiry_batch_preserves_outer_rollback(sqlite_sales):
    sessions, cid, aid, principal = sqlite_sales
    with sessions.begin() as db:
        db.add_all(
            [held_serial(cid, aid), held_serial(cid, aid, "other"), held_serial("elsewhere", aid, "outside")]
        )
    with sessions() as db:
        assert expire_stale_serial_reservations(db, conversation_ids=[], commit=False) == 0

    def delayed(db):
        assert expire_stale_serial_reservations(db, conversation_ids=[cid], commit=False) == 1
        assert db.get(SalesSerialReservation, "held").status == "RELEASED"
        assert db.get(SalesSerialReservation, "other").status == "EXPIRED"
        assert db.get(SalesSerialReservation, "outside").status == "ACTIVE"
        assert db.query(AuditLog).filter_by(action="SERIAL_RESERVATION_EXPIRED").count() == 1
        db.rollback()

    def winner(db):
        return release_serial_reservation(
            db, conv=db.get(Conversation, cid), reservation_id="held", principal=principal, reason="manual"
        )

    interleave(sessions, SalesSerialReservation, delayed, winner)
    with sessions() as db:
        assert db.get(SalesSerialReservation, "other").status == "ACTIVE"
        assert db.get(SalesSerialReservation, "held").release_reason == "manual"
        assert not db.query(AuditLog).filter_by(action="SERIAL_RESERVATION_EXPIRED").count()
        assert db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").count() == 1


def test_sqlite_release_refreshes_loaded_serial_before_writing(sqlite_sales):
    sessions, cid, aid, principal = sqlite_sales
    with sessions.begin() as db:
        db.add(held_serial(cid, aid))
    with sessions(expire_on_commit=True) as db:
        cached = db.get(SalesSerialReservation, "held")
        with sessions.begin() as newer:
            active = newer.get(SalesSerialReservation, "held")
            active.version = 2
            active.expires_at = utcnow() + timedelta(hours=2)
            active.note = "renewed"
        assert cached.version == 1
        committed = False

        @event.listens_for(db, "after_commit")
        def mark_committed(session):
            nonlocal committed
            committed = True

        @event.listens_for(db, "do_orm_execute")
        def no_lazy_reload(execution):
            assert not committed

        response = release_serial_reservation(
            db, conv=db.get(Conversation, cid), reservation_id="held", principal=principal, reason="manual"
        )
        assert committed and response["version"] == 3 and response["status"] == "RELEASED"
        assert response["note"] == "renewed" and response["release_reason"] == "manual"
    with sessions() as db:
        assert db.get(SalesSerialReservation, "held").version == 3
        assert db.query(AuditLog).filter_by(action="SERIAL_RELEASED").count() == 1
        assert db.query(DeskSyncEvent).filter_by(event_type="serial_reservation_updated").count() == 1


def test_sqlite_carrier_rejects_changed_source_without_partial_write(sqlite_sales):
    sessions, cid, aid, _ = sqlite_sales
    with sessions.begin() as db:
        db.add(
            SalesShipment(
                id="ship",
                conversation_id=cid,
                account_id=aid,
                tracking_code="TEST",
                order_draft_id="test",
                sku="test",
                status="DELIVERED",
                cod_status="RECONCILED",
            )
        )

    def winner(db):
        row = db.get(SalesShipment, "ship")
        row.conversation_id = "different"
        row.version = 2
        db.commit()

    def delayed(db):
        with pytest.raises(SalesToolError) as exc:
            ingest_carrier_shipment_event(db, tracking_code="TEST", status="FAILED_DELIVERY")
        assert (exc.value.status_code, exc.value.code) == (409, "SHIPMENT_VERSION_CONFLICT")

    interleave(sessions, SalesShipment, delayed, winner)
    with sessions() as db:
        row = db.get(SalesShipment, "ship")
        assert (row.conversation_id, row.version, row.status) == ("different", 2, "DELIVERED")
        assert row.cod_status == "RECONCILED" and not row.delivery_attempts and not row.last_carrier_event
        assert not db.query(AuditLog).filter_by(action="CARRIER_SHIPMENT_EVENT_INGESTED").count()
        assert not db.query(DeskSyncEvent).filter_by(event_type="shipment_updated").count()


@pytest.mark.parametrize("first_action", ["cod", "cod_then_collected", "carrier", "two_carriers"])
def test_sqlite_carrier_and_cod_publish_exact_versions(sqlite_sales, first_action):
    sessions, cid, aid, _ = sqlite_sales
    pending = "COLLECTED_PENDING_RECONCILE"
    with sessions.begin() as db:
        db.add(
            SalesShipment(
                id="ship",
                conversation_id=cid,
                account_id=aid,
                tracking_code="TEST",
                order_draft_id="test",
                sku="test",
                status="DELIVERED",
                cod_status=pending,
                cod_amount_vnd=100,
                note="original",
            )
        )

    def carrier(db):
        if first_action == "cod_then_collected":
            return ingest_carrier_shipment_event(
                db, tracking_code="TEST", status="DELIVERED", carrier_event="collected", cod_collected=True
            )
        return ingest_carrier_shipment_event(
            db, tracking_code="TEST", status="RETURNED", carrier_event="returned"
        )

    def cod(db):
        return reconcile_shipment_cod(db, shipment_id="ship", actor="owner", note="once")

    def delayed_cod(db):
        with pytest.raises(SalesToolError) as exc:
            cod(db)
        assert (exc.value.status_code, exc.value.code) == (409, "SHIPMENT_VERSION_CONFLICT")
        with sessions() as fresh:
            row = fresh.get(SalesShipment, "ship")
            assert row.version == 2 and row.note == "original" and row.cod_status == pending
            assert not fresh.query(AuditLog).filter_by(action="SHIPMENT_COD_RECONCILED").count()
            assert fresh.query(DeskSyncEvent).filter_by(event_type="shipment_updated").count() == 1
            return cod(fresh)

    def failed(db):
        return ingest_carrier_shipment_event(db, tracking_code="TEST", status="FAILED_DELIVERY")

    if first_action in {"cod", "cod_then_collected"}:
        first, last = interleave(sessions, SalesShipment, carrier, cod)
        assert first["status"] == "DELIVERED" and last["cod_status"] == "RECONCILED"
    elif first_action == "carrier":
        first, last = interleave(sessions, SalesShipment, delayed_cod, carrier)
        assert first["cod_status"] == pending and last["cod_status"] == "RECONCILED"
    else:
        first, last = interleave(sessions, SalesShipment, failed, failed)
        assert (first["delivery_attempts"], last["delivery_attempts"]) == (1, 2)
    assert (first["version"], last["version"]) == (2, 3)
    with sessions() as db:
        row = db.get(SalesShipment, "ship")
        assert row.version == 3 and row.status == last["status"] and row.cod_status == last["cod_status"]
        assert not row.auto_notified_customer
        if first_action != "two_carriers":
            assert row.cod_status == "RECONCILED"
            if first_action == "cod_then_collected":
                assert row.status == "DELIVERED" and row.last_carrier_event == "collected"
            else:
                assert row.status == "RETURNED" and row.last_carrier_event == "returned"
            assert row.note == last["note"] == "original | Đối soát COD: once"
            assert row.cod_reconciled_by == "owner"
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.action.in_(["CARRIER_SHIPMENT_EVENT_INGESTED", "SHIPMENT_COD_RECONCILED"]))
            .all()
        )
        events = (
            db.query(DeskSyncEvent)
            .filter_by(event_type="shipment_updated")
            .order_by(DeskSyncEvent.cursor)
            .all()
        )
        assert len(audits) == len(events) == 2
        assert sum(a.action == "SHIPMENT_COD_RECONCILED" for a in audits) == (first_action != "two_carriers")
        details = {d["version"]: d for d in (json.loads(a.details_json) for a in audits)}
        for response, sync in zip((first, last), events, strict=True):
            payload = json.loads(sync.payload_json)
            assert sync.account_id == aid and sync.conversation_id == cid
            for key in ("version", "status", "cod_status"):
                assert details[response["version"]][key] == payload[key] == response[key]
        assert not db.query(Task).count() and not db.query(OutboundDispatch).count()
