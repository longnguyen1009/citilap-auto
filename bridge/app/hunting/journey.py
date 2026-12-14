"""Internal sales consultation and verified handover. No outbound transport."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, timedelta
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import case, func, update
from sqlalchemy.orm import Session

from app.ai.client import redact_pii
from app.autosale import pipeline
from app.autosale.inbox_pro import _apply_active_connection_filter
from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import (
    extract_verified_customer_budget_vnd,
    format_vnd,
    validate_autonomous_chat_reply,
)
from app.core.engine import commit_takeover
from app.core.models import (
    Account,
    Conversation,
    ConversationInternalNote,
    DealPipelineActivity,
    DealPipelineItem,
    DiscoveredPost,
    HuntReply,
    Message,
    Task,
    utcnow,
)
from app.hunting import advisor, care

STAGES = {s["key"]: s["label"] for s in pipeline.PIPELINE_STAGES}
USES = dict(
    gaming="Chơi game",
    architecture="Kiến trúc",
    graphics="Đồ họa",
    coding="Lập trình",
    accounting="Kế toán",
    mobile="Di chuyển",
    office="Học tập, văn phòng",
    general="Chưa rõ mục đích",
)


def candidate(db: Session, p: DiscoveredPost, lock: bool = False) -> Conversation | None:
    if not re.fullmatch(r"[1-9][0-9]{5,24}", p.author_id or ""):
        return None
    q = _apply_active_connection_filter(db, db.query(Conversation)).filter_by(
        account_id=p.assigned_account_id,
        channel_type="PERSONAL",
        external_thread_id=p.author_id,
        sync_state="READY",
    )
    q = q.filter(
        db.query(Message.id)
        .filter(
            Message.conversation_id == Conversation.id,
            Message.account_id == p.assigned_account_id,
            Message.channel_type == "PERSONAL",
            Message.sender_origin == "CUSTOMER",
        )
        .exists()
    )
    if lock:
        q = q.with_for_update().populate_existing()
    return q.one_or_none()


def card(db: Session, p: DiscoveredPost, lock: bool = False) -> DealPipelineItem | None:
    q = db.query(DealPipelineItem).filter_by(discovered_post_id=p.id)
    if lock:
        q = q.with_for_update().populate_existing()
    items = q.limit(2).all()
    if len(items) > 1 or (items and items[0].account_id != p.assigned_account_id):
        raise ValueError("Có nhiều cơ hội hoặc khác sale phụ trách. Kiểm tra phễu CRM.")
    return items[0] if items else None


def closed(db: Session, post_id: str) -> bool:
    return (
        db.query(DealPipelineItem.id)
        .filter(
            DealPipelineItem.discovered_post_id == post_id,
            DealPipelineItem.stage_key.in_(pipeline.CLOSED_STAGE_KEYS),
        )
        .first()
        is not None
    )


def close_work(db: Session, post_id: str) -> None:
    db.execute(
        update(HuntReply)
        .where(HuntReply.post_id == post_id, HuntReply.state.in_(["OPEN", "LATER"]))
        .values(state="DONE", updated_at=utcnow())
    )
    db.execute(
        update(Task)
        .where(Task.discovered_post_id == post_id, Task.type == "GROUP_REPLY_CHECK", Task.status == "PENDING")
        .values(status="CANCELLED_STALE", error_message="HUNT_DEAL_CLOSED")
    )


def replies(db: Session, p: DiscoveredPost) -> list[HuntReply]:
    return list(
        reversed(
            db.query(HuntReply)
            .filter_by(post_id=p.id, account_id=p.assigned_account_id, author_key=p.author_id)
            .order_by(HuntReply.created_at.desc(), HuntReply.id.desc())
            .limit(20)
            .all()
        )
    )


def brief(p: DiscoveredPost, rows: list[HuntReply]) -> str:
    lines = [f"Săn khách · {p.opportunity_id or p.id}", "Bài gốc · " + redact_pii(p.content_text)[:240]]
    lines.extend(f"{care.clock(r.created_at)} · {r.body[:140]}" for r in rows[-4:])
    return "\n".join(lines)[:1000]


def inbox_turns(
    db: Session, p: DiscoveredPost, conv: Conversation | None, deal: DealPipelineItem | None
) -> list[Message]:
    if not conv or not deal or deal.conversation_id != conv.id:
        return []
    return (
        db.query(Message)
        .filter_by(conversation_id=conv.id, account_id=p.assigned_account_id, channel_type="PERSONAL")
        .filter(Message.created_at >= p.created_at)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(12)
        .all()
    )


def consult(
    p: DiscoveredPost, rows: list[HuntReply], catalog: CatalogAdapter, messages: list[Message]
) -> dict[str, Any]:
    # Only customer statements can change requirements, never an old sale price.
    inputs = [(r.created_at, r.body, r.kind) for r in rows]
    for m in messages:
        if m.sender_origin == "CUSTOMER" and m.content_text.strip():
            body = redact_pii(m.content_text)[:500]
            inputs.append((m.created_at, body, care.classify(body)))
    inputs.sort(key=lambda row: row[0].replace(tzinfo=UTC))
    texts = [row[1] for row in inputs]
    last = inputs[-1][2]
    need = advisor.understand(p.content_text, {"comments": [dict(text=t, owner=True) for t in texts]})
    budget = p.customer_budget_vnd or extract_verified_customer_budget_vnd(p.content_text)
    use = advisor.understand(p.content_text, {}).use
    for text in texts:
        change = advisor.understand(text, {})
        if change.use != "general":
            use = change.use
        if re.search(
            r"\b(?:toi da|ngan sach|tam|duoi|chi co|co the len|nang len|ha xuong|khong qua|kinh phi|tai chinh)\b",
            advisor.fold(text),
        ):
            budget = extract_verified_customer_budget_vnd(text) or budget
    need = replace(need, budget=budget, use=use)
    draft = care.DRAFTS.get(last, "")
    reason = ""
    offer = None
    if any(k in ("stop", "closed") for _, _, k in inputs):
        return dict(
            budget="—",
            use="Khách đã dừng",
            features="",
            offer=None,
            draft="",
            reason="Không tiếp tục liên hệ.",
        )
    if need.ambiguous or need.kind in ("trade", "compare", "seller", "closed", "support"):
        reason = "Xác nhận lại mẫu và yêu cầu trước khi báo giá."
    elif catalog.is_stale():
        reason = "Dữ liệu kho chưa cập nhật. Chưa thể báo giá."
    else:
        choices = advisor.matches(need, catalog.get_sellable_items(limit=10000))
        if choices and (budget or need.features or use != "general"):
            item = choices[0]
            if not budget or item.price_vnd <= budget:
                price = format_vnd(item.price_vnd)
                proposal = f"{item.model_name} · {item.specs_summary} · {price}. "
                proposal += (
                    "Bạn muốn mình gửi ảnh thực tế hay hẹn xem máy tại shop?"
                    if last in ("stock", "price")
                    else advisor.QUESTIONS[need.question]
                )
                checked = validate_autonomous_chat_reply(
                    reply_text=proposal,
                    referenced_skus=[item.sku],
                    catalog_adapter=catalog,
                    customer_context_text=need.text,
                )
                if checked.passed:
                    offer = dict(sku=item.sku, model=item.model_name, price=price, value=item.price_vnd)
                    if last in ("stock", "price", "advice"):
                        draft = checked.rendered_text or draft
        if not offer:
            reason = "Chưa xác minh được máy phù hợp với các yêu cầu hiện tại."
    if last == "advice" and not offer:
        draft = advisor.QUESTIONS["clarify" if need.features else need.question]
    return dict(
        budget=format_vnd(budget) if budget else "Chưa xác nhận",
        use=USES[use],
        features=", ".join(need.features[:8]),
        offer=offer,
        draft=draft,
        reason=reason,
    )


def ended(db: Session, p: DiscoveredPost, deal: DealPipelineItem | None, conv: Conversation | None) -> bool:
    return bool(
        not p.author_id
        or care.stopped(db, p.author_id)
        or db.query(HuntReply.id).filter_by(post_id=p.id, state="CLOSED").first()
        or (deal and deal.stage_key in pipeline.CLOSED_STAGE_KEYS)
        or (
            conv
            and deal
            and deal.conversation_id == conv.id
            and conv.lead_outcome in pipeline.CLOSED_STAGE_KEYS
        )
    )


def panel(db: Session, p: DiscoveredPost, catalog: CatalogAdapter) -> dict[str, Any] | None:
    if not p.assigned_account_id or not p.author_id or not p.external_comment_id or p.status != "COMMENTED":
        return None
    rows = replies(db, p)
    if not rows:
        return None
    try:
        deal = card(db, p)
    except ValueError as exc:
        return dict(error=str(exc))
    conv = candidate(db, p)
    linked = bool(deal and conv and deal.conversation_id == conv.id)
    messages = inbox_turns(db, p, conv, deal)
    done = ended(db, p, deal, conv)
    turns: list[dict[str, Any]] = [dict(at=r.created_at, who="Khách · Group", text=r.body) for r in rows]
    if deal:
        for act in (
            db.query(DealPipelineActivity)
            .filter_by(deal_id=deal.id, action="SALE_TURN")
            .order_by(DealPipelineActivity.created_at.desc())
            .limit(12)
        ):
            turns.append(
                dict(
                    at=act.created_at,
                    who="Sale · đã ghi nhận",
                    text=json.loads(act.detail_json or "{}").get("text", ""),
                )
            )
    for msg in messages:
        turns.append(
            dict(
                at=msg.created_at,
                who="Khách · Inbox" if msg.sender_origin == "CUSTOMER" else "Shop · Inbox",
                text=redact_pii(msg.content_text)[:500],
            )
        )
    turns.sort(key=lambda t: t["at"].replace(tzinfo=UTC))
    for t in turns:
        t["time"] = care.clock(t["at"])
    return dict(
        original=redact_pii(p.content_text),
        turns=turns,
        ended=done,
        consult=None if done else consult(p, rows, catalog, messages),
        latest=rows[-1].id,
        stage=STAGES.get(deal.stage_key, "") if deal else "",
        deal_id=deal.id if deal else "",
        stage_key=deal.stage_key if deal else "",
        stages=pipeline.PIPELINE_STAGES,
        linked=linked,
        candidate=conv.id
        if conv
        and not linked
        and not (deal and deal.conversation_id)
        and conv.lead_outcome not in pipeline.CLOSED_STAGE_KEYS
        else "",
        customer=conv.customer_name if conv else "",
        inbox="/inbox?" + urlencode({"focus": conv.id, "account_id": conv.account_id})
        if linked and conv
        else "",
    )


def apply(
    db: Session,
    post_id: str,
    action: str,
    *,
    latest: str,
    conversation_id: str = "",
    text: str = "",
    stage: str = "",
    expected_stage: str = "",
    sku: str = "",
    price: int = 0,
    catalog: CatalogAdapter,
) -> None:
    p = db.get(DiscoveredPost, post_id, with_for_update=True, populate_existing=True)
    if (
        not p
        or not p.assigned_account_id
        or not p.author_id
        or p.status != "COMMENTED"
        or not p.external_comment_id
    ):
        raise ValueError("Không có bài đã xác minh.")
    rows = replies(db, p)
    account = db.get(Account, p.assigned_account_id)
    if not account or account.channel_type != "PERSONAL" or not rows or rows[-1].id != latest:
        raise ValueError("Dữ liệu đã thay đổi. Mở lại bài để kiểm tra.")
    deal = card(db, p, True)
    conv = candidate(db, p, action in ("stage", "handoff"))
    if ended(db, p, deal, conv):
        raise ValueError("Khách đã dừng hoặc cơ hội đã đóng.")
    if action == "stage" and deal and deal.conversation_id and (not conv or deal.conversation_id != conv.id):
        raise ValueError("Cần xác minh lại liên kết Inbox trước khi đổi giai đoạn.")
    if action == "handoff":
        if (
            not conv
            or conv.id != conversation_id
            or conv.lead_outcome in pipeline.CLOSED_STAGE_KEYS
            or (deal and deal.conversation_id not in (None, conv.id))
        ):
            raise ValueError("Chưa xác minh đúng hội thoại của sale.")
        existing = (
            db.query(DealPipelineItem)
            .filter_by(conversation_id=conv.id)
            .with_for_update()
            .populate_existing()
            .limit(2)
            .all()
        )
        if existing and (
            len(existing) > 1
            or existing[0].account_id != p.assigned_account_id
            or existing[0].discovered_post_id not in (None, p.id)
            or (deal and existing[0].id != deal.id)
            or existing[0].stage_key in pipeline.CLOSED_STAGE_KEYS
        ):
            raise ValueError("Inbox đã gắn cơ hội khác. Kiểm tra phễu CRM trước khi chuyển.")
        if existing:
            deal = existing[0]
    if action in ("create", "handoff") and not deal:
        deal, _ = pipeline.create_deal_item(
            db,
            account_id=p.assigned_account_id,
            customer_name=p.author_name or "Khách Group",
            stage_key="CONSULTING",
            discovered_post_id=p.id,
            notes=brief(p, rows),
            idempotency_key=f"post:{p.id}",
            actor="hunting",
            commit=False,
        )
        if deal.discovered_post_id != p.id or deal.account_id != p.assigned_account_id:
            raise ValueError("Cơ hội đã thay đổi.")
    if not deal:
        raise ValueError("Tạo cơ hội trước khi cập nhật.")
    if action == "handoff" and conv:
        note_id = "hunt_" + hashlib.sha256(f"{p.id}:{conv.id}:{latest}".encode()).hexdigest()[:48]
        if not db.get(ConversationInternalNote, note_id):
            db.add(
                ConversationInternalNote(
                    id=note_id, conversation_id=conv.id, author="Săn khách", note_text=brief(p, rows)
                )
            )
            pipeline._record_activity(
                db,
                deal_id=deal.id,
                action="INBOX_LINKED",
                actor="hunting",
                detail={"conversation_id": conv.id, "handoff_note_id": note_id},
                now=utcnow(),
            )
        deal.discovered_post_id = p.id
        deal.conversation_id = conv.id
        db.flush()
        if conv.handoff_state != "HUMAN_ACTIVE":
            commit_takeover(db, conv.id, actor="hunting")
            return
    elif action == "turn":
        body = redact_pii(" ".join(text.split()))[:800]
        if not body:
            raise ValueError("Cần nhập nội dung đã trả lời.")
        key = "turn_" + hashlib.sha256(f"{deal.id}:{latest}:{body}".encode()).hexdigest()[:48]
        if not db.get(DealPipelineActivity, key):
            db.add(
                DealPipelineActivity(
                    id=key,
                    deal_id=deal.id,
                    actor="hunting",
                    action="SALE_TURN",
                    detail_json=json.dumps(dict(text=body, reply=latest), ensure_ascii=False),
                )
            )
            db.execute(
                update(HuntReply)
                .where(HuntReply.id == latest, HuntReply.state.in_(["OPEN", "LATER"]))
                .values(state="DONE", updated_at=utcnow())
            )
    elif action == "stage":
        if deal.stage_key != expected_stage or stage not in STAGES:
            raise ValueError("Giai đoạn đã thay đổi. Mở lại cơ hội.")
        if stage != deal.stage_key:
            if stage == "QUOTED_SPECCARD":
                offer = consult(p, rows, catalog, inbox_turns(db, p, conv, deal))["offer"]
                if not offer or offer["sku"] != sku or offer["value"] != price:
                    raise ValueError("Kho hoặc giá đã thay đổi. Kiểm tra lại trước khi ghi nhận.")
                deal.sku = sku
                deal.deal_value_vnd = price
                db.flush()
                pipeline._record_activity(
                    db,
                    deal_id=deal.id,
                    action="VALUE_UPDATED",
                    actor="hunting",
                    detail={"sku": sku, "deal_value_vnd": price},
                    now=utcnow(),
                )
            pipeline.move_deal_stage(db, deal_id=deal.id, to_stage=stage, actor="hunting")
            return
    elif action != "create":
        raise ValueError("Thao tác không hợp lệ.")
    db.commit()


def summary(db: Session, account: str) -> dict[str, int]:
    d = DealPipelineItem
    ongoing = ~d.stage_key.in_(pipeline.CLOSED_STAGE_KEYS)
    cutoff = utcnow() - timedelta(hours=24)
    counts = (
        db.query(
            func.count(case((ongoing, 1))),
            func.count(case((ongoing & d.conversation_id.is_not(None), 1))),
            func.count(case((ongoing & (d.stage_entered_at <= cutoff), 1))),
            func.count(case((d.stage_key == "WON", 1))),
        )
        .filter(d.account_id == account, d.discovered_post_id.is_not(None))
        .one()
    )
    return dict(zip(("active", "linked", "stuck", "won"), counts, strict=True))
