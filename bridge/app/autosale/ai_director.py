"""
AI Autonomous Sales Director (Tool-Use Brain for CitiLap AUTO Sale v2.0).

Grants AI broad analytical & operational tool-control capabilities:
- Analyzes catalog stock + market demand + missed inventory
- Proactively finds past customers matching in-stock/new laptops (Reverse Demand Matching)
- Schedules & executes 24h/72h follow-ups for silent qualified leads
- Generates branded Spec-Card PNGs for hot SKUs
- Audits Group ROI and rebalances/pauses underperforming groups
- Searches Pancake Semantic Memory for proven objection handling
- Creates proactive outreach drafts or queues Guardrail-verified tasks in `FULL_AUTO` mode
- Sends executive briefings to the shop owner via Telegram

Safety invariants preserved ALWAYS:
- Respects global `STOP_ALL` and per-account `stop_flag`
- Never fabricates laptop prices/specs (grounded in `CatalogAdapter`)
- Never overrides `HUMAN_ACTIVE` conversations
- Logs every single decision & tool execution transparently to `ai_agent_decisions`
"""
from __future__ import annotations

import json
import uuid
from typing import Any, cast

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, field_validator
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.autosale.followups import process_due_followups, schedule_followups_for_conversation
from app.autosale.market_radar import compute_market_demand_report
from app.autosale.multi_sale import fan_out_post_to_multiple_sales
from app.autosale.reverse_matching import find_reverse_demand_matches, unscheduled_conversations
from app.autosale.spec_card import generate_spec_card_png, validate_persona_id
from app.brain import (
    ask_brain_with_reasoning,
    build_brain_prompt_context,
    get_brain_root,
    mine_golden_sales_exemplars,
    run_chat_reasoning_cycle,
    run_curator,
    run_learning_cycle,
    search_brain,
)
from app.connectors import (
    fb_page_comments,
    fb_page_posts,
    list_connected_meta_pages,
    list_pancake_connections,
    list_zalo_connections,
    meta_ads_read_insights,
    pancake_get_messages,
    pancake_list_conversations,
    sync_pancake_to_inbox_and_kb,
    zalo_list_threads,
)
from app.catalog.adapter import CatalogAdapter, CatalogStatus
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.notify import notifier

VALID_AUTONOMY_LEVELS = ("ADVISORY", "SEMI_AUTO", "FULL_AUTO")


def normalize_autonomy_level(autonomy_level: Any) -> str:
    """Strictly validate autonomy_level without ever silently upgrading unknown values."""
    if not isinstance(autonomy_level, str):
        raise ValueError(f"INVALID_AUTONOMY_LEVEL:{autonomy_level!r}")
    clean = autonomy_level.strip().upper()
    if clean not in VALID_AUTONOMY_LEVELS:
        raise ValueError(f"INVALID_AUTONOMY_LEVEL:{autonomy_level!r}")
    return clean


class _StrictToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AnalyzeCatalogAndDemandArgs(_StrictToolArgs):
    days: StrictInt = Field(default=30, ge=1, le=365)


