"""Index inbox history and delivery lookups in cursor order."""
from alembic import op

revision = "0019_inbox_thread_indexes"
down_revision = "0018_inbox_message_semantics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("messages", "tasks"):
        op.create_index(f"ix_{table}_thread_time", table, ["conversation_id", "created_at", "id"], if_not_exists=True)


def downgrade() -> None:
    for table in ("messages", "tasks"):
        op.drop_index(f"ix_{table}_thread_time", table_name=table, if_exists=True)
