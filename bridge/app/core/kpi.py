"""
Business KPI & Baseline Comparison Calculator (08-validation-and-rollout.md §2 — R1-13)
and Phase 2 Messenger AI Consultant Flow (02-workflows.md §2 — AI_DRAFT vs AI_AUTO vs WAITING_HUMAN).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from math import ceil
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from app.ai.client import StatelessAIOrchestrator
from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output
from app.core.models import (
    Account,
    AuditLog,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    HandoffState,
    Message,
    MessengerMode,
    OutboundDispatch,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.notify import notifier
from app.transport.chatwoot import ChatwootClient

# Reference pricing estimate from 07-operations-and-budget.md §1: $0.30/1M in, $1.20/1M out, 25,500 VND/USD.
# This is a reference estimate only, NOT actual provider billing.
REF_USD_PER_1M_IN = 0.30
REF_USD_PER_1M_OUT = 1.20
VND_PER_USD = 25500


def _parse_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


@dataclass
class AITokenUsageSummary:
    tokens_in_known: int
    tokens_out_known: int
    workflow_runs_total: int
    known_usage_count: int
    missing_usage_count: int
    non_billable_count: int
    usage_complete: bool
    cached_tokens_known: int = 0
    cache_reported_tokens_in: int = 0


def system_token_usage(db: Session) -> AITokenUsageSummary:
    workflows = (
        db.query(AuditLog)
        .options(load_only(AuditLog.action, AuditLog.details_json))
        .filter(AuditLog.action.startswith("WORKFLOW_", autoescape=True))
        .yield_per(500)
    )
    return summarize_ai_token_usage(workflows)


def summarize_ai_token_usage(logs: Iterable[AuditLog]) -> AITokenUsageSummary:
    """
    Aggregate known AI tokens (including prompt-cache hits) and completeness from `WORKFLOW_*` audit entries ONLY.
    Non-AI operational audit rows (which leave tokens_in/out as NULL or legacy 0) are excluded
    from `missing_usage_count` so they never falsely mark AI usage as incomplete.
    """
    tokens_in_known = 0
    tokens_out_known = 0
    cached_tokens_known = 0
    cache_reported_tokens_in = 0
    workflow_runs_total = 0
    known_usage_count = 0
    missing_usage_count = 0
    non_billable_count = 0

    for entry in logs:
        if not entry.action or not entry.action.startswith("WORKFLOW_"):
            continue
        workflow_runs_total += 1

        details: Any = None
        if entry.details_json:
            try:
                details = json.loads(entry.details_json)
            except Exception:
                details = None

        if not isinstance(details, dict):
            missing_usage_count += 1
            continue

        usage_status = details.get("usage_status")
        usage_complete = details.get("usage_complete")

        if usage_status == "non_billable":
            non_billable_count += 1
            continue

        raw_cached = (
            details["known_cached_tokens"]
            if "known_cached_tokens" in details
            else details.get("cached_tokens")
        )
        t_cached = _parse_non_negative_int(raw_cached)
        reported = _parse_non_negative_int(details.get("cache_reported_tokens_in", details.get("tokens_in")))
        if t_cached is not None and reported is not None and t_cached <= reported:
            cached_tokens_known += t_cached
            cache_reported_tokens_in += reported

        if usage_status == "known" and usage_complete is not False:
            raw_in = (
                details["known_tokens_in"]
                if "known_tokens_in" in details
                else details.get("tokens_in")
            )
            raw_out = (
                details["known_tokens_out"]
                if "known_tokens_out" in details
                else details.get("tokens_out")
            )
            t_in = _parse_non_negative_int(raw_in)
            t_out = _parse_non_negative_int(raw_out)
            if t_in is not None and t_out is not None:
                tokens_in_known += t_in
                tokens_out_known += t_out
                known_usage_count += 1
            else:
                missing_usage_count += 1
            continue

        # Unknown / incomplete billable usage: keep any partial known tokens from attempts,
        # but count the workflow run as missing usage so complete cost is not reported as 0.
        missing_usage_count += 1
        partial_in = _parse_non_negative_int(details.get("known_tokens_in"))
        partial_out = _parse_non_negative_int(details.get("known_tokens_out"))
        if partial_in is not None:
            tokens_in_known += partial_in
        if partial_out is not None:
            tokens_out_known += partial_out

    return AITokenUsageSummary(
        tokens_in_known=tokens_in_known,
        tokens_out_known=tokens_out_known,
        workflow_runs_total=workflow_runs_total,
        known_usage_count=known_usage_count,
        missing_usage_count=missing_usage_count,
        non_billable_count=non_billable_count,
        usage_complete=(missing_usage_count == 0),
        cached_tokens_known=cached_tokens_known,
        cache_reported_tokens_in=cache_reported_tokens_in,
    )


@dataclass
class BusinessKPIReport:
    total_scanned_posts: int
    total_comments_sent: int
    total_shadow_logged: int
    qualified_leads_count: int
    confirmed_group_source_leads: int
    unattributed_direct_leads: int
    won_orders_count: int
    lost_orders_count: int
    tokens_in_total: int
    tokens_out_total: int
    estimated_ai_cost_vnd: int | None
    cost_per_qualified_lead_vnd: int | None
    avg_latency_ms: int
    baseline_comparison_status: str  # "CONCLUSIVE" | "INCONCLUSIVE"
    inconclusive_reason: str | None
    ai_workflow_runs_total: int = 0
    ai_usage_known_count: int = 0
    ai_usage_missing_count: int = 0
    ai_usage_non_billable_count: int = 0
    ai_usage_complete: bool = True
    ai_cost_is_reference_estimate: bool = True
    cached_tokens_total: int = 0
    prompt_cache_hit_rate_pct: float | None = None
    chat_performance: dict[str, Any] = field(default_factory=dict)


def _percentiles(values: list[int]) -> dict[str, int]:
    values.sort()
    return {"n": len(values), "p50": values[ceil(len(values) / 2) - 1], "p95": values[ceil(len(values) * .95) - 1]}


def _delivery_times(session: Session, report: dict[str, Any]) -> None:
    def epoch(ts):
        return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)).timestamp()

    samples: dict[tuple[str, str], list[int]] = {}
    tasks = session.query(Task.payload_json, Task.created_at, Task.status).filter(
        Task.origin == "AI", Task.type == "MESSENGER_SEND", Task.payload_json.contains('"_decision_at"'))
    for task in tasks:
        try:
            data = json.loads(task.payload_json)
            decided = epoch(datetime.fromisoformat(data["_decision_at"]))
            start = epoch(datetime.fromisoformat(data["_inbound_at"]))
            receipt = epoch(datetime.fromisoformat(data["_receipt_at"])) if data.get("_receipt_at") else None
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        group = "tools" if data.get("_used_tools") else "direct"
        times = {"inbound_to_decision_ms": decided}
        if data.get("batched_message_ids"):
            times["last_message_to_flush_ms"] = epoch(task.created_at)
        if task.status == "SUCCEEDED" and receipt is not None:
            times["inbound_to_receipt_ms"] = receipt
        for key, end in times.items():
            if end >= start:
                samples.setdefault((group, key), []).append(round((end - start) * 1000))
    for (group, key), values in samples.items():
        report.setdefault(group, {})[key] = _percentiles(values)


def chat_performance(logs: list[AuditLog]) -> dict[str, Any]:
    groups: dict[str, list[tuple[AuditLog, list[dict[str, Any]]]]] = {}
    for log in logs:
        if log.action != "WORKFLOW_CHAT_AUTONOMOUS":
            continue
        try:
            attempts = json.loads(log.details_json or "{}")["attempts"]
        except (ValueError, TypeError, KeyError):
            continue
        if not isinstance(attempts, list) or not all(isinstance(a, dict) for a in attempts):
            continue
        group = "tools" if any("tool_ms" in a or a.get("status") == "tool_calls" for a in attempts) else "direct"
        groups.setdefault(group, []).append((log, attempts))

    report = {}
    for group, rows in groups.items():
        usage = summarize_ai_token_usage([log for log, _ in rows])
        calls = [a for _, attempts in rows for a in attempts]
        metrics = {
            "turns": len(rows), "tokens_in_known": usage.tokens_in_known, "tokens_out_known": usage.tokens_out_known,
            "missing_usage": usage.missing_usage_count,
            "cached_tokens": usage.cached_tokens_known if usage.cache_reported_tokens_in else None,
            "http_429": sum(a.get("http_status") == 429 for a in calls),
            "http_503": sum(a.get("http_status") == 503 for a in calls),
            "timeouts": sum("timeout" in str(a.get("status")).lower() for a in calls),
        }
        for key in ("latency_ms", "queue_ms", "model_ms", "tool_ms", "rounds"):
            values = []
            for log, attempts in rows:
                if key == "latency_ms":
                    if log.latency_ms is not None:
                        values.append(log.latency_ms)
                elif key == "rounds":
                    values.append(len({a["round"] for a in attempts if isinstance(a.get("round"), str)}))
                else:
                    samples = [n for a in attempts if (n := _parse_non_negative_int(a.get(key))) is not None]
                    if samples:
                        values.append(sum(samples))
            if values:
                metrics[key] = _percentiles(values)
        report[group] = metrics
    return report


def compute_business_kpi_report(
    session: Session,
    *,
    baseline_sales_qualified_leads_30d: int | None = None,
    min_qualified_leads_threshold: int = 50,
) -> BusinessKPIReport:
    """
    08-validation-and-rollout.md §2 (R1-13):
    Computes the 4 KPI groups:
    1. Group Lead Quality: Qualified Leads (customers with real laptop buying intent in CitiLap's price range
       who interacted back via comment reply or inbox), separating confirmed group source (`src:group:...` or `has_customer_reply`)
       from unattributed direct Fanpage leads.
    2. Operational Efficiency: Average latency (ms) and draft/shadow counts from `audit_logs`.
    3. Cost & Sales Outcome: Token cost in VND, cost per Qualified Lead, and manual `WON` / `LOST` order tags.
    4. Baseline Comparison with `Inconclusive` rule: If total sample < 50 Qualified Leads in 30 days OR
       missing baseline sales data -> returns `"INCONCLUSIVE"` instead of claiming 3–4 sales equivalence.
    """
    posts = session.query(DiscoveredPost).all()
    convs = session.query(Conversation).all()
    logs = session.query(AuditLog).all()

    total_scanned = len(posts)
    total_commented = sum(1 for p in posts if p.status == DiscoveredPostStatus.COMMENTED.value)
    total_shadow = sum(1 for p in posts if p.status == DiscoveredPostStatus.SHADOW_LOGGED.value)

    # Qualified Leads from Group replies or attributed/qualified conversations
    reply_leads = sum(1 for p in posts if p.has_customer_reply)
    confirmed_group_convs = sum(
        1 for c in convs if c.source_tag and c.source_tag.startswith("src:group:")
    )
    direct_qualified_convs = sum(
        1
        for c in convs
        if (not c.source_tag or not c.source_tag.startswith("src:group:"))
        and c.lead_outcome in ("QUALIFIED", "WON", "LOST")
    )

    confirmed_group_leads = reply_leads + confirmed_group_convs
    qualified_total = confirmed_group_leads + direct_qualified_convs

    won_count = sum(1 for c in convs if c.lead_outcome == "WON")
    lost_count = sum(1 for c in convs if c.lead_outcome == "LOST")

    performance = chat_performance(logs)
    _delivery_times(session, performance)
    usage_summary = summarize_ai_token_usage(logs)
    tokens_in = usage_summary.tokens_in_known
    tokens_out = usage_summary.tokens_out_known
    latencies = [a.latency_ms for a in logs if (a.latency_ms or 0) > 0]
    avg_latency = int(sum(latencies) / len(latencies)) if latencies else 0

    cost_vnd: int | None = None
    cost_per_lead: int | None = None
    if usage_summary.usage_complete:
        # Reference pricing estimate only (NOT actual provider invoice).
        cost_usd = (tokens_in / 1_000_000.0) * REF_USD_PER_1M_IN + (
            tokens_out / 1_000_000.0
        ) * REF_USD_PER_1M_OUT
        computed_cost_vnd = int(round(cost_usd * VND_PER_USD))
        cost_vnd = computed_cost_vnd
        cost_per_lead = (
            int(round(computed_cost_vnd / qualified_total)) if qualified_total > 0 else None
        )

    # Rule 4: Inconclusive threshold check (< 50 Qualified Leads or missing baseline)
    if qualified_total < min_qualified_leads_threshold:
        comp_status = "INCONCLUSIVE"
        inc_reason = (
            f"Mẫu hiện tại ({qualified_total} Qualified Leads) < ngưỡng tối thiểu "
            f"{min_qualified_leads_threshold} leads/30 ngày — chưa đủ kết luận tương đương 3–4 sale."
        )
    elif baseline_sales_qualified_leads_30d is None or baseline_sales_qualified_leads_30d <= 0:
        comp_status = "INCONCLUSIVE"
        inc_reason = "Thiếu dữ liệu baseline 30 ngày của đội sale hiện tại để đối chứng."
    else:
        comp_status = "CONCLUSIVE"
        inc_reason = None

    return BusinessKPIReport(
        total_scanned_posts=total_scanned,
        total_comments_sent=total_commented,
        total_shadow_logged=total_shadow,
        qualified_leads_count=qualified_total,
        confirmed_group_source_leads=confirmed_group_leads,
        unattributed_direct_leads=direct_qualified_convs,
        won_orders_count=won_count,
        lost_orders_count=lost_count,
        chat_performance=performance,
        tokens_in_total=tokens_in,
        tokens_out_total=tokens_out,
        estimated_ai_cost_vnd=cost_vnd,
        cost_per_qualified_lead_vnd=cost_per_lead,
        avg_latency_ms=avg_latency,
        baseline_comparison_status=comp_status,
        inconclusive_reason=inc_reason,
        ai_workflow_runs_total=usage_summary.workflow_runs_total,
        ai_usage_known_count=usage_summary.known_usage_count,
        ai_usage_missing_count=usage_summary.missing_usage_count,
        ai_usage_non_billable_count=usage_summary.non_billable_count,
        ai_usage_complete=usage_summary.usage_complete,
        ai_cost_is_reference_estimate=True,
        cached_tokens_total=usage_summary.cached_tokens_known,
        prompt_cache_hit_rate_pct=(
            round(usage_summary.cached_tokens_known / usage_summary.cache_reported_tokens_in * 100.0, 2)
            if usage_summary.cache_reported_tokens_in else None
        ),
    )


def tag_conversation_sales_outcome(
    session: Session,
    *,
    conversation_id: str,
    outcome: str,  # QUALIFIED | WON | LOST
    order_code: str | None = None,
    chatwoot_client: ChatwootClient | None = None,
) -> Conversation:
    """08-validation-and-rollout.md §2: Manually tag conversation sales outcome (`QUALIFIED`, `WON`, `LOST` + order_code)."""
    if outcome not in ("QUALIFIED", "WON", "LOST"):
        raise ValueError(f"Invalid sales outcome: {outcome}")
    # Canonical lock order: lock (FOR NO KEY UPDATE — compatible with FK FOR KEY SHARE) & flush
    # Conversation FIRST (same order as sync.py inbound) BEFORE locking AttributionCode rows.
    conv = (
        session.execute(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .with_for_update(read=False, key_share=True)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if not conv:
        raise ValueError(f"Conversation {conversation_id} not found")
    conv.lead_outcome = outcome
    if order_code is not None:
        conv.order_code = order_code
    session.flush()

    from app.autosale.attribution import sync_conversation_won_attribution

    sync_conversation_won_attribution(
        session,
        conversation=conv,
        outcome=outcome,
        order_code=conv.order_code,
        commit=False,
    )
    session.commit()

    if outcome in ("WON", "LOST"):
        from app.autosale.followups import cancel_followups_for_conversation

        cancel_followups_for_conversation(session, conversation_id=conv.id, reason=outcome)

    if outcome == "WON":
        from app.autosale.retention_and_qa import schedule_post_purchase_care_for_won_order

        schedule_post_purchase_care_for_won_order(
            session,
            conversation_id=conv.id,
            order_code=conv.order_code,
        )

    if chatwoot_client and conv.chatwoot_conversation_id:
        labels = [f"outcome:{outcome.lower()}"]
        if order_code:
            labels.append(f"order:{order_code}")
        chatwoot_client.add_conversation_labels(
            chatwoot_conversation_id=conv.chatwoot_conversation_id,
            labels=labels,
        )
    return conv


class MessengerAIConsultant:
    """
    02-workflows.md §2 (Flowchart) & 05-data-and-contracts.md §2:
    Executes the Messenger AI Consultation workflow:
    - If `handoff_state` in (`HUMAN_ACTIVE`, `WAITING_HUMAN`) or `account.messenger_mode == HUMAN_ONLY`
      or `conv.sync_state != READY`:
      Do NOT call AI.
    - If `account.messenger_mode == AI_DRAFT` or `conv.handoff_state == AI_DRAFT`:
      Call StatelessAIOrchestrator + Template Guardrail -> write Private Note (`private=True`) into Chatwoot
      and NEVER send to Facebook.
    - If `account.messenger_mode == AI_AUTO` and `conv.handoff_state == AI_AUTO`:
      Call StatelessAIOrchestrator + Template Guardrail:
      - If `need_handoff == True` (closing order / deep price negotiation / warranty claim):
        Transition conversation to `WAITING_HUMAN`, increment `handoff_version`, alert sale via Telegram,
        and do NOT auto-send.
      - Otherwise: queue `MESSENGER_SEND` task (`origin=AI`) with `expected_handoff_v`, `expected_context_v`,
        `expected_policy_v`, and `OutboundDispatch` (`source_id=br:...`) ready for `authorize_dispatch` Gate.
    """

    def __init__(
        self,
        catalog_adapter: CatalogAdapter,
        ai_orchestrator: StatelessAIOrchestrator | None = None,
        chatwoot_client: ChatwootClient | None = None,
    ):
        self.catalog_adapter = catalog_adapter
        self.ai = ai_orchestrator or StatelessAIOrchestrator()
        self.chatwoot = chatwoot_client or ChatwootClient(dry_run=True)

    def handle_customer_turn(
        self,
        session: Session,
        *,
        conversation_id: str,
        customer_text: str,
    ) -> dict[str, Any]:
        conv = session.get(Conversation, conversation_id)
        if not conv:
            raise ValueError(f"Conversation {conversation_id} not found")
        acc = session.get(Account, conv.account_id)
        if not acc:
            raise ValueError(f"Account {conv.account_id} not found")

        # 1. Check sync_state and HUMAN_ONLY / HUMAN_ACTIVE / WAITING_HUMAN gates
        if conv.sync_state != SyncState.READY.value:
            return {"action": f"SKIPPED_SYNC_STATE_{conv.sync_state}", "task_id": None}

        if acc.messenger_mode == MessengerMode.HUMAN_ONLY.value:
            return {"action": "SKIPPED_ACCOUNT_HUMAN_ONLY", "task_id": None}

        if conv.handoff_state in (HandoffState.HUMAN_ACTIVE.value, HandoffState.WAITING_HUMAN.value):
            return {"action": f"SKIPPED_HANDOFF_{conv.handoff_state}", "task_id": None}

        from app.autosale.inbox_pro import (
            build_conversation_history_with_profile,
            build_living_customer_memory,
            is_conversation_human_yielding,
            save_conversation_ai_draft,
        )
        from app.brain.customer_profiles import record_ai_consultation_thought
        from app.core.desk_collab import (
            assign_waiting_human_conversation,
            get_ai_cancel_token,
            record_ai_first_responder,
        )

        if (
            conv.handoff_state == HandoffState.AI_AUTO.value
            and is_conversation_human_yielding(session, conv.id)
        ):
            return {"action": "SKIPPED_HUMAN_TYPING_YIELD", "task_id": None}

        start_cancel_tok = get_ai_cancel_token(conv.id)

        from app.config import settings

        if (settings.ai_provider_mode in ("direct_9router", "cloud_ai")
                and conv.handoff_state == HandoffState.AI_AUTO.value
                and acc.messenger_mode == MessengerMode.AI_AUTO.value):
            # DOM observation and extension ingestion can already have queued the same turn.
            existing = session.query(Task.id).filter_by(idempotency_key=f"msg:{conv.id}:{conv.context_version}").first()
            if existing:
                return {"action": "AI_AUTO_ALREADY_QUEUED", "task_id": existing.id}
            from app.core.models import InboundMessageBatch

            batch = session.get(InboundMessageBatch, conv.id)
            if batch and batch.status == "BUFFERING":
                return {"action": "AI_AUTO_BATCH_BUFFERED", "task_id": None}

        recent_msgs = (
            session.query(Message)
            .filter(Message.conversation_id == conv.id, Message.account_id == conv.account_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(settings.ai_recent_messages_limit)
            .all()
        )
        history_turns = build_conversation_history_with_profile(
            session, conv.id, recent_msgs, include_profile=False
        )
        customer_mem = build_living_customer_memory(session, conv)

        ai_mode = str(getattr(self.ai, "mode", "") or "").strip()
        rendered_text = ""
        ref_skus: list[str] = []
        snap_map: dict[str, dict[str, Any]] = {}
        pending_memory: dict[str, Any] = {}

        if ai_mode in ("direct_9router", "cloud_ai") and hasattr(self.ai, "execute_autonomous_chat_reply"):
            original_versions = (conv.context_version, conv.handoff_version)
            aid, persona = acc.id, acc.persona_id or "sale_1"
            if session.info.get("ai_read_only"):
                session.rollback()
            try:
                ok_auto, auto_out, auto_info = self.ai.execute_autonomous_chat_reply(
                    session, account_id=aid, entity_id=conversation_id, persona_id=persona,
                    customer_text=customer_text, catalog_adapter=self.catalog_adapter,
                    conversation_history=history_turns, customer_memory=customer_mem,
                )
            except Exception as exc:
                ok_auto, auto_out, auto_info = False, None, f"PROVIDER_EXCEPTION:{type(exc).__name__}"
            from app.core.engine import is_stop_all_enabled

            if is_stop_all_enabled(session, for_share=True):
                return {"action": "SKIPPED_STOP_ALL", "task_id": None}
            session.refresh(acc)
            session.refresh(conv, with_for_update=True)
            if (acc.status != "ACTIVE" or acc.stop_flag or acc.messenger_mode == MessengerMode.HUMAN_ONLY.value
                    or conv.account_id != aid or conv.sync_state != SyncState.READY.value
                    or (conv.context_version, conv.handoff_version) != original_versions
                    or conv.handoff_state in (HandoffState.HUMAN_ACTIVE.value, HandoffState.WAITING_HUMAN.value)):
                return {"action": "STALE_CONTEXT", "task_id": None}
            from app.autosale.inbox_pro import apply_chat_decision, chat_task_context, humanize_ai_failure_reason

            if not ok_auto or not auto_out:
                from app.core.realtime_bus import set_conversation_ai_activity

                set_conversation_ai_activity(conv.id, phase="blocked", level="error",
                                             label=humanize_ai_failure_reason(auto_info), detail=auto_info[:240])
                session.commit()
                return {"action": "AI_TURN_FAILED", "reason": auto_info, "task_id": None}

            terminal = apply_chat_decision(session, conv, auto_out)
            if terminal:
                if terminal.startswith("AI_EXPLICIT_HANDOFF:"):
                    assign_waiting_human_conversation(
                        session,
                        conv,
                        handoff_reason=str(auto_out.get("reason") or "ai_handoff"),
                        commit=False,
                    )
                    session.commit()
                    notifier.send_alert(
                        title=f"Cần Sale tiếp quản hội thoại ({acc.id})",
                        body=f"Hội thoại `{conv.id}` đang chờ Sale. Xem lý do trong Hộp chat.",
                    )
                    return {"action": "HANDOFF_TO_WAITING_HUMAN", "reason": auto_out.get("reason"), "task_id": None}
                session.commit()
                return {"action": terminal, "task_id": None}

            pending_memory = chat_task_context(auto_out)
            rendered_text = str(auto_out["reply_text"])
            ref_skus = list(auto_out.get("referenced_skus") or [])
            snap_map = dict(auto_out.get("catalog_snapshot_map") or {})
            record_ai_consultation_thought(
                session, conversation_id=conv.id, thought_summary=pending_memory["_ai_thought_summary"],
                updated_context=pending_memory["_ai_updated_context"], referenced_skus=pending_memory["_ai_thought_skus"],
                reply_preview=rendered_text[:160], preview_only=True, commit=False,
            )
        else:
            # Fallback for heuristic_fallback / non-autonomous test orchestrators
            expected_turn = (conv.account_id, conv.context_version, conv.handoff_version, conv.handoff_state)
            expected_mode = acc.messenger_mode

            def hand_off_current_turn(reason: str) -> bool:
                from app.autosale.inbox_control import lock_verified_customer_cluster

                lock_verified_customer_cluster(session, conversation_id)
                session.refresh(conv, with_for_update=True)
                if (conv.account_id, conv.context_version, conv.handoff_version, conv.handoff_state) != expected_turn:
                    return False
                conv.handoff_state = HandoffState.WAITING_HUMAN.value
                conv.handoff_version = (conv.handoff_version or 0) + 1
                # The assignment router reloads the row even in autoflush=False sessions.
                session.flush()
                assign_waiting_human_conversation(session, conv, handoff_reason=reason, commit=False)
                session.commit()
                return True

            chat_tpls = get_allowed_template_ids(session, persona_id=acc.persona_id, task_type="chat")
            effective_task_type = "chat" if chat_tpls else "comment"

            ok, ai_output, info = self.ai.execute_stateless_workflow(
                session,
                account_id=acc.id,
                entity_id=conv.id,
                task_type=effective_task_type,
                persona_id=acc.persona_id,
                customer_text=customer_text,
                catalog_adapter=self.catalog_adapter,
                customer_memory=customer_mem,
                conversation_history=history_turns,
            )
            if not ok or not ai_output:
                if not hand_off_current_turn(f"fail_closed:{info}"[:160]):
                    return {"action": "STALE_CONTEXT", "task_id": None}
                return {"action": f"FAIL_CLOSED_TO_WAITING_HUMAN:{info}", "task_id": None}

            if ai_output.get("need_handoff") is True:
                if not hand_off_current_turn(str(ai_output.get("handoff_reason") or "ai_handoff")):
                    return {"action": "STALE_CONTEXT", "task_id": None}
                notifier.send_alert(
                    title=f"Cần Sale Tiếp Quản Hội Thoại ({acc.id})",
                    body=(
                        f"Hội thoại `{conv.id}` chuyển sang `WAITING_HUMAN` "
                        f"(lý do: `{ai_output.get('handoff_reason')}`).\nKhách nhắn: \"{customer_text}\""
                    ),
                )
                return {
                    "action": "HANDOFF_TO_WAITING_HUMAN",
                    "reason": ai_output.get("handoff_reason"),
                    "task_id": None,
                }

            allowed_tpls = (
                chat_tpls
                if effective_task_type == "chat"
                else get_allowed_template_ids(session, persona_id=acc.persona_id, task_type="comment")
            )
            render_res = render_and_validate_ai_output(
                ai_output=ai_output,
                allowed_templates=allowed_tpls,
                catalog_adapter=self.catalog_adapter,
                customer_source_text=customer_text,
                max_length=1200,
            )
            if not render_res.passed or not render_res.rendered_text:
                if not hand_off_current_turn(f"guardrail:{render_res.failure_reason}"[:160]):
                    return {"action": "STALE_CONTEXT", "task_id": None}
                return {
                    "action": f"GUARDRAIL_BLOCKED_TO_WAITING_HUMAN:{render_res.failure_reason}",
                    "task_id": None,
                }
            rendered_text = render_res.rendered_text
            ref_skus = list(render_res.referenced_skus)
            snap_map = dict(render_res.catalog_snapshot_map)

            # A claim can commit while generation is in flight. Refresh before
            # even saving a private draft, including across worker processes.
            from app.core.engine import is_stop_all_enabled

            if is_stop_all_enabled(session, for_share=True):
                return {"action": "SKIPPED_STOP_ALL", "task_id": None}
            session.refresh(acc)
            session.refresh(conv, with_for_update=True)
            if (
                (conv.account_id, conv.context_version, conv.handoff_version, conv.handoff_state) != expected_turn
                or acc.status != "ACTIVE" or acc.stop_flag or acc.messenger_mode != expected_mode
            ):
                return {"action": "STALE_CONTEXT", "task_id": None}

        # Real-time typing yield check: if any Sale started typing while AI was generating, save draft instead of sending.
        if (
            conv.handoff_state == HandoffState.AI_AUTO.value
            and (
                get_ai_cancel_token(conv.id) != start_cancel_tok
                or is_conversation_human_yielding(session, conv.id)
            )
        ):
            save_conversation_ai_draft(
                session,
                conv.id,
                draft_text=rendered_text,
                context_version=conv.context_version,
                commit=True,
            )
            return {
                "action": "YIELDED_TO_HUMAN_TYPING_SAVED_DRAFT",
                "draft_text": rendered_text,
                "task_id": None,
            }

        # 3. Branch A: AI_DRAFT mode -> Write Private Note into Chatwoot, NEVER send to Facebook (02-workflows.md §2)
        if (
            acc.messenger_mode == MessengerMode.AI_DRAFT.value
            or conv.handoff_state == HandoffState.AI_DRAFT.value
        ):
            cw_id = conv.chatwoot_conversation_id
            if cw_id is None or cw_id <= 0:
                if ai_mode in ("direct_9router", "cloud_ai"):
                    from app.autosale.inbox_pro import save_conversation_ai_draft

                    save_conversation_ai_draft(session, conv.id, draft_text=rendered_text,
                                               context_version=conv.context_version, commit=True)
                    return {"action": "AI_DRAFT_GENERATED", "draft_text": rendered_text, "task_id": None}
                conv.handoff_state = HandoffState.WAITING_HUMAN.value
                conv.handoff_version = (conv.handoff_version or 0) + 1
                session.commit()
                return {
                    "action": "FAILED_MISSING_CHATWOOT_CONVERSATION_ID_MANUAL_HANDLING",
                    "reason": "MISSING_CHATWOOT_CONVERSATION_ID",
                    "draft_text": rendered_text,
                    "task_id": None,
                }
            self.chatwoot.create_ai_draft_private_note(
                chatwoot_conversation_id=cw_id,
                draft_text=rendered_text,
                referenced_skus=ref_skus,
            )
            session.commit()
            return {
                "action": "AI_DRAFT_PRIVATE_NOTE_CREATED",
                "draft_text": rendered_text,
                "task_id": None,
            }

        # 4. Branch B: AI_AUTO mode -> Create AI task with version guards + OutboundDispatch
        task_id = f"tsk_msg_ai_{uuid.uuid4().hex[:10]}"
        disp_id = f"dsp_ai_{uuid.uuid4().hex[:10]}"
        idem_key = f"msg:{conv.id}:{conv.context_version}"

        task = Task(
            id=task_id,
            account_id=acc.id,
            conversation_id=conv.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            priority=5,
            idempotency_key=idem_key,
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "text": rendered_text,
                    "external_thread_id": conv.external_thread_id,
                    "dispatch_id": disp_id,
                    "customer_text": customer_text,
                    **pending_memory,
                },
                ensure_ascii=False,
            ),
            referenced_skus_json=json.dumps(ref_skus),
            catalog_snapshot_json=json.dumps(snap_map) if ref_skus else None,
            expected_handoff_v=conv.handoff_version,
            expected_context_v=conv.context_version,
            expected_policy_v=self.catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        session.add(task)
        session.flush()

        dispatch = OutboundDispatch(
            dispatch_id=disp_id,
            task_id=task_id,
            channel_type=conv.channel_type,
            account_id=acc.id,
            source_id=f"br:{disp_id}",
            external_msg_id=None,
            delivery_status="queued",
            created_at=utcnow(),
        )
        session.add(dispatch)
        record_ai_first_responder(session, conv.id)
        session.commit()

        return {
            "action": "AI_AUTO_TASK_QUEUED",
            "task_id": task_id,
            "dispatch_id": disp_id,
            "rendered_text": rendered_text,
        }
