"""Features #4 & #8: AI Market Demand, Missed-Inventory Radar & Group ROI Pruning."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from app.autosale.reverse_matching import USE_CASE_HINTS
from app.catalog.adapter import CatalogAdapter, CatalogItem
from app.content.guardrail import extract_verified_customer_budget_vnd
from app.core.models import (
    AttributionCode,
    AttributionMention,
    AttributionWonOrder,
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


MANUFACTURER_TOKENS: tuple[str, ...] = (
    "lenovo",
    "dell",
    "hp",
    "apple",
    "asus",
    "acer",
    "msi",
)

MODEL_FAMILY_TOKENS: tuple[str, ...] = (
    "thinkpad",
    "thinkbook",
    "legion",
    "ideapad",
    "latitude",
    "xps",
    "inspiron",
    "precision",
    "elitebook",
    "probook",
    "victus",
    "macbook",
    "zenbook",
    "vivobook",
    "tuf",
    "rog",
    "nitro",
    "swift",
    "surface",
)


def _item_matches_demand(
    item: CatalogItem,
    *,
    budget_vnd: int,
    customer_text_lower: str,
) -> bool:
    """
    Check whether an in-stock SKU matches a buyer's budget (±15%) AND explicit
    model-family (or manufacturer when no family is specified) plus heavy use-case
    (gaming/graphics) requirements. Supports multi-choice requests (e.g. "ThinkPad hoặc Latitude")
    without letting a shared manufacturer ("Dell") mask a mismatched family ("XPS" vs "Latitude").
    """
    if abs(item.price_vnd - budget_vnd) / max(1, budget_vnd) > 0.15:
        return False
    sku_hay = f"{item.model_name} {item.specs_summary} {item.sku}".lower()

    requested_families = [fam for fam in MODEL_FAMILY_TOKENS if fam in customer_text_lower]
    if requested_families:
        if not any(fam in sku_hay for fam in requested_families):
            return False
    else:
        requested_makers = [mk for mk in MANUFACTURER_TOKENS if mk in customer_text_lower]
        if requested_makers and not any(mk in sku_hay for mk in requested_makers):
            return False

    for strict_uc in ("gaming", "graphics"):
        uc_kws = USE_CASE_HINTS[strict_uc]
        if any(k in customer_text_lower for k in uc_kws):
            if not any(k in sku_hay for k in uc_kws):
                return False
    return True


def compute_market_demand_report(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    days: int = 30,
) -> dict[str, Any]:
    """
    Aggregate market demand from scanned Group buyer posts, detect Missed Inventory
    (only when catalog snapshot is fresh — distinguishes STALE_OR_UNAVAILABLE from OUT_OF_STOCK),
    and compute source conversion counts within the requested `days` window (no fake monetary ROI).
    """
    clean_days = max(1, int(days))
    cutoff = utcnow() - timedelta(days=clean_days)
    all_posts = (
        db.query(DiscoveredPost)
        .filter(DiscoveredPost.created_at >= cutoff)
        .all()
    )
    buyer_posts = [p for p in all_posts if p.intent == "BUY_LAPTOP"]

    snap = catalog_adapter.prepare_snapshot()
    catalog_stale = snap is None or catalog_adapter.is_stale()
    sellable = [] if catalog_stale else catalog_adapter.get_sellable_items(limit=200)
    catalog_status = (
        "STALE_OR_UNAVAILABLE"
        if catalog_stale
        else ("OUT_OF_STOCK" if len(sellable) == 0 else "FRESH")
    )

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

        # Never infer missed inventory when catalog is stale/unavailable
        if not catalog_stale and (p.lead_score or 0) >= 70 and budget and budget > 0:
            has_stock_match = any(
                _item_matches_demand(it, budget_vnd=budget, customer_text_lower=txt)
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

    # Source conversion leaderboard strictly within the requested `days` time window (deduped by unique order)
    def _unique_order_key(conv: Conversation) -> str:
        clean_ord = (conv.order_code or "").strip().upper()
        return f"order:{clean_ord}" if clean_ord else f"conv:{conv.id}"

    groups = db.query(FacebookGroup).order_by(FacebookGroup.id).all()
    convs = db.query(Conversation).filter(Conversation.created_at >= cutoff).all()
    won_orders_by_group: dict[str, set[str]] = {}
    for c in convs:
        if c.lead_outcome == "WON" and c.source_tag and c.source_tag.startswith("src:group:"):
            gid = c.source_tag[len("src:group:") :].split(":", 1)[0].strip()
            if gid:
                won_orders_by_group.setdefault(gid, set()).add(_unique_order_key(c))

    group_roi: list[dict[str, Any]] = []
    for g in groups:
        g_posts = [p for p in all_posts if p.group_id == g.id]
        g_buyers = [p for p in g_posts if p.intent == "BUY_LAPTOP"]
        g_cmt = sum(1 for p in g_posts if p.status == DiscoveredPostStatus.COMMENTED.value)
        g_rep = sum(1 for p in g_posts if p.has_customer_reply)
        g_won = len(won_orders_by_group.get(g.id, set()))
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

    # Evidence-backed attribution summary (deduplicated by unique order_key, zero fallback to stale legacy counters)
    won_convs_in_window = [c for c in convs if c.lead_outcome == "WON"]
    won_conv_ids_in_window = {c.id for c in won_convs_in_window}
    unique_won_order_keys_in_window = {_unique_order_key(c) for c in won_convs_in_window}
    insp = inspect(db.connection())
    has_evidence = bool(
        insp.has_table(AttributionMention.__tablename__)
        and insp.has_table(AttributionWonOrder.__tablename__)
    )
    mention_counts_by_code: dict[str, int] = {}
    won_counts_by_code: dict[str, int] = {}
    attributed_won_conv_ids_in_window: set[str] = set()
    total_lifetime_mentions = 0
    total_lifetime_code_won_associations = 0
    total_lifetime_unique_won_orders = 0
    if has_evidence:
        for code_val, cnt in db.execute(
            select(AttributionMention.code, func.count(AttributionMention.id)).group_by(
                AttributionMention.code
            )
        ).all():
            mention_counts_by_code[str(code_val)] = int(cnt or 0)
            total_lifetime_mentions += int(cnt or 0)
        for code_val, cnt in db.execute(
            select(AttributionWonOrder.code, func.count(AttributionWonOrder.id)).group_by(
                AttributionWonOrder.code
            )
        ).all():
            won_counts_by_code[str(code_val)] = int(cnt or 0)
            total_lifetime_code_won_associations += int(cnt or 0)
        total_lifetime_unique_won_orders = int(
            db.execute(
                select(func.count(func.distinct(AttributionWonOrder.order_key)))
            ).scalar_one()
            or 0
        )
        if won_conv_ids_in_window:
            attributed_won_conv_ids_in_window = set(
                db.execute(
                    select(AttributionMention.conversation_id)
                    .where(AttributionMention.conversation_id.in_(won_conv_ids_in_window))
                    .distinct()
                )
                .scalars()
                .all()
            )

    attributed_order_keys_in_window = {
        _unique_order_key(c)
        for c in won_convs_in_window
        if c.id in attributed_won_conv_ids_in_window
    }
    attributed_won_orders_in_window = len(attributed_order_keys_in_window)
    unattributed_won_orders_in_window = len(
        unique_won_order_keys_in_window - attributed_order_keys_in_window
    )

    return {
        "days": clean_days,
        "window_days": clean_days,
        "catalog_status": catalog_status,
        "missed_demand_evaluated": not catalog_stale,
        "metric_basis": "source_conversion_counts_only",
        "has_monetary_roi": False,
        "total_scanned": len(all_posts),
        "total_buyer_leads": len(buyer_posts),
        "sellable_stock_count": len(sellable),
        "price_segments": price_segments,
        "top_keywords": top_keywords,
        "missed_demand_count": len(missed_demand),
        "missed_demand": missed_demand[:20],
        "group_roi": group_roi,
        "attribution_summary": {
            "window_days": clean_days,
            "code_counters_window": "lifetime",
            "won_conversations_in_window": len(won_conv_ids_in_window),
            "unique_won_orders_in_window": len(unique_won_order_keys_in_window),
            "attributed_won_in_window": attributed_won_orders_in_window,
            "unattributed_won_in_window": unattributed_won_orders_in_window,
            "lifetime_code_mentions": total_lifetime_mentions,
            "lifetime_code_won_associations": total_lifetime_code_won_associations,
            "lifetime_unique_attributed_won_orders": total_lifetime_unique_won_orders,
            "coverage_scope": "code_mention_evidence_only",
            "has_monetary_roi": False,
            "coverage_note": "Chỉ thống kê đơn duy nhất có bằng chứng khách nhắc mã ưu đãi; không đại diện 100% đơn thực tế và không phải ROI tiền.",
        },
        "attribution_codes": [
            {
                "code": ac.code,
                "group_id": ac.group_id,
                "account_id": ac.account_id,
                "perk_text": ac.perk_text,
                "mentions_count": mention_counts_by_code.get(ac.code, 0) if has_evidence else 0,
                "won_orders_count": won_counts_by_code.get(ac.code, 0) if has_evidence else 0,
                "counters_window": "lifetime",
                "is_active": ac.is_active,
            }
            for ac in codes
        ],
    }
