"""SQLAlchemy 2.0 ORM Models for CitiLap Auto Bridge (05-data-and-contracts.md + F1-F5)."""
from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class ChannelType(StrEnum):
    PERSONAL = "PERSONAL"
    FANPAGE = "FANPAGE"
    GROUP = "GROUP"
    ZALO = "ZALO"
    TIKTOK = "TIKTOK"
    WEBSITE = "WEBSITE"


class GroupMode(StrEnum):
    AI_AUTO = "AI_AUTO"
    AI_DRAFT = "AI_DRAFT"
    SHADOW = "SHADOW"
    HUMAN_ONLY = "HUMAN_ONLY"
    OFF = "OFF"


class MessengerMode(StrEnum):
    HUMAN_ONLY = "HUMAN_ONLY"
    AI_AUTO = "AI_AUTO"
    AI_DRAFT = "AI_DRAFT"


class AccountStatus(StrEnum):
    ACTIVE = "ACTIVE"
    NEEDS_HUMAN_AUTH = "NEEDS_HUMAN_AUTH"
    PAUSED = "PAUSED"
    RESTRICTED = "RESTRICTED"


class HandoffState(StrEnum):
    AI_AUTO = "AI_AUTO"
    AI_DRAFT = "AI_DRAFT"
    WAITING_HUMAN = "WAITING_HUMAN"
    HUMAN_ACTIVE = "HUMAN_ACTIVE"
    READY_FOR_AI = "READY_FOR_AI"


class SyncState(StrEnum):
    READY = "READY"
    BACKFILLING = "BACKFILLING"
    SYNC_GAP = "SYNC_GAP"


class DiscoveredPostStatus(StrEnum):
    NEW = "NEW"
    SKIPPED = "SKIPPED"
    UNCERTAIN_ID = "UNCERTAIN_ID"
    SHADOW_LOGGED = "SHADOW_LOGGED"
    COMMENTED = "COMMENTED"
    UNCERTAIN = "UNCERTAIN"
    BLOCKED_CATALOG_CHANGED = "BLOCKED_CATALOG_CHANGED"


class PublishPlanStatus(StrEnum):
    PLANNED = "PLANNED"
    SUBMITTED = "SUBMITTED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    BLOCKED_CATALOG_CHANGED = "BLOCKED_CATALOG_CHANGED"


class TaskOrigin(StrEnum):
    AI = "AI"
    HUMAN = "HUMAN"


class TaskType(StrEnum):
    GROUP_SCAN = "GROUP_SCAN"
    GROUP_COMMENT = "GROUP_COMMENT"
    GROUP_POST = "GROUP_POST"
    GROUP_REPLY_CHECK = "GROUP_REPLY_CHECK"
    PAGE_POST = "PAGE_POST"
    MESSENGER_SEND = "MESSENGER_SEND"
    ZALO_REACTION = "ZALO_REACTION"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    LEASED = "LEASED"
    SENDING = "SENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    CANCELLED_STALE = "CANCELLED_STALE"
    EXPIRED = "EXPIRED"
    QUARANTINED_RESTORE = "QUARANTINED_RESTORE"
    BLOCKED_CATALOG_CHANGED = "BLOCKED_CATALOG_CHANGED"


