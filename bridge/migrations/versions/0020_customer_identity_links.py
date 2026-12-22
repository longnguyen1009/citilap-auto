"""Add evidence-backed customer_identity_links reference table."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020_customer_identity_links"
down_revision = "0019_inbox_thread_indexes"
branch_labels = None
depends_on = None

_TABLE_NAME = "customer_identity_links"
_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_customer_identity_links_source_conversation_id", ["source_conversation_id"]),
    ("ix_customer_identity_links_target_conversation_id", ["target_conversation_id"]),
    ("ix_customer_identity_links_status", ["status"]),
)


def _has_table(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return sa.inspect(op.get_bind()).has_table(
        name, schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not _has_table(_TABLE_NAME):
        op.create_table(
            _TABLE_NAME,
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column(
                "source_conversation_id",
                sa.String(64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "target_conversation_id",
                sa.String(64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("canonical_pair_key", sa.String(140), nullable=False, unique=True),
            sa.Column("method", sa.String(32), nullable=False),
            sa.Column("confidence", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("evidence_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("status", sa.String(16), nullable=False, server_default="PROPOSED"),
            sa.Column("verified_by", sa.String(64), nullable=True),
            sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    for ix_name, cols in _INDEXES:
        op.create_index(ix_name, _TABLE_NAME, cols, if_not_exists=True)


def downgrade() -> None:
    if op.get_context().as_sql or _has_table(_TABLE_NAME):
        for ix_name, _cols in reversed(_INDEXES):
            op.drop_index(ix_name, table_name=_TABLE_NAME, if_exists=True)
        op.drop_table(_TABLE_NAME)
