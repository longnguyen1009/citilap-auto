"""Create brain_reasoning_episodes table for autonomous chat-reading & self-reasoning Second Brain."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0011_brain_reasoning_episodes"
down_revision = "0010_conversation_inbox_states"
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

    if "brain_reasoning_episodes" not in existing:
        op.create_table(
            "brain_reasoning_episodes",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("brain_name", sa.String(length=64), nullable=False, server_default="default"),
            sa.Column("trigger_reason", sa.String(length=64), nullable=False, server_default="manual"),
            sa.Column("mode", sa.String(length=24), nullable=False, server_default="auto"),
            sa.Column("conversations_scanned", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("messages_read", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("hypotheses_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("hypotheses_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("playbooks_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("contradictions_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("open_questions_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("vault_paths_written_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("summary_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("git_commit_hash", sa.String(length=64), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="COMPLETED"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("brain_reasoning_episodes", "ix_brain_reasoning_episodes_brain_name", ["brain_name"])
    _ensure_index("brain_reasoning_episodes", "ix_brain_reasoning_episodes_created_at", ["created_at"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    if is_sql or "brain_reasoning_episodes" in existing:
        op.drop_table("brain_reasoning_episodes")
