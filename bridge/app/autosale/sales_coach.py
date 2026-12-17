"""Read models for Inbox and the store-wide Brain review page."""
import json
from collections import Counter, defaultdict
from datetime import UTC, timedelta

from app.brain.sales_coach import LESSONS, engagement, followup_copy, observed_patterns, outcomes, ranked
from app.autosale.advisor_memory import boundary, instruction
from app.config import settings
from app.laptop_advisor import LABELS, TASKS
from app.core.models import Conversation, KBExample, Message, OutboundDispatch, Task, utcnow


def latest_question(db, cid):
    conv = db.get(Conversation, cid)
    if not conv:
        return ""
    marker = boundary(db, cid)
    query = db.query(Message.content_text).filter_by(
        conversation_id=cid, account_id=conv.account_id, sender_origin="CUSTOMER",
    )
    if marker:
        query = query.filter(Message.created_at > marker.created_at)
    return query.order_by(Message.created_at.desc(), Message.id.desc()).limit(1).scalar() or ""


def coach_card(db, cid, adapter):
    from app.autosale.inbox_pro import customer_sales_facts
    from app.autosale.stock_watch import state

    conv = db.get(Conversation, cid)
    if not conv:
        return None
    saved = instruction(db, cid)
    facts = customer_sales_facts(db, cid)
    latest = latest_question(db, cid)
    # Never initiate a catalog refresh from a CRM heartbeat.
    snapshot = getattr(adapter, "_snapshot", None)
    stale = not snapshot or adapter.is_stale()
    stock = [] if stale else list(snapshot.items_by_sku.values())
    outcome = conv.lead_outcome
    g, choices = ranked(facts, latest, stock, outcome)
    closed = outcome in ("WON", "LOST")
    waiting = not latest and boundary(db, cid) is not None
    blocked = closed or waiting or g["intent_hint"] in ("stop", "human")
    expert = g["advisor"]
    details = {row["sku"]: row for row in expert["options"]}
    comparison = expert.get("comparison")
    if comparison and [x.sku for x in choices[:2]] != [comparison["first"], comparison["second"]]:
        comparison = None
    return {
        "stage": {"WON": "Đã chốt", "LOST": "Không chốt"}.get(outcome, g["stage"]),
        "next": "Đã đóng cơ hội. Dừng chăm sóc bán hàng." if closed else g["next_step"],
        "watch": state(db, conv, facts, latest, choices, stale),
        "version": conv.context_version, "waiting": waiting,
        "ai_memory": settings.ai_provider_mode in ("direct_9router", "cloud_ai"),
        "instruction": saved.note_text if saved else "",
        "models": facts.get("models", []), "rejected": facts.get("rejected", []),
        "needs": [TASKS[key][0] for key in facts.get("needs", []) if key in TASKS],
        "requirements": [LABELS[k] + " " + v for k, v in facts.get("requirements", {}).items()],
        "move": expert["move"], "guidance": expert["guidance"], "comparison": comparison,
        "budget": facts.get("ceiling") or facts.get("target"),
        "hard_limit": bool(facts.get("ceiling")),
        "concern": facts.get("last_concern"),
        "blocked": blocked, "stale": stale,
        "follow": "" if blocked or not latest else followup_copy(g, 1),
        "choices": [dict(sku=i.sku, model=i.model_name, price=i.price_vnd,
                         specs=i.specs_summary, verify=details[i.sku]["verify"]) for i in choices],
    }


def evidence(db, cutoff):
    deals = dict(db.query(Conversation.id, Conversation.lead_outcome)
                 .filter(Conversation.created_at >= cutoff, Conversation.lead_outcome.in_(["WON", "LOST"]))
                 .order_by(Conversation.created_at.desc(), Conversation.id).limit(300).all())
    history = defaultdict(list)
    if deals:
        for cid, sender, body in (db.query(Message.conversation_id, Message.sender_origin, Message.content_text)
                                  .filter(Message.conversation_id.in_(list(deals)))
                                  .order_by(Message.created_at, Message.id)):
            history[cid].append((sender, body or ""))
    counts = defaultdict(Counter)
    for cid, turns in history.items():
        for key in observed_patterns(turns):
            counts[key][deals[cid]] += 1
    return len(deals), counts


def review(db, key, enable):
    from app.autosale.semantic_memory import _build_sparse_vector

    if key not in LESSONS:
        return False
    if enable and not evidence(db, utcnow() - timedelta(days=30))[1][key]["WON"]:
        return False
    uid = "coach_v38_" + key
    row = db.get(KBExample, uid)
    if enable:
        _, question, answer, _ = LESSONS[key]
        if row is None:
            row = KBExample(id=uid, category="SALES_COACH", persona_id="ALL")
            db.add(row)
        row.customer_question = question
        row.sale_answer = answer
        row.embedding_json = json.dumps(_build_sparse_vector(question))
        row.approved_by = "brain_review"
    if row is not None:
        row.is_approved = enable
        db.commit()
    return True


def as_utc(ts):
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def dashboard(db):
    now = as_utc(utcnow())
    cutoff = now - timedelta(days=30)
    channels = defaultdict(list)
    for channel, result in (db.query(Conversation.channel_type, Conversation.lead_outcome)
                            .filter(Conversation.created_at >= cutoff)):
        channels[channel].append(result)
    sample, counts = evidence(db, cutoff)
    approved = {r.id for r in db.query(KBExample.id).filter(
        KBExample.category == "SALES_COACH", KBExample.is_approved.is_(True))}
    lessons = [dict(key=k, question=q, answer=a, won=counts[k]["WON"], lost=counts[k]["LOST"],
                    enabled="coach_v38_" + k in approved) for k, (_, q, a, _) in LESSONS.items()]
    receipts = (db.query(Task.conversation_id, Task.completed_at, OutboundDispatch.delivery_status,
                         OutboundDispatch.external_msg_id)
                .join(OutboundDispatch, OutboundDispatch.task_id == Task.id)
                .filter(Task.idempotency_key.like("followup:%"), Task.completed_at >= cutoff,
                        OutboundDispatch.delivery_status == "sent").all())
    replies = defaultdict(list)
    if receipts:
        ids = db.query(Task.conversation_id).filter(Task.idempotency_key.like("followup:%"),
                                                    Task.completed_at >= cutoff)
        for cid, ts in db.query(Message.conversation_id, Message.created_at).filter(
                Message.conversation_id.in_(ids), Message.sender_origin == "CUSTOMER", Message.created_at >= cutoff):
            replies[cid].append(as_utc(ts))
    touches = [dict(id=cid, at=as_utc(at), status=status, receipt=receipt, replies=replies[cid])
               for cid, at, status, receipt in receipts]
    from app.autosale.sales_report import report

    return dict(report=report(db, cutoff), channels={k: outcomes(v) for k, v in sorted(channels.items())},
                total=outcomes([r for values in channels.values() for r in values]),
                sample=sample, lessons=lessons, follow=engagement(touches, now))
