"""Store per-post source evidence separately from original customer text."""
import sqlalchemy as sa
from alembic import op

revision = "0014_hunt_contexts"
down_revision = "0013_hunt_progress"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return sa.inspect(op.get_bind()).has_table(
        "hunt_contexts", schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not op.get_context().as_sql and _exists():
        return
    op.create_table(
        "hunt_contexts",
        sa.Column("group_id", sa.String(64), sa.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("fb_post_id", sa.String(128), primary_key=True),
        sa.Column("notes_json", sa.Text(), nullable=False),
        sa.Column("review", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_context().as_sql or _exists():
        op.drop_table("hunt_contexts")
