"""One active hunting case per author with the original scoring explanation."""
import sqlalchemy as sa
from alembic import op

revision = "0015_hunt_cases"
down_revision = "0014_hunt_contexts"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return sa.inspect(op.get_bind()).has_table(
        "hunt_cases", schema=op.get_context().version_table_schema
    )


def upgrade() -> None:
    if not op.get_context().as_sql and _exists():
        return
    op.create_table(
        "hunt_cases",
        sa.Column("fb_post_id", sa.String(128), primary_key=True),
        sa.Column("author_key", sa.String(128), nullable=True, unique=True),
        sa.Column("details_json", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_context().as_sql or _exists():
        op.drop_table("hunt_cases")
