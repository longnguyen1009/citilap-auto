"""Create Second Brain customer_profiles table (adapted from Javis OS)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_second_brain_profiles"
down_revision = "0004_chatbotx_tables"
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
    if "customer_profiles" not in existing:
        op.create_table(
            "customer_profiles",
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("customer_name", sa.String(length=256), nullable=False, server_default=""),
            sa.Column("profile_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("last_message_id", sa.String(length=64), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("updated_by", sa.String(length=32), nullable=False, server_default="auto"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("customer_profiles", "ix_customer_profiles_account_id", ["account_id"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "customer_profiles" in existing:
        op.drop_table("customer_profiles")
