"""Transport Layer Package: Fake Transport, Facebook Group, Messenger Personal, Meta Pages API & Chatwoot Client."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.ai.client import StatelessAIOrchestrator, evaluate_hard_eligibility_filter
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output
from app.core.engine import (
    authorize_dispatch,
    check_account_rate_limit,
    check_author_dedup,
    complete_task_dispatch,
    is_stop_all_enabled,
    normalize_stable_author_id,
)
from app.core.models import (
    Account,
    AccountStatus,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    GroupMode,
    PublishPlan,
    PublishPlanStatus,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.notify import notifier
from app.supervisor import PlaywrightSupervisor, supervisor


def _emit_lead_realtime_event(post: DiscoveredPost) -> None:
    try:
        from app.core.realtime_bus import publish_realtime_event

        publish_realtime_event(
            topic="leads",
            event_type="lead_changed",
            data={"post_id": post.id, "status": post.status, "group_id": post.group_id},
        )
    except Exception:
        pass


@dataclass
class TransportDispatchResult:
    status: TaskStatus  # SUCCEEDED | FAILED | UNCERTAIN
    external_id: str | None = None
    error_message: str | None = None


class FakeTransport:
    """
    Deterministic Fake Transport for PoC-8 & T-01..T-05 (08-validation-and-rollout.md §1, T10).
    Supports injecting:
    - Crash before send
    - Crash during send (after entering SENDING, before saving outcome -> turns UNCERTAIN on recovery)
    - Platform timeout / DOM verification failure -> UNCERTAIN
    - Pre-send failure -> FAILED
    - Normal send -> SUCCEEDED with unique external_msg_id and recorded sent_history (to assert 0 duplicates).
    """

    def __init__(
        self,
        pw_supervisor: PlaywrightSupervisor | None = None,
        catalog_adapter: CatalogAdapter | None = None,
    ):
        self.supervisor = pw_supervisor or supervisor
        self.catalog_adapter = catalog_adapter
        self.sent_records: list[dict[str, Any]] = []
        self.failure_mode_by_task_id: dict[str, str] = {}

    def set_failure_mode(self, task_id: str, mode: str) -> None:
        """Modes: 'crash_during_send' | 'dom_timeout_uncertain' | 'pre_send_error' | 'fenced_attempt'"""
        self.failure_mode_by_task_id[task_id] = mode

    def execute_leased_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        catalog_adapter: CatalogAdapter | None = None,
    ) -> tuple[bool, str]:
        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"

        # Verify worker hasn't been fenced out-of-DB by supervisor
        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        adapter = catalog_adapter if catalog_adapter is not None else self.catalog_adapter
        # Prepare catalog data before authorize_dispatch acquires Conversation/Account row locks
        validator = adapter.make_task_validator() if adapter is not None else None
        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        mode = self.failure_mode_by_task_id.get(task_id, "normal")

        if mode == "crash_during_send":
            # Simulate abrupt worker crash AFTER entering SENDING but before recording result
            raise RuntimeError("SIMULATED_CRASH_DURING_SENDING")

        if mode == "dom_timeout_uncertain":
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="DOM verification timed out after click",
            )
            return False, "UNCERTAIN"

        if mode == "pre_send_error":
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="Platform rejected before receiving payload",
            )
            return False, "FAILED"

        # Double-check fence right before physical send
        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            try:
                complete_task_dispatch(
                    session,
                    task_id=task_id,
                    outcome=TaskStatus.FAILED,
                    worker_id=worker_id,
                    task_lease_generation=task_lease_generation,
                    account_lock_generation=account_lock_generation,
                    error_message="Fenced right before physical send",
                )
            except ValueError:
                session.rollback()
            return False, "WORKER_FENCED_BEFORE_SEND"

        ext_id = f"ext_{task.type.lower()}_{uuid.uuid4().hex[:10]}"
        self.sent_records.append(
            {
                "task_id": task.id,
                "account_id": task.account_id,
                "conversation_id": task.conversation_id,
                "type": task.type,
                "origin": task.origin,
                "idempotency_key": task.idempotency_key,
                "external_id": ext_id,
                "worker_id": worker_id,
                "payload": json.loads(task.payload_json or "{}"),
            }
        )
        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_id,
        )
        return True, ext_id


class FacebookGroupPipeline:
    """
    02-workflows.md §1 & 15-assessment-and-implementation-plan.md (1a Radar -> 1b Shadow -> 1c AI_AUTO):
    - Scans Group in <= 15s slice.
    - Applies 4-rule Hard Eligibility Filter.
    - Applies F2 Author cross-group deduplication.
    - Calls StatelessAIOrchestrator + 8-case Template Guardrail.
    - Alerts Telegram on high-score leads (F3).
    - If account.group_mode == SHADOW: logs rendered comment as SHADOW_LOGGED for owner review without sending.
    - If account.group_mode == AI_AUTO: checks F1 rate limits and queues GROUP_COMMENT task with global idempotency_key `comment:{fb_post_id}`.
    """

    def __init__(
        self,
        catalog_adapter: CatalogAdapter,
        ai_orchestrator: StatelessAIOrchestrator | None = None,
    ):
        self.catalog_adapter = catalog_adapter
        self.ai = ai_orchestrator or StatelessAIOrchestrator()

    def process_scanned_post(
        self,
        session: Session,
        *,
        group_id: str,
        account_id: str,
        fb_post_id: str | None,
        author_id: str | None,
        author_name: str | None,
        content_text: str,
        post_url: str | None = None,
        post_age_hours: float | None = None,
        created_timestamp: int | float | None = None,
        now_epoch: float | None = None,
        existing_sales_comments_count: int = 0,
        max_post_age_hours: float | None = None,
        ai_batch_decision: dict[str, Any] | None = None,
        hunt_note: dict[str, Any] | None = None,
    ) -> tuple[DiscoveredPost, Task | None]:
        grp = session.get(FacebookGroup, group_id)
        if not grp:
            raise ValueError(f"Group {group_id} not found")
        acc = session.get(Account, account_id)
        if not acc:
            raise ValueError(f"Account {account_id} not found")

        effective_age_hours = post_age_hours
        if (
            effective_age_hours is None
            and created_timestamp is not None
            and not isinstance(created_timestamp, bool)
            and isinstance(created_timestamp, (int, float))
            and created_timestamp > 0
        ):
            ref_epoch = float(now_epoch) if now_epoch is not None else time.time()
            effective_age_hours = max(0.0, (ref_epoch - float(created_timestamp)) / 3600.0)

        # Optional recency window filter (e.g., scan only ~1-1.5h recent posts)
        if (
            max_post_age_hours is not None
            and max_post_age_hours > 0
            and effective_age_hours is not None
            and effective_age_hours > max_post_age_hours
        ):
            if fb_post_id:
                existing_old = (
                    session.query(DiscoveredPost)
                    .filter(DiscoveredPost.fb_post_id == fb_post_id)
                    .first()
                )
                if existing_old is not None:
                    return existing_old, None
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:OLD_POST",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # IMP-02: Strict assignment & mode allowlist BEFORE AI / enqueue.
        # Only SHADOW / AI_DRAFT / AI_AUTO may process scanned posts; OFF, HUMAN_ONLY,
        # or any unknown mode never triggers AI or enqueues outbound tasks.
        if (
            grp.assigned_account_id is not None
            and grp.assigned_account_id != account_id
            and not bool(settings.multi_sale_comment_mode)
        ):
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:MODE_OR_ASSIGNMENT",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        if acc.group_mode not in (
            GroupMode.SHADOW.value,
            GroupMode.AI_DRAFT.value,
            GroupMode.AI_AUTO.value,
        ):
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:MODE_OR_ASSIGNMENT",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        from app.hunting.context import prompt

        evidence = hunt_note or {}
        summary = prompt(content_text, evidence)
        if evidence.get("review") and fb_post_id:
            previous = session.query(DiscoveredPost).filter_by(fb_post_id=fb_post_id).first()
            if previous:
                return previous, None
            if evidence["closed"] or not content_text.strip():
                # An image alone does not establish buyer intent or a customer budget.
                post = DiscoveredPost(
                    id=f"dp_{uuid.uuid4().hex[:10]}", fb_post_id=fb_post_id, group_id=group_id,
                    author_id=author_id, author_name=author_name, content_text=content_text,
                    post_url=post_url, assigned_account_id=account_id,
                    status=DiscoveredPostStatus.SKIPPED.value if evidence["closed"] else DiscoveredPostStatus.SHADOW_LOGGED.value,
                    intent="SKIP:CLOSED_BY_AUTHOR" if evidence["closed"] else "IMAGE_REVIEW",
                )
                session.add(post)
                session.commit()
                _emit_lead_realtime_event(post)
                return post, None
        use_ai_decision = settings.ai_provider_mode in ("direct_9router", "cloud_ai") or ai_batch_decision is not None
        decision = evaluate_hard_eligibility_filter(
            session,
            group=grp,
            fb_post_id=fb_post_id,
            content_text=content_text,
            post_age_hours=effective_age_hours,
            existing_sales_comments_count=existing_sales_comments_count,
            bypass_keyword_filter=use_ai_decision,
        )

        if not decision.eligible:
            if decision.status == "SKIPPED_ALREADY_SEEN" and fb_post_id:
                existing_post = (
                    session.query(DiscoveredPost)
                    .filter(DiscoveredPost.fb_post_id == fb_post_id)
                    .first()
                )
                if existing_post:
                    # Independent per-Sale parallel commenting: if another Sale already discovered
                    # this BUY_LAPTOP post in a shared group (or multi-sale mode) and THIS Sale
                    # is in AI_AUTO and hasn't queued/commented on it yet, create THIS Sale's own
                    # persona comment + unique Spec-Card PNG task!
                    can_this_sale_comment = (
                        existing_post.intent == "BUY_LAPTOP"
                        and acc.group_mode == GroupMode.AI_AUTO.value
                        and not acc.stop_flag
                        and acc.status == AccountStatus.ACTIVE.value
                        and not is_stop_all_enabled(session)
                        and grp.allow_comment
                        and (
                            grp.assigned_account_id is None
                            or grp.assigned_account_id == account_id
                            or bool(settings.multi_sale_comment_mode)
                        )
                    )
                    if can_this_sale_comment:
                        idem_acc = f"comment:{fb_post_id}:{account_id}"
                        already_has_task = (
                            session.query(Task)
                            .filter(
                                Task.account_id == account_id,
                                Task.discovered_post_id == existing_post.id,
                                Task.type == TaskType.GROUP_COMMENT.value,
                            )
                            .first()
                            is not None
                            or session.query(Task).filter(Task.idempotency_key == idem_acc).first() is not None
                        )
                        if not already_has_task:
                            rate_ok, _ = check_account_rate_limit(
                                session, account_id=account_id, task_type=TaskType.GROUP_COMMENT.value
                            )
                            if rate_ok:
                                ok_ai, ai_out, _ = self.ai.execute_stateless_workflow(
                                    session,
                                    account_id=account_id,
                                    entity_id=f"{fb_post_id}:{account_id}",
                                    task_type="comment",
                                    persona_id=acc.persona_id,
                                    customer_text=existing_post.content_text or content_text,
                                    catalog_adapter=self.catalog_adapter,
                                )
                                if ok_ai and ai_out:
                                    tpls = get_allowed_template_ids(
                                        session, persona_id=acc.persona_id, task_type="comment"
                                    )
                                    r_res = render_and_validate_ai_output(
                                        ai_output=ai_out,
                                        allowed_templates=tpls,
                                        catalog_adapter=self.catalog_adapter,
                                        customer_source_text=existing_post.content_text or content_text,
                                    )
                                    if r_res.passed and r_res.rendered_text:
                                        from app.autosale.spec_card import generate_spec_card_png

                                        img_path_str: str | None = None
                                        snap = self.catalog_adapter.get_snapshot()
                                        if r_res.referenced_skus:
                                            top_it = snap.items_by_sku.get(r_res.referenced_skus[0])
                                            if top_it is not None and top_it.status == "CON_HANG":
                                                img_path_str = str(
                                                    generate_spec_card_png(top_it, persona_id=acc.persona_id)
                                                )
                                        st_author = (
                                            normalize_stable_author_id(existing_post.author_id or author_id)
                                            or f"fb_post_{existing_post.id}"
                                        )
                                        new_task = Task(
                                            id=f"tsk_cmt_{uuid.uuid4().hex[:10]}",
                                            account_id=account_id,
                                            discovered_post_id=existing_post.id,
                                            origin=TaskOrigin.AI.value,
                                            type=TaskType.GROUP_COMMENT.value,
                                            priority=10,
                                            idempotency_key=idem_acc,
                                            status=TaskStatus.PENDING.value,
                                            payload_json=json.dumps(
                                                {
                                                    "fb_post_id": fb_post_id,
                                                    "group_id": group_id,
                                                    "author_id": st_author,
                                                    "post_url": existing_post.post_url or post_url,
                                                    "text": r_res.rendered_text,
                                                    "image_path": img_path_str,
                                                },
                                                ensure_ascii=False,
                                            ),
                                            referenced_skus_json=json.dumps(r_res.referenced_skus),
                                            catalog_snapshot_json=json.dumps(r_res.catalog_snapshot_map),
                                            expected_policy_v=self.catalog_adapter.policy_version,
                                            created_at=utcnow(),
                                        )
                                        session.add(new_task)
                                        session.commit()
                                        return existing_post, new_task
                    return existing_post, None

            status_val = (
                DiscoveredPostStatus.UNCERTAIN_ID.value
                if decision.status == DiscoveredPostStatus.UNCERTAIN_ID.value
                else DiscoveredPostStatus.SKIPPED.value
            )
            skip_intent_map = {
                "SKIPPED_GROUP_DISABLED": "SKIP:GROUP_DISABLED",
                "SKIPPED_COMPETITOR_OR_SPAM": "SKIP:COMPETITOR_OR_SPAM",
                "SKIPPED_OLD_OR_HOT": "SKIP:OLD_OR_HOT",
                DiscoveredPostStatus.UNCERTAIN_ID.value: "SKIP:UNCERTAIN_ID",
            }
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id if status_val != DiscoveredPostStatus.UNCERTAIN_ID.value else None,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=status_val,
                assigned_account_id=account_id,
                intent=skip_intent_map.get(decision.status, f"SKIP:{decision.status[:40]}"),
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # When in live AI mode, let AI decide whether the post is a real buyer (no keyword list)
        effective_ai_decision = ai_batch_decision
        if effective_ai_decision is None and settings.ai_provider_mode in ("direct_9router", "cloud_ai") and fb_post_id:
            batch_res = self.ai.classify_posts_batch_with_ai(
                session,
                account_id=account_id,
                posts=[{"id": fb_post_id, "text": summary}],
            )
            effective_ai_decision = batch_res.get(fb_post_id)

        if effective_ai_decision is not None and not bool(effective_ai_decision.get("is_buyer")):
            ai_reason = str(
                effective_ai_decision.get("reason")
                or effective_ai_decision.get("intent")
                or "Không phải nhu cầu mua laptop"
            ).strip()
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                lead_score=int(effective_ai_decision.get("lead_score") or 15),
                intent=f"SKIP:AI:{ai_reason[:85]}",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # F2: Early author-level cross-group dedup check when stable author_id is available.
        # Note (IMP-03): Never write `last_commented_at` at enqueue/SHADOW; final atomic
        # reservation happens inside `authorize_dispatch` in the LEASED -> SENDING transaction.
        stable_author_id = normalize_stable_author_id(author_id)
        if stable_author_id is not None:
            author_ok, _author_reason = check_author_dedup(session, author_id=stable_author_id)
            if not author_ok:
                post = DiscoveredPost(
                    id=f"dp_{uuid.uuid4().hex[:10]}",
                    fb_post_id=fb_post_id,
                    group_id=group_id,
                    author_id=stable_author_id,
                    author_name=author_name,
                    content_text=content_text,
                    post_url=post_url,
                    status=DiscoveredPostStatus.SKIPPED.value,
                    assigned_account_id=account_id,
                    intent="SKIP:AUTHOR_COOLDOWN",
                    created_at=utcnow(),
                )
                session.add(post)
                session.commit()
                return post, None

        # Run AI classification & template selection
        ok, ai_output, _info = self.ai.execute_stateless_workflow(
            session,
            account_id=account_id,
            entity_id=fb_post_id or "unknown",
            task_type="comment",
            persona_id=acc.persona_id,
            customer_text=summary,
            catalog_adapter=self.catalog_adapter,
        )
        if not ok or not ai_output:
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:AI_FAILED",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        allowed_tpls = get_allowed_template_ids(session, persona_id=acc.persona_id, task_type="comment")
        render_res = render_and_validate_ai_output(
            ai_output=ai_output,
            allowed_templates=allowed_tpls,
            catalog_adapter=self.catalog_adapter,
            customer_source_text=content_text,
        )

        lead_score = int(ai_output.get("lead_score") or 0)
        # Decision table rule (IMP-06/S3): old post > 6h (or unknown age None) requires lead_score >= 70
        if (effective_age_hours is None or effective_age_hours > 6.0) and lead_score < 70:
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:LOW_SCORE_OLD",
                lead_score=lead_score,
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        if not render_res.passed:
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent="SKIP:GUARDRAIL_BLOCKED",
                lead_score=lead_score,
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # F3: Alert Telegram if high lead score
        if lead_score >= settings.telegram_alert_min_lead_score:
            notifier.send_alert(
                title=f"Lead Group Điểm Cao ({lead_score}/100) — {grp.name or group_id}",
                body=f"Khách: {author_name or author_id}\nNội dung: {content_text[:200]}",
                link=post_url or f"https://facebook.com/{fb_post_id}",
            )

        # 1b: Shadow / Draft Mode support (D-08)
        if evidence.get("review") or acc.group_mode in (GroupMode.SHADOW.value, GroupMode.AI_DRAFT.value):
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id=account_id,
                intent=str(ai_output.get("intent")),
                lead_score=lead_score,
                customer_budget_vnd=ai_output.get("customer_budget_vnd"),
                recommended_skus_json=json.dumps(render_res.referenced_skus),
                intro_template_id=str(ai_output.get("intro_template_id")),
                outro_template_id=str(ai_output.get("outro_template_id")),
                rendered_comment_text=render_res.rendered_text,
                opportunity_id=f"OPP-{uuid.uuid4().hex[:6].upper()}",
                created_at=utcnow(),
            )
            session.add(post)
            grp.last_seen_post_cursor = fb_post_id
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # 1c: Strict AI_AUTO allowlist + STOP/Group/Assignment check before enqueuing any outbound task (IMP-02)
        if (
            acc.group_mode != GroupMode.AI_AUTO.value
            or acc.stop_flag
            or acc.status != AccountStatus.ACTIVE.value
            or is_stop_all_enabled(session)
            or not grp.allow_comment
            or (grp.assigned_account_id is not None and grp.assigned_account_id != account_id)
        ):
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SKIPPED.value,
                assigned_account_id=account_id,
                intent=str(ai_output.get("intent")),
                lead_score=lead_score,
                customer_budget_vnd=ai_output.get("customer_budget_vnd"),
                recommended_skus_json=json.dumps(render_res.referenced_skus),
                intro_template_id=str(ai_output.get("intro_template_id")),
                outro_template_id=str(ai_output.get("outro_template_id")),
                rendered_comment_text=render_res.rendered_text,
                opportunity_id=f"OPP-{uuid.uuid4().hex[:6].upper()}",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # IMP-03: Missing/unstable author_id must NEVER auto-dispatch GROUP_COMMENT;
        # keep rendered comment in SHADOW_LOGGED for manual review without reserving AuthorLead.
        if stable_author_id is None:
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=None,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id=account_id,
                intent=str(ai_output.get("intent")),
                lead_score=lead_score,
                customer_budget_vnd=ai_output.get("customer_budget_vnd"),
                recommended_skus_json=json.dumps(render_res.referenced_skus),
                intro_template_id=str(ai_output.get("intro_template_id")),
                outro_template_id=str(ai_output.get("outro_template_id")),
                rendered_comment_text=render_res.rendered_text,
                opportunity_id=f"OPP-{uuid.uuid4().hex[:6].upper()}",
                created_at=utcnow(),
            )
            session.add(post)
            grp.last_seen_post_cursor = fb_post_id
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        # AI_AUTO mode -> advisory F1 account rate-limit pre-check (authoritative check is at authorize_dispatch)
        rate_ok, _rate_reason = check_account_rate_limit(
            session, account_id=account_id, task_type=TaskType.GROUP_COMMENT.value
        )
        if not rate_ok:
            post = DiscoveredPost(
                id=f"dp_{uuid.uuid4().hex[:10]}",
                fb_post_id=fb_post_id,
                group_id=group_id,
                author_id=stable_author_id,
                author_name=author_name,
                content_text=content_text,
                post_url=post_url,
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id=account_id,
                intent=str(ai_output.get("intent")),
                lead_score=lead_score,
                customer_budget_vnd=ai_output.get("customer_budget_vnd"),
                recommended_skus_json=json.dumps(render_res.referenced_skus),
                intro_template_id=str(ai_output.get("intro_template_id")),
                outro_template_id=str(ai_output.get("outro_template_id")),
                rendered_comment_text=render_res.rendered_text,
                opportunity_id=f"OPP-{uuid.uuid4().hex[:6].upper()}",
                created_at=utcnow(),
            )
            session.add(post)
            session.commit()
            _emit_lead_realtime_event(post)
            return post, None

        post_id_pk = f"dp_{uuid.uuid4().hex[:10]}"
        opp_id = f"OPP-{uuid.uuid4().hex[:6].upper()}"
        post = DiscoveredPost(
            id=post_id_pk,
            fb_post_id=fb_post_id,
            group_id=group_id,
            author_id=stable_author_id,
            author_name=author_name,
            content_text=content_text,
            post_url=post_url,
            status=DiscoveredPostStatus.NEW.value,
            assigned_account_id=account_id,
            intent=str(ai_output.get("intent")),
            lead_score=lead_score,
            customer_budget_vnd=ai_output.get("customer_budget_vnd"),
            recommended_skus_json=json.dumps(render_res.referenced_skus),
            intro_template_id=str(ai_output.get("intro_template_id")),
            outro_template_id=str(ai_output.get("outro_template_id")),
            rendered_comment_text=render_res.rendered_text,
            opportunity_id=opp_id,
            created_at=utcnow(),
        )
        session.add(post)
        session.flush()

        # Global idempotency key `comment:{fb_post_id}` prevents 2 accounts from ever commenting on the same post.
        # Author reservation is intentionally deferred to `authorize_dispatch` (IMP-03).
        task = Task(
            id=f"tsk_cmt_{uuid.uuid4().hex[:10]}",
            account_id=account_id,
            discovered_post_id=post.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.GROUP_COMMENT.value,
            priority=10,
            idempotency_key=f"comment:{fb_post_id}",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "fb_post_id": fb_post_id,
                    "group_id": group_id,
                    "author_id": stable_author_id,
                    "post_url": post_url,
                    "text": render_res.rendered_text,
                },
                ensure_ascii=False,
            ),
            referenced_skus_json=json.dumps(render_res.referenced_skus),
            catalog_snapshot_json=json.dumps(render_res.catalog_snapshot_map),
            expected_policy_v=self.catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        session.add(task)
        grp.last_seen_post_cursor = fb_post_id
        session.commit()
        _emit_lead_realtime_event(post)
        return post, task


class MetaPagesPublisher:
    """
    04-architecture.md §2 & FR-08b (PoC-4b):
    Independent Fanpage publishing via Meta Pages Graph API (`/{page-id}/feed` and `/{page-id}/photos`),
    completely decoupled from Chatwoot.
    """

    def __init__(self, page_id: str | None = None, access_token: str | None = None):
        self.page_id = page_id if page_id is not None else settings.meta_page_id
        self.access_token = access_token if access_token is not None else settings.meta_page_access_token

    def create_publish_plan(
        self,
        session: Session,
        *,
        account_id: str,
        target_type: str,  # GROUP | PAGE
        target_id: str,
        skus: list[str],
        catalog_adapter: CatalogAdapter,
        intro_template_id: str = "post_intro_featured",
        outro_template_id: str = "post_outro_standard",
        attach_spec_card: bool = False,
        extra_media_asset_ids: list[str] | None = None,
    ) -> tuple[PublishPlan, Task]:
        acc = session.get(Account, account_id)
        if not acc:
            raise ValueError(f"Account {account_id} not found")
        if acc.stop_flag or acc.status != AccountStatus.ACTIVE.value or is_stop_all_enabled(session):
            raise ValueError(f"Account {account_id} is stopped or STOP_ALL is active")
        if target_type == "GROUP":
            if acc.group_mode != GroupMode.AI_AUTO.value:
                raise ValueError(
                    f"Account {account_id} group_mode={acc.group_mode} is not allowed to enqueue GROUP_POST"
                )
            grp = session.get(FacebookGroup, target_id)
            if not grp:
                raise ValueError(f"Group {target_id} not found")
            if not grp.allow_post:
                raise ValueError(f"Group {target_id} has allow_post=False")
            if (
            grp.assigned_account_id is not None
            and grp.assigned_account_id != account_id
            and not bool(settings.multi_sale_comment_mode)
        ):
                raise ValueError(
                    f"Account {account_id} is not assigned to Group {target_id} (assigned={grp.assigned_account_id})"
                )

        allowed_tpls = get_allowed_template_ids(session, persona_id="ALL", task_type="post")
        ai_out = {
            "intent": "PUBLISH_LISTING",
            "lead_score": 100,
            "recommended_skus": skus,
            "intro_template_id": intro_template_id,
            "outro_template_id": outro_template_id,
            "customer_budget_vnd": None,
            "need_handoff": False,
            "handoff_reason": None,
        }
        render_res = render_and_validate_ai_output(
            ai_output=ai_out,
            allowed_templates=allowed_tpls,
            catalog_adapter=catalog_adapter,
            customer_source_text="",
            max_length=2000,
        )
        if not render_res.passed or not render_res.rendered_text:
            raise ValueError(f"Publish plan failed guardrail: {render_res.failure_reason}")

        snap = catalog_adapter.get_snapshot()
        image_urls: list[str] = []
        if attach_spec_card and skus:
            first_it = snap.items_by_sku.get(skus[0])
            if first_it is not None:
                try:
                    from app.autosale.spec_card import generate_spec_card_png

                    card_path = generate_spec_card_png(
                        first_it,
                        persona_id=acc.persona_id or "sale_1",
                    )
                    image_urls.append(str(card_path))
                except Exception:
                    pass
        if extra_media_asset_ids:
            from app.autosale.inbox_pro import resolve_media_asset_path

            for mid in extra_media_asset_ids[:4]:
                try:
                    _asset, fpath = resolve_media_asset_path(session, str(mid).strip())
                    image_urls.append(str(fpath))
                except Exception:
                    continue
        for s in skus:
            it = snap.items_by_sku.get(s)
            if it and it.image_urls:
                image_urls.extend(it.image_urls)
        image_urls = image_urls[:4]

        plan_id = f"plan_{uuid.uuid4().hex[:10]}"
        plan = PublishPlan(
            id=plan_id,
            account_id=account_id,
            target_type=target_type,
            target_id=target_id,
            referenced_skus_json=json.dumps(render_res.referenced_skus),
            intro_template_id=intro_template_id,
            outro_template_id=outro_template_id,
            rendered_text=render_res.rendered_text,
            image_paths_json=json.dumps(image_urls),
            status=PublishPlanStatus.PLANNED.value,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        session.add(plan)
        session.flush()

        task_type = TaskType.PAGE_POST.value if target_type == "PAGE" else TaskType.GROUP_POST.value
        task = Task(
            id=f"tsk_pub_{uuid.uuid4().hex[:10]}",
            account_id=account_id,
            publish_plan_id=plan.id,
            origin=TaskOrigin.AI.value,
            type=task_type,
            priority=15,
            idempotency_key=f"post:{account_id}:{plan.id}",
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "plan_id": plan.id,
                    "target_type": target_type,
                    "target_id": target_id,
                    "text": render_res.rendered_text,
                    "image_urls": image_urls,
                },
                ensure_ascii=False,
            ),
            referenced_skus_json=json.dumps(render_res.referenced_skus),
            catalog_snapshot_json=json.dumps(render_res.catalog_snapshot_map),
            expected_policy_v=catalog_adapter.policy_version,
            created_at=utcnow(),
        )
        session.add(task)
        session.commit()
        return plan, task

    def execute_page_post_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        catalog_adapter: CatalogAdapter,
        http_client: Any | None = None,
        pw_supervisor: PlaywrightSupervisor | None = None,
    ) -> tuple[bool, str]:
        """
        IMP-06 / FR-08b (PoC-4b): Execute a leased PAGE_POST task via Meta Pages Graph API
        (`POST /{version}/{page_id}/feed`), enforcing `authorize_dispatch` pre-send catalog check
        and `complete_task_dispatch` with worker/generation proof.
        """
        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"
        if task.type != TaskType.PAGE_POST.value:
            return False, f"UNSUPPORTED_TASK_TYPE_FOR_META_PAGES:{task.type}"

        sup = pw_supervisor or supervisor
        if sup.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        validator = catalog_adapter.make_task_validator()
        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        plan = session.get(PublishPlan, task.publish_plan_id) if task.publish_plan_id else None
        try:
            payload_obj = json.loads(task.payload_json or "{}")
        except Exception:
            payload_obj = {}

        page_id = (self.page_id or "").strip()
        token = (self.access_token or "").strip()
        is_env_configured = (
            bool(page_id)
            and page_id != "your_page_id"
            and bool(token)
            and token != "your_page_access_token"
        )
        target_id = str(payload_obj.get("target_id") or "").strip()
        if (not is_env_configured) or (target_id and target_id not in ("fanpage_main", page_id)):
            from app.connectors.secrets_store import decrypt_credentials_dict
            from app.core.models import ExternalConnection

            conns = (
                session.query(ExternalConnection)
                .filter(
                    ExternalConnection.connector_type == "meta_page",
                    ExternalConnection.enabled.is_(True),
                )
                .all()
            )
            matched_conn = next(
                (c for c in conns if target_id and (c.external_id or "").strip() == target_id),
                None,
            ) or next(
                (c for c in conns if c.account_id == task.account_id),
                None,
            )
            if matched_conn is not None and matched_conn.credentials_encrypted:
                try:
                    creds = decrypt_credentials_dict(matched_conn.credentials_encrypted)
                except Exception:
                    creds = {}
                ext_pid = str(creds.get("page_id") or matched_conn.external_id or "").strip()
                ext_tok = str(creds.get("page_token") or creds.get("page_access_token") or "").strip()
                if ext_pid and ext_tok:
                    page_id = ext_pid
                    token = ext_tok

        if (
            not page_id
            or page_id == "your_page_id"
            or not token
            or token == "your_page_access_token"
        ):
            if plan is not None:
                plan.status = PublishPlanStatus.UNKNOWN.value
                plan.updated_at = utcnow()
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="MISSING_META_PAGE_CREDENTIALS",
            )
            return False, "MISSING_META_PAGE_CREDENTIALS"

        message_text = str(payload_obj.get("text") or "").strip()
        if not message_text:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="EMPTY_PAGE_POST_TEXT",
            )
            return False, "EMPTY_PAGE_POST_TEXT"

        endpoint = (
            f"https://graph.facebook.com/{settings.meta_graph_api_version}/{page_id}/feed"
        )
        headers = {"Authorization": f"Bearer {token}"}
        req_body: dict[str, Any] = {"message": message_text}

        try:
            if http_client is not None:
                resp = http_client.post(endpoint, headers=headers, json=req_body)
            else:
                with httpx.Client(timeout=15.0, trust_env=False) as client:
                    resp = client.post(endpoint, headers=headers, json=req_body)
        except Exception as exc:
            # Post-request transport ambiguity -> UNCERTAIN (never blind retry)
            if plan is not None:
                plan.status = PublishPlanStatus.UNKNOWN.value
                plan.updated_at = utcnow()
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"META_GRAPH_API_TRANSPORT_UNCERTAIN:{type(exc).__name__}",
            )
            return False, "UNCERTAIN"

        status_code = int(getattr(resp, "status_code", 0) or 0)
        if 400 <= status_code < 500:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"META_GRAPH_API_REJECTED_HTTP_{status_code}",
            )
            return False, f"META_GRAPH_API_REJECTED_HTTP_{status_code}"

        if status_code != 200:
            if plan is not None:
                plan.status = PublishPlanStatus.UNKNOWN.value
                plan.updated_at = utcnow()
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"META_GRAPH_API_HTTP_{status_code}_UNCERTAIN",
            )
            return False, "UNCERTAIN"

        try:
            data = resp.json()
        except Exception:
            data = None
        ext_post_id = str(data.get("id") or "").strip() if isinstance(data, dict) else ""
        if not ext_post_id:
            if plan is not None:
                plan.status = PublishPlanStatus.UNKNOWN.value
                plan.updated_at = utcnow()
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="META_GRAPH_API_MISSING_POST_ID",
            )
            return False, "UNCERTAIN"

        if plan is not None:
            plan.status = PublishPlanStatus.APPROVED.value
            plan.external_post_id = ext_post_id
            plan.updated_at = utcnow()
        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_post_id,
        )
        return True, ext_post_id

    def scan_page_comments(
        self,
        session: Session,
        *,
        account_id: str,
        catalog_adapter: CatalogAdapter,
        ai_orchestrator: StatelessAIOrchestrator | None = None,
        limit_posts: int = 5,
        http_client: Any | None = None,
    ) -> dict[str, Any]:
        """
        Scan recent comments on official Fanpage posts via Meta Pages Graph API,
        evaluate each buyer comment with AI + Truth Guardrail, and log SHADOW_LOGGED drafts
        (or SKIPPED with reason tags) in DiscoveredPost without auto-replying blindly.
        """
        page_id = (self.page_id or "").strip()
        token = (self.access_token or "").strip()
        if (
            not page_id
            or page_id == "your_page_id"
            or not token
            or token == "your_page_access_token"
        ):
            return {
                "ok": False,
                "error": "MISSING_META_PAGE_CREDENTIALS",
                "posts_checked": 0,
                "comments_discovered": 0,
                "comment_ids": [],
            }

        acc = session.get(Account, account_id)
        if acc is None:
            return {
                "ok": False,
                "error": f"ACCOUNT_NOT_FOUND:{account_id}",
                "posts_checked": 0,
                "comments_discovered": 0,
                "comment_ids": [],
            }

        endpoint = (
            f"https://graph.facebook.com/{settings.meta_graph_api_version}/{page_id}/posts"
        )
        params = {
            "fields": "id,message,created_time,permalink_url,comments.limit(20){id,from,message,created_time}",
            "limit": str(max(1, min(int(limit_posts), 20))),
        }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            if http_client is not None:
                resp = http_client.get(endpoint, headers=headers, params=params)
            else:
                with httpx.Client(timeout=15.0, trust_env=False) as client:
                    resp = client.get(endpoint, headers=headers, params=params)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            return {
                "ok": False,
                "error": f"META_GRAPH_API_SCAN_FAILED:{type(exc).__name__}",
                "posts_checked": 0,
                "comments_discovered": 0,
                "comment_ids": [],
            }

        grp_id = "grp_fanpage_comments"
        grp = session.get(FacebookGroup, grp_id)
        if grp is None:
            grp = FacebookGroup(
                id=grp_id,
                fb_group_id=f"page_{page_id}",
                name="Bình luận Fanpage Chính thức",
                allow_comment=True,
                allow_post=False,
                assigned_account_id=account_id,
                created_at=utcnow(),
            )
            session.add(grp)
            session.flush()

        posts_list = payload.get("data") if isinstance(payload, dict) else []
        if not isinstance(posts_list, list):
            posts_list = []

        orchestrator = ai_orchestrator or StatelessAIOrchestrator()
        allowed_tpls = get_allowed_template_ids(
            session, persona_id=acc.persona_id or "sale_3", task_type="comment"
        )
        discovered_ids: list[str] = []

        for p_item in posts_list:
            if not isinstance(p_item, dict):
                continue
            permalink = str(p_item.get("permalink_url") or "")
            cmt_wrap = p_item.get("comments")
            cmt_items = cmt_wrap.get("data") if isinstance(cmt_wrap, dict) else []
            if not isinstance(cmt_items, list):
                continue
            for c_item in cmt_items:
                if not isinstance(c_item, dict):
                    continue
                cid = str(c_item.get("id") or "").strip()
                c_text = str(c_item.get("message") or "").strip()
                raw_from = c_item.get("from")
                from_obj: dict[str, Any] = raw_from if isinstance(raw_from, dict) else {}
                author_id = str(from_obj.get("id") or "").strip() or None
                author_name = str(from_obj.get("name") or "").strip() or None
                if not cid or not c_text or author_id == page_id:
                    continue

                fb_key = f"page_cmt_{cid}"
                if (
                    session.query(DiscoveredPost)
                    .filter(DiscoveredPost.fb_post_id == fb_key)
                    .first()
                    is not None
                ):
                    continue

                created_ts: float | None = None
                raw_ct = str(c_item.get("created_time") or "").strip()
                if raw_ct:
                    try:
                        created_ts = datetime.fromisoformat(raw_ct.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        created_ts = None
                age_hrs = (
                    max(0.0, (time.time() - created_ts) / 3600.0)
                    if created_ts is not None
                    else None
                )

                decision = evaluate_hard_eligibility_filter(
                    session,
                    group=grp,
                    fb_post_id=fb_key,
                    content_text=c_text,
                    post_age_hours=age_hrs,
                    existing_sales_comments_count=0,
                )
                if not decision.eligible:
                    dp = DiscoveredPost(
                        id=f"dp_{uuid.uuid4().hex[:10]}",
                        fb_post_id=fb_key,
                        group_id=grp_id,
                        author_id=author_id,
                        author_name=author_name,
                        content_text=c_text,
                        post_url=permalink or None,
                        status=DiscoveredPostStatus.SKIPPED.value,
                        assigned_account_id=account_id,
                        intent="SKIP:COMPETITOR_OR_SPAM",
                        created_at=utcnow(),
                    )
                    session.add(dp)
                    discovered_ids.append(dp.id)
                    continue

                ok_ai, ai_output, _info = orchestrator.execute_stateless_workflow(
                    session,
                    account_id=account_id,
                    entity_id=fb_key,
                    task_type="comment",
                    persona_id=acc.persona_id or "sale_3",
                    customer_text=c_text,
                    catalog_adapter=catalog_adapter,
                )
                if not ok_ai or not ai_output:
                    dp = DiscoveredPost(
                        id=f"dp_{uuid.uuid4().hex[:10]}",
                        fb_post_id=fb_key,
                        group_id=grp_id,
                        author_id=author_id,
                        author_name=author_name,
                        content_text=c_text,
                        post_url=permalink or None,
                        status=DiscoveredPostStatus.SKIPPED.value,
                        assigned_account_id=account_id,
                        intent="SKIP:AI_FAILED",
                        created_at=utcnow(),
                    )
                    session.add(dp)
                    discovered_ids.append(dp.id)
                    continue

                render_res = render_and_validate_ai_output(
                    ai_output=ai_output,
                    allowed_templates=allowed_tpls,
                    catalog_adapter=catalog_adapter,
                    customer_source_text=c_text,
                )
                lead_score = int(ai_output.get("lead_score") or 0)
                if not render_res.passed:
                    dp = DiscoveredPost(
                        id=f"dp_{uuid.uuid4().hex[:10]}",
                        fb_post_id=fb_key,
                        group_id=grp_id,
                        author_id=author_id,
                        author_name=author_name,
                        content_text=c_text,
                        post_url=permalink or None,
                        status=DiscoveredPostStatus.SKIPPED.value,
                        assigned_account_id=account_id,
                        intent="SKIP:GUARDRAIL_BLOCKED",
                        lead_score=lead_score,
                        created_at=utcnow(),
                    )
                else:
                    dp = DiscoveredPost(
                        id=f"dp_{uuid.uuid4().hex[:10]}",
                        fb_post_id=fb_key,
                        group_id=grp_id,
                        author_id=author_id,
                        author_name=author_name,
                        content_text=c_text,
                        post_url=permalink or None,
                        status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                        assigned_account_id=account_id,
                        intent=str(ai_output.get("intent")),
                        lead_score=lead_score,
                        customer_budget_vnd=ai_output.get("customer_budget_vnd"),
                        recommended_skus_json=json.dumps(render_res.referenced_skus),
                        intro_template_id=str(ai_output.get("intro_template_id")),
                        outro_template_id=str(ai_output.get("outro_template_id")),
                        rendered_comment_text=render_res.rendered_text,
                        opportunity_id=f"OPP-{uuid.uuid4().hex[:6].upper()}",
                        created_at=utcnow(),
                    )
                session.add(dp)
                discovered_ids.append(dp.id)

        session.commit()
        return {
            "ok": True,
            "posts_checked": len(posts_list),
            "comments_discovered": len(discovered_ids),
            "comment_ids": discovered_ids,
        }

    def reply_to_page_comment(
        self,
        *,
        comment_id: str,
        message_text: str,
        http_client: Any | None = None,
    ) -> tuple[bool, str]:
        """Post an approved reply to a Fanpage comment via Meta Graph API."""
        token = (self.access_token or "").strip()
        if not token or token == "your_page_access_token":
            return False, "MISSING_META_PAGE_CREDENTIALS"
        endpoint = (
            f"https://graph.facebook.com/{settings.meta_graph_api_version}/{comment_id}/comments"
        )
        headers = {"Authorization": f"Bearer {token}"}
        try:
            if http_client is not None:
                resp = http_client.post(endpoint, headers=headers, json={"message": message_text})
            else:
                with httpx.Client(timeout=15.0, trust_env=False) as client:
                    resp = client.post(endpoint, headers=headers, json={"message": message_text})
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            return False, f"META_GRAPH_API_REPLY_FAILED:{type(exc).__name__}"
        reply_id = str(data.get("id") or "").strip() if isinstance(data, dict) else ""
        return (True, reply_id) if reply_id else (False, "META_GRAPH_API_MISSING_COMMENT_ID")
