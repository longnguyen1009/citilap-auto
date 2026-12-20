"""
Opt-in Real PostgreSQL Multi-Connection Concurrency Suite (IMP-07a).

Enabled ONLY when BOTH:
  - CITILAP_RUN_POSTGRES_TESTS=1
  - CITILAP_TEST_POSTGRES_URL points to a dedicated PostgreSQL database whose name starts
    with `citilap_test_` (never operational DB, never SQLite fallback, never drops DB).

When PostgreSQL opt-in is absent or the server is unreachable, this suite skips explicitly
as Needs-validation on PostgreSQL rather than faking PASS with SQLite. Configuration, schema,
and SQL errors fail loudly instead of being masked as unreachable skips.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Generator
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.catalog.adapter import CatalogAdapter
from app.core.engine import (
    acquire_account_lock,
    authorize_dispatch,
    commit_takeover,
    ensure_stop_all_flag_bootstrapped,
    lease_next_task,
)
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    AuthorLead,
    Base,
    ChannelType,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    GroupMode,
    HandoffState,
    MessengerMode,
    SyncState,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)

_NEEDS_PG_MSG = (
    "PostgreSQL concurrency suite skipped (Needs-validation on PostgreSQL: "
    "set CITILAP_RUN_POSTGRES_TESTS=1 and CITILAP_TEST_POSTGRES_URL targeting citilap_test_*)."
)


def _validated_postgres_test_url() -> str:
    if os.environ.get("CITILAP_RUN_POSTGRES_TESTS") != "1":
        pytest.skip(_NEEDS_PG_MSG)

    raw_url = os.environ.get("CITILAP_TEST_POSTGRES_URL", "").strip()
    if not raw_url:
        pytest.skip(_NEEDS_PG_MSG)

    try:
        parsed = make_url(raw_url)
    except Exception:
        pytest.fail("Invalid CITILAP_TEST_POSTGRES_URL format.")

    if not parsed.drivername.startswith("postgresql"):
        pytest.fail("CITILAP_TEST_POSTGRES_URL must use a PostgreSQL dialect, never SQLite.")

    db_name = (parsed.database or "").strip()
    if not db_name.startswith("citilap_test_"):
        pytest.fail("CITILAP_TEST_POSTGRES_URL database name must start with 'citilap_test_'.")
    return raw_url


@pytest.fixture()
def pg_session_factory() -> Generator[tuple[Engine, sessionmaker[Session]], None, None]:
    """
    Create an isolated temporary schema inside the dedicated `citilap_test_*` PostgreSQL DB,
    seed accounts/groups/STOP_ALL=FALSE in strict FK order, yield (engine, SessionFactory),
    and drop ONLY the temporary schema on teardown (never drops the database).
    """
    pg_url = _validated_postgres_test_url()
    schema_name = f"citilap_pgtest_{uuid.uuid4().hex[:12]}"

    admin_engine = create_engine(
        pg_url,
        future=True,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError:
        admin_engine.dispose()
        pytest.skip("PostgreSQL test server unreachable (Needs-validation on PostgreSQL).")

    # Schema creation runs outside OperationalError skip guard so permission/SQL errors fail loudly
    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    test_engine = create_engine(
        pg_url,
        future=True,
        pool_pre_ping=True,
        pool_size=6,
        max_overflow=4,
        connect_args={"connect_timeout": 3},
    )

    @event.listens_for(test_engine, "connect")
    def _configure_connection(dbapi_conn: Any, _conn_record: Any) -> None:
        cur = dbapi_conn.cursor()
        try:
            cur.execute(f'SET search_path TO "{schema_name}"')
            cur.execute("SET lock_timeout TO '5s'")
            cur.execute("SET statement_timeout TO '10s'")
        finally:
            cur.close()
        if not getattr(dbapi_conn, "autocommit", False):
            dbapi_conn.commit()

    try:
        Base.metadata.create_all(bind=test_engine)
        SessionFactory = sessionmaker(
            bind=test_engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        with SessionFactory() as seed:
            ensure_stop_all_flag_bootstrapped(seed, default_value="FALSE")
            seed.add_all(
                [
                    Account(
                        id="acc_sale_1",
                        name="PG Sale 1",
                        persona_id="sale_1",
                        channel_type=ChannelType.PERSONAL.value,
                        chatwoot_inbox_id=101,
                        group_mode=GroupMode.AI_AUTO.value,
                        messenger_mode=MessengerMode.AI_AUTO.value,
                        stop_flag=False,
                        status=AccountStatus.ACTIVE.value,
                        max_comments_per_hour=3,
                        max_comments_per_day=8,
                        max_posts_per_day=2,
                        min_action_gap_seconds=0,
                    ),
                    Account(
                        id="acc_sale_2",
                        name="PG Sale 2",
                        persona_id="sale_2",
                        channel_type=ChannelType.PERSONAL.value,
                        chatwoot_inbox_id=102,
                        group_mode=GroupMode.AI_AUTO.value,
                        messenger_mode=MessengerMode.AI_AUTO.value,
                        stop_flag=False,
                        status=AccountStatus.ACTIVE.value,
                        max_comments_per_hour=3,
                        max_comments_per_day=8,
                        max_posts_per_day=2,
                        min_action_gap_seconds=0,
                    ),
                ]
            )
            seed.flush()
            seed.add_all(
                [
                    FacebookGroup(
                        id="grp_pg_1",
                        fb_group_id="fb_grp_pg_1",
                        name="PG Group 1",
                        allow_comment=True,
                        allow_post=True,
                        assigned_account_id="acc_sale_1",
                    ),
                    FacebookGroup(
                        id="grp_pg_2",
                        fb_group_id="fb_grp_pg_2",
                        name="PG Group 2",
                        allow_comment=True,
                        allow_post=True,
                        assigned_account_id="acc_sale_2",
                    ),
                ]
            )
            seed.commit()

        yield test_engine, SessionFactory
    finally:
        test_engine.dispose()
        try:
            with admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        finally:
            admin_engine.dispose()


def test_pg_stale_resume_after_second_stop(pg_session_factory):
    from app.api.routes_ops import global_realtime_state_endpoint
    from app.core.engine import set_stop_all, stop_all_state

    _, sessions = pg_session_factory
    with sessions() as first, sessions() as second:
        set_stop_all(first, True)
        before = global_realtime_state_endpoint(db=second, scope="badges")
        assert before["stop_all"] and before["stop_version"]
        set_stop_all(first, True)
        with pytest.raises(ValueError, match="STOP_ALL_CHANGED"):
            set_stop_all(second, False, expected_version=before["stop_version"])
        second.rollback()
        current = global_realtime_state_endpoint(db=second)
        assert current["stop_all"] and current["badges"] == before["badges"]
        set_stop_all(second, False, expected_version=current["stop_version"])
        assert not stop_all_state(first)[0]


def test_pg_conflicting_manual_resolutions_have_one_winner(pg_session_factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi import HTTPException, Request

    from app.api.auth import CSRF_COOKIE_NAME, issue_csrf_token
    from app.api.routes_ops import resolve_uncertain_task_endpoint
    from app.config import settings
    from app.core.models import AuditLog, OutboundDispatch

    _, sessions = pg_session_factory
    monkeypatch.setattr(settings, "admin_api_token", "test-resolution")
    csrf = issue_csrf_token(settings.admin_api_token)
    with sessions() as db:
        db.add(Task(id="unclear", account_id="acc_sale_1", type="MESSENGER_SEND", status="UNCERTAIN",
                    lease_generation=2, idempotency_key="unclear"))
        db.flush()
        db.add(OutboundDispatch(dispatch_id="out", task_id="unclear", channel_type="PERSONAL",
                                account_id="acc_sale_1", source_id="br:out", delivery_status="uncertain"))
        db.commit()
    barrier = threading.Barrier(2)

    def decide(result):
        req = Request({"type": "http", "method": "POST", "path": "/api/tasks/unclear/resolve-uncertain", "headers": [
            (b"cookie", f"{CSRF_COOKIE_NAME}={csrf}".encode()),
        ]})
        with sessions() as db:
            barrier.wait(timeout=5)
            try:
                return resolve_uncertain_task_endpoint(
                    req, "unclear", result, "UNCERTAIN", 2, external_msg_id="receipt" if result == "SUCCEEDED" else "", redirect_to="/system", csrf_token=csrf, db=db,
                ).status_code
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(decide, ["SUCCEEDED", "FAILED"])) == [303, 409]
    with sessions() as db:
        winner = db.get(Task, "unclear").status
        assert db.query(AuditLog).filter_by(task_id="unclear").one().result == winner
        assert db.get(OutboundDispatch, "out").delivery_status == {"SUCCEEDED": "sent", "FAILED": "failed"}[winner]


def test_pg_private_reply_single_attempt_after_timeout(pg_session_factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi import HTTPException

    from app.api.routes_ops import _send_private_comment_reply
    from app.core.models import Message, SenderOrigin

    _, sessions = pg_session_factory
    with sessions() as db:
        db.add(Conversation(id="thread", account_id="acc_sale_1", channel_type="FANPAGE",
                            external_thread_id="meta_cmt:page:post"))
        db.flush()
        db.add(Message(id="comment", account_id="acc_sale_1", channel_type="FANPAGE",
                       conversation_id="thread", external_msg_id="ext", sender_origin=SenderOrigin.CUSTOMER.value))
        db.commit()
    calls = []
    barrier = threading.Barrier(2)

    def timeout(db, **kw):
        calls.append(kw["comment_id"])
        raise TimeoutError

    monkeypatch.setattr("app.connectors.meta_graph.fb_page_private_reply_comment", timeout)

    def send():
        with sessions() as db:
            conv = db.get(Conversation, "thread")
            barrier.wait(timeout=5)
            try:
                return _send_private_comment_reply(db, conv, "comment", "page", "test")["uncertain"]
            except HTTPException as exc:
                assert exc.status_code == 409
                return False

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [False, True]
    with sessions() as db:
        assert db.get(AccountLock, "acc_sale_1").lock_owner is None
        assert db.query(Task).filter_by(conversation_id="thread").one().status == "UNCERTAIN"
        with pytest.raises(HTTPException) as exc:
            _send_private_comment_reply(db, db.get(Conversation, "thread"), "comment", "page", "test")
        assert exc.value.status_code == 409
    assert calls == ["ext"]


def test_pg_acquire_account_lock_absent_row_race(
    pg_session_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    _eng, SessionFactory = pg_session_factory
    barrier = threading.Barrier(2)
    results: list[Any] = []
    errors: list[Exception] = []

    def _worker(worker_id: str) -> None:
        with SessionFactory() as sess:
            try:
                barrier.wait(timeout=5)
                res = acquire_account_lock(sess, "acc_sale_1", worker_id, ttl_seconds=30)
                results.append(res)
            except Exception as exc:
                errors.append(exc)

    t1 = threading.Thread(target=_worker, args=("pg_w1",))
    t2 = threading.Thread(target=_worker, args=("pg_w2",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not t1.is_alive() and not t2.is_alive()
    assert not errors
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0].lock_generation == 1
    with SessionFactory() as verify:
        row = verify.get(AccountLock, "acc_sale_1")
        assert row is not None
        assert row.lock_owner == winners[0].lock_owner
        assert row.lock_generation == 1


def test_pg_quota_and_author_reservation_concurrency(
    pg_session_factory: tuple[Engine, sessionmaker[Session]],
    catalog_fixture: CatalogAdapter,
) -> None:
    _eng, SessionFactory = pg_session_factory
    snap = catalog_fixture.get_snapshot()
    sku_fp = snap.items_by_sku["CL-DL-5420-01"].commercial_fingerprint()
    valid_refs_json = json.dumps(["CL-DL-5420-01"])
    valid_snap_json = json.dumps({"CL-DL-5420-01": sku_fp})

    # Part A: Two concurrent GROUP_COMMENT dispatches on acc_sale_1 with max_comments_per_hour=1
    with SessionFactory() as setup:
        acc1 = setup.get(Account, "acc_sale_1")
        assert acc1 is not None
        acc1.max_comments_per_hour = 1
        acc1.min_action_gap_seconds = 0
        for idx in (1, 2):
            dp = DiscoveredPost(
                id=f"dp_q_{idx}",
                fb_post_id=f"P_Q_{idx}",
                group_id="grp_pg_1",
                author_id=f"auth_q_{idx}",
                author_name=f"Quota User {idx}",
                content_text="Tìm máy Dell",
                assigned_account_id="acc_sale_1",
            )
            setup.add(dp)
            setup.flush()
            t = Task(
                id=f"tsk_q_{idx}",
                account_id="acc_sale_1",
                discovered_post_id=dp.id,
                origin=TaskOrigin.AI.value,
                type=TaskType.GROUP_COMMENT.value,
                idempotency_key=f"comment:P_Q_{idx}",
                status=TaskStatus.PENDING.value,
                payload_json=json.dumps({"group_id": "grp_pg_1", "fb_post_id": f"P_Q_{idx}", "author_id": f"auth_q_{idx}"}),
                referenced_skus_json=valid_refs_json,
                catalog_snapshot_json=valid_snap_json,
                expected_policy_v=catalog_fixture.policy_version,
            )
            setup.add(t)
        setup.commit()

        lock1 = acquire_account_lock(setup, "acc_sale_1", "w_pg_q", ttl_seconds=30)
        assert lock1 is not None
        lease1 = lease_next_task(setup, "acc_sale_1", "w_pg_q", lease_seconds=30)
        lease2 = lease_next_task(setup, "acc_sale_1", "w_pg_q", lease_seconds=30)
        assert lease1 is not None and lease2 is not None

    q_barrier = threading.Barrier(2)
    q_outcomes: list[tuple[bool, str]] = []
    q_errors: list[Exception] = []

    def _dispatch_quota(task_id: str, lease_gen: int) -> None:
        validator = catalog_fixture.make_task_validator()
        with SessionFactory() as sess:
            try:
                q_barrier.wait(timeout=5)
                res = authorize_dispatch(
                    sess,
                    task_id=task_id,
                    worker_id="w_pg_q",
                    task_lease_generation=lease_gen,
                    account_lock_generation=lock1.lock_generation,
                    pre_send_catalog_validator=validator,
                )
                q_outcomes.append(res)
            except Exception as exc:
                q_errors.append(exc)

    th_q1 = threading.Thread(target=_dispatch_quota, args=(lease1.task_id, lease1.lease_generation))
    th_q2 = threading.Thread(target=_dispatch_quota, args=(lease2.task_id, lease2.lease_generation))
    th_q1.start()
    th_q2.start()
    th_q1.join(timeout=10)
    th_q2.join(timeout=10)

    assert not th_q1.is_alive() and not th_q2.is_alive()
    assert not q_errors
    assert sum(1 for ok, _ in q_outcomes if ok) == 1
    assert any("HOURLY_COMMENT_LIMIT_REACHED" in r for ok, r in q_outcomes if not ok)

    # Part B: Two accounts concurrently racing to reserve the SAME AuthorLead row (initially absent)
    with SessionFactory() as setup:
        acc1 = setup.get(Account, "acc_sale_1")
        assert acc1 is not None
        acc1.max_comments_per_hour = 5
        dp_a = DiscoveredPost(
            id="dp_shared_a",
            fb_post_id="P_SHARED_A",
            group_id="grp_pg_1",
            author_id="shared_pg_author",
            author_name="Shared Lead",
            content_text="Tìm máy",
            assigned_account_id="acc_sale_1",
        )
        dp_b = DiscoveredPost(
            id="dp_shared_b",
            fb_post_id="P_SHARED_B",
            group_id="grp_pg_2",
            author_id="shared_pg_author",
            author_name="Shared Lead",
            content_text="Tìm máy",
            assigned_account_id="acc_sale_2",
        )
        setup.add_all([dp_a, dp_b])
        setup.flush()
        t_a = Task(
            id="tsk_shared_a",
            account_id="acc_sale_1",
            discovered_post_id=dp_a.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            idempotency_key="comment:P_SHARED_A",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"group_id": "grp_pg_1", "fb_post_id": "P_SHARED_A", "author_id": "shared_pg_author"}),
            referenced_skus_json=valid_refs_json,
            catalog_snapshot_json=valid_snap_json,
            expected_policy_v=catalog_fixture.policy_version,
        )
        t_b = Task(
            id="tsk_shared_b",
            account_id="acc_sale_2",
            discovered_post_id=dp_b.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            idempotency_key="comment:P_SHARED_B",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps({"group_id": "grp_pg_2", "fb_post_id": "P_SHARED_B", "author_id": "shared_pg_author"}),
            referenced_skus_json=valid_refs_json,
            catalog_snapshot_json=valid_snap_json,
            expected_policy_v=catalog_fixture.policy_version,
        )
        setup.add_all([t_a, t_b])
        setup.commit()

        lock_a = acquire_account_lock(setup, "acc_sale_1", "w_pg_q", ttl_seconds=30)
        lock_b = acquire_account_lock(setup, "acc_sale_2", "w_pg_2", ttl_seconds=30)
        assert lock_a is not None and lock_b is not None
        lease_a = lease_next_task(setup, "acc_sale_1", "w_pg_q", lease_seconds=30)
        lease_b = lease_next_task(setup, "acc_sale_2", "w_pg_2", lease_seconds=30)
        assert lease_a is not None and lease_b is not None

    a_barrier = threading.Barrier(2)
    a_outcomes: list[tuple[bool, str]] = []
    a_errors: list[Exception] = []

    def _dispatch_author(task_id: str, worker_id: str, lease_gen: int, lock_gen: int) -> None:
        validator = catalog_fixture.make_task_validator()
        with SessionFactory() as sess:
            try:
                a_barrier.wait(timeout=5)
                res = authorize_dispatch(
                    sess,
                    task_id=task_id,
                    worker_id=worker_id,
                    task_lease_generation=lease_gen,
                    account_lock_generation=lock_gen,
                    pre_send_catalog_validator=validator,
                )
                a_outcomes.append(res)
            except Exception as exc:
                a_errors.append(exc)

    th_a = threading.Thread(
        target=_dispatch_author,
        args=(lease_a.task_id, "w_pg_q", lease_a.lease_generation, lock_a.lock_generation),
    )
    th_b = threading.Thread(
        target=_dispatch_author,
        args=(lease_b.task_id, "w_pg_2", lease_b.lease_generation, lock_b.lock_generation),
    )
    th_a.start()
    th_b.start()
    th_a.join(timeout=10)
    th_b.join(timeout=10)

    assert not th_a.is_alive() and not th_b.is_alive()
    assert not a_errors
    assert sum(1 for ok, _ in a_outcomes if ok) == 1
    assert any("AUTHOR_RECENTLY_CONTACTED_BY_" in r for ok, r in a_outcomes if not ok)
    with SessionFactory() as verify:
        lead = verify.get(AuthorLead, "shared_pg_author")
        assert lead is not None and lead.total_interactions == 1


def test_pg_takeover_and_stop_all_vs_authorize_dispatch(
    pg_session_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    eng, SessionFactory = pg_session_factory

    with SessionFactory() as setup:
        conv = Conversation(
            id="conv_pg_race",
            channel_type=ChannelType.PERSONAL.value,
            account_id="acc_sale_2",
            external_thread_id="th_pg_race",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
        )
        setup.add(conv)
        setup.flush()
        t_ho = Task(
            id="tsk_pg_ho",
            account_id="acc_sale_2",
            conversation_id=conv.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="msg:conv_pg_race:1",
            status=TaskStatus.PENDING.value,
            expected_handoff_v=1,
            expected_context_v=1,
            expected_policy_v="policy_v1.0",
        )
        setup.add(t_ho)
        setup.commit()
        lock = acquire_account_lock(setup, "acc_sale_2", "w_pg_ho", ttl_seconds=30)
        assert lock is not None
        lease = lease_next_task(setup, "acc_sale_2", "w_pg_ho", lease_seconds=30)
        assert lease is not None

    # Part A: Operator holds Conversation FOR UPDATE; authorizer acquires Account lock then blocks on Conversation
    conv_locked = threading.Event()
    auth_entering_conv = threading.Event()
    auth_done = threading.Event()
    auth_tid: dict[str, int | None] = {"id": None}
    auth_result: list[tuple[bool, str]] = []
    errors: list[Exception] = []

    def _on_before_conv(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _executemany: bool
    ) -> None:
        if threading.get_ident() != auth_tid["id"]:
            return
        upper = statement.upper()
        if "FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper:
            auth_entering_conv.set()

    event.listen(eng, "before_cursor_execute", _on_before_conv)
    try:
        def _run_auth_ho() -> None:
            auth_tid["id"] = threading.get_ident()
            with SessionFactory() as sess:
                try:
                    conv_locked.wait(timeout=5)
                    res = authorize_dispatch(
                        sess,
                        task_id=lease.task_id,
                        worker_id="w_pg_ho",
                        task_lease_generation=lease.lease_generation,
                        account_lock_generation=lock.lock_generation,
                    )
                    auth_result.append(res)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    auth_done.set()

        th = threading.Thread(target=_run_auth_ho)
        th.start()
        with SessionFactory() as op_sess:
            locked_conv = op_sess.execute(
                select(Conversation).where(Conversation.id == "conv_pg_race").with_for_update()
            ).scalar_one()
            assert locked_conv.id == "conv_pg_race"
            conv_locked.set()
            assert auth_entering_conv.wait(timeout=5)
            assert not auth_done.is_set()
            commit_takeover(op_sess, conversation_id="conv_pg_race", actor="pg_human")
        th.join(timeout=10)
    finally:
        event.remove(eng, "before_cursor_execute", _on_before_conv)

    assert not th.is_alive()
    assert not errors
    assert len(auth_result) == 1 and auth_result[0][0] is False

    # Part B: Operator holds SystemFlag("STOP_ALL") FOR UPDATE and flips to TRUE while authorizer waits
    with SessionFactory() as setup:
        t_stop = Task(
            id="tsk_pg_stop",
            account_id="acc_sale_1",
            origin=TaskOrigin.HUMAN.value,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="msg:pg_stop:1",
            status=TaskStatus.PENDING.value,
        )
        setup.add(t_stop)
        setup.commit()
        lock_s = acquire_account_lock(setup, "acc_sale_1", "w_pg_stop", ttl_seconds=30)
        assert lock_s is not None
        lease_s = lease_next_task(setup, "acc_sale_1", "w_pg_stop", lease_seconds=30)
        assert lease_s is not None

    stop_locked = threading.Event()
    auth_entering_stop = threading.Event()
    stop_auth_done = threading.Event()
    stop_tid: dict[str, int | None] = {"id": None}
    stop_auth_result: list[tuple[bool, str]] = []
    stop_errors: list[Exception] = []

    def _on_before_stop(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _executemany: bool
    ) -> None:
        if threading.get_ident() != stop_tid["id"]:
            return
        upper = statement.upper()
        if "FROM SYSTEM_FLAGS" in upper and "FOR SHARE" in upper:
            auth_entering_stop.set()

    event.listen(eng, "before_cursor_execute", _on_before_stop)
    try:
        def _run_auth_stop() -> None:
            stop_tid["id"] = threading.get_ident()
            with SessionFactory() as sess:
                try:
                    stop_locked.wait(timeout=5)
                    res = authorize_dispatch(
                        sess,
                        task_id=lease_s.task_id,
                        worker_id="w_pg_stop",
                        task_lease_generation=lease_s.lease_generation,
                        account_lock_generation=lock_s.lock_generation,
                    )
                    stop_auth_result.append(res)
                except Exception as exc:
                    stop_errors.append(exc)
                finally:
                    stop_auth_done.set()

        th_stop = threading.Thread(target=_run_auth_stop)
        th_stop.start()
        with SessionFactory() as op_sess:
            flag = op_sess.execute(
                select(SystemFlag).where(SystemFlag.key == "STOP_ALL").with_for_update()
            ).scalar_one()
            flag.value = "TRUE"
            flag.updated_at = utcnow()
            stop_locked.set()
            assert auth_entering_stop.wait(timeout=5)
            assert not stop_auth_done.is_set()
            op_sess.commit()
        th_stop.join(timeout=10)
    finally:
        event.remove(eng, "before_cursor_execute", _on_before_stop)

    assert not th_stop.is_alive()
    assert not stop_errors
    assert stop_auth_result == [(False, "STOP_ALL_ACTIVE")]


def test_pg_no_deadlock_between_authorize_dispatch_and_sync_account_fk(
    pg_session_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    """
    Deterministic Account-FK vs Conversation lock-order test (no time.sleep):
      1. Connection 1 (sync) locks Conversation FOR UPDATE and signals `conv_locked`.
      2. Connection 2 (authorize_dispatch) acquires Account FOR NO KEY UPDATE; SQLAlchemy
         `after_cursor_execute` fires `account_lock_acquired`, then `before_cursor_execute`
         for Conversation FOR UPDATE fires `auth_entering_conv` right as it heads into the
         blocked Conversation lock.
      3. Connection 1 waits on both Events, then INSERTs a Task referencing Account FK
         (acquiring Account FOR KEY SHARE) and commits.
    Must complete with ZERO DeadlockDetected because FOR NO KEY UPDATE is compatible with FOR KEY SHARE.
    """
    eng, SessionFactory = pg_session_factory

    with SessionFactory() as setup:
        conv = Conversation(
            id="conv_pg_fk",
            channel_type=ChannelType.FANPAGE.value,
            account_id="acc_sale_2",
            external_thread_id="th_pg_fk",
            handoff_state=HandoffState.AI_AUTO.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
        )
        setup.add(conv)
        setup.flush()
        t_existing = Task(
            id="tsk_pg_fk_auth",
            account_id="acc_sale_2",
            conversation_id=conv.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            idempotency_key="msg:conv_pg_fk:1",
            status=TaskStatus.PENDING.value,
            expected_handoff_v=1,
            expected_context_v=1,
            expected_policy_v="policy_v1.0",
        )
        setup.add(t_existing)
        setup.commit()
        lock = acquire_account_lock(setup, "acc_sale_2", "w_pg_fk", ttl_seconds=30)
        assert lock is not None
        lease = lease_next_task(setup, "acc_sale_2", "w_pg_fk", lease_seconds=30)
        assert lease is not None

    conv_locked = threading.Event()
    account_lock_acquired = threading.Event()
    auth_entering_conv = threading.Event()
    auth_tid: dict[str, int | None] = {"id": None}
    auth_errors: list[Exception] = []
    auth_outcomes: list[tuple[bool, str]] = []

    def _on_after_account_lock(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _executemany: bool
    ) -> None:
        if threading.get_ident() != auth_tid["id"]:
            return
        upper = statement.upper()
        if "FROM ACCOUNTS" in upper and "FOR NO KEY UPDATE" in upper:
            account_lock_acquired.set()

    def _on_before_conv_lock(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _executemany: bool
    ) -> None:
        if threading.get_ident() != auth_tid["id"]:
            return
        upper = statement.upper()
        if "FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper:
            auth_entering_conv.set()

    event.listen(eng, "after_cursor_execute", _on_after_account_lock)
    event.listen(eng, "before_cursor_execute", _on_before_conv_lock)
    try:
        def _run_authorize() -> None:
            auth_tid["id"] = threading.get_ident()
            with SessionFactory() as sess:
                try:
                    conv_locked.wait(timeout=5)
                    res = authorize_dispatch(
                        sess,
                        task_id=lease.task_id,
                        worker_id="w_pg_fk",
                        task_lease_generation=lease.lease_generation,
                        account_lock_generation=lock.lock_generation,
                    )
                    auth_outcomes.append(res)
                except Exception as exc:
                    auth_errors.append(exc)

        th_auth = threading.Thread(target=_run_authorize)
        th_auth.start()

        with SessionFactory() as sync_sess:
            locked_conv = sync_sess.execute(
                select(Conversation).where(Conversation.id == "conv_pg_fk").with_for_update()
            ).scalar_one()
            assert locked_conv.id == "conv_pg_fk"
            conv_locked.set()
            assert account_lock_acquired.wait(timeout=5)
            assert auth_entering_conv.wait(timeout=5)
            # INSERT Task referencing accounts(id) acquires Account FOR KEY SHARE; must NOT deadlock
            sync_sess.add(
                Task(
                    id="tsk_pg_fk_inserted",
                    account_id="acc_sale_2",
                    conversation_id="conv_pg_fk",
                    origin=TaskOrigin.AI.value,
                    type=TaskType.MESSENGER_SEND.value,
                    idempotency_key="msg:conv_pg_fk:inserted_during_lock",
                    status=TaskStatus.PENDING.value,
                    created_at=utcnow(),
                )
            )
            sync_sess.commit()

        th_auth.join(timeout=10)
    finally:
        event.remove(eng, "after_cursor_execute", _on_after_account_lock)
        event.remove(eng, "before_cursor_execute", _on_before_conv_lock)

    assert not th_auth.is_alive()
    assert not auth_errors
    assert len(auth_outcomes) == 1


@pytest.mark.parametrize("autonomous_send", [True, False])
def test_postgres_care_force_serializes(pg_session_factory, autonomous_send):
    from test_ci08a_care_queue_truth import test_concurrent_care_force_creates_one_dispatch as check

    _engine, factory = pg_session_factory
    with factory() as session:
        check(session, autonomous_send)


def test_postgres_care_cancel_and_force_serialize(pg_session_factory):
    from test_ci08b_care_cancel_dispatch import test_cancel_and_force_queue_serialize_without_leaving_pending_dispatch as check

    _engine, factory = pg_session_factory
    with factory() as session:
        check(session)


def test_pg_hunt_to_won(pg_session_factory, catalog_fixture):
    from test_hunting_journey import check_hunt_to_won

    with pg_session_factory[1]() as db:
        check_hunt_to_won(db, "grp_pg_1", catalog_fixture)


@pytest.mark.parametrize("same_post", [True, False])
def test_pg_shared_opportunity_has_one_owner(pg_session_factory, catalog_fixture, monkeypatch, same_post):
    from concurrent.futures import ThreadPoolExecutor

    from app.content.guardrail import seed_default_templates
    from app.hunting import cases
    from app.transport import FacebookGroupPipeline

    factory = pg_session_factory[1]
    with factory() as db:
        seed_default_templates(db)
        db.get(FacebookGroup, "grp_pg_1").assigned_account_id = None
        db.commit()

    barrier = threading.Barrier(2, timeout=10)
    claim = cases.claim

    def simultaneous_claim(*args, **kwargs):
        barrier.wait()
        return claim(*args, **kwargs)

    monkeypatch.setattr(cases, "claim", simultaneous_claim)

    def scan(sale):
        with factory() as db:
            FacebookGroupPipeline(catalog_adapter=catalog_fixture).process_scanned_post(
                db, group_id="grp_pg_1", account_id=f"acc_sale_{sale}",
                fb_post_id="111222333" if same_post else f"11122233{sale}",
                author_id="798123456", author_name="An",
                content_text="Cần mua laptop văn phòng tầm 11 triệu học kế toán",
                created_timestamp=int(utcnow().timestamp()) - 120,
            )

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(scan, [1, 2]))
    with factory() as db:
        task = db.query(Task).filter_by(type="GROUP_COMMENT").one()
        posts = db.query(DiscoveredPost).all()
        assert len(posts) == (1 if same_post else 2)
        assert {p.assigned_account_id for p in posts} == {task.account_id}
        assert [p.id for p in posts if p.status == "NEW"] == [task.discovered_post_id]


@pytest.mark.parametrize("change", ["new_message", "takeover", "stop", "new_lease"])
def test_pg_parallel_inbox_discards_stale_completions(pg_session_factory, catalog_fixture, monkeypatch, change):
    """Two independent sessions must be able to change the thread while the LLM is blocked."""
    from concurrent.futures import ThreadPoolExecutor

    from app.ai.client import StatelessAIOrchestrator
    from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation
    from app.brain.customer_profiles import get_customer_profile_context
    from app.config import settings
    from app.core.worker import AccountWorkerOrchestrator

    _, factory = pg_session_factory
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    calls, sends = [], []
    started, resume = threading.Event(), threading.Event()

    def generate(self, session, **kw):
        calls.append(kw["customer_text"])
        started.set()
        assert resume.wait(10)
        return True, {"reply_text": "Tin cũ", "updated_customer_context": "Không lưu"}, "ok"

    monkeypatch.setattr(StatelessAIOrchestrator, "execute_autonomous_chat_reply", generate)
    monkeypatch.setattr("app.connectors.meta_graph.fb_page_send_messenger_reply", lambda *a, **kw: sends.append(kw))
    with factory() as db:
        conv = Conversation(id="parallel", channel_type="FANPAGE", account_id="acc_sale_1",
                            external_thread_id="meta_msg:example:123", handoff_state="AI_AUTO",
                            sync_state="READY", context_version=1, handoff_version=1)
        db.add(conv)
        db.commit()
        tid = trigger_ai_for_inbound_conversation(db, conversation_id=conv.id, customer_text="Tin đầu", commit=True)["task_id"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(worker.process_connector_conversations_parallel, factory)
        try:
            assert started.wait(6)
            with factory() as db:
                assert db.get(AccountLock, "acc_sale_1") is None
                task = db.get(Task, tid)
                assert task.status == "LEASED"
                if change == "takeover":
                    commit_takeover(db, conversation_id="parallel", actor="sale")
                elif change == "new_message":
                    db.get(Conversation, "parallel").context_version += 1
                    db.commit()
                    trigger_ai_for_inbound_conversation(db, conversation_id="parallel", customer_text="Tin sau", commit=True)
                    assert worker.process_connector_conversations_parallel(factory)["prepared"] == 0
                elif change == "new_lease":
                    task.lease_owner = "other"
                    task.lease_generation += 1
                    db.commit()
                else:
                    db.get(SystemFlag, "STOP_ALL").value = "TRUE"
                    db.commit()
        finally:
            resume.set()
        result = job.result(timeout=10)
        assert result["prepared"] == result["dispatched"] == 0
    with factory() as db:
        task = db.get(Task, tid)
        assert task.status == ("LEASED" if change == "new_lease" else "CANCELLED_STALE")
        assert "text" not in json.loads(task.payload_json)
        assert calls == ["Tin đầu"] and not sends
        assert not get_customer_profile_context(db, "parallel")
        if change == "new_message":
            assert db.query(Task).filter_by(status="PENDING", conversation_id="parallel").count() == 1


def test_pg_parallel_inbox_100_customers(pg_session_factory, tmp_path, monkeypatch):
    from test_token_optimized_parallel_architecture import check_parallel_load

    _, factory = pg_session_factory
    check_parallel_load(factory, 100, tmp_path, monkeypatch, delay=3)


@pytest.mark.parametrize("count", [1, 5, 10, 50])
@pytest.mark.parametrize("pool", ["", "draft-a,draft-b"], ids=["primary", "pool"])
def test_pg_draft_ramp(pg_session_factory, catalog_fixture, monkeypatch, count, pool):
    import json
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from app.ai.client import StatelessAIOrchestrator
    from app.autosale.inbox_pro import trigger_ai_for_inbound_conversation
    from app.config import settings
    from app.core.kpi import compute_business_kpi_report
    from app.core.models import AuditLog, Conversation, Message, Task

    _, factory = pg_session_factory
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    monkeypatch.setattr(settings, "ninerouter_api_key", "offline")
    monkeypatch.setattr(settings, "ninerouter_select_model", "draft-a")
    monkeypatch.setattr(settings, "ninerouter_model_pool", pool)

    def respond(req):
        messages = json.loads(req.content)["messages"]
        latest = json.loads(messages[1]["content"])["customer_latest_message"]
        if len(messages) == 2 and int(latest.split()[-1]) % 2:
            msg = {"tool_calls": [{"id": "q", "type": "function",
                                   "function": {"name": "search_catalog", "arguments": "{}"}}]}
        else:
            msg = {"content": json.dumps({"decision": "reply", "reply_text": "Chào bạn " + latest,
                                          "claims": [{"kind": "non_claim", "text": latest}]})}
        return httpx.Response(200, json={"choices": [{"message": msg}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    monkeypatch.setattr(StatelessAIOrchestrator, "_make_http_client",
                        lambda self: httpx.Client(transport=httpx.MockTransport(respond)))
    with factory() as db:
        for i in range(count):
            cid = f"draft{i}"
            db.add(Conversation(id=cid, account_id="acc_sale_1", channel_type="PERSONAL",
                                external_thread_id=cid, handoff_state="AI_DRAFT", sync_state="READY"))
            db.flush()
            db.add(Message(id=cid, account_id="acc_sale_1", channel_type="PERSONAL", conversation_id=cid,
                           sender_origin="CUSTOMER", external_msg_id=cid, content_text=f"Khách {i}"))
        db.commit()

    def draft(i):
        with factory() as db:
            result = trigger_ai_for_inbound_conversation(db, conversation_id=f"draft{i}", customer_text=f"Khách {i}",
                                                         catalog_adapter=catalog_fixture, background_draft=False, commit=True)
            assert result.get("draft_text") == f"Chào bạn Khách {i}", result

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(draft, range(count)))
    with factory() as db:
        assert db.query(Task).count() == 0
        assert db.query(AuditLog).filter_by(action="WORKFLOW_CHAT_AUTONOMOUS").count() == count
        perf = compute_business_kpi_report(db).chat_performance
        assert perf["direct"]["turns"] == (count + 1) // 2
        if count > 1:
            assert perf["tools"]["turns"] == count // 2
        print("draft", count, pool or "primary", json.dumps(perf))


def test_pg_followup_stop_after_lease(pg_session_factory, catalog_fixture):
    from app.autosale.followups import process_due_followups, schedule_followups_for_conversation
    from app.autosale.reverse_matching import outreach_candidates, outreach_history
    from app.core.models import Message, OutboundDispatch

    _, factory = pg_session_factory
    with factory() as worker, factory() as inbox:
        conv = Conversation(id="pg-follow", channel_type="PERSONAL", account_id="acc_sale_1",
                            external_thread_id="pg-thread", handoff_state="AI_AUTO", sync_state="READY")
        worker.add(conv)
        worker.commit()
        schedule = schedule_followups_for_conversation(worker, conversation_id=conv.id)[0]
        schedule.due_at = utcnow()
        worker.commit()
        process_due_followups(worker, catalog_adapter=catalog_fixture, autonomous_send=True)
        lock = acquire_account_lock(worker, conv.account_id, "w")
        lease = lease_next_task(worker, conv.account_id, "w")
        assert lock and lease
        inbox.add(Message(id="stop", conversation_id=conv.id, account_id=conv.account_id, channel_type="PERSONAL",
                          external_msg_id="stop", sender_origin="CUSTOMER", content_text="Đừng nhắn nữa"))
        inbox.commit()
        assert conv.id not in outreach_history(worker, outreach_candidates(worker).all())
        assert authorize_dispatch(
            worker, task_id=lease.task_id, worker_id="w", task_lease_generation=lease.lease_generation,
            account_lock_generation=lock.lock_generation, pre_send_catalog_validator=catalog_fixture.make_task_validator(),
        ) == (False, "INBOX_V5_STOP")
        assert inbox.get(Task, lease.task_id).status == "CANCELLED_STALE"
        assert inbox.query(OutboundDispatch).filter_by(task_id=lease.task_id).one().delivery_status == "cancelled"


def test_pg_100_customers_duplicate_page_events(pg_session_factory):
    from concurrent.futures import ThreadPoolExecutor

    from app.connectors.meta_graph import claim_page_inbound
    from app.core.models import PageInboundReceipt

    _, factory = pg_session_factory
    with factory() as db:
        db.add_all(Conversation(id=f"v6-{n}", account_id="acc_sale_1", channel_type="FANPAGE",
                                external_thread_id=f"thread-{n}") for n in range(100))
        db.commit()

    def claim(n):
        with factory() as db:
            won = claim_page_inbound(db, "page", f"mid-{n}", f"v6-{n}")
            db.commit()
            return won

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(claim, [i // 2 for i in range(200)])) == 100
    with factory() as db:
        assert db.query(PageInboundReceipt).count() == 100


def test_pg_stale_reader_cannot_clear_manual_unread(pg_session_factory):
    from app.autosale.inbox_pro import mark_conversation_read, mark_conversation_unread

    _, factory = pg_session_factory
    with factory() as reader, factory() as other:
        reader.add(Conversation(id="tabs", account_id="acc_sale_1", channel_type="FANPAGE",
                                external_thread_id="two-tabs", context_version=2))
        reader.commit()
        version = mark_conversation_unread(reader, "tabs", commit=True)["unread_version"]
        mark_conversation_unread(other, "tabs", manual=True, commit=True)
        result = mark_conversation_read(reader, "tabs", expected_context_version=2,
                                        expected_unread_version=version, commit=True)
        assert result["stale"] and result["is_unread"]
