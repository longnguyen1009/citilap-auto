"""
Business KPI & Baseline Comparison Calculator (08-validation-and-rollout.md §2 — R1-13)
and Phase 2 Messenger AI Consultant Flow (02-workflows.md §2 — AI_DRAFT vs AI_AUTO vs WAITING_HUMAN).
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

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


def summarize_ai_token_usage(logs: list[AuditLog]) -> AITokenUsageSummary:
    """
    Aggregate known AI tokens and completeness from `WORKFLOW_*` audit entries ONLY.
    Non-AI operational audit rows (which leave tokens_in/out as NULL or legacy 0) are excluded
    from `missing_usage_count` so they never falsely mark AI usage as incomplete.
    """
    tokens_in_known = 0
    tokens_out_known = 0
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

        # 2. Gather multi-turn conversation history + CustomerProfile memory (Second Brain)
        from app.brain.customer_profiles import get_customer_profile_context

        recent_msgs = (
            session.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
            .limit(8)
            .all()
        )
        history_turns = [
            f"{m.sender_origin}: {(m.content_text or '').strip()[:300]}"
            for m in reversed(recent_msgs)
            if (m.content_text or "").strip() and not (m.content_text or "").startswith("[NHÁP ")
        ]
        profile_ctx = get_customer_profile_context(session, conv.id)
        customer_mem: dict[str, Any] = {
            "channel_type": conv.channel_type,
            "customer_name": conv.customer_name or "",
            "source_tag": conv.source_tag or "",
            "lead_outcome": conv.lead_outcome or "OPEN",
        }
        if profile_ctx:
            customer_mem["distilled_profile"] = profile_ctx[:1500]

        # Prefer Messenger-native `chat` templates (never tells an Inbox customer to "nhắn inbox"!),
        # gracefully falling back to `comment` if a custom test DB only seeded `comment` templates.
        chat_tpls = get_allowed_template_ids(session, persona_id=acc.persona_id, task_type="chat")
        effective_task_type = "chat" if chat_tpls else "comment"

        # 3. Run stateless AI workflow + Template Truth Guardrail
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
            conv.handoff_state = HandoffState.WAITING_HUMAN.value
            conv.handoff_version = (conv.handoff_version or 0) + 1
            session.commit()
            return {"action": f"FAIL_CLOSED_TO_WAITING_HUMAN:{info}", "task_id": None}

        # Check if customer is closing order / negotiating price / asking warranty exception -> WAITING_HUMAN
        if ai_output.get("need_handoff") is True:
            conv.handoff_state = HandoffState.WAITING_HUMAN.value
            conv.handoff_version = (conv.handoff_version or 0) + 1
            session.commit()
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
            conv.handoff_state = HandoffState.WAITING_HUMAN.value
            conv.handoff_version = (conv.handoff_version or 0) + 1
            session.commit()
            return {
                "action": f"GUARDRAIL_BLOCKED_TO_WAITING_HUMAN:{render_res.failure_reason}",
                "task_id": None,
            }

        # 3. Branch A: AI_DRAFT mode -> Write Private Note into Chatwoot, NEVER send to Facebook (02-workflows.md §2)
        if (
            acc.messenger_mode == MessengerMode.AI_DRAFT.value
            or conv.handoff_state == HandoffState.AI_DRAFT.value
        ):
            # IMP-06: Never fall back to hardcoded Chatwoot conversation ID 1001.
            # Missing mapping must fail closed to manual handling so notes are never written to another customer's thread.
            cw_id = conv.chatwoot_conversation_id
            if cw_id is None or cw_id <= 0:
                conv.handoff_state = HandoffState.WAITING_HUMAN.value
                conv.handoff_version = (conv.handoff_version or 0) + 1
                session.commit()
                return {
                    "action": "FAILED_MISSING_CHATWOOT_CONVERSATION_ID_MANUAL_HANDLING",
                    "reason": "MISSING_CHATWOOT_CONVERSATION_ID",
                    "draft_text": render_res.rendered_text,
                    "task_id": None,
                }
            self.chatwoot.create_ai_draft_private_note(
                chatwoot_conversation_id=cw_id,
                draft_text=render_res.rendered_text,
                referenced_skus=render_res.referenced_skus,
            )
            return {
                "action": "AI_DRAFT_PRIVATE_NOTE_CREATED",
                "draft_text": render_res.rendered_text,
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
                    "text": render_res.rendered_text,
                    "external_thread_id": conv.external_thread_id,
                    "dispatch_id": disp_id,
                },
                ensure_ascii=False,
            ),
            referenced_skus_json=json.dumps(render_res.referenced_skus),
            catalog_snapshot_json=json.dumps(render_res.catalog_snapshot_map),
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
        session.commit()

        return {
            "action": "AI_AUTO_TASK_QUEUED",
            "task_id": task_id,
            "dispatch_id": disp_id,
            "rendered_text": render_res.rendered_text,
        }
