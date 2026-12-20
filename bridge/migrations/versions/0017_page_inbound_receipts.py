"""Deduplicate native Messenger IDs across Page connectors."""
import sqlalchemy as sa
from alembic import op

revision = "0017_page_inbound_receipts"
down_revision = "0016_hunt_replies"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return sa.inspect(op.get_bind()).has_table(
        "page_inbound_receipts", schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not op.get_context().as_sql and _exists():
        return
    op.create_table(
        "page_inbound_receipts",
        sa.Column("event_key", sa.String(64), primary_key=True),
        sa.Column("conversation_id", sa.String(64), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
    )


def downgrade() -> None:
    if op.get_context().as_sql or _exists():
        op.drop_table("page_inbound_receipts")
