"""Create customer_phone_identities table for Unified Customer 360 (v2.2)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_customer_phone_identities"
down_revision = "0007_inbox_pro_tables"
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
    if "customer_phone_identities" not in existing:
        op.create_table(
            "customer_phone_identities",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("phone_norm", sa.String(length=20), nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column(
                "discovered_post_id",
                sa.String(length=64),
                sa.ForeignKey("discovered_posts.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("channel_type", sa.String(length=32), nullable=False, server_default="PERSONAL"),
            sa.Column("source_label", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("customer_name", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("phone_norm", "conversation_id", name="uq_phone_conv"),
        )
    _ensure_index("customer_phone_identities", "ix_customer_phone_identities_phone_norm", ["phone_norm"])
    _ensure_index("customer_phone_identities", "ix_customer_phone_identities_conversation_id", ["conversation_id"])
    _ensure_index("customer_phone_identities", "ix_customer_phone_identities_discovered_post_id", ["discovered_post_id"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "customer_phone_identities" in existing:
        op.drop_table("customer_phone_identities")
