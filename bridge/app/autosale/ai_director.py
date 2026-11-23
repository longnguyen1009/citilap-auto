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
from app.autosale.reverse_matching import find_reverse_demand_matches
from app.autosale.spec_card import generate_spec_card_png, validate_persona_id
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


TOOL_ARG_MODELS: dict[str, type[BaseModel]] = {
    "analyze_catalog_and_demand": AnalyzeCatalogAndDemandArgs,
    "find_reverse_demand_matches": FindReverseDemandMatchesArgs,
    "schedule_or_run_followups": ScheduleOrRunFollowupsArgs,
    "generate_spec_card": GenerateSpecCardArgs,
    "draft_proactive_outreach": DraftProactiveOutreachArgs,
    "optimize_group_roi": OptimizeGroupRoiArgs,
    "fan_out_multi_sale_post": FanOutMultiSalePostArgs,
    "send_owner_briefing": SendOwnerBriefingArgs,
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
                open_convs = (
                    db.query(Conversation)
                    .filter((Conversation.lead_outcome.is_(None)) | (~Conversation.lead_outcome.in_(["WON", "LOST"])))
                    .order_by(Conversation.created_at.desc())
                    .limit(20)
                    .all()
                )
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
                customer_name = str(valid_args["customer_name"])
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
                    if src_conv.account_id != account_id:
                        return {"ok": False, "error": f"ACCOUNT_MISMATCH:{src_conv.account_id}!={account_id}"}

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
                if acc.channel_type != ChannelType.PERSONAL.value:
                    return {"ok": False, "error": f"ACCOUNT_CHANNEL_NOT_PERSONAL:{acc.channel_type}"}
                if src_post.assigned_account_id and src_post.assigned_account_id != account_id:
                    return {
                        "ok": False,
                        "error": f"POST_ACCOUNT_MISMATCH:{src_post.assigned_account_id}!={account_id}",
                    }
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
                        customer_name=src_post.author_name or customer_name,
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

        if settings.ai_provider_mode != "direct_9router" or not settings.ninerouter_api_key.strip():
            self._last_planner_reason = "offline_or_unconfigured"
            return None
        url = f"{settings.ninerouter_base_url.rstrip('/')}/chat/completions"
        system_prompt = (
            "Bạn là AI Giám đốc Kinh doanh Tự chủ (AI Sales Director) của shop laptop CitiLap. "
            "Nhiệm vụ của bạn là phân tích tình trạng kho máy, nhu cầu khách hàng, lịch chăm sóc và gọi các tool phù hợp "
            "để tăng doanh số bán laptop. Luôn tuân thủ giá thật trong kho, không bịa thông số."
        )
        user_prompt = (
            f"Mục tiêu hiện tại: {goal}\n"
            f"Tóm tắt dữ liệu hệ thống: {json.dumps(context_snapshot, ensure_ascii=False)}"
        )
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
            try:
                tool_res = self.execute_tool(
                    db,
                    tool_name=tool_name,
                    arguments=args,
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
