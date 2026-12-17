"""Feature #1: Reverse Demand Matching — Match newly available/in-stock SKUs to past customers who asked."""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.autosale.advisor_memory import after, note_id
from app.brain.sales_brain import contact_preference
from app.catalog.adapter import CatalogAdapter, CatalogItem
from app.content.guardrail import extract_verified_customer_budget_vnd
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    ConversationInternalNote,
    ConversationTagAssignment,
    DiscoveredPost,
    FollowUpSchedule,
    HandoffState,
    Message,
    utcnow,
)

BRAND_TOKENS = (
    "thinkpad",
    "thinkbook",
    "legion",
    "ideapad",
    "lenovo",
    "latitude",
    "xps",
    "inspiron",
    "precision",
    "dell",
    "elitebook",
    "probook",
    "victus",
    "hp",
    "macbook",
    "apple",
    "zenbook",
    "vivobook",
    "tuf",
    "rog",
    "asus",
    "nitro",
    "swift",
    "acer",
    "msi",
    "surface",
)

USE_CASE_HINTS: dict[str, tuple[str, ...]] = {
    "gaming": ("gaming", "game", "rtx", "gtx", "card rời", "legion", "nitro", "tuf", "victus"),
    "graphics": ("đồ họa", "cad", "autocad", "photoshop", "render", "dựng phim", "premiere", "rtx", "quadro"),
    "office": ("văn phòng", "kế toán", "phím số", "excel", "sinh viên", "học tập", "mỏng nhẹ", "pin trâu"),
    "code": ("code", "lập trình", "it", "dev", "docker", "16gb", "ram 16"),
}


@dataclass
class ReverseMatchItem:
    sku: str
    model_name: str
    price_vnd: int
    specs_summary: str
    source_type: str  # "DISCOVERED_POST" | "CONVERSATION"
    source_id: str
    account_id: str
    customer_name: str
    customer_text: str
    customer_budget_vnd: int | None
    match_score: int
    match_reasons: list[str]
    suggested_message: str
    post_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "model_name": self.model_name,
            "price_vnd": self.price_vnd,
            "specs_summary": self.specs_summary,
            "source_type": self.source_type,
            "source_id": self.source_id,
            "account_id": self.account_id,
            "customer_name": self.customer_name,
            "customer_text": self.customer_text,
            "customer_budget_vnd": self.customer_budget_vnd,
            "match_score": self.match_score,
            "match_reasons": self.match_reasons,
            "suggested_message": self.suggested_message,
            "post_url": self.post_url,
        }


def _extract_tokens(text: str) -> set[str]:
    lower = (text or "").lower()
    return set(re.findall(r"[a-z0-9à-ỹ]{2,}", lower))


def _format_price_vnd(price_vnd: int) -> str:
    return f"{int(price_vnd):,}đ".replace(",", ".")


def _score_item_against_demand(
    item: CatalogItem,
    *,
    customer_text: str,
    budget_vnd: int | None,
) -> tuple[int, list[str]]:
    score = 0
    reasons: list[str] = []
    text_lower = (customer_text or "").lower()
    sku_hay = f"{item.model_name} {item.specs_summary} {item.sku}".lower()

    # 1. Budget fit (up to 50 points)
    if budget_vnd and budget_vnd > 0:
        diff_ratio = abs(item.price_vnd - budget_vnd) / max(1, budget_vnd)
        if diff_ratio <= 0.10:
            score += 50
            reasons.append(f"Khớp sát ngân sách (~{_format_price_vnd(budget_vnd)})")
        elif diff_ratio <= 0.20:
            score += 35
            reasons.append(f"Gần tầm giá khách tìm (~{_format_price_vnd(budget_vnd)})")
        elif item.price_vnd < budget_vnd and diff_ratio <= 0.30:
            score += 22
            reasons.append("Tiết kiệm hơn ngân sách khách dự kiến")
        else:
            return 0, []
    else:
        score += 15

    # 2. Brand / model match (up to 35 points)
    matched_brands = [b for b in BRAND_TOKENS if b in text_lower and b in sku_hay]
    if matched_brands:
        score += 35
        reasons.append(f"Đúng dòng máy khách nhắc ({', '.join(matched_brands[:2])})")

    # 3. Use-case overlap (up to 15 points)
    for uc, kws in USE_CASE_HINTS.items():
        if any(k in text_lower for k in kws):
            if any(k in sku_hay for k in kws) or (uc == "office" and item.price_vnd <= 15_000_000):
                score += 15
                reasons.append(f"Phù hợp nhu cầu {uc}")
                break

    # 4. Specific model number token overlap (bonus up to 15)
    cust_model_nums = {t for t in _extract_tokens(text_lower) if any(ch.isdigit() for ch in t) and len(t) >= 3}
    sku_model_nums = {t for t in _extract_tokens(sku_hay) if any(ch.isdigit() for ch in t) and len(t) >= 3}
    overlap_nums = cust_model_nums & sku_model_nums
    if overlap_nums:
        score += 15
        reasons.append(f"Khớp mã/thông số ({', '.join(sorted(overlap_nums)[:2])})")

    return min(100, score), reasons