class SenderOrigin(StrEnum):
    CUSTOMER = "CUSTOMER"
    AI = "AI"
    HUMAN_CHATWOOT = "HUMAN_CHATWOOT"
    UNKNOWN_OUTGOING = "UNKNOWN_OUTGOING"


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    persona_id: Mapped[str] = mapped_column(String(32), default="sale_1")
    channel_type: Mapped[str] = mapped_column(String(32), default=ChannelType.PERSONAL.value)
    chatwoot_inbox_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    group_mode: Mapped[str] = mapped_column(String(32), default=GroupMode.SHADOW.value)
    messenger_mode: Mapped[str] = mapped_column(String(32), default=MessengerMode.HUMAN_ONLY.value)
    stop_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(32), default=AccountStatus.ACTIVE.value)
    profile_dir: Mapped[str | None] = mapped_column(String(256), nullable=True)

    # F1: Rate Limits & Daily Action Quotas per Account
    max_comments_per_hour: Mapped[int] = mapped_column(Integer, default=3)
    max_comments_per_day: Mapped[int] = mapped_column(Integer, default=8)
    max_posts_per_day: Mapped[int] = mapped_column(Integer, default=2)
    min_action_gap_seconds: Mapped[int] = mapped_column(Integer, default=180)
    last_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    comments_sent_today: Mapped[int] = mapped_column(Integer, default=0)
    posts_sent_today: Mapped[int] = mapped_column(Integer, default=0)
    quota_reset_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AccountLock(Base):
    __tablename__ = "account_locks"

    account_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    lock_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lock_generation: Mapped[int] = mapped_column(BigInteger, default=0)
    lock_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SystemFlag(Base):
    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(256), default="FALSE")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FacebookGroup(Base):
    __tablename__ = "groups"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fb_group_id: Mapped[str] = mapped_column(String(128), unique=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    allow_comment: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_post: Mapped[bool] = mapped_column(Boolean, default=True)
    assigned_account_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    last_seen_post_cursor: Mapped[str | None] = mapped_column(String(256), nullable=True)
    discovery_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # F4: Group feedback loop (deleted comments / rejected posts counter)
    negative_feedback_count: Mapped[int] = mapped_column(Integer, default=0)
    last_feedback_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuthorLead(Base):
    """F2: Author-level cross-group deduplication & lead tracking."""
    __tablename__ = "authors"

    author_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    author_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    first_seen_group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_commented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_commented_by_account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_commented_post_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    total_interactions: Mapped[int] = mapped_column(Integer, default=0)
    lead_status: Mapped[str] = mapped_column(String(32), default="NEW")  # NEW | QUALIFIED | WON | LOST
    order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DiscoveredPost(Base):
    __tablename__ = "discovered_posts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fb_post_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("groups.id", ondelete="CASCADE"))
    author_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    author_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    content_text: Mapped[str] = mapped_column(Text, default="")
    post_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default=DiscoveredPostStatus.NEW.value)
    assigned_account_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lead_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    customer_budget_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recommended_skus_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    intro_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outro_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rendered_comment_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_comment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    opportunity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    has_customer_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PublishPlan(Base):
    __tablename__ = "publish_plans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), ForeignKey("accounts.id", ondelete="CASCADE"))
    target_type: Mapped[str] = mapped_column(String(32))  # GROUP | PAGE
    target_id: Mapped[str] = mapped_column(String(128))
    referenced_skus_json: Mapped[str] = mapped_column(Text, default="[]")
    intro_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outro_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rendered_text: Mapped[str] = mapped_column(Text, default="")
    image_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(32), default=PublishPlanStatus.PLANNED.value)
    external_post_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("channel_type", "account_id", "external_thread_id", name="uq_conv_thread"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel_type: Mapped[str] = mapped_column(String(32))
    account_id: Mapped[str] = mapped_column(String(64), ForeignKey("accounts.id", ondelete="CASCADE"))
    external_thread_id: Mapped[str] = mapped_column(String(128))
    customer_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    chatwoot_conversation_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    source_tag: Mapped[str | None] = mapped_column(String(128), nullable=True)  # e.g. src:group:G123
    handoff_state: Mapped[str] = mapped_column(String(32), default=HandoffState.HUMAN_ACTIVE.value)
    handoff_version: Mapped[int] = mapped_column(BigInteger, default=1)
    context_version: Mapped[int] = mapped_column(BigInteger, default=1)
    last_seen_cursor: Mapped[str | None] = mapped_column(String(256), nullable=True)
    backfill_anchor_cursor: Mapped[str | None] = mapped_column(String(256), nullable=True)
    sync_state: Mapped[str] = mapped_column(String(32), default=SyncState.READY.value)
    takeover_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    takeover_acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lead_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)  # QUALIFIED | WON | LOST
    order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationContext(Base):
    """Provider-backed identity of a conversation. Kept separate from frozen baseline columns."""
    __tablename__ = "conversation_contexts"

    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    peer_kind: Mapped[str] = mapped_column(String(16), default="PERSON")  # PERSON | GROUP | COMMENT
    thread_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    native_thread_id: Mapped[str] = mapped_column(String(256), default="")
    display_name: Mapped[str] = mapped_column(String(256), default="")
    provider: Mapped[str] = mapped_column(String(32), default="")
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (Index("ix_tasks_thread_time", "conversation_id", "created_at", "id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), ForeignKey("accounts.id", ondelete="CASCADE"))
    conversation_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    discovered_post_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    publish_plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    origin: Mapped[str] = mapped_column(String(16), default=TaskOrigin.AI.value)  # AI | HUMAN
    type: Mapped[str] = mapped_column(String(32))
    priority: Mapped[int] = mapped_column(Integer, default=10)  # P0=0 (Human), P1=10 (Group)
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True)
    status: Mapped[str] = mapped_column(String(32), default=TaskStatus.PENDING.value)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    referenced_skus_json: Mapped[str] = mapped_column(Text, default="[]")
    catalog_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    expected_handoff_v: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expected_context_v: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expected_policy_v: Mapped[str | None] = mapped_column(String(64), nullable=True)

    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_generation: Mapped[int] = mapped_column(BigInteger, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sending_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutboundDispatch(Base):
    __tablename__ = "outbound_dispatches"
    __table_args__ = (
        UniqueConstraint(
            "channel_type", "account_id", "external_msg_id", name="uq_dispatch_external_msg"
        ),
    )

    dispatch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id", ondelete="CASCADE"))
    channel_type: Mapped[str] = mapped_column(String(32))
    account_id: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str] = mapped_column(String(128), unique=True)  # br:{dispatch_id}
    external_msg_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(32), default="queued")  # queued|sending|sent|failed|uncertain
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_thread_time", "conversation_id", "created_at", "id"),
        UniqueConstraint("channel_type", "account_id", "external_msg_id", name="uq_message_ext"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE")
    )
    channel_type: Mapped[str] = mapped_column(String(32))
    account_id: Mapped[str] = mapped_column(String(64))
    external_msg_id: Mapped[str] = mapped_column(String(128))
    chatwoot_message_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    sender_origin: Mapped[str] = mapped_column(String(32), default=SenderOrigin.CUSTOMER.value)
    source_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MessageContent(Base):
    """Explicit content and sender metadata for one provider message."""
    __tablename__ = "message_contents"

    message_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    content_kind: Mapped[str] = mapped_column(String(32), default="UNKNOWN")
    media_urls_json: Mapped[str] = mapped_column(Text, default="[]")
    caption_text: Mapped[str] = mapped_column(Text, default="")
    sender_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")


