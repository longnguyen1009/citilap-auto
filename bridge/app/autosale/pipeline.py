"""
Package 3 (ChatbotX-inspired): CRM Kanban Pipeline (`docs/pipelines.md`).

Manages CitiLap laptop sales deals across ordered Kanban stages:
  NEW_LEAD -> CONSULTING -> QUOTED_SPECCARD -> DEPOSIT_BOOKED -> WON / LOST

Key invariants:
- Idempotent deal creation via `idempotency_key` (replay returns existing deal).
- Truth Guardrail: when `sku` is provided and `deal_value_vnd` is 0, price is grounded
  strictly from `CatalogAdapter` (never fabricated).
- Mutation-engine pattern: every create/move/update writes an append-only
  `DealPipelineActivity` row inside the same DB transaction.
- Stuck-deal detection: identifies open deals sitting in a stage longer than `stuck_hours`.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.core.models import (
    Conversation,
    DealPipelineActivity,
    DealPipelineItem,
    DiscoveredPost,
    utcnow,
)

PIPELINE_STAGES: tuple[dict[str, str], ...] = (
    {"key": "NEW_LEAD", "label": "Mới săn", "badge": "info"},
    {"key": "CONSULTING", "label": "Đang tư vấn", "badge": "info"},
    {"key": "QUOTED_SPECCARD", "label": "Đã báo giá / Spec-Card", "badge": "warn"},
    {"key": "DEPOSIT_BOOKED", "label": "Hẹn qua shop / Cọc", "badge": "warn"},
    {"key": "WON", "label": "Đã chốt (WON)", "badge": "ok"},
    {"key": "LOST", "label": "Trượt (LOST)", "badge": "neutral"},
)

VALID_STAGE_KEYS: frozenset[str] = frozenset(s["key"] for s in PIPELINE_STAGES)
CLOSED_STAGE_KEYS: frozenset[str] = frozenset({"WON", "LOST"})


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_stage_key(stage_key: str) -> str:
    clean = (stage_key or "").strip().upper()
    if clean not in VALID_STAGE_KEYS:
        raise ValueError(f"INVALID_PIPELINE_STAGE:{stage_key!r}")
    return clean


def _record_activity(
    db: Session,
    *,
    deal_id: str,
    actor: str,
    action: str,
    from_stage: str | None = None,
    to_stage: str | None = None,
    detail: dict[str, Any] | None = None,
    now: datetime,
) -> DealPipelineActivity:
    act = DealPipelineActivity(
        id=f"dact_{uuid.uuid4().hex[:12]}",
        deal_id=deal_id,
        actor=(actor or "owner_ui").strip()[:64],
        action=action,
        from_stage=from_stage,
        to_stage=to_stage,
        detail_json=json.dumps(detail, ensure_ascii=False) if detail else None,
        created_at=now,
    )
    db.add(act)
    return act


def serialize_deal(
    item: DealPipelineItem,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = _ensure_utc(now_utc)
    entered = _ensure_utc(item.stage_entered_at)
    hours_in_stage = round(max(0.0, (now - entered).total_seconds() / 3600.0), 1)
    is_closed = item.stage_key in CLOSED_STAGE_KEYS
    return {
        "id": item.id,
        "conversation_id": item.conversation_id,
        "discovered_post_id": item.discovered_post_id,
        "account_id": item.account_id,
        "customer_name": item.customer_name,
        "stage_key": item.stage_key,
        "sku": item.sku,
        "deal_value_vnd": int(item.deal_value_vnd or 0),
        "notes": item.notes or "",
        "idempotency_key": item.idempotency_key,
        "stage_entered_at": entered.isoformat(),
        "hours_in_stage": hours_in_stage,
        "is_stuck": (not is_closed) and hours_in_stage >= 24.0,
        "closed_at": item.closed_at.isoformat() if item.closed_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def create_deal_item(
    db: Session,
    *,
    customer_name: str,
    account_id: str,
    stage_key: str = "NEW_LEAD",
    sku: str | None = None,
    deal_value_vnd: int | None = None,
    conversation_id: str | None = None,
    discovered_post_id: str | None = None,
    notes: str | None = None,
    idempotency_key: str | None = None,
    actor: str = "owner_ui",
    catalog_adapter: CatalogAdapter | None = None,
    commit: bool = True,
) -> tuple[DealPipelineItem, bool]:
    """
    Create a CRM pipeline deal card idempotently.
    Returns `(item, created_bool)`. If `idempotency_key` already exists, returns `(existing, False)`.
    """
    clean_name = (customer_name or "").strip()[:256]
    if not clean_name:
        raise ValueError("customer_name must not be blank")
    clean_account = (account_id or "").strip()[:64]
    if not clean_account:
        raise ValueError("account_id must not be blank")
    clean_stage = normalize_stage_key(stage_key)
    clean_idem = (idempotency_key or "").strip()[:128] or None

    if clean_idem:
        existing = (
            db.query(DealPipelineItem)
            .filter(DealPipelineItem.idempotency_key == clean_idem)
            .first()
        )
        if existing is not None:
            return existing, False

    clean_sku = (sku or "").strip()[:64] or None
    resolved_value = max(0, int(deal_value_vnd or 0))
    if resolved_value == 0 and clean_sku and catalog_adapter is not None:
        snap = catalog_adapter.get_snapshot()
        cat_item = snap.items_by_sku.get(clean_sku) if snap is not None else None
        if cat_item is not None:
            resolved_value = max(0, int(cat_item.price_vnd or 0))

    now = utcnow()
    item = DealPipelineItem(
        id=f"deal_{uuid.uuid4().hex[:10]}",
        conversation_id=(conversation_id or "").strip() or None,
        discovered_post_id=(discovered_post_id or "").strip() or None,
        account_id=clean_account,
        customer_name=clean_name,
        stage_key=clean_stage,
        sku=clean_sku,
        deal_value_vnd=resolved_value,
        notes=(notes or "").strip()[:2000] or None,
        idempotency_key=clean_idem,
        stage_entered_at=now,
        closed_at=now if clean_stage in CLOSED_STAGE_KEYS else None,
        created_at=now,
        updated_at=now,
    )
    db.add(item)
    db.flush()
    _record_activity(
        db,
        deal_id=item.id,
        actor=actor,
        action="CREATED",
        to_stage=clean_stage,
        detail={"sku": clean_sku, "deal_value_vnd": resolved_value},
        now=now,
    )
    if commit:
        db.commit()
    return item, True


def move_deal_stage(
    db: Session,
    *,
    deal_id: str,
    to_stage: str,
    actor: str = "owner_ui",
    note: str | None = None,
) -> DealPipelineItem:
    """Move a deal card to a new stage atomically and record `DealPipelineActivity`."""
    item = db.get(DealPipelineItem, deal_id, with_for_update=True)
    if item is None:
        raise ValueError(f"Deal {deal_id} not found")
    target = normalize_stage_key(to_stage)
    now = utcnow()
    prev = item.stage_key

    if prev != target:
        item.stage_key = target
        item.stage_entered_at = now
        item.closed_at = now if target in CLOSED_STAGE_KEYS else None
        if note and note.strip():
            existing_notes = (item.notes or "").strip()
            item.notes = f"{existing_notes}\n{note.strip()}".strip()[:2000] if existing_notes else note.strip()[:2000]
        item.updated_at = now

        if item.discovered_post_id and target in CLOSED_STAGE_KEYS:
            from app.hunting.journey import close_work

            close_work(db, item.discovered_post_id)

        # Sync linked Conversation.lead_outcome when moving to WON / LOST
        if item.conversation_id and target in CLOSED_STAGE_KEYS:
            conv = db.get(Conversation, item.conversation_id, with_for_update=True)
            if conv is not None:
                from app.autosale.followups import cancel_followups_for_conversation

                conv.lead_outcome = target
                cancel_followups_for_conversation(db, conversation_id=conv.id, reason=target, commit=False)

        _record_activity(
            db,
            deal_id=item.id,
            actor=actor,
            action="STAGE_MOVED",
            from_stage=prev,
            to_stage=target,
            detail={"note": note.strip()} if note and note.strip() else None,
            now=now,
        )
        db.commit()
        if item.conversation_id and target == "WON":
            from app.autosale.retention_and_qa import schedule_post_purchase_care_for_won_order

            schedule_post_purchase_care_for_won_order(
                db,
                conversation_id=item.conversation_id,
                sku=item.sku,
            )
    return item


def update_deal_item(
    db: Session,
    *,
    deal_id: str,
    sku: str | None = None,
    deal_value_vnd: int | None = None,
    notes: str | None = None,
    actor: str = "owner_ui",
    catalog_adapter: CatalogAdapter | None = None,
) -> DealPipelineItem:
    item = db.get(DealPipelineItem, deal_id)
    if item is None:
        raise ValueError(f"Deal {deal_id} not found")
    now = utcnow()
    changes: dict[str, Any] = {}

    if sku is not None:
        clean_sku = sku.strip()[:64] or None
        if clean_sku != item.sku:
            changes["sku"] = {"from": item.sku, "to": clean_sku}
            item.sku = clean_sku
            if deal_value_vnd is None and clean_sku and catalog_adapter is not None:
                snap = catalog_adapter.get_snapshot()
                cat_item = snap.items_by_sku.get(clean_sku) if snap is not None else None
                if cat_item is not None:
                    deal_value_vnd = int(cat_item.price_vnd or 0)

    if deal_value_vnd is not None:
        new_val = max(0, int(deal_value_vnd))
        if new_val != int(item.deal_value_vnd or 0):
            changes["deal_value_vnd"] = {"from": int(item.deal_value_vnd or 0), "to": new_val}
            item.deal_value_vnd = new_val

    if notes is not None:
        clean_notes = notes.strip()[:2000] or None
        if clean_notes != item.notes:
            changes["notes_updated"] = True
            item.notes = clean_notes

    if changes:
        item.updated_at = now
        _record_activity(
            db,
            deal_id=item.id,
            actor=actor,
            action="VALUE_UPDATED" if "deal_value_vnd" in changes else "NOTE_UPDATED",
            detail=changes,
            now=now,
        )
        db.commit()
    return item


def list_pipeline_board(
    db: Session,
    *,
    account_id: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return full Kanban board grouped by ordered stages + value/stuck KPIs."""
    now = _ensure_utc(now_utc)
    if not inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
        return {
            "ok": True,
            "stages": [{**s, "items": [], "count": 0, "total_value_vnd": 0} for s in PIPELINE_STAGES],
            "total_deals": 0,
            "open_value_vnd": 0,
            "won_value_vnd": 0,
            "stuck_count": 0,
        }

    q = db.query(DealPipelineItem)
    if account_id and account_id.strip():
        q = q.filter(DealPipelineItem.account_id == account_id.strip())
    rows = q.order_by(DealPipelineItem.updated_at.desc()).limit(300).all()

    grouped: dict[str, list[dict[str, Any]]] = {s["key"]: [] for s in PIPELINE_STAGES}
    open_value = 0
    won_value = 0
    stuck_count = 0

    for row in rows:
        ser = serialize_deal(row, now_utc=now)
        stage_bucket = grouped.get(row.stage_key)
        if stage_bucket is None:
            stage_bucket = grouped["NEW_LEAD"]
        stage_bucket.append(ser)
        if row.stage_key == "WON":
            won_value += ser["deal_value_vnd"]
        elif row.stage_key not in CLOSED_STAGE_KEYS:
            open_value += ser["deal_value_vnd"]
            if ser["is_stuck"]:
                stuck_count += 1

    stages_out = []
    for s in PIPELINE_STAGES:
        items = grouped[s["key"]]
        stages_out.append(
            {
                **s,
                "items": items,
                "count": len(items),
                "total_value_vnd": sum(it["deal_value_vnd"] for it in items),
            }
        )

    return {
        "ok": True,
        "stages": stages_out,
        "total_deals": len(rows),
        "open_value_vnd": open_value,
        "won_value_vnd": won_value,
        "stuck_count": stuck_count,
    }


