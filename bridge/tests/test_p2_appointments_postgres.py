"""Opt-in D02 appointment parity on disposable PostgreSQL 16."""
from test_p2_appointments import check_reminders
from test_p04_postgres import _assert_real_postgres16
from test_postgres_concurrency import pg_session_factory as pg_session_factory


def test_reminders_on_postgres(pg_session_factory, tmp_path):
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    with factory() as db:
        check_reminders(db, tmp_path)
