"""Track the latest bounded reading window per sale and Facebook group."""
import sqlalchemy as sa
from alembic import op

revision = "0013_hunt_progress"
down_revision = "0012_sync_checkpoints"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return sa.inspect(op.get_bind()).has_table(
        "hunt_progress", schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not op.get_context().as_sql and _exists():
        return
    op.create_table(
        "hunt_progress",
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("state", sa.String(64), nullable=False),
        sa.Column("anchor", sa.String(128)),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("events_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_context().as_sql or _exists():
        op.drop_table("hunt_progress")