class PageInboundReceipt(Base):
    """One owner for a customer Messenger event observed by Meta and Pancake."""
    __tablename__ = "page_inbound_receipts"

    event_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))


class ContentTemplate(Base):
    """F5: Approved Template Library (intro/outro per persona x task_type x need_tag)."""
    __tablename__ = "templates"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    persona_id: Mapped[str] = mapped_column(String(32))  # sale_1..sale_5 or ALL
    slot_type: Mapped[str] = mapped_column(String(16))  # INTRO | OUTRO
    task_type: Mapped[str] = mapped_column(String(32))  # comment | post | chat
    need_tag: Mapped[str] = mapped_column(String(64))  # student | office | gaming | graphics | budget_match | battery_untested | battery_tested | general
    text_template: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workflow_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[str] = mapped_column(String(64))
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== AUTO Sale Expansion Models (v2.0) ====================


class FollowUpSchedule(Base):
    """Smart 24h/72h follow-up drip schedule for silent qualified conversations."""
    __tablename__ = "followup_schedules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE")
    )
    account_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="CASCADE")
    )
    step_number: Mapped[int] = mapped_column(Integer, default=1)  # 1 (24h) | 2 (72h)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="SCHEDULED")
    draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    recommended_skus_json: Mapped[str] = mapped_column(Text, default="[]")
    cancel_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KBExample(Base):
    """Anonymized Pancake sales knowledge base with semantic vector representation."""
    __tablename__ = "kb_examples"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    category: Mapped[str] = mapped_column(String(48), default="GENERAL")
    customer_question: Mapped[str] = mapped_column(Text)
    sale_answer: Mapped[str] = mapped_column(Text)
    persona_id: Mapped[str] = mapped_column(String(32), default="ALL")
    keywords_json: Mapped[str] = mapped_column(Text, default="[]")
    embedding_json: Mapped[str] = mapped_column(Text, default="{}")
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=True)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AccountSchedule(Base):
    """Per-Sale active working hours & golden-hour rhythm (UTC+7 Vietnam default)."""
    __tablename__ = "account_schedules"

    account_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    work_start_hour: Mapped[int] = mapped_column(Integer, default=8)
    work_end_hour: Mapped[int] = mapped_column(Integer, default=22)
    break_start_hour: Mapped[int] = mapped_column(Integer, default=12)
    break_end_hour: Mapped[int] = mapped_column(Integer, default=13)
    golden_hours_csv: Mapped[str] = mapped_column(String(64), default="11,12,20,21,22")
    timezone_offset_hours: Mapped[int] = mapped_column(Integer, default=7)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AttributionCode(Base):
    """Short source-tracking promo codes (e.g. SV-T11) mapped to Group & Sale."""
    __tablename__ = "attribution_codes"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    group_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("groups.id", ondelete="SET NULL"), nullable=True
    )
    account_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    perk_text: Mapped[str] = mapped_column(
        String(256), default="tặng kèm chuột không dây + túi chống sốc"
    )
    mentions_count: Mapped[int] = mapped_column(Integer, default=0)
    won_orders_count: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AIAgentDecision(Base):
    """Audit & approval log for the AI Autonomous Sales Director tool-use decisions."""
    __tablename__ = "ai_agent_decisions"
    __table_args__ = (
        Index("ix_ai_agent_decisions_status_account_target", "status", "account_id", "target_entity_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    cycle_id: Mapped[str] = mapped_column(String(64))
    tool_name: Mapped[str] = mapped_column(String(64))
    decision_type: Mapped[str] = mapped_column(String(64))
    target_entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    execution_mode: Mapped[str] = mapped_column(String(32), default="SEMI_AUTO")
    status: Mapped[str] = mapped_column(String(32), default="PROPOSED")  # PROPOSED | EXECUTED | APPROVED | REJECTED | FAILED
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TaskSchedule(Base):
    """Auxiliary schedule table for delayed/staggered tasks (keeps baseline `tasks` schema frozen)."""
    __tablename__ = "task_schedules"

    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AttributionMention(Base):
    """Idempotent evidence of a real customer inbound message mentioning an active AttributionCode."""
    __tablename__ = "attribution_mentions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(
        String(32), ForeignKey("attribution_codes.code", ondelete="CASCADE"), index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    message_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    account_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AttributionWonOrder(Base):
    """Idempotent evidence of a WON order attributed to an AttributionCode (deduped by order_code or conversation)."""
    __tablename__ = "attribution_won_orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(
        String(32), ForeignKey("attribution_codes.code", ondelete="CASCADE"), index=True
    )
    order_key: Mapped[str] = mapped_column(String(128), index=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    order_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AutomationJobState(Base):
    """DB-persisted opt-in automation job claim & schedule state (keeps baseline schema frozen)."""
    __tablename__ = "automation_job_states"

    job_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="IDLE")  # IDLE | RUNNING | FAILED | UNCERTAIN
    run_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== ChatbotX-Inspired Enhancements (Packages 1-3) ====================


class InboundMessageBatch(Base):
    """Smart Delay / Message Debouncing buffer per conversation (coalesces burst customer texts)."""
    __tablename__ = "inbound_message_batches"

    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    message_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    combined_text: Mapped[str] = mapped_column(Text, default="")
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(24), default="BUFFERING", index=True)  # BUFFERING | FLUSHED | CANCELLED
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AutomationCircuitWindow(Base):
    """Per-(rule, contact) fixed-window Circuit Breaker to prevent automation spam/loops."""
    __tablename__ = "automation_circuit_windows"

    window_key: Mapped[str] = mapped_column(String(192), primary_key=True)
    rule_key: Mapped[str] = mapped_column(String(64), index=True)
    contact_key: Mapped[str] = mapped_column(String(128), index=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    window_seconds: Mapped[int] = mapped_column(Integer, default=60)
    limit_value: Mapped[int] = mapped_column(Integer, default=5)
    tripped_count: Mapped[int] = mapped_column(Integer, default=0)
    last_tripped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationSlaState(Base):
    """Working-hours-aware Response SLA tracking per conversation (without altering baseline tables)."""
    __tablename__ = "conversation_sla_states"

    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    awaiting_human_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_human_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    response_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    breaching_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    target_seconds: Mapped[int] = mapped_column(Integer, default=900)
    last_response_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_sla_met: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DealPipelineItem(Base):
    """CRM Kanban Pipeline deal card linked to a Conversation or DiscoveredPost."""
    __tablename__ = "deal_pipeline_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    discovered_post_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("discovered_posts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_name: Mapped[str] = mapped_column(String(256))
    stage_key: Mapped[str] = mapped_column(String(32), default="NEW_LEAD", index=True)
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deal_value_vnd: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    stage_entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DealPipelineActivity(Base):
    """Append-only audit trail for CRM Pipeline mutations."""
    __tablename__ = "deal_pipeline_activities"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deal_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("deal_pipeline_items.id", ondelete="CASCADE"), index=True
    )
    actor: Mapped[str] = mapped_column(String(64), default="owner_ui")
    action: Mapped[str] = mapped_column(String(32))  # CREATED | STAGE_MOVED | VALUE_UPDATED | NOTE_UPDATED
    from_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== Javis OS-Inspired Second Brain Models ====================


