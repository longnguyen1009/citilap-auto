"""Reviewed human replies and 30-day, store-wide metrics for the sales tab."""
import json
from collections import defaultdict
from datetime import timedelta

from app.brain.sales_coach import outcomes
from app.core.models import (
    AuditLog, Conversation, DealPipelineItem, KBExample, Message, SaleQaAuditReport, utcnow,
)
from app.sales_insights import cohort, digest, human_pairs, performance, safe_example

CATEGORY = "SALE_WON_QA"
MIN_QA = 80


def candidates(db, cutoff):
    from app.brain.learner import injection_in_output, scrub_for_second_brain, secret_hits

    sample = (db.query(Conversation.id, SaleQaAuditReport.overall_score)
              .join(SaleQaAuditReport, SaleQaAuditReport.conversation_id == Conversation.id)
              .filter(Conversation.lead_outcome == "WON", Conversation.created_at >= cutoff,
                      SaleQaAuditReport.overall_score >= MIN_QA)
              .order_by(SaleQaAuditReport.overall_score.desc(), Conversation.id).limit(100).all())
    history = defaultdict(list)
    if sample:
        for cid, role, body in (db.query(Message.conversation_id, Message.sender_origin, Message.content_text)
                                .filter(Message.conversation_id.in_([c for c, _ in sample]))
                                .order_by(Message.created_at, Message.id)):
            history[cid].append((role, body))
    seen = set()
    for cid, score in sample:
        for q, a in human_pairs(history[cid]):
            if any(secret_hits(t) or injection_in_output(t) or scrub_for_second_brain(t) != t for t in (q, a)):
                continue
            if not safe_example(q, a):
                continue
            key = "won47_" + digest(q.casefold(), a.casefold())
            if key in seen:
                continue
            seen.add(key)
            yield dict(key=key, question=q, answer=a, qa=score)
            break


def moderate(db, key, action):
    from app.autosale.semantic_memory import _build_sparse_vector

    if not key.startswith("won47_") or len(key) != 42 or action not in ("approve", "dismiss", "revoke"):
        return False
    row = db.get(KBExample, key)
    if row and row.category != CATEGORY:
        return False
    if action == "revoke":
        if not row or not row.is_approved:
            return False
        row.is_approved = False
        row.approved_by = "revoked"
        row.customer_question = row.sale_answer = ""
        row.embedding_json = "{}"
    else:
        if row is not None:
            return False
        sample = next((s for s in candidates(db, utcnow()-timedelta(days=30)) if s["key"] == key), None)
        if not sample:
            return False
        enable = action == "approve"
        # Keep only a fingerprint when dismissed. No arbitrary client-supplied training text.
        question = sample["question"] if enable else ""
        db.add(KBExample(
            id=key, category=CATEGORY, customer_question=question, persona_id="ALL",
            sale_answer=sample["answer"] if enable else "", is_approved=enable,
            approved_by="sales_review" if enable else "dismissed",
            embedding_json=json.dumps(_build_sparse_vector(question) if enable else {}),
        ))
    db.commit()
    return True


def report(db, cutoff):
    from app.core.kpi import REF_USD_PER_1M_IN, REF_USD_PER_1M_OUT, VND_PER_USD, summarize_ai_token_usage

    examples = db.query(KBExample).filter(KBExample.category == CATEGORY).order_by(KBExample.created_at.desc()).all()
    known = {ex.id for ex in examples}
    pending = [s for s in candidates(db, cutoff) if s["key"] not in known]
    logs = db.query(AuditLog).filter(AuditLog.action == "WORKFLOW_CHAT_AUTONOMOUS",
                                     AuditLog.created_at >= cutoff).all()
    usage = summarize_ai_token_usage(logs)
    metrics = performance(logs)
    estimate = round((usage.tokens_in_known * REF_USD_PER_1M_IN +
                      usage.tokens_out_known * REF_USD_PER_1M_OUT) * VND_PER_USD / 1000000)
    metrics.update(cost=estimate if usage.known_usage_count or usage.tokens_in_known or usage.tokens_out_known else None,
                   missing=usage.missing_usage_count, tokens=usage.tokens_in_known + usage.tokens_out_known,
                   price_in=REF_USD_PER_1M_IN, price_out=REF_USD_PER_1M_OUT, fx=VND_PER_USD)

    roles = defaultdict(set)
    for cid, role in (db.query(Message.conversation_id, Message.sender_origin)
                      .join(Conversation, Conversation.id == Message.conversation_id)
                      .filter(Conversation.created_at >= cutoff,
                              Message.sender_origin.in_(["HUMAN_CHATWOOT", "AI"]),
                              ~Message.content_text.startswith("["), Message.content_text != "").distinct()):
        roles[cid].add(role)
    groups = defaultdict(list)
    for cid, outcome in db.query(Conversation.id, Conversation.lead_outcome).filter(Conversation.created_at >= cutoff):
        groups[cohort(roles[cid])].append(outcome)

    values = [v for v, in db.query(DealPipelineItem.deal_value_vnd).filter(
        DealPipelineItem.stage_key == "WON", DealPipelineItem.closed_at >= cutoff)]
    recorded = [v for v in values if v and v > 0]
    return dict(ai=metrics, groups={k: outcomes(v) for k, v in sorted(groups.items())},
                pending=pending[:10], pending_count=len(pending), approved=[x for x in examples if x.is_approved],
                won_deals=len(values), valued=len(recorded), revenue=sum(recorded) if recorded else None)
