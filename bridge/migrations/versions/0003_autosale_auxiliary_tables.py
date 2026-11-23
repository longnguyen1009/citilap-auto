"""Create AUTO Sale v2.0 and auxiliary tables (task_schedules, attribution evidence, automation_job_states)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_autosale_auxiliary_tables"
down_revision = "0002_ai_usage_nullable"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def upgrade() -> None:
    existing = _existing_tables()

    if "followup_schedules" not in existing:
        op.create_table(
            "followup_schedules",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "account_id",
                sa.String(length=64),
                sa.ForeignKey("accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("step_number", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="SCHEDULED"),
            sa.Column("draft_text", sa.Text(), nullable=True),
            sa.Column("recommended_skus_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("cancel_reason", sa.String(length=128), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "kb_examples" not in existing:
        op.create_table(
            "kb_examples",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("category", sa.String(length=48), nullable=False, server_default="GENERAL"),
            sa.Column("customer_question", sa.Text(), nullable=False),
            sa.Column("sale_answer", sa.Text(), nullable=False),
            sa.Column("persona_id", sa.String(length=32), nullable=False, server_default="ALL"),
            sa.Column("keywords_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("embedding_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("approved_by", sa.String(length=64), nullable=True),
            sa.Column("is_approved", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("usage_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "account_schedules" not in existing:
        op.create_table(
            "account_schedules",
            sa.Column(
                "account_id",
                sa.String(length=64),
                sa.ForeignKey("accounts.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("work_start_hour", sa.Integer(), nullable=False, server_default="8"),
            sa.Column("work_end_hour", sa.Integer(), nullable=False, server_default="22"),
            sa.Column("break_start_hour", sa.Integer(), nullable=False, server_default="12"),
            sa.Column("break_end_hour", sa.Integer(), nullable=False, server_default="13"),
            sa.Column("golden_hours_csv", sa.String(length=64), nullable=False, server_default="11,12,20,21,22"),
            sa.Column("timezone_offset_hours", sa.Integer(), nullable=False, server_default="7"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "attribution_codes" not in existing:
        op.create_table(
            "attribution_codes",
            sa.Column("code", sa.String(length=32), primary_key=True),
            sa.Column(
                "group_id",
                sa.String(length=64),
                sa.ForeignKey("groups.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "account_id",
                sa.String(length=64),
                sa.ForeignKey("accounts.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "perk_text",
                sa.String(length=256),
                nullable=False,
                server_default="tặng kèm chuột không dây + túi chống sốc",
            ),
            sa.Column("mentions_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("won_orders_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "ai_agent_decisions" not in existing:
        op.create_table(
            "ai_agent_decisions",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("cycle_id", sa.String(length=64), nullable=False),
            sa.Column("tool_name", sa.String(length=64), nullable=False),
            sa.Column("decision_type", sa.String(length=64), nullable=False),
            sa.Column("target_entity_id", sa.String(length=128), nullable=True),
            sa.Column("account_id", sa.String(length=64), nullable=True),
            sa.Column("reasoning", sa.Text(), nullable=False, server_default=""),
            sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("execution_mode", sa.String(length=32), nullable=False, server_default="SEMI_AUTO"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="PROPOSED"),
            sa.Column("result_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        )

    if "task_schedules" not in existing:
        op.create_table(
            "task_schedules",
            sa.Column(
                "task_id",
                sa.String(length=64),
                sa.ForeignKey("tasks.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_task_schedules_due_at", "task_schedules", ["due_at"])

    if "attribution_mentions" not in existing:
        op.create_table(
            "attribution_mentions",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "code",
                sa.String(length=32),
                sa.ForeignKey("attribution_codes.code", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "message_id",
                sa.String(length=64),
                sa.ForeignKey("messages.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_attribution_mentions_code", "attribution_mentions", ["code"])
        op.create_index(
            "ix_attribution_mentions_conversation_id", "attribution_mentions", ["conversation_id"]
        )

    if "attribution_won_orders" not in existing:
        op.create_table(
            "attribution_won_orders",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "code",
                sa.String(length=32),
                sa.ForeignKey("attribution_codes.code", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("order_key", sa.String(length=128), nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("order_code", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_attribution_won_orders_code", "attribution_won_orders", ["code"])
        op.create_index("ix_attribution_won_orders_order_key", "attribution_won_orders", ["order_key"])
        op.create_index(
            "ix_attribution_won_orders_conversation_id", "attribution_won_orders", ["conversation_id"]
        )
        op.create_index("ix_attribution_won_orders_order_code", "attribution_won_orders", ["order_code"])

    if "automation_job_states" not in existing:
        op.create_table(
            "automation_job_states",
            sa.Column("job_name", sa.String(length=64), primary_key=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="IDLE"),
            sa.Column("run_token", sa.String(length=64), nullable=True),
            sa.Column("last_started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("next_due_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    for tbl in (
        "automation_job_states",
        "attribution_won_orders",
        "attribution_mentions",
        "task_schedules",
        "ai_agent_decisions",
        "attribution_codes",
        "account_schedules",
        "kb_examples",
        "followup_schedules",
    ):
        if is_sql or tbl in existing:
            op.drop_table(tbl)
