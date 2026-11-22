"""Features #4 & #8: AI Market Demand, Missed-Inventory Radar & Group ROI Pruning."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.content.guardrail import extract_verified_customer_budget_vnd
from app.core.models import (
    AttributionCode,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    utcnow,
)

DEMAND_KEYWORDS = (
    "thinkpad",
    "dell",
    "latitude",
    "xps",
    "legion",
    "macbook",
    "hp",
    "asus",
    "acer",
    "gaming",
    "kế toán",
    "văn phòng",
    "đồ họa",
    "autocad",
    "lập trình",
    "sinh viên",
    "mỏng nhẹ",
    "phím số",
)


def _bucket_for_budget(budget_vnd: int | None) -> str:
    if not budget_vnd or budget_vnd <= 0:
        return "Chưa nêu rõ ngân sách"
    if budget_vnd < 8_000_000:
        return "Dưới 8 triệu"
    if budget_vnd < 11_000_000:
        return "8 – 11 triệu"
    if budget_vnd < 15_000_000:
        return "11 – 15 triệu"
    if budget_vnd < 20_000_000:
        return "15 – 20 triệu"
    return "Trên 20 triệu"


def compute_market_demand_report(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    days: int = 30,
) -> dict[str, Any]:
    """
    Aggregate market demand from scanned Group buyer posts, detect Missed Inventory
    (high-intent customer requests with no matching `CON_HANG` SKU), and rank Group ROI.
    """
    cutoff = utcnow() - timedelta(days=max(1, int(days)))
    all_posts = (
        db.query(DiscoveredPost)
        .filter(DiscoveredPost.created_at >= cutoff)
        .all()
    )
    buyer_posts = [p for p in all_posts if p.intent == "BUY_LAPTOP"]
    sellable = catalog_adapter.get_sellable_items(limit=200)

    bucket_counts: Counter[str] = Counter()
    keyword_counts: Counter[str] = Counter()
    missed_demand: list[dict[str, Any]] = []

    for p in buyer_posts:
        txt = (p.content_text or "").lower()
        budget = p.customer_budget_vnd or extract_verified_customer_budget_vnd(p.content_text or "")
        bucket_counts[_bucket_for_budget(budget)] += 1

        matched_kws = [kw for kw in DEMAND_KEYWORDS if kw in txt]
        for kw in matched_kws:
            keyword_counts[kw] += 1

        # Check whether any CON_HANG SKU matches this high-intent demand (±15% budget)
        if (p.lead_score or 0) >= 70 and budget and budget > 0:
            has_stock_match = any(
                abs(it.price_vnd - budget) / max(1, budget) <= 0.15
                for it in sellable
            )
            if not has_stock_match:
                missed_demand.append(
                    {
                        "post_id": p.id,
                        "budget_vnd": budget,
                        "bucket": _bucket_for_budget(budget),
                        "keywords": matched_kws[:4],
                        "snippet": (p.content_text or "")[:160],
                        "lead_score": p.lead_score or 0,
                    }
                )

    total_buyers = max(1, len(buyer_posts))
    price_segments = [
        {
            "bucket": b,
            "count": c,
            "pct": round((c / total_buyers) * 100, 1),
        }
        for b, c in bucket_counts.most_common()
    ]
    top_keywords = [{"keyword": k, "count": c} for k, c in keyword_counts.most_common(12)]

    # Group ROI leaderboard
    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    convs = db.query(Conversation).all()
    won_by_group: Counter[str] = Counter()
    for c in convs:
        if c.lead_outcome == "WON" and c.source_tag and c.source_tag.startswith("src:group:"):
            gid = c.source_tag[len("src:group:") :]
            won_by_group[gid] += 1

    group_roi: list[dict[str, Any]] = []
    for g in groups:
        g_posts = [p for p in all_posts if p.group_id == g.id]
        g_buyers = [p for p in g_posts if p.intent == "BUY_LAPTOP"]
        g_cmt = sum(1 for p in g_posts if p.status == DiscoveredPostStatus.COMMENTED.value)
        g_rep = sum(1 for p in g_posts if p.has_customer_reply)
        g_won = won_by_group.get(g.id, 0)
        buyer_ratio = round((len(g_buyers) / len(g_posts)) * 100, 1) if g_posts else 0.0
        if (g.negative_feedback_count or 0) >= 2:
            verdict = "RISK_HIGH"
        elif g_won > 0 or g_rep >= 2 or (len(g_buyers) >= 3 and buyer_ratio >= 30.0):
            verdict = "GOLDEN_GROUP"
        elif len(g_posts) >= 10 and len(g_buyers) == 0:
            verdict = "SUGGEST_PAUSE"
        else:
            verdict = "MONITORING"
        group_roi.append(
            {
                "group_id": g.id,
                "name": g.name,
                "assigned_account_id": g.assigned_account_id,
                "allow_comment": g.allow_comment,
                "scanned": len(g_posts),
                "buyers": len(g_buyers),
                "buyer_ratio_pct": buyer_ratio,
                "commented": g_cmt,
                "replied": g_rep,
                "won_orders": g_won,
                "negative_feedback": g.negative_feedback_count or 0,
                "verdict": verdict,
            }
        )
    group_roi.sort(key=lambda r: (r["won_orders"], r["replied"], r["buyers"]), reverse=True)

    codes = db.query(AttributionCode).order_by(AttributionCode.created_at.desc()).all()

    return {
        "days": days,
        "total_scanned": len(all_posts),
        "total_buyer_leads": len(buyer_posts),
        "sellable_stock_count": len(sellable),
        "price_segments": price_segments,
        "top_keywords": top_keywords,
        "missed_demand_count": len(missed_demand),
        "missed_demand": missed_demand[:20],
        "group_roi": group_roi,
        "attribution_codes": [
            {
                "code": ac.code,
                "group_id": ac.group_id,
                "account_id": ac.account_id,
                "perk_text": ac.perk_text,
                "mentions_count": ac.mentions_count,
                "won_orders_count": ac.won_orders_count,
                "is_active": ac.is_active,
            }
            for ac in codes
        ],
    }
