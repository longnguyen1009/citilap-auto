"""Add Inbox v2 lookup evidence, quota and idempotency tables."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021_inbox_v2_requests"
down_revision = "0020_customer_identity_links"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return sa.inspect(op.get_bind()).has_table(name, schema=op.get_context().version_table_schema)


def upgrade() -> None:
    if not _has_table("inbox_phone_lookups"):
        op.create_table(
            "inbox_phone_lookups",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("user_id", sa.String(64), nullable=False),
            sa.Column("session_id", sa.String(64), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=False),
            sa.Column("account_id", sa.String(64), nullable=False),
            sa.Column("connection_id", sa.String(64), nullable=False),
            sa.Column("grants_fingerprint", sa.String(128), nullable=False),
            sa.Column("request_digest", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False),
            sa.Column("uid", sa.String(128), nullable=False),
            sa.Column("display_name", sa.String(200), nullable=False),
            sa.UniqueConstraint("session_id", "request_id", name="uq_inbox_phone_lookup_request"),
        )
    op.create_index("ix_inbox_phone_lookups_user_id", "inbox_phone_lookups", ["user_id"], if_not_exists=True)
    op.create_index("ix_inbox_phone_lookups_expires_at", "inbox_phone_lookups", ["expires_at"], if_not_exists=True)
    if not _has_table("inbox_lookup_quotas"):
        op.create_table(
            "inbox_lookup_quotas",
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.Column("count", sa.Integer(), nullable=False),
        )
    op.create_index("ix_inbox_lookup_quotas_expires_at", "inbox_lookup_quotas", ["expires_at"], if_not_exists=True)
    if not _has_table("inbox_send_requests"):
        op.create_table(
            "inbox_send_requests",
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("user_id", sa.String(64), nullable=False),
            sa.Column("account_id", sa.String(64), nullable=False),
            sa.Column("conversation_id", sa.String(64), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=False),
            sa.Column("digest", sa.String(64), nullable=False),
        )

    op.create_index("ix_inbox_send_requests_scope", "inbox_send_requests", ["user_id", "account_id", "conversation_id"], if_not_exists=True)


def downgrade() -> None:
    # Stop v2 and reconcile the dispatch ledger before any operational downgrade.
    # The original task/dispatch tables and their idempotency keys are untouched.
    for table in ("inbox_send_requests", "inbox_lookup_quotas", "inbox_phone_lookups"):
        if op.get_context().as_sql or _has_table(table):
            op.drop_table(table)
