"""Initial baseline schema for CitiLap Auto Bridge (05-data-and-contracts.md §1.2 + F1-F5)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_baseline_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("persona_id", sa.String(length=32), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("chatwoot_inbox_id", sa.Integer(), nullable=True),
        sa.Column("group_mode", sa.String(length=32), nullable=False),
        sa.Column("messenger_mode", sa.String(length=32), nullable=False),
        sa.Column("stop_flag", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("profile_dir", sa.String(length=256), nullable=True),
        sa.Column("max_comments_per_hour", sa.Integer(), nullable=False),
        sa.Column("max_comments_per_day", sa.Integer(), nullable=False),
        sa.Column("max_posts_per_day", sa.Integer(), nullable=False),
        sa.Column("min_action_gap_seconds", sa.Integer(), nullable=False),
        sa.Column("last_action_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("comments_sent_today", sa.Integer(), nullable=False),
        sa.Column("posts_sent_today", sa.Integer(), nullable=False),
        sa.Column("quota_reset_date", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chatwoot_inbox_id"),
    )
    op.create_table(
        "system_flags",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.String(length=256), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_table(
        "authors",
        sa.Column("author_id", sa.String(length=128), nullable=False),
        sa.Column("author_name", sa.String(length=256), nullable=True),
        sa.Column("first_seen_group_id", sa.String(length=64), nullable=True),
        sa.Column("last_commented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_commented_by_account_id", sa.String(length=64), nullable=True),
        sa.Column("last_commented_post_id", sa.String(length=128), nullable=True),
        sa.Column("total_interactions", sa.Integer(), nullable=False),
        sa.Column("lead_status", sa.String(length=32), nullable=False),
        sa.Column("order_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("author_id"),
    )
    op.create_table(
        "templates",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("persona_id", sa.String(length=32), nullable=False),
        sa.Column("slot_type", sa.String(length=16), nullable=False),
        sa.Column("task_type", sa.String(length=32), nullable=False),
        sa.Column("need_tag", sa.String(length=64), nullable=False),
        sa.Column("text_template", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.String(length=64), nullable=True),
        sa.Column("is_approved", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=True),
        sa.Column("workflow_run_id", sa.String(length=128), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("result", sa.String(length=64), nullable=False),
        sa.Column("details_json", sa.Text(), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "account_locks",
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("lock_owner", sa.String(length=128), nullable=True),
        sa.Column("lock_generation", sa.BigInteger(), nullable=False),
        sa.Column("lock_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id"),
    )
    op.create_table(
        "groups",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("fb_group_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("allow_comment", sa.Boolean(), nullable=False),
        sa.Column("allow_post", sa.Boolean(), nullable=False),
        sa.Column("assigned_account_id", sa.String(length=64), nullable=True),
        sa.Column("last_seen_post_cursor", sa.String(length=256), nullable=True),
        sa.Column("discovery_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("negative_feedback_count", sa.Integer(), nullable=False),
        sa.Column("last_feedback_reason", sa.String(length=256), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["assigned_account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fb_group_id"),
    )
    op.create_table(
        "publish_plans",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", sa.String(length=128), nullable=False),
        sa.Column("referenced_skus_json", sa.Text(), nullable=False),
        sa.Column("intro_template_id", sa.String(length=64), nullable=True),
        sa.Column("outro_template_id", sa.String(length=64), nullable=True),
        sa.Column("rendered_text", sa.Text(), nullable=False),
        sa.Column("image_paths_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("external_post_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "conversations",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("external_thread_id", sa.String(length=128), nullable=False),
        sa.Column("customer_name", sa.String(length=256), nullable=True),
        sa.Column("chatwoot_conversation_id", sa.Integer(), nullable=True),
        sa.Column("source_tag", sa.String(length=128), nullable=True),
        sa.Column("handoff_state", sa.String(length=32), nullable=False),
        sa.Column("handoff_version", sa.BigInteger(), nullable=False),
        sa.Column("context_version", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_cursor", sa.String(length=256), nullable=True),
        sa.Column("backfill_anchor_cursor", sa.String(length=256), nullable=True),
        sa.Column("sync_state", sa.String(length=32), nullable=False),
        sa.Column("takeover_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("takeover_acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lead_outcome", sa.String(length=32), nullable=True),
        sa.Column("order_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chatwoot_conversation_id"),
        sa.UniqueConstraint("channel_type", "account_id", "external_thread_id", name="uq_conv_thread"),
    )
    op.create_table(
        "discovered_posts",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("fb_post_id", sa.String(length=128), nullable=True),
        sa.Column("group_id", sa.String(length=64), nullable=False),
        sa.Column("author_id", sa.String(length=128), nullable=True),
        sa.Column("author_name", sa.String(length=256), nullable=True),
        sa.Column("content_text", sa.Text(), nullable=False),
        sa.Column("post_url", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("assigned_account_id", sa.String(length=64), nullable=True),
        sa.Column("intent", sa.String(length=64), nullable=True),
        sa.Column("lead_score", sa.Integer(), nullable=True),
        sa.Column("customer_budget_vnd", sa.BigInteger(), nullable=True),
        sa.Column("recommended_skus_json", sa.Text(), nullable=True),
        sa.Column("intro_template_id", sa.String(length=64), nullable=True),
        sa.Column("outro_template_id", sa.String(length=64), nullable=True),
        sa.Column("rendered_comment_text", sa.Text(), nullable=True),
        sa.Column("external_comment_id", sa.String(length=128), nullable=True),
        sa.Column("opportunity_id", sa.String(length=64), nullable=True),
        sa.Column("has_customer_reply", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["assigned_account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fb_post_id"),
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=64), nullable=True),
        sa.Column("discovered_post_id", sa.String(length=64), nullable=True),
        sa.Column("publish_plan_id", sa.String(length=64), nullable=True),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("referenced_skus_json", sa.Text(), nullable=False),
        sa.Column("catalog_snapshot_json", sa.Text(), nullable=True),
        sa.Column("expected_handoff_v", sa.BigInteger(), nullable=True),
        sa.Column("expected_context_v", sa.BigInteger(), nullable=True),
        sa.Column("expected_policy_v", sa.String(length=64), nullable=True),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_generation", sa.BigInteger(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sending_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_table(
        "messages",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("external_msg_id", sa.String(length=128), nullable=False),
        sa.Column("chatwoot_message_id", sa.Integer(), nullable=True),
        sa.Column("sender_origin", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=128), nullable=True),
        sa.Column("content_text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chatwoot_message_id"),
        sa.UniqueConstraint("channel_type", "account_id", "external_msg_id", name="uq_message_ext"),
    )
    op.create_table(
        "outbound_dispatches",
        sa.Column("dispatch_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("source_id", sa.String(length=128), nullable=False),
        sa.Column("external_msg_id", sa.String(length=128), nullable=True),
        sa.Column("delivery_status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("dispatch_id"),
        sa.UniqueConstraint("source_id"),
        sa.UniqueConstraint(
            "channel_type", "account_id", "external_msg_id", name="uq_dispatch_external_msg"
        ),
    )


def downgrade() -> None:
    op.drop_table("outbound_dispatches")
    op.drop_table("messages")
    op.drop_table("tasks")
    op.drop_table("discovered_posts")
    op.drop_table("conversations")
    op.drop_table("publish_plans")
    op.drop_table("groups")
    op.drop_table("account_locks")
    op.drop_table("audit_logs")
    op.drop_table("templates")
    op.drop_table("authors")
    op.drop_table("system_flags")
    op.drop_table("accounts")
