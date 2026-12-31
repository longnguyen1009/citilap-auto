"""Opt-in isolated PostgreSQL 16 parity audit on the same synthetic history."""
import pytest
from check_desk_web_parity import main
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client
from test_p08_history import history as history
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app import db


@pytest.fixture
def db_session(pg_session_factory):
    _, factory = pg_session_factory
    with factory() as session:
        yield session


def test_p08_postgres_snapshot(history, pg_session_factory, monkeypatch, capsys):
    _, factory = pg_session_factory
    monkeypatch.setattr(db, "SessionLocal", factory)
    monkeypatch.setenv("PGOPTIONS", "")
    main()
    assert "Matching Zalo threads, pages, messages 1 2 150" in capsys.readouterr().out