def outreach_candidates(db: Session):
    opted_out = db.query(ConversationTagAssignment.id).filter_by(tag_key="opt-out").filter(
        ConversationTagAssignment.conversation_id == Conversation.id
    ).exists()
    return db.query(Conversation).populate_existing().filter(
        ~opted_out,
        (Conversation.lead_outcome.is_(None)) | (~Conversation.lead_outcome.in_(["WON", "LOST"])),
        ~Conversation.external_thread_id.startswith("proactive_", autoescape=True),
        ~Conversation.external_thread_id.startswith("draft_post:", autoescape=True),
    )


def unscheduled_conversations(db: Session, limit: int) -> list[Conversation]:
    scheduled = db.query(FollowUpSchedule.id).filter(FollowUpSchedule.conversation_id == Conversation.id).exists()
    return (outreach_candidates(db).filter(~scheduled)
            .order_by(Conversation.created_at.desc(), Conversation.id.desc()).limit(limit).all())


def outreach_history(db: Session, convs: list[Conversation]) -> dict[str, deque[str]]:
    """Read consent since reset and retain at most five recent buyer turns per thread."""
    if not convs:
        return {}
    ids = {c.id: note_id(c.id) for c in convs}
    markers = {
        note.conversation_id: note
        for note in db.query(ConversationInternalNote).populate_existing().filter(
            ConversationInternalNote.id.in_(ids.values()), ConversationInternalNote.author == "CitiLap Brain"
        )
        if ids.get(note.conversation_id) == note.id
    }
    stopped = {cid for cid, note in markers.items() if json.loads(note.note_text).get("opt_out")}
    recent: dict[str, deque[str]] = {cid: deque(maxlen=5) for cid in ids}
    turns = db.query(Message.conversation_id, Message.created_at, Message.content_text).join(
        Conversation, Conversation.id == Message.conversation_id
    ).filter(
        Message.conversation_id.in_(ids.keys()), Message.account_id == Conversation.account_id,
        Message.sender_origin == "CUSTOMER",
    ).order_by(Message.conversation_id, Message.created_at, Message.id).yield_per(128)
    for cid, ts, body in turns:
        if cid in markers and not after(ts, markers[cid].created_at):
            continue
        preference = contact_preference(body or "")
        if preference is True:
            stopped.add(cid)
        elif preference is False:
            stopped.discard(cid)
        recent[cid].appendleft(body or "")
    return {cid: texts for cid, texts in recent.items() if cid not in stopped}


