"""Opt-in actual PG16 race: two employee sessions open the same verified peer."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.config import settings
from app.core.desk_collab import DeskUserPolicy, build_principal_from_user, create_desk_user
from app.core.models import Account, Conversation, ExternalConnection, Message, Task
from app.core.phone_lookup import PhoneLookupResult, lookup_phone, open_lookup_conversation


class FixturePhoneConnector:
    def lookup(self, account_id, connection_id, uin, phone):
        assert account_id == "acc_zalo_123000" and connection_id == "conn_p03_pg" and uin == "123000"
        return PhoneLookupResult("FOUND", "123000456", "Synthetic")


def test_pg_p03_two_readers_open_one_canonical_thread(pg_session_factory, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_token", "fixture-p03-pg")
    _, factory = pg_session_factory
    aid = "acc_zalo_123000"
    with factory() as db:
        db.add(Account(id=aid, name="Fixture", channel_type="ZALO", messenger_mode="HUMAN_ONLY"))
        db.flush()
        db.add(ExternalConnection(id="conn_p03_pg", label="Fixture", account_id=aid, external_id="123000",
                                  connector_type="zalo_ctdozlite", enabled=True, status="CONNECTED"))
        db.commit()
        callers = []
        for idx in range(2):
            user, session, _ = create_desk_user(
                db, username=f"p03_pg_sale_{idx}", display_name="Fixture Sale", role="SALE",
                allowed_account_ids=[aid], explicit_account_scope=True,
                permissions={"view": True, "send": True, "view_phone": True, "lookup_phone": True},
            )
            principal = build_principal_from_user(user, db.get(DeskUserPolicy, user.id),
                                                   auth_kind="test", session_id=session.id)
            result = lookup_phone(db, principal, aid, "0912345678", f"pg_{idx}", FixturePhoneConnector())
            callers.append((principal, result["lookup_id"]))
    barrier = Barrier(2)

    def run(caller):
        with factory() as db:
            barrier.wait(timeout=10)
            return open_lookup_conversation(db, caller[0], aid, caller[1])["conversation_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(run, callers))
    assert ids[0] == ids[1]
    with factory() as db:
        assert db.query(Conversation).filter_by(account_id=aid).count() == 1
        assert db.query(Task).filter_by(account_id=aid).count() == 0
        assert db.query(Message).filter_by(account_id=aid).count() == 0


def test_pg_p03_user_quota_is_shared_by_two_sessions(pg_session_factory, monkeypatch):
    from fastapi import HTTPException
    import app.core.phone_lookup as service
    from app.core.desk_collab import issue_desk_session_token

    monkeypatch.setattr(settings, "admin_api_token", "fixture-p03-pg")
    monkeypatch.setattr(service, "USER_LIMIT", 1)
    monkeypatch.setattr(service, "time", type("Clock", (), {"time": staticmethod(lambda: 1000000)}))
    _, factory = pg_session_factory
    aid = "acc_zalo_123000"
    with factory() as db:
        db.add(Account(id=aid, name="Fixture", channel_type="ZALO", messenger_mode="HUMAN_ONLY"))
        db.flush()
        db.add(ExternalConnection(id="conn_p03_pg", label="Fixture", account_id=aid, external_id="123000",
                                  connector_type="zalo_ctdozlite", enabled=True, status="CONNECTED"))
        db.commit()
        user, sess_a, _ = create_desk_user(
            db, username="p03_pg_quota", display_name="Fixture Sale", role="SALE",
            allowed_account_ids=[aid], explicit_account_scope=True,
            permissions={"view": True, "send": True, "view_phone": True, "lookup_phone": True},
        )
        sess_b, _ = issue_desk_session_token(db, user_id=user.id)
        callers = [build_principal_from_user(user, db.get(DeskUserPolicy, user.id),
                                             auth_kind="test", session_id=sess.id) for sess in (sess_a, sess_b)]
    barrier = Barrier(2)

    def run(principal):
        with factory() as db:
            barrier.wait(timeout=10)
            try:
                return lookup_phone(db, principal, aid, "0912345678", "request", FixturePhoneConnector())["status"]
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(run, callers)) == {"FOUND", 429}


def test_pg_p03_send_reservation_returning_is_authoritative(pg_session_factory):
    from app.core.models import InboxSendRequest
    from app.core.phone_lookup import insert_ignore

    _, factory = pg_session_factory
    values = {"key": "v2_fixture", "user_id": "employee", "account_id": "acc_fixture",
              "conversation_id": "conv_fixture", "request_id": "req", "digest": "digest"}
    with factory() as db:
        assert insert_ignore(db, InboxSendRequest, values, ["key"])
        db.commit()
    with factory() as db:
        assert not insert_ignore(db, InboxSendRequest, {**values, "conversation_id": "other"}, ["key"])
        row = db.get(InboxSendRequest, values["key"])
        assert row.conversation_id == "conv_fixture"


def test_pg_p03_recover_own_committed_operation_after_new_session(pg_session_factory, monkeypatch):
    import json

    from fastapi import Response

    from app.api.routes_inbox_v2 import _send_key, recover_operations_endpoint
    from app.core.desk_collab import issue_desk_session_token
    from app.core.models import InboxSendRequest, OutboundDispatch

    monkeypatch.setattr(settings, "admin_api_token", "fixture-p03-recovery")
    _, factory = pg_session_factory
    aid, cid = "acc_zalo_123000", "p03_recovery_pg"
    with factory() as db:
        db.add(Account(id=aid, name="Fixture", channel_type="ZALO", messenger_mode="HUMAN_ONLY"))
        db.flush()
        db.add(Conversation(id=cid, account_id=aid, channel_type="ZALO",
                            external_thread_id="zalo:fixture:123456"))
        db.flush()
        user, _, _ = create_desk_user(
            db, username="p03_pg_recover", display_name="Fixture", role="SALE",
            allowed_account_ids=[aid], explicit_account_scope=True, permissions={"view": True, "send": True},
        )
        key = _send_key(user.id, aid, "fixture-request")
        db.add(InboxSendRequest(key=key, user_id=user.id, account_id=aid, conversation_id=cid,
                                request_id="fixture-request", digest="fixture-digest"))
        db.add(Task(id="p03_recovery_task", account_id=aid, conversation_id=cid, type="MESSENGER_SEND",
                    origin="HUMAN", status="PENDING", priority=0, idempotency_key=f"desk:{cid}:{key}",
                    payload_json=json.dumps({"client_request_id": key, "dispatch_id": "p03_recovery_dispatch"})))
        db.flush()
        db.add(OutboundDispatch(dispatch_id="p03_recovery_dispatch", task_id="p03_recovery_task",
                                channel_type="ZALO", account_id=aid, source_id="br:p03_recovery",
                                delivery_status="queued"))
        db.commit()
        session, _ = issue_desk_session_token(db, user_id=user.id)
        principal = build_principal_from_user(user, db.get(DeskUserPolicy, user.id),
                                               auth_kind="test", session_id=session.id)
    with factory() as db:
        result = recover_operations_endpoint(cid, Response(), request_id=None, principal=principal, db=db)
        assert result["operations"] == [{"operation_id": "p03_recovery_task", "request_id": "fixture-request",
                                         "delivery_status": "queued"}]
        exact = recover_operations_endpoint(cid, Response(), request_id="fixture-request", principal=principal, db=db)
        assert exact["operations"] == result["operations"]
        missing = recover_operations_endpoint(cid, Response(), request_id="unknown", principal=principal, db=db)
        assert missing["reconciliation_required"] and missing["operations"] == []
        assert db.query(Task).filter_by(account_id=aid).count() == 1
