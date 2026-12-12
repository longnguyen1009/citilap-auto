"""Create sync_checkpoints table for 7-day startup & incremental omnichannel history sync."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_sync_checkpoints"
down_revision = "0011_brain_reasoning_episodes"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def _ensure_index(table_name: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    if op.get_context().as_sql:
        op.create_index(index_name, table_name, columns, unique=unique)
        return
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    existing_ix = {
        ix.get("name")
        for ix in sa.inspect(bind).get_indexes(table_name, schema=schema)
    }
    if index_name not in existing_ix:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    existing = _existing_tables()

    if "sync_checkpoints" not in existing:
        op.create_table(
            "sync_checkpoints",
            sa.Column("id", sa.String(length=128), primary_key=True, nullable=False),
            sa.Column("source_type", sa.String(length=32), nullable=False),
            sa.Column("target_id", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="IDLE"),
            sa.Column("lookback_days", sa.Integer(), nullable=False, server_default="7"),
            sa.Column("initial_7d_done", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("last_cursor", sa.String(length=512), nullable=True),
            sa.Column("cutoff_since_utc", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("conversations_synced", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("messages_synced", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("sync_checkpoints", "ix_sync_checkpoints_source_type", ["source_type"])
    _ensure_index("sync_checkpoints", "ix_sync_checkpoints_updated_at", ["updated_at"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "sync_checkpoints" in existing:
        op.drop_table("sync_checkpoints")
