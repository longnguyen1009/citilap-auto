"""Store provider-backed chat identity and message content classification."""
import sqlalchemy as sa
from alembic import op

revision = "0018_inbox_message_semantics"
down_revision = "0017_page_inbound_receipts"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("conversation_contexts"):
        op.create_table(
            "conversation_contexts",
            sa.Column("conversation_id", sa.String(64), sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("peer_kind", sa.String(16), nullable=False, server_default="PERSON"),
            sa.Column("thread_type", sa.String(32), nullable=True),
            sa.Column("native_thread_id", sa.String(256), nullable=False, server_default=""),
            sa.Column("display_name", sa.String(256), nullable=False, server_default=""),
            sa.Column("provider", sa.String(32), nullable=False, server_default=""),
            sa.Column("evidence_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if not _has_table("message_contents"):
        op.create_table(
            "message_contents",
            sa.Column("message_id", sa.String(64), sa.ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("content_kind", sa.String(32), nullable=False, server_default="UNKNOWN"),
            sa.Column("media_urls_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("caption_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("sender_id", sa.String(128), nullable=True),
            sa.Column("sender_name", sa.String(256), nullable=True),
            sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        )


def downgrade() -> None:
    if op.get_context().as_sql or _has_table("message_contents"):
        op.drop_table("message_contents")
    if op.get_context().as_sql or _has_table("conversation_contexts"):
        op.drop_table("conversation_contexts")
