"""Create post_purchase_care_schedules and sale_qa_audit_reports tables for Phase 3 (v2.3)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0009_retention_and_qa_coach"
down_revision = "0008_customer_phone_identities"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def _ensure_index(table_name: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    if op.get_context().as_sql:
        op.create_index(index_name, table_name, columns, unique=unique)
        return
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    existing_ix = {
        ix.get("name")
        for ix in sa.inspect(bind).get_indexes(table_name, schema=schema)
    }
    if index_name not in existing_ix:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    existing = _existing_tables()

    if "post_purchase_care_schedules" not in existing:
        op.create_table(
            "post_purchase_care_schedules",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("customer_name", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("order_code", sa.String(length=64), nullable=True),
            sa.Column("sku", sa.String(length=64), nullable=True),
            sa.Column("milestone_type", sa.String(length=32), nullable=False),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
            sa.Column("draft_text", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("conversation_id", "milestone_type", name="uq_care_conv_milestone"),
        )
    _ensure_index("post_purchase_care_schedules", "ix_post_purchase_care_schedules_conversation_id", ["conversation_id"])
    _ensure_index("post_purchase_care_schedules", "ix_post_purchase_care_schedules_account_id", ["account_id"])
    _ensure_index("post_purchase_care_schedules", "ix_post_purchase_care_schedules_milestone_type", ["milestone_type"])
    _ensure_index("post_purchase_care_schedules", "ix_post_purchase_care_schedules_due_at", ["due_at"])
    _ensure_index("post_purchase_care_schedules", "ix_post_purchase_care_schedules_status", ["status"])

    if "sale_qa_audit_reports" not in existing:
        op.create_table(
            "sale_qa_audit_reports",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("channel_type", sa.String(length=32), nullable=False, server_default="PERSONAL"),
            sa.Column("customer_name", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("lead_outcome", sa.String(length=32), nullable=False, server_default="QUALIFIED"),
            sa.Column("overall_score", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("first_response_seconds", sa.Integer(), nullable=True),
            sa.Column("checklist_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("missed_opportunities_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("coaching_tip", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("sale_qa_audit_reports", "ix_sale_qa_audit_reports_conversation_id", ["conversation_id"], unique=True)
    _ensure_index("sale_qa_audit_reports", "ix_sale_qa_audit_reports_account_id", ["account_id"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    for tbl in ("sale_qa_audit_reports", "post_purchase_care_schedules"):
        if is_sql or tbl in existing:
            op.drop_table(tbl)
