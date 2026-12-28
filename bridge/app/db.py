"""Database Engine, Session & Schema Support."""
from __future__ import annotations

import re
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import Pool

from app.config import settings

_PG_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def get_schema_name(db_url: str) -> str | None:
    """Use 'bridge' schema on PostgreSQL and None on SQLite for seamless tests."""
    if db_url.startswith("postgresql"):
        return "bridge"
    return None


def quote_pg_schema(schema: str) -> str:
    """Validate and double-quote a PostgreSQL schema identifier."""
    if not _PG_SCHEMA_RE.match(schema):
        raise ValueError(f"Invalid PostgreSQL schema identifier: {schema!r}")
    return f'"{schema}"'


def get_engine_schema(target_engine: Engine) -> str | None:
    """Resolve the active PostgreSQL schema configured for `target_engine` (None for SQLite)."""
    if target_engine.dialect.name != "postgresql":
        return None
    translate_map = target_engine.get_execution_options().get("schema_translate_map")
    if isinstance(translate_map, Mapping) and None in translate_map:
        mapped = translate_map[None]
        return str(mapped) if mapped else None
    return get_schema_name(str(target_engine.url))


class Base(DeclarativeBase):
    pass


def make_engine(
    db_url: str | None = None,
    *,
    schema: str | None = None,
    poolclass: type[Pool] | None = None,
) -> Engine:
    url = db_url or settings.database_url
    connect_args: dict[str, Any] = {}
    execution_options: dict[str, Any] = {}
    target_schema: str | None = None

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30.0
    else:
        target_schema = schema if schema is not None else get_schema_name(url)
        if target_schema:
            quote_pg_schema(target_schema)
            execution_options["schema_translate_map"] = {None: target_schema}

    if poolclass is not None:
        eng = create_engine(
            url,
            connect_args=connect_args,
            execution_options=execution_options,
            poolclass=poolclass,
            future=True,
            pool_pre_ping=True,
        )
    else:
        eng = create_engine(
            url,
            connect_args=connect_args,
            execution_options=execution_options,
            future=True,
            pool_pre_ping=True,
        )

    if url.startswith("sqlite"):
        is_memory = ":memory:" in url

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection: Any, connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if not is_memory:
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
            cursor.close()
    elif url.startswith("postgresql") and target_schema:
        quoted_schema = quote_pg_schema(target_schema)

        @event.listens_for(eng, "connect")
        def _set_pg_search_path(dbapi_connection: Any, connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"SET search_path TO {quoted_schema}")
            finally:
                cursor.close()
            if not getattr(dbapi_connection, "autocommit", False):
                dbapi_connection.commit()

    return eng


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db(target_engine: Engine | None = None) -> None:
    """Create schema, tables, and fail-closed STOP_ALL bootstrap row if they don't exist."""
    from app.core.engine import ensure_stop_all_flag_bootstrapped

    eng = target_engine or engine
    target_schema = get_engine_schema(eng)
    if eng.dialect.name == "postgresql" and target_schema:
        quoted_schema = quote_pg_schema(target_schema)
        with eng.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quoted_schema}"))
    Base.metadata.create_all(bind=eng)
    from app.core.desk_sync import DeskSyncBase
    import app.autosale.sales_tools  # noqa: F401
    import app.core.desk_collab  # noqa: F401
    import app.core.desk_reads  # noqa: F401
    import app.core.observability_rollout  # noqa: F401

    DeskSyncBase.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="TRUE")


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope(custom_session_factory=None) -> Generator[Session, None, None]:
    factory = custom_session_factory or SessionLocal
    session: Session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
