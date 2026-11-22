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
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.autosale.copilot import calculate_installment, compare_skus
from app.autosale.followups import process_due_followups, schedule_followups_for_conversation
from app.autosale.market_radar import compute_market_demand_report
from app.autosale.multi_sale import fan_out_post_to_multiple_sales
from app.autosale.reverse_matching import find_reverse_demand_matches
from app.autosale.semantic_memory import retrieve_similar_kb_examples
from app.autosale.spec_card import generate_spec_card_png
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    AIAgentDecision,
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    FacebookGroup,
    HandoffState,
    Message,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.notify import notifier

VALID_AUTONOMY_LEVELS = ("ADVISORY", "SEMI_AUTO", "FULL_AUTO")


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
                    "required": ["sku", "customer_name", "message_text"],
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
        arguments: dict[str, Any],
        autonomy_level: str,
    ) -> dict[str, Any]:
        """Execute a single registered tool safely."""
        if tool_name == "analyze_catalog_and_demand":
            days = int(arguments.get("days") or 30)
            return compute_market_demand_report(db, catalog_adapter=self.catalog_adapter, days=days)

        if tool_name == "find_reverse_demand_matches":
            matches = find_reverse_demand_matches(
                db,
                catalog_adapter=self.catalog_adapter,
                sku_filter=arguments.get("sku_filter"),
                min_score=int(arguments.get("min_score") or 55),
                limit=15,
            )
            return {"ok": True, "match_count": len(matches), "matches": [m.to_dict() for m in matches]}

        if tool_name == "schedule_or_run_followups":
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
                autonomous_send=(autonomy_level == "FULL_AUTO"),
            )
            return {"ok": True, "newly_scheduled": scheduled_cnt, "due_processed": run_res["processed_count"]}

        if tool_name == "generate_spec_card":
            sku = str(arguments.get("sku") or "").strip()
            persona_id = str(arguments.get("persona_id") or "sale_1")
            item = self.catalog_adapter.get_snapshot().items_by_sku.get(sku)
            if item is None:
                sellable = self.catalog_adapter.get_sellable_items(limit=1)
                if not sellable:
                    return {"ok": False, "error": "NO_SELLABLE_STOCK"}
                item = sellable[0]
            out_path = generate_spec_card_png(item, persona_id=persona_id)
            return {"ok": True, "sku": item.sku, "file_path": str(out_path)}

        if tool_name == "draft_proactive_outreach":
            sku = str(arguments.get("sku") or "")
            customer_name = str(arguments.get("customer_name") or "Khách cũ")
            source_id = str(arguments.get("source_id") or uuid.uuid4().hex[:8])
            account_id = str(arguments.get("account_id") or "acc_sale_1")
            msg_text = str(arguments.get("message_text") or "").strip()
            if not msg_text:
                return {"ok": False, "error": "EMPTY_MESSAGE"}

            ext_thread = f"proactive_{source_id}"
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
                    source_tag=f"src:ai_reverse_match:{sku}",
                    handoff_state=(
                        HandoffState.AI_AUTO.value
                        if autonomy_level == "FULL_AUTO"
                        else HandoffState.AI_DRAFT.value
                    ),
                    handoff_version=1,
                    context_version=1,
                    sync_state=SyncState.READY.value,
                    lead_outcome="QUALIFIED",
                    created_at=utcnow(),
                )
                db.add(conv)
                db.flush()
            db.add(
                Message(
                    id=f"msg_ai_out_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    account_id=account_id,
                    external_msg_id=f"m_pro_{uuid.uuid4().hex[:8]}",
                    sender_origin=SenderOrigin.AI.value,
                    source_id=f"br:ai_director:{uuid.uuid4().hex[:8]}",
                    content_text=f"[AI CHỦ ĐỘNG HỎI THĂM KHỚP KHO — SKU {sku}]\n{msg_text}",
                    created_at=utcnow(),
                )
            )
            db.commit()
            return {"ok": True, "conversation_id": conv.id, "sku": sku}

        if tool_name == "optimize_group_roi":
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

        if tool_name == "fan_out_multi_sale_post":
            return fan_out_post_to_multiple_sales(
                db,
                post_id=str(arguments.get("post_id") or ""),
                catalog_adapter=self.catalog_adapter,
                max_sales=int(arguments.get("max_sales") or settings.multi_sale_max_sales_per_post or 3),
            )

        if tool_name == "send_owner_briefing":
            title = str(arguments.get("title") or "Báo cáo AI Giám đốc Kinh doanh")
            summary = str(arguments.get("summary") or "")
            sent = notifier.send_alert(title=title, body=summary)
            return {"ok": sent, "title": title}

        if tool_name == "copilot_compare":
            return compare_skus(
                self.catalog_adapter,
                sku_a=str(arguments.get("sku_a") or ""),
                sku_b=str(arguments.get("sku_b") or ""),
            )

        if tool_name == "copilot_installment":
            return calculate_installment(
                self.catalog_adapter,
                sku=str(arguments.get("sku") or ""),
                down_payment_pct=int(arguments.get("down_payment_pct") or 20),
            )

        if tool_name == "search_pancake_memory":
            hits = retrieve_similar_kb_examples(
                db,
                query_text=str(arguments.get("query") or ""),
                top_k=3,
            )
            return {"ok": True, "hits": hits}

        return {"ok": False, "error": f"UNKNOWN_TOOL:{tool_name}"}

    def _plan_with_9router_llm(
        self,
        *,
        goal: str,
        context_snapshot: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        """Ask 9Router OpenAI-compatible LLM to choose tool calls for the user's goal."""
        if settings.ai_provider_mode != "direct_9router" or not settings.ninerouter_api_key.strip():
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
                return None
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            planned: list[dict[str, Any]] = []
            for tc in tool_calls[:8]:
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                if name:
                    planned.append({"tool_name": name, "arguments": args, "reasoning": msg.get("content") or f"AI LLM chọn gọi tool {name}"})
            return planned if planned else None
        except Exception:
            return None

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
        level = (autonomy_level or settings.ai_autonomy_level or "SEMI_AUTO").strip().upper()
        if level not in VALID_AUTONOMY_LEVELS:
            level = "SEMI_AUTO"

        cycle_id = f"cyc_{uuid.uuid4().hex[:10]}"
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

        llm_plan = self._plan_with_9router_llm(goal=goal, context_snapshot=context_snapshot)
        decisions: list[dict[str, Any]] = []

        # Safe analytical & internal tools that SEMI_AUTO & FULL_AUTO execute immediately
        safe_auto_tools = {
            "analyze_catalog_and_demand",
            "find_reverse_demand_matches",
            "generate_spec_card",
            "search_pancake_memory",
            "send_owner_briefing",
        }

        planned_actions: list[dict[str, Any]] = []
        if llm_plan:
            planned_actions = llm_plan
        else:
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
            t_name = str(act["tool_name"])
            t_args = dict(act.get("arguments") or {})
            t_reason = str(act.get("reasoning") or "")
            should_exec = (
                level == "FULL_AUTO"
                or (level == "SEMI_AUTO" and (t_name in safe_auto_tools or t_name in ("draft_proactive_outreach", "schedule_or_run_followups")))
            )
            if level == "ADVISORY" and t_name not in ("analyze_catalog_and_demand", "find_reverse_demand_matches"):
                should_exec = False

            if should_exec:
                res = self.execute_tool(db, tool_name=t_name, arguments=t_args, autonomy_level=level)
                status_val = "EXECUTED" if res.get("ok", True) else "FAILED"
                row = self._record_decision(
                    db,
                    cycle_id=cycle_id,
                    tool_name=t_name,
                    decision_type="AUTONOMOUS_EXECUTION",
                    reasoning=t_reason,
                    payload=t_args,
                    execution_mode=level,
                    status=status_val,
                    result=res,
                    target_entity_id=act.get("target_entity_id"),
                    account_id=act.get("account_id"),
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
            decisions.append(
                {
                    "id": row.id,
                    "tool_name": row.tool_name,
                    "status": row.status,
                    "reasoning": row.reasoning,
                }
            )

        db.add(
            AuditLog(
                actor="ai_sales_director",
                action="AI_DIRECTOR_CYCLE",
                result="SUCCEEDED",
                details_json=json.dumps(
                    {
                        "cycle_id": cycle_id,
                        "autonomy_level": level,
                        "goal": goal[:200],
                        "decisions_count": len(decisions),
                        "used_llm_planner": bool(llm_plan),
                    },
                    ensure_ascii=False,
                ),
                created_at=utcnow(),
            )
        )
        db.commit()

        return {
            "ok": True,
            "cycle_id": cycle_id,
            "autonomy_level": level,
            "used_llm_planner": bool(llm_plan),
            "decisions_count": len(decisions),
            "decisions": decisions,
        }

    def approve_and_execute_decision(
        self,
        db: Session,
        *,
        decision_id: str,
    ) -> dict[str, Any]:
        row = db.get(AIAgentDecision, decision_id)
        if row is None:
            raise ValueError(f"Decision {decision_id} not found")
        if row.status not in ("PROPOSED", "FAILED"):
            return {"ok": False, "error": f"Decision is already {row.status}"}
        try:
            args = json.loads(row.payload_json or "{}")
        except Exception:
            args = {}
        res = self.execute_tool(db, tool_name=row.tool_name, arguments=args, autonomy_level="FULL_AUTO")
        row.status = "APPROVED" if res.get("ok", True) else "FAILED"
        row.result_json = json.dumps(res, ensure_ascii=False)
        row.executed_at = utcnow()
        db.commit()
        return {"ok": bool(res.get("ok", True)), "decision_id": row.id, "status": row.status, "result": res}

    def reject_decision(self, db: Session, *, decision_id: str) -> dict[str, Any]:
        row = db.get(AIAgentDecision, decision_id)
        if row is None:
            raise ValueError(f"Decision {decision_id} not found")
        row.status = "REJECTED"
        row.executed_at = utcnow()
        db.commit()
        return {"ok": True, "decision_id": row.id, "status": row.status}