def find_reverse_demand_matches(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    sku_filter: str | None = None,
    lookback_days: int = 30,
    min_score: int = 55,
    limit: int = 30,
) -> list[ReverseMatchItem]:
    """
    Scan in-stock (`CON_HANG`) catalog items against past buyer posts and eligible open conversations
    to surface warm re-engagement opportunities whenever inventory arrives or prices drop.
    Excludes WON/LOST/HUMAN_ACTIVE conversations, synthetic draft threads, and inactive/stopped accounts.
    """
    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        return []
    sellable = catalog_adapter.get_sellable_items(limit=200)
    if sku_filter and sku_filter.strip():
        target = sku_filter.strip().lower()
        sellable = [it for it in sellable if it.sku.lower() == target or target in it.model_name.lower()]
    if not sellable:
        return []

    active_account_ids = {
        r[0]
        for r in db.query(Account.id)
        .filter(
            Account.status == AccountStatus.ACTIVE.value,
            Account.stop_flag.is_(False),
        )
        .all()
    }
    if not active_account_ids:
        return []
    active_personal_account_ids = {
        r[0]
        for r in db.query(Account.id)
        .filter(
            Account.channel_type == "PERSONAL",
            Account.status == AccountStatus.ACTIVE.value,
            Account.stop_flag.is_(False),
        )
        .all()
    }
    default_active_acc = (
        "acc_sale_1"
        if "acc_sale_1" in active_personal_account_ids
        else (sorted(active_personal_account_ids)[0] if active_personal_account_ids else None)
    )

    cutoff = utcnow() - timedelta(days=max(1, int(lookback_days)))
    matches: list[ReverseMatchItem] = []

    # 1. Past DiscoveredPost buyer leads (only eligible active accounts)
    posts = (
        db.query(DiscoveredPost)
        .filter(
            DiscoveredPost.created_at >= cutoff,
            DiscoveredPost.intent == "BUY_LAPTOP",
        )
        .order_by(DiscoveredPost.created_at.desc())
        .limit(200)
        .all()
    )
    for p in posts:
        eff_acc = p.assigned_account_id or default_active_acc
        if not eff_acc or eff_acc not in active_personal_account_ids:
            continue
        budget = p.customer_budget_vnd or extract_verified_customer_budget_vnd(p.content_text or "")
        best_item: CatalogItem | None = None
        best_score = 0
        best_reasons: list[str] = []
        for it in sellable:
            sc, rs = _score_item_against_demand(it, customer_text=p.content_text or "", budget_vnd=budget)
            if sc > best_score:
                best_score = sc
                best_item = it
                best_reasons = rs
        if best_item is not None and best_score >= min_score:
            cust_name = p.author_name or "Anh/chị"
            batt_part = f" (pin: {best_item.battery_test})" if best_item.battery_test else ""
            msg = (
                f"Chào {cust_name}, bên CitiLap hiện đang sẵn hàng "
                f"{best_item.model_name} ({best_item.specs_summary}), giá hiện tại {_format_price_vnd(best_item.price_vnd)}"
                f"{batt_part}. Anh/chị cần em gửi thêm ảnh thật và thông tin chi tiết không ạ?"
            )
            matches.append(
                ReverseMatchItem(
                    sku=best_item.sku,
                    model_name=best_item.model_name,
                    price_vnd=best_item.price_vnd,
                    specs_summary=best_item.specs_summary,
                    source_type="DISCOVERED_POST",
                    source_id=p.id,
                    account_id=eff_acc,
                    customer_name=cust_name,
                    customer_text=(p.content_text or "")[:240],
                    customer_budget_vnd=budget,
                    match_score=best_score,
                    match_reasons=best_reasons,
                    suggested_message=msg,
                    post_url=p.post_url,
                )
            )

    # 2. Past open, non-WON/non-LOST, non-HUMAN_ACTIVE Conversations on active accounts
    convs = (
        outreach_candidates(db)
        .filter(
            Conversation.created_at >= cutoff,
            Conversation.handoff_state != HandoffState.HUMAN_ACTIVE.value,
            Conversation.account_id.in_(active_account_ids),
        )
        .order_by(Conversation.created_at.desc(), Conversation.id.desc())
        .limit(100)
        .all()
    )
    recent = outreach_history(db, convs)
    for c in convs:
        if c.id not in recent:
            continue
        combined_text = " ".join(recent[c.id]).strip()
        if not combined_text:
            continue
        budget = next((amount for text in recent[c.id]
                       if (amount := extract_verified_customer_budget_vnd(text)) is not None), None)
        best_item = None
        best_score = 0
        best_reasons = []
        for it in sellable:
            sc, rs = _score_item_against_demand(it, customer_text=combined_text, budget_vnd=budget)
            if sc > best_score:
                best_score = sc
                best_item = it
                best_reasons = rs
        if best_item is not None and best_score >= min_score:
            cust_name = c.customer_name or "Anh/chị"
            batt_part = f" (pin: {best_item.battery_test})" if best_item.battery_test else ""
            msg = (
                f"Chào {cust_name}, CitiLap hiện đang sẵn hàng {best_item.model_name} "
                f"({best_item.specs_summary}) giá {_format_price_vnd(best_item.price_vnd)}{batt_part}. "
                f"Anh/chị còn tìm máy không em gửi thêm thông tin chi tiết nhé!"
            )
            matches.append(
                ReverseMatchItem(
                    sku=best_item.sku,
                    model_name=best_item.model_name,
                    price_vnd=best_item.price_vnd,
                    specs_summary=best_item.specs_summary,
                    source_type="CONVERSATION",
                    source_id=c.id,
                    account_id=c.account_id,
                    customer_name=cust_name,
                    customer_text=combined_text[:240],
                    customer_budget_vnd=budget,
                    match_score=best_score,
                    match_reasons=best_reasons,
                    suggested_message=msg,
                )
            )

    matches.sort(key=lambda m: m.match_score, reverse=True)
    return matches[:limit]
