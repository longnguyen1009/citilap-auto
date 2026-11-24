"""Create external_connections table for Meta Pages/Messenger/Ads & Zalo Agent MCP."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_connector_tables"
down_revision = "0005_second_brain_profiles"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def _ensure_index(table_name: str, index_name: str, columns: list[str]) -> None:
    if op.get_context().as_sql:
        op.create_index(index_name, table_name, columns)
        return
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    existing_ix = {
        ix.get("name")
        for ix in sa.inspect(bind).get_indexes(table_name, schema=schema)
    }
    if index_name not in existing_ix:
        op.create_index(index_name, table_name, columns)


def upgrade() -> None:
    existing = _existing_tables()
    if "external_connections" not in existing:
        op.create_table(
            "external_connections",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("connector_type", sa.String(length=32), nullable=False),
            sa.Column("label", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("external_id", sa.String(length=128), nullable=True),
            sa.Column(
                "account_id",
                sa.String(length=64),
                sa.ForeignKey("accounts.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("perm_level", sa.String(length=16), nullable=False, server_default="safe"),
            sa.Column("comment_mode", sa.String(length=24), nullable=False, server_default="inbox_only"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="CONNECTED"),
            sa.Column("home_dir", sa.String(length=512), nullable=True),
            sa.Column("credentials_encrypted", sa.Text(), nullable=False, server_default=""),
            sa.Column("meta_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("health_json", sa.Text(), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("external_connections", "ix_external_connections_connector_type", ["connector_type"])
    _ensure_index("external_connections", "ix_external_connections_external_id", ["external_id"])
    _ensure_index("external_connections", "ix_external_connections_account_id", ["account_id"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "external_connections" in existing:
        op.drop_table("external_connections")