class CustomerProfile(Base):
    """Distilled long-term memory profile per customer conversation (adapted from Javis OS customer_profile.py)."""
    __tablename__ = "customer_profiles"

    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_name: Mapped[str] = mapped_column(String(256), default="")
    profile_text: Mapped[str] = mapped_column(Text, default="")
    last_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(32), default="auto")  # auto | owner_ui
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== Javis OS-Inspired External Connectors (Meta & Zalo MCP) ====================


class ExternalConnection(Base):
    """Encrypted external channel & API connector registry (meta_page | meta_ads | zalo_personal)."""
    __tablename__ = "external_connections"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    connector_type: Mapped[str] = mapped_column(String(32), index=True)  # meta_page | meta_ads | zalo_personal
    label: Mapped[str] = mapped_column(String(128), default="")
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)  # page_id / ad_account / zalo ownId
    account_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    perm_level: Mapped[str] = mapped_column(String(16), default="safe")  # readonly | safe | full
    comment_mode: Mapped[str] = mapped_column(String(24), default="inbox_only")  # inbox_only | auto_reply | off
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(32), default="CONNECTED")  # CONNECTED | NEEDS_AUTH | ERROR
    home_dir: Mapped[str | None] = mapped_column(String(512), nullable=True)
    credentials_encrypted: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    health_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== Pancake-Pro Inbox & Media Library Models (v2.1) ====================


