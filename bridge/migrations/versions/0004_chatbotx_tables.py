"""Create ChatbotX-inspired enhancement tables (inbound_message_batches, automation_circuit_windows, conversation_sla_states, deal_pipeline_items, deal_pipeline_activities)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_chatbotx_tables"
down_revision = "0003_autosale_auxiliary_tables"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def _ensure_index(table_name: str, index_name: str, columns: list[str]) -> None:
    if op.get_context().as_sql:
        op.create_index(index_name, table_name, columns)
        return
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    existing_ix = {
        ix.get("name")
        for ix in sa.inspect(bind).get_indexes(table_name, schema=schema)
    }
    if index_name not in existing_ix:
        op.create_index(index_name, table_name, columns)


def upgrade() -> None:
    existing = _existing_tables()

    if "inbound_message_batches" not in existing:
        op.create_table(
            "inbound_message_batches",
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("message_ids_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("combined_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="BUFFERING"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(
        "inbound_message_batches",
        "ix_inbound_message_batches_account_id",
        ["account_id"],
    )
    _ensure_index(
        "inbound_message_batches",
        "ix_inbound_message_batches_due_at",
        ["due_at"],
    )
    _ensure_index(
        "inbound_message_batches",
        "ix_inbound_message_batches_status",
        ["status"],
    )

    if "automation_circuit_windows" not in existing:
        op.create_table(
            "automation_circuit_windows",
            sa.Column("window_key", sa.String(length=192), primary_key=True, nullable=False),
            sa.Column("rule_key", sa.String(length=64), nullable=False),
            sa.Column("contact_key", sa.String(length=128), nullable=False),
            sa.Column("run_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("window_seconds", sa.Integer(), nullable=False, server_default="60"),
            sa.Column("limit_value", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("tripped_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_tripped_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(
        "automation_circuit_windows",
        "ix_automation_circuit_windows_rule_key",
        ["rule_key"],
    )
    _ensure_index(
        "automation_circuit_windows",
        "ix_automation_circuit_windows_contact_key",
        ["contact_key"],
    )

    if "conversation_sla_states" not in existing:
        op.create_table(
            "conversation_sla_states",
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("awaiting_human_since", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_human_closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("response_due_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("breaching_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("target_seconds", sa.Integer(), nullable=False, server_default="900"),
            sa.Column("last_response_seconds", sa.Integer(), nullable=True),
            sa.Column("last_sla_met", sa.Boolean(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(
        "conversation_sla_states",
        "ix_conversation_sla_states_account_id",
        ["account_id"],
    )
    _ensure_index(
        "conversation_sla_states",
        "ix_conversation_sla_states_response_due_at",
        ["response_due_at"],
    )

    if "deal_pipeline_items" not in existing:
        op.create_table(
            "deal_pipeline_items",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "discovered_post_id",
                sa.String(length=64),
                sa.ForeignKey("discovered_posts.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("customer_name", sa.String(length=256), nullable=False),
            sa.Column("stage_key", sa.String(length=32), nullable=False, server_default="NEW_LEAD"),
            sa.Column("sku", sa.String(length=64), nullable=True),
            sa.Column("deal_value_vnd", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True),
            sa.Column("stage_entered_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("idempotency_key"),
        )
    _ensure_index(
        "deal_pipeline_items",
        "ix_deal_pipeline_items_conversation_id",
        ["conversation_id"],
    )
    _ensure_index(
        "deal_pipeline_items",
        "ix_deal_pipeline_items_discovered_post_id",
        ["discovered_post_id"],
    )
    _ensure_index(
        "deal_pipeline_items",
        "ix_deal_pipeline_items_account_id",
        ["account_id"],
    )
    _ensure_index(
        "deal_pipeline_items",
        "ix_deal_pipeline_items_stage_key",
        ["stage_key"],
    )

    if "deal_pipeline_activities" not in existing:
        op.create_table(
            "deal_pipeline_activities",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "deal_id",
                sa.String(length=64),
                sa.ForeignKey("deal_pipeline_items.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("actor", sa.String(length=64), nullable=False, server_default="owner_ui"),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("from_stage", sa.String(length=32), nullable=True),
            sa.Column("to_stage", sa.String(length=32), nullable=True),
            sa.Column("detail_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index(
        "deal_pipeline_activities",
        "ix_deal_pipeline_activities_deal_id",
        ["deal_id"],
    )


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    for tbl in (
        "deal_pipeline_activities",
        "deal_pipeline_items",
        "conversation_sla_states",
        "automation_circuit_windows",
        "inbound_message_batches",
    ):
        if is_sql or tbl in existing:
            op.drop_table(tbl)
