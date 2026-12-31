"""Add composite index for account-scoped read-only AI decision counts."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022_ai_agent_decisions_index"
down_revision = "0021_inbox_v2_requests"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_ai_agent_decisions_status_account_target"
TABLE_NAME = "ai_agent_decisions"


def _has_table(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return sa.inspect(op.get_bind()).has_table(name, schema=op.get_context().version_table_schema)


def upgrade() -> None:
    if op.get_context().as_sql or _has_table(TABLE_NAME):
        op.create_index(
            INDEX_NAME,
            TABLE_NAME,
            ["status", "account_id", "target_entity_id"],
            if_not_exists=True,
        )


def downgrade() -> None:
    if op.get_context().as_sql or _has_table(TABLE_NAME):
        op.drop_index(INDEX_NAME, table_name=TABLE_NAME, if_exists=True)