class MediaFolder(Base):
    """Folder taxonomy for organizing product photos, showroom images & feedback screenshots."""
    __tablename__ = "media_folders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    slug: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    color: Mapped[str] = mapped_column(String(24), default="#f59e0b")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MediaAsset(Base):
    """Validated local image asset stored inside a MediaFolder for Inbox replies & Group/Page posts."""
    __tablename__ = "media_assets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    folder_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_folders.id", ondelete="CASCADE"), index=True
    )
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    file_name: Mapped[str] = mapped_column(String(256))
    mime_type: Mapped[str] = mapped_column(String(64), default="image/png")
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256_hex: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class QuickReplyShortcut(Base):
    """Pancake-style '/' canned reply shortcuts with safe variable interpolation ({ten_khach}, {ten_sale})."""
    __tablename__ = "quick_reply_shortcuts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    shortcut: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # stored without leading '/'
    title: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(32), default="CHINH_SACH")
    body_text: Mapped[str] = mapped_column(Text)
    media_asset_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationTagAssignment(Base):
    """Colored CRM tags attached to a Conversation (Pancake-style visual tag pills)."""
    __tablename__ = "conversation_tag_assignments"
    __table_args__ = (
        UniqueConstraint("conversation_id", "tag_key", name="uq_conv_tag_key"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    tag_key: Mapped[str] = mapped_column(String(48), index=True)
    tag_label: Mapped[str] = mapped_column(String(80))
    tag_color: Mapped[str] = mapped_column(String(24), default="#f59e0b")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationInternalNote(Base):
    """Sticky internal Sale handover notes per Conversation (never sent to customers)."""
    __tablename__ = "conversation_internal_notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    author: Mapped[str] = mapped_column(String(64), default="Sale")
    note_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomerPhoneIdentity(Base):
    """Cross-channel phone identity link for Unified Customer 360 (Messenger, Pancake, Zalo, FB Groups)."""
    __tablename__ = "customer_phone_identities"
    __table_args__ = (
        UniqueConstraint("phone_norm", "conversation_id", name="uq_phone_conv"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    phone_norm: Mapped[str] = mapped_column(String(20), index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    discovered_post_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("discovered_posts.id", ondelete="CASCADE"), nullable=True, index=True
    )
    channel_type: Mapped[str] = mapped_column(String(32), default="PERSONAL")
    source_label: Mapped[str] = mapped_column(String(128), default="")
    customer_name: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ==================== Phase 3 (v2.3): Post-Purchase Retention (B3) & AI QA Coach (B5) ====================


class PostPurchaseCareSchedule(Base):
    """B3: 3-day check-in/feedback & 6-month free cleaning/thermal-paste retention schedule for WON orders."""
    __tablename__ = "post_purchase_care_schedules"
    __table_args__ = (
        UniqueConstraint("conversation_id", "milestone_type", name="uq_care_conv_milestone"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_name: Mapped[str] = mapped_column(String(200), default="")
    order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    milestone_type: Mapped[str] = mapped_column(String(32), index=True)  # DAY_3_CHECKIN | MONTH_6_MAINTENANCE
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(32), default="SCHEDULED", index=True)  # SCHEDULED | DRAFT_CREATED | QUEUED | SENT | CANCELLED
    draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SaleQaAuditReport(Base):
    """B5: AI Sales Quality Assurance evaluation per conversation (response speed, showroom/COD, installment, warranty)."""
    __tablename__ = "sale_qa_audit_reports"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), unique=True, index=True
    )
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    channel_type: Mapped[str] = mapped_column(String(32), default="PERSONAL")
    customer_name: Mapped[str] = mapped_column(String(200), default="")
    lead_outcome: Mapped[str] = mapped_column(String(32), default="QUALIFIED")
    overall_score: Mapped[int] = mapped_column(Integer, default=0)
    first_response_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checklist_json: Mapped[str] = mapped_column(Text, default="{}")
    missed_opportunities_json: Mapped[str] = mapped_column(Text, default="[]")
    coaching_tip: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationInboxState(Base):
    """Per-conversation Pancake-style unread tracking & auto-generated AI_DRAFT storage."""
    __tablename__ = "conversation_inbox_states"

    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    is_unread: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    marked_unread_manually: Mapped[bool] = mapped_column(Boolean, default=False)
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_customer_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ai_draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_draft_context_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_draft_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BrainReasoningEpisode(Base):
    """Autonomous chat-reading & self-reasoning Second Brain cycle history."""
    __tablename__ = "brain_reasoning_episodes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    brain_name: Mapped[str] = mapped_column(String(64), default="default", index=True)
    trigger_reason: Mapped[str] = mapped_column(String(64), default="manual")
    mode: Mapped[str] = mapped_column(String(24), default="auto")
    conversations_scanned: Mapped[int] = mapped_column(Integer, default=0)
    messages_read: Mapped[int] = mapped_column(Integer, default=0)
    hypotheses_count: Mapped[int] = mapped_column(Integer, default=0)
    hypotheses_json: Mapped[str] = mapped_column(Text, default="[]")
    playbooks_json: Mapped[str] = mapped_column(Text, default="[]")
    contradictions_json: Mapped[str] = mapped_column(Text, default="[]")
    open_questions_json: Mapped[str] = mapped_column(Text, default="[]")
    vault_paths_written_json: Mapped[str] = mapped_column(Text, default="[]")
    summary_text: Mapped[str] = mapped_column(Text, default="")
    git_commit_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="COMPLETED")  # COMPLETED | NO_NEW_DATA | PROPOSED | BLOCKED
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SyncCheckpoint(Base):
    """Per-channel / per-connection 7-day startup & incremental history sync checkpoint."""
    __tablename__ = "sync_checkpoints"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(32), index=True)  # meta_page | pancake_chat | zalo_personal | chatwoot | personal_messenger
    target_id: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(24), default="IDLE")  # IDLE | SYNCING | SYNCED | ERROR
    lookback_days: Mapped[int] = mapped_column(Integer, default=7)
    initial_7d_done: Mapped[bool] = mapped_column(Boolean, default=False)
    last_cursor: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cutoff_since_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversations_synced: Mapped[int] = mapped_column(Integer, default=0)
    messages_synced: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)







