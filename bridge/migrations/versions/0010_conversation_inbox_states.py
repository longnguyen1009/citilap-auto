"""Create conversation_inbox_states table for Pancake-style unread tracking & AI_DRAFT persistence (v2.4)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0010_conversation_inbox_states"
down_revision = "0009_retention_and_qa_coach"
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

    if "conversation_inbox_states" not in existing:
        op.create_table(
            "conversation_inbox_states",
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("is_unread", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("unread_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("marked_unread_manually", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("last_read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_customer_message_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ai_draft_text", sa.Text(), nullable=True),
            sa.Column("ai_draft_context_version", sa.Integer(), nullable=True),
            sa.Column("ai_draft_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("conversation_inbox_states", "ix_conversation_inbox_states_is_unread", ["is_unread"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "conversation_inbox_states" in existing:
        op.drop_table("conversation_inbox_states")
