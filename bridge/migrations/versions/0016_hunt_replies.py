"""Customer replies and local sales reminders."""
import sqlalchemy as sa
from alembic import op

revision = "0016_hunt_replies"
down_revision = "0015_hunt_cases"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return sa.inspect(op.get_bind()).has_table(
        "hunt_replies", schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not op.get_context().as_sql and _exists():
        return
    op.create_table(
        "hunt_replies",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("post_id", sa.String(64), nullable=False, index=True),
        sa.Column("author_key", sa.String(128), nullable=False, index=True),
        sa.Column("account_id", sa.String(64), nullable=False, index=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_context().as_sql or _exists():
        op.drop_table("hunt_replies")