class HuntProgress(Base):
    __tablename__ = "hunt_progress"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(64))
    anchor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    depth: Mapped[int] = mapped_column(Integer, default=0)
    events_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HuntContext(Base):
    """Redacted per-post evidence, also consulted before automated dispatch."""
    __tablename__ = "hunt_contexts"

    group_id: Mapped[str] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    fb_post_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    notes_json: Mapped[str] = mapped_column(Text, nullable=False)
    review: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HuntCase(Base):
    """Active owner is the assigned sale on this post. NULL author keys never reserve a customer."""
    __tablename__ = "hunt_cases"

    fb_post_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    author_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    details_json: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class HuntReply(Base):
    """One redacted observation per customer reply, with a local sales reminder."""
    __tablename__ = "hunt_replies"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    post_id: Mapped[str] = mapped_column(String(64), index=True)
    author_key: Mapped[str] = mapped_column(String(128), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomerIdentityLink(Base):
    """Evidence-backed reference link between conversations. NEVER merges routing."""
    __tablename__ = "customer_identity_links"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    target_conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    canonical_pair_key: Mapped[str] = mapped_column(String(140), unique=True)
    method: Mapped[str] = mapped_column(String(32))  # PHONE_MATCH | ORDER_CODE | MANUAL_SALE
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="PROPOSED", index=True)  # PROPOSED | VERIFIED | REJECTED
    verified_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InboxPhoneLookup(Base):
    """Short-lived session-bound lookup evidence; never stores the full phone."""
    __tablename__ = "inbox_phone_lookups"
    __table_args__ = (UniqueConstraint("session_id", "request_id", name="uq_inbox_phone_lookup_request"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(String(64))
    connection_id: Mapped[str] = mapped_column(String(64))
    grants_fingerprint: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    uid: Mapped[str] = mapped_column(String(128), default="")
    display_name: Mapped[str] = mapped_column(String(200), default="")


class InboxLookupQuota(Base):
    """Fixed-window quota shared by API workers; only opaque scope and counts."""
    __tablename__ = "inbox_lookup_quotas"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class InboxSendRequest(Base):
    """Bind a v2 request to one user/account, conversation and payload."""
    __tablename__ = "inbox_send_requests"
    __table_args__ = (Index("ix_inbox_send_requests_scope", "user_id", "account_id", "conversation_id"),)

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(String(64))
    conversation_id: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