class FindReverseDemandMatchesArgs(_StrictToolArgs):
    sku_filter: StrictStr | None = Field(default=None, max_length=64)
    min_score: StrictInt = Field(default=55, ge=0, le=100)

    @field_validator("sku_filter")
    @classmethod
    def _clean_sku_filter(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ScheduleOrRunFollowupsArgs(_StrictToolArgs):
    pass


class GenerateSpecCardArgs(_StrictToolArgs):
    sku: StrictStr = Field(min_length=1, max_length=64)
    persona_id: StrictStr = Field(default="sale_1", min_length=1, max_length=32)

    @field_validator("sku")
    @classmethod
    def _clean_sku(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("sku must not be blank")
        return cleaned

    @field_validator("persona_id")
    @classmethod
    def _clean_persona(cls, v: str) -> str:
        return validate_persona_id(v)


class DraftProactiveOutreachArgs(_StrictToolArgs):
    sku: StrictStr = Field(min_length=1, max_length=64)
    customer_name: StrictStr = Field(min_length=1, max_length=128)
    source_id: StrictStr = Field(min_length=1, max_length=128)
    account_id: StrictStr = Field(default="acc_sale_1", min_length=1, max_length=64)
    message_text: StrictStr | None = Field(default=None, max_length=2000)

    @field_validator("sku", "customer_name", "source_id", "account_id")
    @classmethod
    def _require_non_blank(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("value must not be blank")
        return cleaned

    @field_validator("message_text")
    @classmethod
    def _clean_message_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class OptimizeGroupRoiArgs(_StrictToolArgs):
    pass


class FanOutMultiSalePostArgs(_StrictToolArgs):
    post_id: StrictStr = Field(min_length=1, max_length=64)
    max_sales: StrictInt | None = Field(default=None, ge=1, le=10)

    @field_validator("post_id")
    @classmethod
    def _clean_post_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("post_id must not be blank")
        return cleaned


class SendOwnerBriefingArgs(_StrictToolArgs):
    title: StrictStr = Field(min_length=1, max_length=200)
    summary: StrictStr = Field(min_length=1, max_length=4000)

    @field_validator("title", "summary")
    @classmethod
    def _require_non_blank(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("value must not be blank")
        return cleaned


class SearchSecondBrainArgs(_StrictToolArgs):
    query: StrictStr = Field(min_length=1, max_length=300)
    brain_name: StrictStr | None = Field(default=None, max_length=60)
    limit: StrictInt = Field(default=5, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def _clean_query(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("query must not be blank")
        return cleaned


class RememberToSecondBrainArgs(_StrictToolArgs):
    note: StrictStr = Field(min_length=5, max_length=3000)
    brain_name: StrictStr | None = Field(default=None, max_length=60)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("note must not be blank")
        return cleaned


class RunBrainLearningOrCuratorArgs(_StrictToolArgs):
    action: StrictStr = Field(default="learn", min_length=1, max_length=24)  # learn | curator
    brain_name: StrictStr | None = Field(default=None, max_length=60)

    @field_validator("action")
    @classmethod
    def _clean_action(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("learn", "curator"):
            raise ValueError("action must be 'learn' or 'curator'")
        return cleaned


class MineGoldenSalesRepliesArgs(_StrictToolArgs):
    brain_name: StrictStr | None = Field(default=None, max_length=60)
    limit_conversations: StrictInt = Field(default=50, ge=1, le=200)
    distill_to_brain: bool = True


class RunBrainChatReasoningArgs(_StrictToolArgs):
    brain_name: StrictStr | None = Field(default=None, max_length=60)
    limit_conversations: StrictInt = Field(default=20, ge=1, le=100)
    rescan_all: bool = False


class AskBrainReasoningArgs(_StrictToolArgs):
    question: StrictStr = Field(min_length=2, max_length=1000)
    brain_name: StrictStr | None = Field(default=None, max_length=60)

    @field_validator("question")
    @classmethod
    def _clean_question(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("question must not be blank")
        return cleaned


class MetaListPagesArgs(_StrictToolArgs):
    pass


class MetaPageReadPostsCommentsArgs(_StrictToolArgs):
    page_ref: StrictStr | None = Field(default=None, max_length=128)
    post_id: StrictStr | None = Field(default=None, max_length=128)
    limit: StrictInt = Field(default=10, ge=1, le=50)


class MetaAdsReadInsightsArgs(_StrictToolArgs):
    account_id: StrictStr | None = Field(default=None, max_length=64)
    date_preset: StrictStr = Field(default="last_7d", max_length=32)
    level: StrictStr = Field(default="account", max_length=24)


class MetaPageReplyOrPostArgs(_StrictToolArgs):
    action: StrictStr = Field(min_length=1, max_length=24)  # post | reply_comment | reply_messenger
    message: StrictStr = Field(min_length=1, max_length=4000)
    page_ref: StrictStr | None = Field(default=None, max_length=128)
    target_id: StrictStr | None = Field(default=None, max_length=128)  # comment_id or recipient_psid
    link: StrictStr | None = Field(default=None, max_length=512)

    @field_validator("action")
    @classmethod
    def _clean_meta_action(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("post", "reply_comment", "reply_messenger"):
            raise ValueError("action must be post | reply_comment | reply_messenger")
        return cleaned


class ZaloReadInboxOrThreadsArgs(_StrictToolArgs):
    connection_id: StrictStr | None = Field(default=None, max_length=64)
    mode: StrictStr = Field(default="connections", max_length=24)  # connections | threads

    @field_validator("mode")
    @classmethod
    def _clean_zalo_mode(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("connections", "threads"):
            raise ValueError("mode must be connections | threads")
        return cleaned


class ZaloSendMessageSafeArgs(_StrictToolArgs):
    thread_id: StrictStr = Field(min_length=1, max_length=128)
    message: StrictStr = Field(min_length=1, max_length=2000)
    thread_type: StrictInt = Field(default=0, ge=0, le=1)
    connection_id: StrictStr | None = Field(default=None, max_length=64)


class PancakeListConversationsArgs(_StrictToolArgs):
    connection_id: StrictStr | None = Field(default=None, max_length=64)
    search: StrictStr | None = Field(default=None, max_length=120)
    unread_first: bool = False
    limit: StrictInt = Field(default=15, ge=1, le=50)


class PancakeReadMessagesArgs(_StrictToolArgs):
    conversation_id: StrictStr = Field(min_length=1, max_length=128)
    customer_id: StrictStr | None = Field(default=None, max_length=128)
    connection_id: StrictStr | None = Field(default=None, max_length=64)
    limit: StrictInt = Field(default=30, ge=1, le=100)


class PancakeSyncInboxAndKbArgs(_StrictToolArgs):
    connection_id: StrictStr | None = Field(default=None, max_length=64)
    limit_conversations: StrictInt = Field(default=10, ge=1, le=30)
    also_ingest_kb: bool = True


class PancakeReplySafeArgs(_StrictToolArgs):
    conversation_id: StrictStr = Field(min_length=1, max_length=128)
    message: StrictStr = Field(min_length=1, max_length=2000)
    action: StrictStr = Field(default="reply_inbox", max_length=24)  # reply_inbox | reply_comment
    comment_id: StrictStr | None = Field(default=None, max_length=128)
    connection_id: StrictStr | None = Field(default=None, max_length=64)

    @field_validator("action")
    @classmethod
    def _clean_pancake_action(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("reply_inbox", "reply_comment"):
            raise ValueError("action must be reply_inbox | reply_comment")
        return cleaned


class RunPostPurchaseRetentionArgs(_StrictToolArgs):
    pass


class RunDailyQaCoachArgs(_StrictToolArgs):
    limit_conversations: StrictInt = Field(default=30, ge=1, le=200)
    send_telegram: bool = True


TOOL_ARG_MODELS: dict[str, type[BaseModel]] = {
    "analyze_catalog_and_demand": AnalyzeCatalogAndDemandArgs,
    "find_reverse_demand_matches": FindReverseDemandMatchesArgs,
    "schedule_or_run_followups": ScheduleOrRunFollowupsArgs,
    "generate_spec_card": GenerateSpecCardArgs,
    "draft_proactive_outreach": DraftProactiveOutreachArgs,
    "optimize_group_roi": OptimizeGroupRoiArgs,
    "fan_out_multi_sale_post": FanOutMultiSalePostArgs,
    "send_owner_briefing": SendOwnerBriefingArgs,
    "search_second_brain": SearchSecondBrainArgs,
    "remember_to_second_brain": RememberToSecondBrainArgs,
    "run_brain_learning_or_curator": RunBrainLearningOrCuratorArgs,
    "mine_golden_sales_replies": MineGoldenSalesRepliesArgs,
    "run_brain_chat_reasoning": RunBrainChatReasoningArgs,
    "ask_brain_reasoning": AskBrainReasoningArgs,
    "meta_list_pages": MetaListPagesArgs,
    "meta_page_read_posts_comments": MetaPageReadPostsCommentsArgs,
    "meta_ads_read_insights": MetaAdsReadInsightsArgs,
    "meta_page_reply_or_post": MetaPageReplyOrPostArgs,
    "zalo_read_inbox_or_threads": ZaloReadInboxOrThreadsArgs,
    "zalo_send_message_safe": ZaloSendMessageSafeArgs,
    "pancake_list_conversations": PancakeListConversationsArgs,
    "pancake_read_messages": PancakeReadMessagesArgs,
    "pancake_sync_inbox_and_kb": PancakeSyncInboxAndKbArgs,
    "pancake_reply_safe": PancakeReplySafeArgs,
    "run_post_purchase_retention": RunPostPurchaseRetentionArgs,
    "run_daily_qa_coach": RunDailyQaCoachArgs,
}


_ACCOUNT_SCOPED_TOOLS_REQUIRE_EXPLICIT_ACCOUNT: frozenset[str] = frozenset(
    {
        "draft_proactive_outreach",
    }
)

_TARGET_ENTITY_ARG_BY_TOOL: dict[str, str] = {
    "draft_proactive_outreach": "source_id",
    "fan_out_multi_sale_post": "post_id",
    "generate_spec_card": "sku",
    "meta_page_read_posts_comments": "post_id",
    "meta_page_reply_or_post": "target_id",
    "zalo_send_message_safe": "thread_id",
    "pancake_read_messages": "conversation_id",
    "pancake_reply_safe": "conversation_id",
}


def validate_tool_invocation(tool_name: Any, arguments: Any) -> tuple[str, dict[str, Any]]:
    """
    Shared trust-boundary validator for all AI Director tool invocations
    (LLM planner, direct calls, HTTP endpoints, and decision approval).
    """
    if not isinstance(tool_name, str) or tool_name not in TOOL_ARG_MODELS:
        raise ValueError(f"UNKNOWN_TOOL:{tool_name}")
    if not isinstance(arguments, dict):
        raise ValueError("INVALID_ARGUMENTS:arguments_must_be_object")
    model_cls = TOOL_ARG_MODELS[tool_name]
    try:
        validated = model_cls.model_validate(arguments)
    except ValidationError as exc:
        first_err = exc.errors()[0] if exc.errors() else {"msg": str(exc)}
        loc = ".".join(str(p) for p in first_err.get("loc", ()))
        msg = str(first_err.get("msg", "validation error"))
        detail = f"{loc}: {msg}" if loc else msg
        raise ValueError(f"INVALID_ARGUMENTS:{detail}") from exc
    return tool_name, validated.model_dump()


def _outreach_stopped_before_write(db: Session) -> bool:
    # SQLite ignores FOR SHARE. A zero-row UPDATE reserves the writer
    # without changing any account, through the draft transaction's end.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(Account).where(False).values(stop_flag=Account.stop_flag))
    return is_stop_all_enabled(db, for_share=True)


class AISalesDirector:
    """Autonomous Tool-Use Orchestrator for CitiLap AUTO Sale."""

    TOOL_SCHEMAS: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "analyze_catalog_and_demand",
                "description": "Phân tích kho laptop còn hàng, nhu cầu thị trường 30 ngày qua, phân khúc giá nóng và cảnh báo thiếu hàng.",
                "parameters": {"type": "object", "properties": {"days": {"type": "integer", "default": 30}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "find_reverse_demand_matches",
                "description": "Tìm lại khách hàng cũ trên Group/Inbox đã từng hỏi mua laptop khớp với máy đang sẵn hàng trong kho.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sku_filter": {"type": "string"},
                        "min_score": {"type": "integer", "default": 55},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "schedule_or_run_followups",
                "description": "Tự động lên lịch nhắc khách 24h/72h cho các hội thoại chưa chốt và xử lý các lịch follow-up đã đến hạn.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "generate_spec_card",
                "description": "Tạo ảnh PNG Spec-Card báo giá chuẩn thương hiệu CitiLap cho một mã SKU đang còn hàng.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sku": {"type": "string"},
                        "persona_id": {"type": "string", "default": "sale_1"},
                    },
                    "required": ["sku"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "draft_proactive_outreach",
                "description": "Tạo hồ sơ hội thoại & tin nhắn hỏi thăm chủ động cho khách cũ khớp kho máy.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sku": {"type": "string"},
                        "customer_name": {"type": "string"},
                        "source_id": {"type": "string"},
                        "account_id": {"type": "string"},
                        "message_text": {"type": "string"},
                    },
                    "required": ["sku", "customer_name", "source_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "optimize_group_roi",
                "description": "Tự động đánh giá hiệu quả Group Facebook, đề xuất/tạm tắt Group spam 0 khách nét và cân bằng lại Group vàng cho đội Sale.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "fan_out_multi_sale_post",
                "description": "Phân phối 1 bài khách nét trên Group cho nhiều nick Sale cùng bình luận với câu văn & ảnh Spec-Card PNG riêng biệt để tăng độ phủ.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "post_id": {"type": "string"},
                        "max_sales": {"type": "integer", "default": 3},
                    },
                    "required": ["post_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "send_owner_briefing",
                "description": "Gửi báo cáo tổng hợp tình hình kho, khách khớp lại và hành động AI đã thực hiện tới Telegram chủ shop.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                    "required": ["title", "summary"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_second_brain",
                "description": "Tra cứu bộ não Second Brain (Memory, Wiki, Skills, Sources) của CitiLap để lấy chính sách, kịch bản xử lý từ chối và kinh nghiệm bán hàng.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "brain_name": {"type": "string"},
                        "limit": {"type": "integer", "default": 5},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "remember_to_second_brain",
                "description": "Ghi nhớ một quy tắc kinh doanh hoặc kinh nghiệm bán hàng bền vững vào Second Brain (tự lọc secret, PII, giá cũ và git-commit undo được).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note": {"type": "string"},
                        "brain_name": {"type": "string"},
                    },
                    "required": ["note"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_brain_learning_or_curator",
                "description": "Chạy một vòng Tự học (chưng cất tri thức từ hội thoại gần đây) hoặc Curator (dọn MEMORY.md và soát lỗi Wiki LINT không xóa file).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["learn", "curator"], "default": "learn"},
                        "brain_name": {"type": "string"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "mine_golden_sales_replies",
                "description": "Khai thác các cặp hỏi-đáp thực chiến chất lượng cao từ tin nhắn nhân viên Sale thật (ưu tiên đơn WON) nạp vào Semantic KB & Wiki Second Brain (ẩn PII & lọc giá cũ).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "brain_name": {"type": "string"},
                        "limit_conversations": {"type": "integer", "default": 50},
                        "distill_to_brain": {"type": "boolean", "default": True},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_brain_chat_reasoning",
                "description": "Agent đọc các đoạn chat chưa đọc trên Zalo/Pancake/Messenger/Group, tự suy luận nguyên nhân thắng/thua (WON/LOST), điểm yếu khi Sale thật tiếp quản, mâu thuẫn & tự cập nhật vào Second Brain.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "brain_name": {"type": "string"},
                        "limit_conversations": {"type": "integer", "default": 20},
                        "rescan_all": {"type": "boolean", "default": False},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "ask_brain_reasoning",
                "description": "Hỏi Bộ não Tự Suy Luận dựa trên Vault, các chu kỳ suy luận chat gần đây và Semantic KB (trích dẫn [[wikilink]], không bịa giá).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "brain_name": {"type": "string"},
                    },
                    "required": ["question"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "meta_list_pages",
                "description": "Liệt kê các Fanpage Meta đã kết nối trong hệ thống CitiLap (chỉ đọc).",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "meta_page_read_posts_comments",
                "description": "Đọc danh sách bài viết mới trên Fanpage hoặc bình luận của một post_id qua Meta Graph API (chỉ đọc).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "page_ref": {"type": "string"},
                        "post_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 10},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "meta_ads_read_insights",
                "description": "Đọc báo cáo chi tiêu, lượt hiển thị, CTR, CPC, chiến dịch Meta Ads (CHỈ ĐỌC, không tiêu tiền).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "account_id": {"type": "string"},
                        "date_preset": {"type": "string", "default": "last_7d"},
                        "level": {"type": "string", "default": "account"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "meta_page_reply_or_post",
                "description": "[BỊ CHẶN — FAIL-CLOSED] Không gửi/đăng bài trực tiếp qua Meta (kể cả FULL_AUTO) vì thiếu Truth Guardrail, kiểm tra HUMAN_ACTIVE và fencing. Hãy dùng draft_proactive_outreach, schedule_or_run_followups, quy trình duyệt bài đăng hoặc Sale trả lời trong Hộp chat.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["post", "reply_comment", "reply_messenger"]},
                        "message": {"type": "string"},
                        "page_ref": {"type": "string"},
                        "target_id": {"type": "string"},
                        "link": {"type": "string"},
                    },
                    "required": ["action", "message"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "zalo_read_inbox_or_threads",
                "description": "Liệt kê các nick Zalo Agent MCP đã kết nối hoặc danh sách hội thoại Zalo hiện có (chỉ đọc).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "connection_id": {"type": "string"},
                        "mode": {"type": "string", "enum": ["connections", "threads"], "default": "connections"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "zalo_send_message_safe",
                "description": "[BỊ CHẶN — FAIL-CLOSED] Không gửi tin Zalo trực tiếp từ văn bản LLM tự do (kể cả FULL_AUTO) vì thiếu Truth Guardrail, kiểm tra HUMAN_ACTIVE và fencing. Hãy dùng draft_proactive_outreach, schedule_or_run_followups hoặc Sale trả lời trong Hộp chat.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "thread_id": {"type": "string"},
                        "message": {"type": "string"},
                        "thread_type": {"type": "integer", "default": 0},
                        "connection_id": {"type": "string"},
                    },
                    "required": ["thread_id", "message"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "pancake_list_conversations",
                "description": "Đọc danh sách hội thoại mới/chưa đọc trên Pancake Hội thoại (pages.fm) của các trang đã kết nối (chỉ đọc).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "connection_id": {"type": "string"},
                        "search": {"type": "string"},
                        "unread_first": {"type": "boolean", "default": False},
                        "limit": {"type": "integer", "default": 15},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "pancake_read_messages",
                "description": "Đọc chi tiết lịch sử tin nhắn trong một hội thoại Pancake (chỉ đọc).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "customer_id": {"type": "string"},
                        "connection_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 30},
                    },
                    "required": ["conversation_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "pancake_sync_inbox_and_kb",
                "description": "Đồng bộ hội thoại Pancake về Hộp chat CitiLap, làm mới Hồ sơ khách và nạp kiến thức bán hàng (đã lọc PII/giá cũ) vào Pancake KB.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "connection_id": {"type": "string"},
                        "limit_conversations": {"type": "integer", "default": 10},
                        "also_ingest_kb": {"type": "boolean", "default": True},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "pancake_reply_safe",
                "description": "[BỊ CHẶN — FAIL-CLOSED] Không gửi trả lời Pancake trực tiếp từ văn bản LLM tự do (kể cả FULL_AUTO) vì thiếu Truth Guardrail và fencing. Hãy dùng draft_proactive_outreach, schedule_or_run_followups hoặc Sale trả lời trong Hộp chat.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "message": {"type": "string"},
                        "action": {"type": "string", "enum": ["reply_inbox", "reply_comment"], "default": "reply_inbox"},
                        "comment_id": {"type": "string"},
                        "connection_id": {"type": "string"},
                    },
                    "required": ["conversation_id", "message"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_post_purchase_retention",
                "description": "Đồng bộ các đơn hàng đã chốt WON để lên lịch chăm sóc sau bán 3 ngày (xin feedback) & 6 tháng (nhắc vệ sinh tra keo miễn phí) và xử lý các lịch đến hạn.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_daily_qa_coach",
                "description": "Chấm điểm chất lượng tư vấn của Sale (thang 100đ: tốc độ SLA, gửi ảnh/cấu hình, mời qua shop/COD, trả góp/thu cũ, bảo hành) và gửi tóm tắt 5 dòng về Telegram chủ shop.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit_conversations": {"type": "integer", "default": 30},
                        "send_telegram": {"type": "boolean", "default": True},
                    },
                },
            },
        },
    ]

    def __init__(self, *, catalog_adapter: CatalogAdapter):
        self.catalog_adapter = catalog_adapter
        self._last_planner_status: str = "UNAVAILABLE"
        self._last_planner_reason: str | None = None
        self._last_planner_rejected_count: int = 0

    def _record_decision(
        self,
        db: Session,
        *,
        cycle_id: str,
        tool_name: str,
        decision_type: str,
        reasoning: str,
        payload: dict[str, Any],
        execution_mode: str,
        status: str,
        result: dict[str, Any] | None = None,
        target_entity_id: str | None = None,
        account_id: str | None = None,
    ) -> AIAgentDecision:
        now = utcnow()
        row = AIAgentDecision(
            id=f"aid_{uuid.uuid4().hex[:10]}",
            cycle_id=cycle_id,
            tool_name=tool_name,
            decision_type=decision_type,
            target_entity_id=target_entity_id,
            account_id=account_id,
            reasoning=reasoning,
            payload_json=json.dumps(payload, ensure_ascii=False),
            execution_mode=execution_mode,
            status=status,
            result_json=json.dumps(result, ensure_ascii=False) if result is not None else None,
            created_at=now,
            executed_at=now if status == "EXECUTED" else None,
        )
        db.add(row)
        db.flush()
        return row

    def execute_tool(
        self,
        db: Session,
        *,
        tool_name: str,
        arguments: Any,
        autonomy_level: str,
    ) -> dict[str, Any]:
        """Execute a single registered tool safely behind strict trust-boundary validation."""
        try:
            clean_level = normalize_autonomy_level(autonomy_level)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        try:
            valid_tool, valid_args = validate_tool_invocation(tool_name, arguments)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        stop_all_guarded_tools = {
            "send_owner_briefing",
            "optimize_group_roi",
            "fan_out_multi_sale_post",
            "meta_page_reply_or_post",
            "zalo_send_message_safe",
            "pancake_reply_safe",
        }
        if valid_tool in stop_all_guarded_tools:
            caller_had_tx = db.in_transaction()
            stop_all_now = is_stop_all_enabled(db)
            if not caller_had_tx and db.in_transaction() and not (db.new or db.dirty or db.deleted):
                db.rollback()
            if stop_all_now:
                return {
                    "ok": False,
                    "error": "STOP_ALL_ACTIVE",
                    "blocked_by_stop_all": True,
                    "delivery_status": "blocked",
                }

        blocked_raw_workflows = {
            "meta_page_reply_or_post": "draft_proactive_outreach|schedule_or_run_followups|publish_plan_approval|inbox_human_reply",
            "zalo_send_message_safe": "draft_proactive_outreach|schedule_or_run_followups|inbox_human_reply",
            "pancake_reply_safe": "draft_proactive_outreach|schedule_or_run_followups|inbox_human_reply",
        }
        if valid_tool in blocked_raw_workflows:
            return {
                "ok": False,
                "delivery_status": "blocked",
                "error": f"RAW_OUTBOUND_TOOL_BLOCKED:{valid_tool}",
                "recommended_workflow": blocked_raw_workflows[valid_tool],
            }

        try:
            if valid_tool == "analyze_catalog_and_demand":
                report = compute_market_demand_report(
                    db,
                    catalog_adapter=self.catalog_adapter,
                    days=int(valid_args["days"]),
                )
                return {"ok": True, **report}

            if valid_tool == "find_reverse_demand_matches":
                matches = find_reverse_demand_matches(
                    db,
                    catalog_adapter=self.catalog_adapter,
                    sku_filter=valid_args.get("sku_filter"),
                    min_score=int(valid_args["min_score"]),
                    limit=15,
                )
                return {"ok": True, "match_count": len(matches), "matches": [m.to_dict() for m in matches]}

            if valid_tool == "schedule_or_run_followups":
                open_convs = unscheduled_conversations(db, limit=20)
                scheduled_cnt = 0
                for c in open_convs:
                    created = schedule_followups_for_conversation(db, conversation_id=c.id)
                    scheduled_cnt += len(created)
                run_res = process_due_followups(
                    db,
                    catalog_adapter=self.catalog_adapter,
                    autonomous_send=(clean_level == "FULL_AUTO"),
                )
                return {
                    "ok": bool(run_res.get("ok", False)),
                    "newly_scheduled": scheduled_cnt,
                    "due_processed": run_res.get("processed_count", 0),
                    "items": run_res.get("items", []),
                }

            if valid_tool == "run_post_purchase_retention":
                from app.autosale.retention_and_qa import (
                    bootstrap_retention_for_existing_won_orders,
                    trigger_or_process_due_care_schedules,
                )

                newly_bootstrapped = bootstrap_retention_for_existing_won_orders(db)
                care_res = trigger_or_process_due_care_schedules(
                    db,
                    autonomous_send=(clean_level == "FULL_AUTO"),
                )
                if not care_res.get("ok"):
                    return care_res
                return {
                    "ok": True,
                    "newly_scheduled": newly_bootstrapped,
                    "due_processed": care_res.get("processed_count", 0),
                    "items": care_res.get("items", []),
                }

            if valid_tool == "run_daily_qa_coach":
                from app.autosale.retention_and_qa import run_daily_qa_coach_audit

                return run_daily_qa_coach_audit(
                    db,
                    limit_conversations=int(valid_args["limit_conversations"]),
                    send_telegram=bool(valid_args["send_telegram"]),
                    telegram_notifier=notifier,
                )

            if valid_tool == "generate_spec_card":
                sku = str(valid_args["sku"])
                persona_id = str(valid_args["persona_id"])
                snap = self.catalog_adapter.prepare_snapshot()
                if snap is None or self.catalog_adapter.is_stale():
                    err_detail = self.catalog_adapter.last_refresh_error
                    err_code = f"CATALOG_STALE:{err_detail}" if err_detail else "CATALOG_STALE"
                    return {"ok": False, "error": err_code}
                item = snap.items_by_sku.get(sku)
                if item is None:
                    return {"ok": False, "error": f"SKU_NOT_FOUND:{sku}"}
                if item.status != CatalogStatus.CON_HANG.value:
                    return {"ok": False, "error": f"SKU_NOT_SELLABLE:{sku}:{item.status}"}
                out_path = generate_spec_card_png(item, persona_id=persona_id)
                return {"ok": True, "sku": item.sku, "file_path": str(out_path)}

            if valid_tool == "draft_proactive_outreach":
                sku = str(valid_args["sku"])
                source_id = str(valid_args["source_id"])
                account_id = str(valid_args["account_id"])

                # 1. Verify catalog freshness and sellable SKU truth
                snap = self.catalog_adapter.prepare_snapshot()
                if snap is None or self.catalog_adapter.is_stale():
                    err_detail = self.catalog_adapter.last_refresh_error
                    err_code = f"CATALOG_STALE:{err_detail}" if err_detail else "CATALOG_STALE"
                    return {"ok": False, "error": err_code}
                item = snap.items_by_sku.get(sku)
                if item is None:
                    return {"ok": False, "error": f"SKU_NOT_FOUND:{sku}"}
                if item.status != CatalogStatus.CON_HANG.value:
                    return {"ok": False, "error": f"SKU_NOT_SELLABLE:{sku}:{item.status}"}

                # 2. Reload Account fresh from DB (never trust stale identity map)
                acc = (
                    db.execute(
                        select(Account)
                        .where(Account.id == account_id)
                        .execution_options(populate_existing=True)
                    )
                    .scalar_one_or_none()
                )
                if acc is None:
                    return {"ok": False, "error": f"ACCOUNT_NOT_FOUND:{account_id}"}
                if acc.status != AccountStatus.ACTIVE.value or acc.stop_flag:
                    return {"ok": False, "error": f"ACCOUNT_INACTIVE_OR_STOPPED:{account_id}"}

                # 3. Reload source fresh from DB (Conversation or DiscoveredPost)
                src_conv = (
                    db.execute(
                        select(Conversation)
                        .where(Conversation.id == source_id)
                        .execution_options(populate_existing=True)
                    )
                    .scalar_one_or_none()
                )
                src_post = (
                    None
                    if src_conv is not None
                    else db.execute(
                        select(DiscoveredPost)
                        .where(DiscoveredPost.id == source_id)
                        .execution_options(populate_existing=True)
                    ).scalar_one_or_none()
                )
                if src_conv is None and src_post is None:
                    return {"ok": False, "error": f"SOURCE_NOT_FOUND:{source_id}"}

                if src_conv is not None:
                    customer_name = src_conv.customer_name or "Anh/chị"
                else:
                    assert src_post is not None
                    customer_name = src_post.author_name or "Anh/chị"

                # 4. Always render commercial copy strictly from verified CatalogItem (never trust LLM price/spec in message_text)
                price_str = f"{int(item.price_vnd):,}đ".replace(",", ".")
                batt_part = f" (pin: {item.battery_test})" if item.battery_test else ""
                verified_text = (
                    f"Chào {customer_name}, bên CitiLap hiện đang sẵn hàng mẫu {item.model_name} "
                    f"({item.specs_summary}) giá {price_str}{batt_part}. "
                    f"Anh/chị cần em gửi thêm thông tin chi tiết hoặc ảnh thực tế thì nhắn em nhé!"
                )

                if src_conv is not None:
                    if (src_conv.external_thread_id or "").startswith(("draft_post:", "proactive_")):
                        return {"ok": False, "error": "SYNTHETIC_DRAFT_SOURCE_NOT_ALLOWED"}
                    if src_conv.lead_outcome in ("WON", "LOST"):
                        return {"ok": False, "error": f"CONVERSATION_CLOSED:{src_conv.lead_outcome}"}
                    if src_conv.handoff_state == HandoffState.HUMAN_ACTIVE.value:
                        return {"ok": False, "error": "CONVERSATION_HUMAN_ACTIVE"}
                    if src_conv.handoff_state == HandoffState.WAITING_HUMAN.value:
                        return {"ok": False, "error": "CONVERSATION_WAITING_HUMAN"}
                    if acc.messenger_mode == MessengerMode.HUMAN_ONLY.value:
                        return {"ok": False, "error": "ACCOUNT_HUMAN_ONLY"}
                    if src_conv.account_id != account_id:
                        return {"ok": False, "error": f"ACCOUNT_MISMATCH:{src_conv.account_id}!={account_id}"}

                    from app.autosale.inbox_control import (
                        effective_ai_policy,
                        evaluate_verified_customer_ai_ownership,
                        is_anyone_typing_on_conversation,
                    )
                    from app.autosale.inbox_pro import (
                        customer_opted_out,
                        customer_sales_facts,
                        is_conversation_human_yielding,
                    )
                    from app.core.models import ConversationContext

                    if src_conv.channel_type == ChannelType.TIKTOK.value:
                        return {"ok": False, "error": "CHANNEL_UNSUPPORTED:TIKTOK"}
                    conv_ctx = db.get(ConversationContext, src_conv.id, populate_existing=True)
                    if conv_ctx is not None and conv_ctx.peer_kind == "GROUP":
                        return {"ok": False, "error": "GROUP_THREAD_UNSUPPORTED"}
                    ai_policy = effective_ai_policy(db, account_id)
                    if ai_policy.profile == "warranty" or not ai_policy.allow_draft:
                        return {"ok": False, "error": "INBOX_POLICY_WARRANTY_BLOCKED"}
                    if customer_opted_out(db, src_conv.id) or customer_sales_facts(db, src_conv.id).get("opt_out"):
                        return {"ok": False, "error": "CUSTOMER_OPT_OUT"}
                    if is_anyone_typing_on_conversation(src_conv.id):
                        return {"ok": False, "error": "CONVERSATION_HUMAN_TYPING"}
                    if is_conversation_human_yielding(db, src_conv.id, cleanup_expired=False):
                        return {"ok": False, "error": "CONVERSATION_HUMAN_YIELDING"}
                    peer_block, _peer_cid = evaluate_verified_customer_ai_ownership(
                        db, src_conv, read_only=True
                    )
                    if peer_block is not None:
                        return {"ok": False, "error": f"CONVERSATION_PEER_OWNER_ACTIVE:{peer_block}"}

                    dedup_source_id = f"br:ai_outreach:{src_conv.id}:{item.sku}"
                    existing_draft = (
                        db.query(Message)
                        .filter(
                            Message.conversation_id == src_conv.id,
                            Message.source_id == dedup_source_id,
                        )
                        .first()
                    )
                    if existing_draft is not None:
                        return {
                            "ok": True,
                            "conversation_id": src_conv.id,
                            "sku": item.sku,
                            "source_type": "CONVERSATION",
                            "deduplicated": True,
                            "draft_only": True,
                        }

                    # Claiming a decision does not lock its source. Serialize the
                    # final check with the insert, after catalog and consent reads.
                    if _outreach_stopped_before_write(db):
                        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
                    allowed_account = db.scalar(
                        select(Account.id).where(
                            Account.id == account_id,
                            Account.status == AccountStatus.ACTIVE.value,
                            Account.stop_flag.is_(False),
                            Account.messenger_mode.in_([MessengerMode.AI_DRAFT.value, MessengerMode.AI_AUTO.value]),
                        ).with_for_update(read=True)
                    )
                    if allowed_account is None:
                        return {"ok": False, "error": "OUTREACH_ACCOUNT_BLOCKED"}
                    allowed_thread = db.scalar(
                        select(Conversation.id).where(
                            Conversation.id == source_id,
                            Conversation.account_id == account_id,
                            Conversation.external_thread_id == src_conv.external_thread_id,
                            Conversation.handoff_version == src_conv.handoff_version,
                            Conversation.context_version == src_conv.context_version,
                            Conversation.handoff_state.in_([
                                HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value,
                                HandoffState.READY_FOR_AI.value,
                            ]),
                            Conversation.lead_outcome == src_conv.lead_outcome,
                        ).with_for_update(read=True)
                    )
                    if allowed_thread is None:
                        return {"ok": False, "error": "OUTREACH_STALE_CONTEXT"}
                    # Re-check policy, opt-out, typing, yield, and peer ownership under write lock
                    ai_policy_final = effective_ai_policy(db, account_id)
                    if ai_policy_final.profile == "warranty" or not ai_policy_final.allow_draft:
                        return {"ok": False, "error": "INBOX_POLICY_WARRANTY_BLOCKED"}
                    if customer_opted_out(db, src_conv.id):
                        return {"ok": False, "error": "CUSTOMER_OPT_OUT"}
                    if is_anyone_typing_on_conversation(src_conv.id):
                        return {"ok": False, "error": "CONVERSATION_HUMAN_TYPING"}
                    if is_conversation_human_yielding(db, src_conv.id, cleanup_expired=False):
                        return {"ok": False, "error": "CONVERSATION_HUMAN_YIELDING"}
                    peer_block_final, _peer_cid_final = evaluate_verified_customer_ai_ownership(
                        db, src_conv, read_only=True
                    )
                    if peer_block_final is not None:
                        return {"ok": False, "error": f"CONVERSATION_PEER_OWNER_ACTIVE:{peer_block_final}"}

                    # Keep original thread and handoff_state untouched!
                    db.add(
                        Message(
                            id=f"msg_ai_out_{uuid.uuid4().hex[:10]}",
                            conversation_id=src_conv.id,
                            channel_type=src_conv.channel_type,
                            account_id=src_conv.account_id,
                            external_msg_id=f"m_pro_{src_conv.id}_{item.sku}",
                            sender_origin=SenderOrigin.AI.value,
                            source_id=dedup_source_id,
                            content_text=f"[NHÁP HỎI THĂM KHỚP KHO — SKU {item.sku}]\n{verified_text}",
                            created_at=utcnow(),
                        )
                    )
                    db.commit()
                    return {
                        "ok": True,
                        "conversation_id": src_conv.id,
                        "sku": item.sku,
                        "source_type": "CONVERSATION",
                        "deduplicated": False,
                        "draft_only": True,
                    }

                # Source is a DiscoveredPost (no real Messenger thread yet):
                # Enforce account binding & PERSONAL active account; NEVER create synthetic AI_AUTO!
                assert src_post is not None
                from app.autosale.inbox_control import effective_ai_policy

                if acc.channel_type != ChannelType.PERSONAL.value:
                    return {"ok": False, "error": f"ACCOUNT_CHANNEL_NOT_PERSONAL:{acc.channel_type}"}
                if acc.messenger_mode == MessengerMode.HUMAN_ONLY.value:
                    return {"ok": False, "error": "ACCOUNT_HUMAN_ONLY"}
                post_policy = effective_ai_policy(db, account_id)
                if post_policy.profile == "warranty" or not post_policy.allow_draft:
                    return {"ok": False, "error": "INBOX_POLICY_WARRANTY_BLOCKED"}
                if src_post.assigned_account_id and src_post.assigned_account_id != account_id:
                    return {
                        "ok": False,
                        "error": f"POST_ACCOUNT_MISMATCH:{src_post.assigned_account_id}!={account_id}",
                    }
                if _outreach_stopped_before_write(db):
                    return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
                allowed_post_account = db.scalar(
                    select(Account.id).where(
                        Account.id == account_id,
                        Account.channel_type == ChannelType.PERSONAL.value,
                        Account.status == AccountStatus.ACTIVE.value,
                        Account.stop_flag.is_(False),
                        Account.messenger_mode.in_([MessengerMode.AI_DRAFT.value, MessengerMode.AI_AUTO.value]),
                    ).with_for_update(read=True)
                )
                if allowed_post_account is None:
                    return {"ok": False, "error": "OUTREACH_ACCOUNT_BLOCKED"}
                post_policy_final = effective_ai_policy(db, account_id)
                if post_policy_final.profile == "warranty" or not post_policy_final.allow_draft:
                    return {"ok": False, "error": "INBOX_POLICY_WARRANTY_BLOCKED"}
                ext_thread = f"draft_post:{src_post.id}"
                conv = (
                    db.query(Conversation)
                    .filter(
                        Conversation.channel_type == ChannelType.PERSONAL.value,
                        Conversation.account_id == account_id,
                        Conversation.external_thread_id == ext_thread,
                    )
                    .first()
                )
                if conv is None:
                    conv = Conversation(
                        id=f"conv_ai_{uuid.uuid4().hex[:10]}",
                        channel_type=ChannelType.PERSONAL.value,
                        account_id=account_id,
                        external_thread_id=ext_thread,
                        customer_name=customer_name,
                        source_tag=f"src:post_draft:{src_post.id}:{item.sku}",
                        handoff_state=HandoffState.AI_DRAFT.value,
                        handoff_version=1,
                        context_version=1,
                        sync_state=SyncState.SYNC_GAP.value,
                        lead_outcome="QUALIFIED",
                        created_at=utcnow(),
                    )
                    db.add(conv)
                    db.flush()

                dedup_source_id = f"br:ai_outreach:{src_post.id}:{item.sku}"
                existing_draft = (
                    db.query(Message)
                    .filter(
                        Message.conversation_id == conv.id,
                        Message.source_id == dedup_source_id,
                    )
                    .first()
                )
                if existing_draft is not None:
                    db.commit()
                    return {
                        "ok": True,
                        "conversation_id": conv.id,
                        "sku": item.sku,
                        "source_type": "DISCOVERED_POST",
                        "deduplicated": True,
                        "draft_only": True,
                        "can_auto_send": False,
                    }

                db.add(
                    Message(
                        id=f"msg_ai_out_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=conv.channel_type,
                        account_id=account_id,
                        external_msg_id=f"m_pro_{src_post.id}_{item.sku}",
                        sender_origin=SenderOrigin.AI.value,
                        source_id=dedup_source_id,
                        content_text=(
                            f"[NHÁP HỎI THĂM TỪ BÀI GROUP — CHƯA CÓ MESSENGER THREAD THẬT — SKU {item.sku}]\n"
                            f"{verified_text}"
                        ),
                        created_at=utcnow(),
                    )
                )
                db.commit()
                return {
                    "ok": True,
                    "conversation_id": conv.id,
                    "sku": item.sku,
                    "source_type": "DISCOVERED_POST",
                    "deduplicated": False,
                    "draft_only": True,
                    "can_auto_send": False,
                }

            if valid_tool == "optimize_group_roi":
                report = compute_market_demand_report(db, catalog_adapter=self.catalog_adapter, days=30)
                paused: list[str] = []
                for row in report["group_roi"]:
                    if row["verdict"] == "SUGGEST_PAUSE" and row["allow_comment"]:
                        grp = db.get(FacebookGroup, row["group_id"])
                        if grp is not None:
                            grp.allow_comment = False
                            paused.append(grp.id)
                if paused:
                    db.commit()
                return {"ok": True, "paused_low_roi_groups": paused}

            if valid_tool == "fan_out_multi_sale_post":
                raw_max = valid_args.get("max_sales")
                effective_max = (
                    int(raw_max)
                    if raw_max is not None
                    else int(settings.multi_sale_max_sales_per_post or 3)
                )
                res = fan_out_post_to_multiple_sales(
                    db,
                    post_id=str(valid_args["post_id"]),
                    catalog_adapter=self.catalog_adapter,
                    max_sales=effective_max,
                )
                if not isinstance(res, dict):
                    return {"ok": False, "error": "INVALID_TOOL_OUTPUT:fan_out_multi_sale_post"}
                return res

            if valid_tool == "send_owner_briefing":
                title = str(valid_args["title"])
                summary = str(valid_args["summary"])
                sent = notifier.send_alert(title=title, body=summary)
                return {"ok": bool(sent), "title": title}

            if valid_tool == "search_second_brain":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                hits = search_brain(b_root, str(valid_args["query"]), limit=int(valid_args["limit"]))
                return {"ok": True, "brain": b_root.name, "hits_count": len(hits), "hits": hits}

            if valid_tool == "remember_to_second_brain":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                res = run_learning_cycle(
                    db,
                    b_root,
                    source_text=f"Ghi nhớ: {valid_args['note']}",
                    mode="auto",
                    reason="ai_director",
                )
                return res

            if valid_tool == "run_brain_learning_or_curator":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                act = str(valid_args["action"])
                if act == "curator":
                    return run_curator(b_root)
                return run_learning_cycle(db, b_root, reason="ai_director")

            if valid_tool == "mine_golden_sales_replies":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                return mine_golden_sales_exemplars(
                    db,
                    b_root,
                    limit_conversations=int(valid_args["limit_conversations"]),
                    distill_to_brain=bool(valid_args["distill_to_brain"]),
                )

            if valid_tool == "run_brain_chat_reasoning":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                return run_chat_reasoning_cycle(
                    db,
                    b_root,
                    limit_conversations=int(valid_args["limit_conversations"]),
                    rescan_all=bool(valid_args["rescan_all"]),
                    reason="ai_director",
                )

            if valid_tool == "ask_brain_reasoning":
                b_root = get_brain_root(valid_args.get("brain_name"), auto_init=True)
                return ask_brain_with_reasoning(
                    db,
                    b_root,
                    question=str(valid_args["question"]),
                )

            if valid_tool == "meta_list_pages":
                pages = list_connected_meta_pages(db)
                return {"ok": True, "pages_count": len(pages), "pages": pages}

            if valid_tool == "meta_page_read_posts_comments":
                post_id = valid_args.get("post_id")
                if post_id:
                    return fb_page_comments(
                        db,
                        post_id=str(post_id),
                        page_ref=valid_args.get("page_ref"),
                        limit=int(valid_args["limit"]),
                    )
                return fb_page_posts(
                    db,
                    page_ref=valid_args.get("page_ref"),
                    limit=int(valid_args["limit"]),
                )

            if valid_tool == "meta_ads_read_insights":
                return meta_ads_read_insights(
                    db,
                    account_id=valid_args.get("account_id"),
                    date_preset=str(valid_args["date_preset"]),
                    level=str(valid_args["level"]),
                )

            if valid_tool == "zalo_read_inbox_or_threads":
                if str(valid_args["mode"]) == "threads":
                    return zalo_list_threads(db, connection_id=valid_args.get("connection_id"))
                conns = list_zalo_connections(db)
                return {"ok": True, "connections_count": len(conns), "connections": conns}

            if valid_tool == "pancake_list_conversations":
                if not valid_args.get("connection_id") and not list_pancake_connections(db):
                    return {"ok": True, "connections_count": 0, "conversations": []}
                return pancake_list_conversations(
                    db,
                    connection_id=valid_args.get("connection_id"),
                    search=valid_args.get("search"),
                    unread_first=bool(valid_args["unread_first"]),
                    limit=int(valid_args["limit"]),
                )

            if valid_tool == "pancake_read_messages":
                return pancake_get_messages(
                    db,
                    conversation_id=str(valid_args["conversation_id"]),
                    customer_id=valid_args.get("customer_id"),
                    connection_id=valid_args.get("connection_id"),
                    limit=int(valid_args["limit"]),
                )

            if valid_tool == "pancake_sync_inbox_and_kb":
                return sync_pancake_to_inbox_and_kb(
                    db,
                    connection_id=valid_args.get("connection_id"),
                    limit_conversations=int(valid_args["limit_conversations"]),
                    also_ingest_kb=bool(valid_args["also_ingest_kb"]),
                )

            return {"ok": False, "error": f"UNKNOWN_TOOL:{valid_tool}"}
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            return {
                "ok": False,
                "uncertain": True,
                "error": f"TOOL_EXECUTION_ERROR:{type(exc).__name__}:{exc}",
            }

    def _plan_with_9router_llm(
        self,
        *,
        goal: str,
        context_snapshot: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        """
        Ask 9Router OpenAI-compatible LLM to choose tool calls for the user's goal.
        Distinguishes:
        - `None` (`UNAVAILABLE`): LLM disabled, network error, or HTTP != 200 (fallback allowed).
        - `[]` (`NO_ACTION`): HTTP 200 with valid envelope and 0 tool calls (no fallback mutations).
        - `[]` (`REJECTED_MALFORMED`): HTTP 200 with invalid JSON/envelope or all tool calls rejected
          (no fallback mutations, cycle reports failure/audit `PLANNER_REJECTED`).
        - `[...]` (`VALID_PLAN`): HTTP 200 with >= 1 validated tool call.
        """
        self._last_planner_status = "UNAVAILABLE"
        self._last_planner_reason = None
        self._last_planner_rejected_count = 0

        if settings.ai_provider_mode not in ("direct_9router", "cloud_ai"):
            self._last_planner_reason = "offline_or_unconfigured"
            return None
        if settings.ai_provider_mode == "direct_9router" and not settings.ninerouter_api_key.strip():
            self._last_planner_reason = "offline_or_unconfigured"
            return None
        brain_ctx = build_brain_prompt_context(query=goal)
        system_prompt = (
            "Bạn là AI Giám đốc Kinh doanh Tự chủ (AI Sales Director) của shop laptop CitiLap. "
            "Nhiệm vụ của bạn là phân tích tình trạng kho máy, nhu cầu khách hàng, lịch chăm sóc và gọi các tool phù hợp "
            "để tăng doanh số bán laptop. Luôn tuân thủ giá thật trong kho, không bịa thông số."
            + (f"\n\n{brain_ctx}" if brain_ctx else "")
        )
        user_prompt = (
            f"Mục tiêu hiện tại: {goal}\n"
            f"Tóm tắt dữ liệu hệ thống: {json.dumps(context_snapshot, ensure_ascii=False)}"
        )
        if settings.ai_provider_mode == "cloud_ai":
            from app.ai.providers import call_cloud_chat_completion

            ok_c, data_c, meta_c = call_cloud_chat_completion(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                role="select",
                tools=self.TOOL_SCHEMAS,
                tool_choice="auto",
                temperature=0.2,
            )
            if not ok_c or not isinstance(data_c, dict):
                self._last_planner_reason = str(meta_c.get("error") or "cloud_ai_unavailable")
                return None
            data = data_c
        else:
            url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
            try:
                with httpx.Client(timeout=min(20.0, float(settings.ai_timeout_seconds))) as client:
                    resp = client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {settings.ninerouter_api_key.strip()}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": settings.ninerouter_select_model,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                            "tools": self.TOOL_SCHEMAS,
                            "tool_choice": "auto",
                            "temperature": 0.2,
                        },
                    )
                if resp.status_code != 200:
                    self._last_planner_reason = f"http_{resp.status_code}"
                    return None
            except Exception as exc:
                self._last_planner_reason = f"http_error:{type(exc).__name__}"
                return None

            try:
                data = resp.json()
            except Exception:
                self._last_planner_status = "REJECTED_MALFORMED"
                self._last_planner_reason = "invalid_json"
                return []
        if not isinstance(data, dict):
            self._last_planner_status = "REJECTED_MALFORMED"
            self._last_planner_reason = "envelope_not_object"
            return []
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            self._last_planner_status = "REJECTED_MALFORMED"
            self._last_planner_reason = "choices_missing_or_invalid"
            return []
        choice = choices[0]
        if not isinstance(choice, dict):
            self._last_planner_status = "REJECTED_MALFORMED"
            self._last_planner_reason = "choice_not_object"
            return []
        msg = choice.get("message")
        if not isinstance(msg, dict):
            self._last_planner_status = "REJECTED_MALFORMED"
            self._last_planner_reason = "message_not_object"
            return []
        tool_calls = msg.get("tool_calls")
        if tool_calls is None or (isinstance(tool_calls, list) and len(tool_calls) == 0):
            self._last_planner_status = "NO_ACTION"
            self._last_planner_reason = "no_tool_calls"
            return []
        if not isinstance(tool_calls, list):
            self._last_planner_status = "REJECTED_MALFORMED"
            self._last_planner_reason = "tool_calls_not_list"
            return []

        raw_content = msg.get("content")
        msg_reasoning = raw_content.strip() if isinstance(raw_content, str) and raw_content.strip() else None

        planned: list[dict[str, Any]] = []
        rejected_count = 0
        for tc in tool_calls[:8]:
            if not isinstance(tc, dict):
                rejected_count += 1
                continue
            fn = tc.get("function")
            if not isinstance(fn, dict):
                rejected_count += 1
                continue
            name = fn.get("name")
            if not isinstance(name, str) or name not in TOOL_ARG_MODELS:
                rejected_count += 1
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                if not raw_args.strip():
                    rejected_count += 1
                    continue
                try:
                    parsed_args = json.loads(raw_args)
                except Exception:
                    rejected_count += 1
                    continue
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                rejected_count += 1
                continue
            if not isinstance(parsed_args, dict):
                rejected_count += 1
                continue
            try:
                valid_tool, valid_args = validate_tool_invocation(name, parsed_args)
            except ValueError:
                rejected_count += 1
                continue
            planned.append(
                {
                    "tool_name": valid_tool,
                    "arguments": valid_args,
                    "reasoning": msg_reasoning or f"AI LLM chọn gọi tool {valid_tool}",
                }
            )

        self._last_planner_rejected_count = rejected_count
        if planned:
            self._last_planner_status = "VALID_PLAN"
            self._last_planner_reason = "partial_tool_calls_rejected" if rejected_count > 0 else None
            return planned
        self._last_planner_status = "REJECTED_MALFORMED"
        self._last_planner_reason = "all_tool_calls_rejected"
        return []

    def run_autonomous_cycle(
        self,
        db: Session,
        *,
        goal: str = "Phân tích kho máy, tìm khách cũ khớp kho để hỏi thăm, cập nhật lịch follow-up và báo cáo chủ shop",
        autonomy_level: str | None = None,
    ) -> dict[str, Any]:
        """
        Run a full AI Sales Director decision cycle:
        1. Collect live state (catalog stock, market demand, reverse matches, open conversations).
        2. Plan tool actions (via 9Router LLM Tool-Calling when online, or deterministic autonomous planner offline).
        3. Execute safe internal tools immediately in `SEMI_AUTO` / `FULL_AUTO`; propose outbound/mutating actions
           in `ADVISORY` mode or execute them automatically in `FULL_AUTO` (always honoring `STOP_ALL`).
        """
        raw_level = settings.ai_autonomy_level if autonomy_level is None else autonomy_level
        level = normalize_autonomy_level(raw_level)

        cycle_id = f"cyc_{uuid.uuid4().hex[:10]}"
        caller_had_tx = db.in_transaction()
        stop_all = is_stop_all_enabled(db)

        # Always start with fresh market + reverse match context
        demand_report = compute_market_demand_report(db, catalog_adapter=self.catalog_adapter, days=30)
        reverse_matches = find_reverse_demand_matches(
            db, catalog_adapter=self.catalog_adapter, min_score=55, limit=10
        )
        sellable = self.catalog_adapter.get_sellable_items(limit=20)
        active_sales = (
            db.query(Account)
            .filter(
                Account.channel_type == ChannelType.PERSONAL.value,
                Account.status == AccountStatus.ACTIVE.value,
                Account.stop_flag.is_(False),
            )
            .count()
        )

        context_snapshot = {
            "sellable_stock_count": len(sellable),
            "top_skus": [s.sku for s in sellable[:5]],
            "total_buyer_leads_30d": demand_report["total_buyer_leads"],
            "missed_demand_count": demand_report["missed_demand_count"],
            "reverse_matches_found": len(reverse_matches),
            "active_sales_count": active_sales,
            "stop_all": stop_all,
        }

        # Release the read-only snapshot transaction before any outbound planner HTTP call
        # without ever committing or discarding a caller's pre-existing transaction/writes.
        if not caller_had_tx and db.in_transaction() and not (db.new or db.dirty or db.deleted):
            db.rollback()

        self._last_planner_status = "UNAVAILABLE"
        self._last_planner_reason = None
        self._last_planner_rejected_count = 0
        llm_plan = self._plan_with_9router_llm(goal=goal, context_snapshot=context_snapshot)
        decisions: list[dict[str, Any]] = []

        # Safe analytical & internal tools that SEMI_AUTO & FULL_AUTO execute immediately
        safe_auto_tools = {
            "analyze_catalog_and_demand",
            "find_reverse_demand_matches",
            "generate_spec_card",
            "send_owner_briefing",
            "search_second_brain",
            "remember_to_second_brain",
            "run_brain_learning_or_curator",
            "mine_golden_sales_replies",
            "run_brain_chat_reasoning",
            "ask_brain_reasoning",
            "meta_list_pages",
            "meta_page_read_posts_comments",
            "meta_ads_read_insights",
            "zalo_read_inbox_or_threads",
            "pancake_list_conversations",
            "pancake_read_messages",
            "pancake_sync_inbox_and_kb",
            "run_post_purchase_retention",
            "run_daily_qa_coach",
        }

        planned_actions: list[dict[str, Any]] = []
        used_llm_planner = llm_plan is not None
        if llm_plan is not None:
            planner_status = (
                self._last_planner_status
                if self._last_planner_status != "UNAVAILABLE"
                else ("VALID_PLAN" if llm_plan else "NO_ACTION")
            )
            planner_reason = self._last_planner_reason
            planned_actions = llm_plan
        else:
            planner_status = "UNAVAILABLE"
            planner_reason = self._last_planner_reason
            # Deterministic Autonomous Planner (works 100% offline & as reliable fallback)
            planned_actions.append(
                {
                    "tool_name": "analyze_catalog_and_demand",
                    "arguments": {"days": 30},
                    "reasoning": f"Phân tích kho ({len(sellable)} máy sẵn bán), {demand_report['total_buyer_leads']} khách nét và {demand_report['missed_demand_count']} nhu cầu thiếu hàng.",
                }
            )
            if reverse_matches:
                for m in reverse_matches[:3]:
                    planned_actions.append(
                        {
                            "tool_name": "draft_proactive_outreach",
                            "arguments": {
                                "sku": m.sku,
                                "customer_name": m.customer_name,
                                "source_id": m.source_id,
                                "account_id": m.account_id,
                                "message_text": m.suggested_message,
                            },
                            "reasoning": f"Khách '{m.customer_name}' khớp {m.match_score}/100 với máy sẵn kho {m.model_name} ({', '.join(m.match_reasons[:2])}).",
                            "target_entity_id": m.source_id,
                            "account_id": m.account_id,
                        }
                    )
            planned_actions.append(
                {
                    "tool_name": "schedule_or_run_followups",
                    "arguments": {},
                    "reasoning": "Kiểm tra các hội thoại chưa chốt đơn để lên lịch nhắc khách 24h/72h và xử lý lịch đến hạn.",
                }
            )
            if sellable:
                planned_actions.append(
                    {
                        "tool_name": "generate_spec_card",
                        "arguments": {"sku": sellable[0].sku, "persona_id": "sale_1"},
                        "reasoning": f"Tạo sẵn ảnh Spec-Card báo giá chuẩn thương hiệu CitiLap cho mã {sellable[0].model_name} ({sellable[0].sku}).",
                        "target_entity_id": sellable[0].sku,
                    }
                )
            low_roi = [g for g in demand_report["group_roi"] if g["verdict"] == "SUGGEST_PAUSE" and g["allow_comment"]]
            if low_roi:
                planned_actions.append(
                    {
                        "tool_name": "optimize_group_roi",
                        "arguments": {},
                        "reasoning": f"Phát hiện {len(low_roi)} Group quét nhiều bài nhưng 0 khách nét — đề xuất tạm tắt để dồn quota cho Group vàng.",
                    }
                )
            brief_body = (
                f"• Kho sẵn bán: {len(sellable)} mã\n"
                f"• Khách cũ khớp máy mới/sẵn kho: {len(reverse_matches)} cơ hội\n"
                f"• Nhu cầu khách hỏi nhưng kho thiếu: {demand_report['missed_demand_count']} bài\n"
                f"• Chế độ AI: {level}"
            )
            planned_actions.append(
                {
                    "tool_name": "send_owner_briefing",
                    "arguments": {"title": "AI Giám đốc Kinh doanh — Báo cáo chu kỳ tự chủ", "summary": brief_body},
                    "reasoning": "Gửi tóm tắt kết quả phân tích & hành động về Telegram chủ shop.",
                }
            )

        for act in planned_actions:
            raw_t_name = act.get("tool_name")
            raw_t_args = act.get("arguments")
            t_reason = str(act.get("reasoning") or "")
            try:
                t_name, t_args = validate_tool_invocation(raw_t_name, raw_t_args)
            except ValueError as exc:
                row = self._record_decision(
                    db,
                    cycle_id=cycle_id,
                    tool_name=str(raw_t_name or "INVALID_TOOL")[:64],
                    decision_type="REJECTED_INVALID_PLAN",
                    reasoning=t_reason,
                    payload={"raw_arguments_type": type(raw_t_args).__name__},
                    execution_mode=level,
                    status="FAILED",
                    result={"ok": False, "error": str(exc)},
                    target_entity_id=act.get("target_entity_id"),
                    account_id=act.get("account_id"),
                )
                db.commit()
                decisions.append(
                    {
                        "id": row.id,
                        "tool_name": row.tool_name,
                        "status": row.status,
                        "reasoning": row.reasoning,
                    }
                )
                continue

            should_exec = (
                level == "FULL_AUTO"
                or (level == "SEMI_AUTO" and (t_name in safe_auto_tools or t_name in ("draft_proactive_outreach", "schedule_or_run_followups")))
            )
            if level == "ADVISORY" and t_name not in ("analyze_catalog_and_demand", "find_reverse_demand_matches"):
                should_exec = False

            if should_exec:
                # Persist decision as EXECUTING BEFORE any side effect so a rollback in this or a
                # subsequent tool can never erase prior decision audits.
                row = self._record_decision(
                    db,
                    cycle_id=cycle_id,
                    tool_name=t_name,
                    decision_type="AUTONOMOUS_EXECUTION",
                    reasoning=t_reason,
                    payload=t_args,
                    execution_mode=level,
                    status="EXECUTING",
                    result=None,
                    target_entity_id=act.get("target_entity_id"),
                    account_id=act.get("account_id"),
                )
                decision_id = row.id
                db.commit()

                try:
                    res = self.execute_tool(db, tool_name=t_name, arguments=t_args, autonomy_level=level)
                except Exception as exc:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    res = {
                        "ok": False,
                        "uncertain": True,
                        "error": f"TOOL_EXECUTION_ERROR:{type(exc).__name__}:{exc}",
                    }
                    status_val = "UNCERTAIN"
                else:
                    if not isinstance(res, dict):
                        res = {"ok": False, "error": "INVALID_TOOL_OUTPUT:must_be_dict"}
                        status_val = "FAILED"
                    elif res.get("ok") is True:
                        status_val = "EXECUTED"
                    elif res.get("uncertain") is True or str(res.get("error") or "").startswith(
                        "TOOL_EXECUTION_ERROR:"
                    ):
                        status_val = "UNCERTAIN"
                    else:
                        status_val = "FAILED"

                db.execute(
                    update(AIAgentDecision)
                    .where(
                        AIAgentDecision.id == decision_id,
                        AIAgentDecision.status == "EXECUTING",
                    )
                    .values(
                        status=status_val,
                        result_json=json.dumps(res, ensure_ascii=False),
                        executed_at=utcnow(),
                    )
                    .execution_options(synchronize_session=False)
                )
                db.commit()
                decisions.append(
                    {
                        "id": decision_id,
                        "tool_name": t_name,
                        "status": status_val,
                        "reasoning": t_reason,
                        "blocked_by_stop_all": bool(isinstance(res, dict) and res.get("blocked_by_stop_all")),
                    }
                )
            else:
                row = self._record_decision(
                    db,
                    cycle_id=cycle_id,
                    tool_name=t_name,
                    decision_type="PROPOSED_ACTION",
                    reasoning=t_reason,
                    payload=t_args,
                    execution_mode=level,
                    status="PROPOSED",
                    result=None,
                    target_entity_id=act.get("target_entity_id"),
                    account_id=act.get("account_id"),
                )
                db.commit()
                try:
                    notifier.send_decision_approval_prompt(
                        decision_id=row.id,
                        tool_name=row.tool_name,
                        summary=row.reasoning or json.dumps(t_args, ensure_ascii=False),
                    )
                except Exception:
                    pass
                decisions.append(
                    {
                        "id": row.id,
                        "tool_name": row.tool_name,
                        "status": row.status,
                        "reasoning": row.reasoning,
                    }
                )

        failed_decisions_count = sum(1 for d in decisions if d["status"] in ("FAILED", "UNCERTAIN"))
        uncertain_decisions_count = sum(1 for d in decisions if d["status"] == "UNCERTAIN")
        stop_all_blocked_count = sum(
            1 for d in decisions if d["status"] == "FAILED" and d.get("blocked_by_stop_all")
        )
        if planner_status == "REJECTED_MALFORMED":
            cycle_ok = False
            audit_result = "PLANNER_REJECTED"
        elif planner_status == "NO_ACTION" and not decisions:
            cycle_ok = True
            audit_result = "NO_ACTION"
        elif (
            failed_decisions_count > 0
            and uncertain_decisions_count == 0
            and stop_all_blocked_count == failed_decisions_count
        ):
            cycle_ok = True
            audit_result = "BLOCKED_STOP_ALL"
        elif failed_decisions_count > 0:
            cycle_ok = True
            audit_result = "PARTIAL_FAILURE"
        else:
            cycle_ok = True
            audit_result = "SUCCEEDED"

        db.add(
            AuditLog(
                actor="ai_sales_director",
                action="AI_DIRECTOR_CYCLE",
                result=audit_result,
                details_json=json.dumps(
                    {
                        "cycle_id": cycle_id,
                        "autonomy_level": level,
                        "goal": goal[:200],
                        "decisions_count": len(decisions),
                        "failed_decisions_count": failed_decisions_count,
                        "used_llm_planner": used_llm_planner,
                        "planner_status": planner_status,
                        "planner_reason": planner_reason,
                        "planner_rejected_count": self._last_planner_rejected_count,
                    },
                    ensure_ascii=False,
                ),
                created_at=utcnow(),
            )
        )
        db.commit()

        out: dict[str, Any] = {
            "ok": cycle_ok,
            "cycle_id": cycle_id,
            "autonomy_level": level,
            "used_llm_planner": used_llm_planner,
            "planner_status": planner_status,
            "planner_reason": planner_reason,
            "audit_result": audit_result,
            "decisions_count": len(decisions),
            "decisions": decisions,
        }
        if not cycle_ok:
            if audit_result == "BLOCKED_STOP_ALL":
                out["error"] = "STOP_ALL_ACTIVE"
            else:
                out["error"] = f"PLANNER_REJECTED:{planner_reason or 'malformed'}"
        return out

    def approve_and_execute_decision(
        self,
        db: Session,
        *,
        decision_id: str,
    ) -> dict[str, Any]:
        """
        Atomically claim a `PROPOSED` decision (`PROPOSED -> EXECUTING`) in DB before executing
        any side effect, release the claim transaction prior to tool invocation, and finalize to
        `APPROVED` / `FAILED` / `UNCERTAIN`. Never replays FAILED, EXECUTING, UNCERTAIN, or
        already executed decisions.
        """
        now_claim = utcnow()
        claim = cast(
            CursorResult[Any],
            db.execute(
                update(AIAgentDecision)
                .where(
                    AIAgentDecision.id == decision_id,
                    AIAgentDecision.status == "PROPOSED",
                )
                .values(status="EXECUTING", executed_at=now_claim)
                .execution_options(synchronize_session=False)
            ),
        )
        db.commit()

        if (claim.rowcount or 0) != 1:
            current = (
                db.execute(
                    select(AIAgentDecision)
                    .where(AIAgentDecision.id == decision_id)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            if current is None:
                raise ValueError(f"Decision {decision_id} not found")
            return {
                "ok": False,
                "decision_id": current.id,
                "status": current.status,
                "error": f"CANNOT_APPROVE_STATUS:{current.status}",
            }

        row = (
            db.execute(
                select(AIAgentDecision)
                .where(AIAgentDecision.id == decision_id)
                .execution_options(populate_existing=True)
            )
            .scalar_one()
        )
        tool_name = row.tool_name
        raw_payload = row.payload_json
        row_account_id = (row.account_id or "").strip() or None
        row_target_entity_id = (row.target_entity_id or "").strip() or None
        if db.in_transaction() and not (db.new or db.dirty or db.deleted):
            db.rollback()

        try:
            args = json.loads(raw_payload or "")
        except Exception:
            args = None

        if not isinstance(args, dict):
            res: dict[str, Any] = {"ok": False, "error": "INVALID_DECISION_PAYLOAD:must_be_json_object"}
            final_status = "FAILED"
        else:
            binding_error: str | None = None
            valid_tool: str | None = None
            validated_args: dict[str, Any] | None = None
            try:
                valid_tool, validated_args = validate_tool_invocation(tool_name, args)
            except ValueError as exc:
                binding_error = str(exc)

            if binding_error is None and valid_tool is not None and validated_args is not None:
                if valid_tool in _ACCOUNT_SCOPED_TOOLS_REQUIRE_EXPLICIT_ACCOUNT:
                    raw_acc = args.get("account_id")
                    if not isinstance(raw_acc, str) or not raw_acc.strip():
                        binding_error = "DECISION_ACCOUNT_MISSING:account_id"
                    elif row_account_id is None:
                        binding_error = "DECISION_ACCOUNT_UNSCOPED"
                    elif str(validated_args.get("account_id") or "").strip() != row_account_id:
                        binding_error = (
                            f"DECISION_ACCOUNT_MISMATCH:{row_account_id}!={validated_args.get('account_id')}"
                        )
                elif row_account_id is not None and "account_id" in validated_args:
                    bound_acc = str(validated_args.get("account_id") or "").strip()
                    if not bound_acc:
                        binding_error = "DECISION_ACCOUNT_MISSING:account_id"
                    elif bound_acc != row_account_id:
                        binding_error = f"DECISION_ACCOUNT_MISMATCH:{row_account_id}!={bound_acc}"

            if binding_error is None and valid_tool is not None and validated_args is not None:
                target_key = _TARGET_ENTITY_ARG_BY_TOOL.get(valid_tool)
                if row_target_entity_id is not None and target_key is not None:
                    bound_target = str(validated_args.get(target_key) or "").strip()
                    if not bound_target:
                        binding_error = f"DECISION_TARGET_MISSING:{target_key}"
                    elif bound_target != row_target_entity_id:
                        binding_error = f"DECISION_TARGET_MISMATCH:{row_target_entity_id}!={bound_target}"

            if binding_error is not None or valid_tool is None or validated_args is None:
                res = {"ok": False, "error": binding_error or "INVALID_DECISION_PAYLOAD"}
                final_status = "FAILED"
            else:
                try:
                    tool_res = self.execute_tool(
                        db,
                        tool_name=valid_tool,
                        arguments=validated_args,
                        autonomy_level="FULL_AUTO",
                    )
                except Exception as exc:
                    # Claim EXECUTING is already committed; rollback only clears any poisoned session state.
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    res = {"ok": False, "error": f"TOOL_EXECUTION_ERROR:{type(exc).__name__}:{exc}"}
                    final_status = "UNCERTAIN"
                else:
                    if not isinstance(tool_res, dict):
                        res = {"ok": False, "error": "INVALID_TOOL_OUTPUT:must_be_dict"}
                        final_status = "FAILED"
                    elif tool_res.get("ok") is True:
                        res = tool_res
                        final_status = "APPROVED"
                    elif tool_res.get("uncertain") is True or str(tool_res.get("error") or "").startswith(
                        "TOOL_EXECUTION_ERROR:"
                    ):
                        res = tool_res
                        final_status = "UNCERTAIN"
                    else:
                        res = tool_res
                        final_status = "FAILED"

        db.execute(
            update(AIAgentDecision)
            .where(
                AIAgentDecision.id == decision_id,
                AIAgentDecision.status == "EXECUTING",
            )
            .values(
                status=final_status,
                result_json=json.dumps(res, ensure_ascii=False),
                executed_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return {
            "ok": final_status == "APPROVED",
            "decision_id": decision_id,
            "status": final_status,
            "result": res,
        }

    def reject_decision(self, db: Session, *, decision_id: str) -> dict[str, Any]:
        """Atomically reject only a `PROPOSED` decision (`PROPOSED -> REJECTED`)."""
        upd = cast(
            CursorResult[Any],
            db.execute(
                update(AIAgentDecision)
                .where(
                    AIAgentDecision.id == decision_id,
                    AIAgentDecision.status == "PROPOSED",
                )
                .values(status="REJECTED", executed_at=utcnow())
                .execution_options(synchronize_session=False)
            ),
        )
        db.commit()
        if (upd.rowcount or 0) != 1:
            current = (
                db.execute(
                    select(AIAgentDecision)
                    .where(AIAgentDecision.id == decision_id)
                    .execution_options(populate_existing=True)
                )
                .scalar_one_or_none()
            )
            if current is None:
                raise ValueError(f"Decision {decision_id} not found")
            return {
                "ok": False,
                "decision_id": current.id,
                "status": current.status,
                "error": f"CANNOT_REJECT_STATUS:{current.status}",
            }
        return {"ok": True, "decision_id": decision_id, "status": "REJECTED"}