def find_stuck_deals(
    db: Session,
    *,
    stuck_hours: float = 24.0,
    stage_key: str | None = None,
    now_utc: datetime | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Find open deals that have sat in their current stage for >= `stuck_hours`."""
    if not inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
        return []
    now = _ensure_utc(now_utc)
    cutoff = now - timedelta(hours=max(1.0, float(stuck_hours)))
    q = db.query(DealPipelineItem).filter(
        ~DealPipelineItem.stage_key.in_(list(CLOSED_STAGE_KEYS)),
        DealPipelineItem.stage_entered_at <= cutoff,
    )
    if stage_key and stage_key.strip():
        q = q.filter(DealPipelineItem.stage_key == normalize_stage_key(stage_key))
    rows = q.order_by(DealPipelineItem.stage_entered_at.asc()).limit(max(1, min(100, int(limit)))).all()
    return [serialize_deal(r, now_utc=now) for r in rows]


def bootstrap_pipeline_from_existing_leads(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Idempotently sync recent open Conversations & BUY_LAPTOP DiscoveredPosts into the Kanban board."""
    created_count = 0
    convs = db.query(Conversation).order_by(Conversation.created_at.desc()).limit(limit).all()
    linked_convs = {v for (v,) in db.query(DealPipelineItem.conversation_id).filter(
        DealPipelineItem.conversation_id.in_([c.id for c in convs])
    )}
    for c in convs:
        if c.id in linked_convs:
            continue
        stage = "WON" if c.lead_outcome == "WON" else ("LOST" if c.lead_outcome == "LOST" else "CONSULTING")
        _item, created = create_deal_item(
            db,
            customer_name=c.customer_name or c.external_thread_id,
            account_id=c.account_id,
            stage_key=stage,
            conversation_id=c.id,
            idempotency_key=f"conv:{c.id}",
            actor="system_sync",
            catalog_adapter=catalog_adapter,
        )
        if created:
            created_count += 1

    posts = (
        db.query(DiscoveredPost)
        .filter(DiscoveredPost.intent == "BUY_LAPTOP")
        .order_by(DiscoveredPost.created_at.desc())
        .limit(limit)
        .all()
    )
    linked_posts = {v for (v,) in db.query(DealPipelineItem.discovered_post_id).filter(
        DealPipelineItem.discovered_post_id.in_([p.id for p in posts])
    )}
    for p in posts:
        if p.id in linked_posts:
            continue
        _item, created = create_deal_item(
            db,
            customer_name=p.author_name or f"Khách Group {p.group_id}",
            account_id=p.assigned_account_id or "acc_sale_1",
            stage_key="NEW_LEAD",
            discovered_post_id=p.id,
            notes=(p.content_text or "")[:240],
            idempotency_key=f"post:{p.id}",
            actor="system_sync",
            catalog_adapter=catalog_adapter,
        )
        if created:
            created_count += 1

    return {"ok": True, "created_count": created_count}
