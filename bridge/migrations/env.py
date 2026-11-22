"""Alembic Environment Configuration for CitiLap Auto Bridge."""
from __future__ import annotations

from collections.abc import Mapping

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection, make_url

from app.config import settings
from app.core.models import Base
from app.db import get_schema_name, make_engine, quote_pg_schema

config = context.config
target_metadata = Base.metadata


def _resolve_database_url() -> str:
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    return configured or settings.database_url


def _resolve_target_schema(
    dialect_name: str,
    *,
    connection: Connection | None = None,
    url: str | None = None,
) -> str | None:
    if dialect_name != "postgresql":
        return None
    if "target_schema" in config.attributes:
        explicit = config.attributes["target_schema"]
        return str(explicit) if explicit else None
    if connection is not None:
        translate_map = connection.get_execution_options().get("schema_translate_map")
        if isinstance(translate_map, Mapping) and None in translate_map:
            mapped = translate_map[None]
            return str(mapped) if mapped else None
    if url is not None:
        return get_schema_name(url)
    return "bridge"


def run_migrations_offline() -> None:
    url = _resolve_database_url()
    dialect_name = make_url(url).get_backend_name()
    target_schema = _resolve_target_schema(dialect_name, url=url)

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=target_schema,
    )
    with context.begin_transaction():
        if target_schema:
            quoted = quote_pg_schema(target_schema)
            context.execute(f"CREATE SCHEMA IF NOT EXISTS {quoted}")
            context.execute(f"SET LOCAL search_path TO {quoted}")
        context.run_migrations()


def _run_online_with_connection(connection: Connection, *, url: str | None = None) -> None:
    dialect_name = connection.dialect.name
    target_schema = _resolve_target_schema(dialect_name, connection=connection, url=url)
    migrating_conn = (
        connection.execution_options(schema_translate_map={None: target_schema})
        if target_schema
        else connection
    )
    context.configure(
        connection=migrating_conn,
        target_metadata=target_metadata,
        version_table_schema=target_schema,
    )
    with context.begin_transaction():
        if target_schema:
            quoted = quote_pg_schema(target_schema)
            migrating_conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quoted}"))
            migrating_conn.execute(text(f"SET LOCAL search_path TO {quoted}"))
        context.run_migrations()


def run_migrations_online() -> None:
    provided_connection: Connection | None = config.attributes.get("connection")
    if provided_connection is not None:
        _run_online_with_connection(provided_connection)
        return

    url = _resolve_database_url()
    explicit_schema = (
        str(config.attributes["target_schema"])
        if "target_schema" in config.attributes and config.attributes["target_schema"]
        else None
    )
    connectable = make_engine(url, schema=explicit_schema, poolclass=pool.NullPool)
    try:
        with connectable.connect() as connection:
            _run_online_with_connection(connection, url=url)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
