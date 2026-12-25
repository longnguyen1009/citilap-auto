"""P2.2: Original Post Comment Cards, Draft Replies & Dry-Run Per-Post Rules.

All tables inherit from `DeskSyncBase` so frozen baseline Alembic migrations (`0001`/`0002`)
and `Base.metadata` remain strictly untouched.

Hard safety invariants (`docs/68-citilap-auto-phase17-roadmap.md`):
- Per-post rules run strictly in `DRY_RUN_DRAFT` simulation mode.
- NO auto-like, NO auto-delete, NO bulk private DM, and NO outbound Tasks/Messages created.
- Strictly matched to exact `(account_id, post_ref)` and live `CON_HANG` SKU from `CatalogAdapter`.
- Strictly one action per event (`event_id` deduplication).
- Never leaks customer comments externally; masks phone numbers when `view_phone=False`.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.autosale.sales_tools import SalesToolError, _fmt_vnd, revalidate_catalog_item
from app.catalog.adapter import CatalogAdapter
from app.core.desk_collab import mask_phone_numbers
from app.core.desk_sync import DeskSyncBase, ensure_desk_sync_tables
from app.core.models import (
    AuditLog,
    Conversation,
    ConversationContext,
    DiscoveredPost,
    utcnow,
)

DRY_RUN_MODE = "DRY_RUN_DRAFT"
VALID_SIM_ACTIONS: frozenset[str] = frozenset(
    {"DRAFT_REPLY", "SKIPPED_NO_RULE", "SKIPPED_OUT_OF_STOCK", "SKIPPED_NO_KEYWORD"}
)
_SAFE_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")


class CommentPostRule(DeskSyncBase):
    """Per-post dry-run comment rule linked to a live CON_HANG SKU."""

    __tablename__ = "desk_comment_post_rules"
    __table_args__ = (
        Index("ix_desk_comment_rule_acc_post_en", "account_id", "post_ref", "enabled"),
        Index("ix_desk_comment_rule_sku", "sku"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    post_ref: Mapped[str] = mapped_column(String(128), index=True)
    post_title: Mapped[str] = mapped_column(String(240), default="")
    post_url: Mapped[str] = mapped_column(String(512), default="")
    sku: Mapped[str] = mapped_column(String(64), index=True)
    keywords_json: Mapped[str] = mapped_column(Text, default="[]")
    reply_template: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[str] = mapped_column(String(24), default=DRY_RUN_MODE)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(64), default="owner")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommentRuleSimulationEvent(DeskSyncBase):
    """Idempotent dry-run evaluation log (strictly one action per event_id)."""

    __tablename__ = "desk_comment_rule_events"
    __table_args__ = (
        Index("ix_desk_comment_ev_rule_created", "rule_id", "created_at"),
        Index("ix_desk_comment_ev_acc_post", "account_id", "post_ref"),
        Index("ix_desk_comment_ev_conv_created", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    rule_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    event_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    post_ref: Mapped[str] = mapped_column(String(128), index=True)
    comment_excerpt: Mapped[str] = mapped_column(Text, default="")
    matched_keyword: Mapped[str] = mapped_column(String(120), default="")
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quoted_price_vnd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposed_action: Mapped[str] = mapped_column(String(32), default="SKIPPED_NO_RULE")
    draft_reply_text: Mapped[str] = mapped_column(Text, default="")
    executed_externally: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _safe_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except (TypeError, ValueError):
        pass
    return []


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def serialize_comment_rule(row: CommentPostRule) -> dict[str, Any]:
    return {
        "id": row.id,
        "account_id": row.account_id,
        "post_ref": row.post_ref,
        "post_title": row.post_title or "",
        "post_url": row.post_url or "",
        "sku": row.sku,
        "keywords": _safe_json_list(row.keywords_json),
        "reply_template": row.reply_template or "",
        "mode": DRY_RUN_MODE,
        "enabled": bool(row.enabled),
        "created_by": row.created_by or "",
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
        "updated_at": format_utc_iso_timestamp(_as_utc(row.updated_at)),
    }


def serialize_comment_sim_event(
    row: CommentRuleSimulationEvent,
    *,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    excerpt = row.comment_excerpt or ""
    draft = row.draft_reply_text or ""
    if not can_view_phone:
        excerpt = mask_phone_numbers(excerpt)
        draft = mask_phone_numbers(draft)
    return {
        "id": row.id,
        "rule_id": row.rule_id,
        "event_id": row.event_id,
        "conversation_id": row.conversation_id,
        "account_id": row.account_id,
        "post_ref": row.post_ref,
        "comment_excerpt": excerpt,
        "matched_keyword": row.matched_keyword or "",
        "sku": row.sku,
        "quoted_price_vnd": int(row.quoted_price_vnd) if row.quoted_price_vnd is not None else None,
        "proposed_action": row.proposed_action,
        "draft_reply_text": draft,
        "executed_externally": bool(row.executed_externally),
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
    }


def upsert_comment_post_rule(
    db: Session,
    *,
    account_id: str,
    post_ref: str,
    sku: str,
    keywords: list[str],
    reply_template: str,
    catalog_adapter: CatalogAdapter,
    post_title: str = "",
    post_url: str = "",
    enabled: bool = True,
    actor: str = "owner",
) -> dict[str, Any]:
    """Create or update a per-post comment rule locked strictly to DRY_RUN_DRAFT mode."""
    ensure_desk_sync_tables(db)
    clean_acc = str(account_id or "").strip()[:64]
    clean_post = str(post_ref or "").strip()[:128]
    clean_tpl = str(reply_template or "").strip()[:2000]
    clean_keywords = list(dict.fromkeys(str(k or "").strip().lower() for k in (keywords or []) if str(k or "").strip()))

    if not clean_acc:
        raise SalesToolError(status_code=422, code="MISSING_ACCOUNT_ID", detail="Thiếu account_id cho quy tắc bình luận.")
    if not clean_post:
        raise SalesToolError(status_code=422, code="MISSING_POST_REF", detail="Thiếu mã bài viết gốc (post_ref).")
    if not clean_keywords:
        raise SalesToolError(status_code=422, code="MISSING_KEYWORDS", detail="Cần ít nhất 1 từ khóa kích hoạt quy tắc.")
    if not clean_tpl:
        raise SalesToolError(status_code=422, code="MISSING_REPLY_TEMPLATE", detail="Thiếu mẫu câu trả lời nháp.")

    # Enforce live CON_HANG SKU before saving rule
    item, _snap = revalidate_catalog_item(catalog_adapter, sku=sku)

    now_utc = utcnow()
    existing = (
        db.query(CommentPostRule)
        .filter(
            CommentPostRule.account_id == clean_acc,
            CommentPostRule.post_ref == clean_post,
        )
        .first()
    )
    if existing is None:
        row = CommentPostRule(
            id=f"crule_{uuid.uuid4().hex[:14]}",
            account_id=clean_acc,
            post_ref=clean_post,
            post_title=(post_title or "").strip()[:240],
            post_url=(post_url or "").strip()[:512],
            sku=item.sku,
            keywords_json=json.dumps(clean_keywords, ensure_ascii=False),
            reply_template=clean_tpl,
            mode=DRY_RUN_MODE,
            enabled=bool(enabled),
            created_by=(actor or "owner")[:64],
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(row)
    else:
        row = existing
        row.post_title = (post_title or row.post_title or "").strip()[:240]
        row.post_url = (post_url or row.post_url or "").strip()[:512]
        row.sku = item.sku
        row.keywords_json = json.dumps(clean_keywords, ensure_ascii=False)
        row.reply_template = clean_tpl
        row.mode = DRY_RUN_MODE
        row.enabled = bool(enabled)
        row.updated_at = now_utc

    db.add(
        AuditLog(
            actor=(actor or "owner")[:64],
            action="COMMENT_POST_RULE_SAVED",
            account_id=clean_acc,
            result="OK",
            details_json=json.dumps(
                {
                    "rule_id": row.id,
                    "post_ref": clean_post,
                    "sku": row.sku,
                    "mode": DRY_RUN_MODE,
                    "enabled": bool(row.enabled),
                },
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return serialize_comment_rule(row)


def list_comment_post_rules(
    db: Session,
    *,
    account_id: str | None = None,
    post_ref: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    ensure_desk_sync_tables(db)
    q = db.query(CommentPostRule)
    clean_acc = (account_id or "").strip()
    if clean_acc:
        q = q.filter(CommentPostRule.account_id == clean_acc)
    clean_post = (post_ref or "").strip()
    if clean_post:
        q = q.filter(CommentPostRule.post_ref == clean_post)
    rows = q.order_by(CommentPostRule.updated_at.desc()).limit(max(1, min(int(limit), 500))).all()
    return [serialize_comment_rule(r) for r in rows]


def _render_draft_reply(template: str, *, sku: str, model_name: str, specs_summary: str, price_vnd: int) -> str:
    price_display = _fmt_vnd(price_vnd)
    return (
        template.replace("{sku}", sku)
        .replace("{model_name}", model_name)
        .replace("{specs_summary}", specs_summary)
        .replace("{price_display}", price_display)
    )


def simulate_comment_rule_event(
    db: Session,
    *,
    event_id: str,
    account_id: str,
    post_ref: str,
    comment_text: str,
    catalog_adapter: CatalogAdapter,
    conversation_id: str | None = None,
    actor: str = "simulator",
    can_view_phone: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Dry-run evaluate one comment event against exact `(account_id, post_ref)` rule.

    Guarantees:
    - Strictly ONE action per `event_id` (replays return existing row with `replayed=True`).
    - `executed_externally` is ALWAYS False; never sends DMs, likes, deletes, or Tasks.
    """
    ensure_desk_sync_tables(db)
    clean_ev = str(event_id or "").strip()
    if not clean_ev or not _SAFE_EVENT_ID_RE.fullmatch(clean_ev):
        raise SalesToolError(
            status_code=422,
            code="INVALID_EVENT_ID",
            detail="Mã sự kiện bình luận (event_id) không hợp lệ (4-128 ký tự).",
        )
    existing = db.scalar(select(CommentRuleSimulationEvent).where(CommentRuleSimulationEvent.event_id == clean_ev))
    if existing is not None:
        return serialize_comment_sim_event(existing, can_view_phone=can_view_phone), True

    clean_acc = str(account_id or "").strip()[:64]
    clean_post = str(post_ref or "").strip()[:128]
    clean_comment = str(comment_text or "").strip()[:1000]
    lower_comment = clean_comment.lower()

    rule = (
        db.query(CommentPostRule)
        .filter(
            CommentPostRule.account_id == clean_acc,
            CommentPostRule.post_ref == clean_post,
            CommentPostRule.enabled.is_(True),
        )
        .first()
    )

    rule_id: str | None = None
    matched_kw = ""
    sku_val: str | None = None
    quoted_price: int | None = None
    proposed_action = "SKIPPED_NO_RULE"
    draft_text = ""

    if rule is not None:
        rule_id = rule.id
        sku_val = rule.sku
        keywords = _safe_json_list(rule.keywords_json)
        for kw in keywords:
            if kw.lower() in lower_comment:
                matched_kw = kw
                break
        if not matched_kw:
            proposed_action = "SKIPPED_NO_KEYWORD"
        else:
            try:
                item, _snap = revalidate_catalog_item(catalog_adapter, sku=rule.sku)
                quoted_price = int(item.price_vnd)
                draft_text = _render_draft_reply(
                    rule.reply_template,
                    sku=item.sku,
                    model_name=item.model_name,
                    specs_summary=item.specs_summary,
                    price_vnd=quoted_price,
                )
                proposed_action = "DRAFT_REPLY"
            except SalesToolError:
                proposed_action = "SKIPPED_OUT_OF_STOCK"

    now_utc = utcnow()
    ev_row = CommentRuleSimulationEvent(
        id=f"cev_{uuid.uuid4().hex[:14]}",
        rule_id=rule_id,
        event_id=clean_ev,
        conversation_id=(conversation_id or "").strip()[:64] or None,
        account_id=clean_acc,
        post_ref=clean_post,
        comment_excerpt=clean_comment[:500],
        matched_keyword=matched_kw[:120],
        sku=sku_val,
        quoted_price_vnd=quoted_price,
        proposed_action=proposed_action,
        draft_reply_text=draft_text,
        executed_externally=False,
        created_at=now_utc,
    )
    db.add(ev_row)
    try:
        db.flush()
        db.add(
            AuditLog(
                actor=(actor or "simulator")[:64],
                action="COMMENT_RULE_SIMULATED",
                account_id=clean_acc,
                result="OK",
                details_json=json.dumps(
                    {
                        "event_id": clean_ev,
                        "post_ref": clean_post,
                        "rule_id": rule_id,
                        "proposed_action": proposed_action,
                        "sku": sku_val,
                        "executed_externally": False,
                    },
                    ensure_ascii=False,
                ),
                created_at=now_utc,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        reloaded = db.scalar(select(CommentRuleSimulationEvent).where(CommentRuleSimulationEvent.event_id == clean_ev))
        if reloaded is not None:
            return serialize_comment_sim_event(reloaded, can_view_phone=can_view_phone), True
        raise

    return serialize_comment_sim_event(ev_row, can_view_phone=can_view_phone), False


def build_comment_origin_card(
    db: Session,
    conv: Conversation,
    *,
    can_view_phone: bool = True,
) -> dict[str, Any] | None:
    """Build original post context card for comment/post-sourced conversations."""
    ensure_desk_sync_tables(db)
    ctx = db.get(ConversationContext, conv.id)
    src_tag = str(conv.source_tag or "").strip()
    ext_tid = str(conv.external_thread_id or "").strip().lower()

    is_comment_source = (
        (ctx is not None and str(ctx.peer_kind or "").upper() == "COMMENT")
        or src_tag.startswith(("src:post:", "src:comment:", "src:group:"))
        or "comment" in ext_tid
    )
    if not is_comment_source:
        return None

    evidence = _safe_json_dict(ctx.evidence_json if ctx is not None else None)
    post_ref = str(evidence.get("post_ref") or evidence.get("post_id") or "").strip()
    post_url = str(evidence.get("post_url") or "").strip()
    post_excerpt = str(evidence.get("post_excerpt") or evidence.get("post_text") or "").strip()

    if not post_ref:
        for prefix in ("src:post:", "src:comment:", "src:group:"):
            if src_tag.startswith(prefix):
                post_ref = src_tag[len(prefix) :].strip()
                break

    if post_ref:
        dp = (
            db.query(DiscoveredPost)
            .filter((DiscoveredPost.fb_post_id == post_ref) | (DiscoveredPost.id == post_ref))
            .first()
        )
        if dp is not None:
            post_url = post_url or (dp.post_url or "")
            post_excerpt = post_excerpt or (dp.content_text or "")[:400]

    rules_q = db.query(CommentPostRule).filter(
        CommentPostRule.account_id == conv.account_id,
        CommentPostRule.enabled.is_(True),
    )
    if post_ref:
        rules_q = rules_q.filter(CommentPostRule.post_ref == post_ref)
    rules = [serialize_comment_rule(r) for r in rules_q.order_by(CommentPostRule.updated_at.desc()).limit(5).all()]

    sim_rows = (
        db.query(CommentRuleSimulationEvent)
        .filter(CommentRuleSimulationEvent.conversation_id == conv.id)
        .order_by(CommentRuleSimulationEvent.created_at.desc())
        .limit(5)
        .all()
    )
    recent_sims = [serialize_comment_sim_event(s, can_view_phone=can_view_phone) for s in sim_rows]

    if not can_view_phone:
        post_excerpt = mask_phone_numbers(post_excerpt)

    return {
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "source_tag": src_tag,
        "post_ref": post_ref,
        "post_url": post_url,
        "post_excerpt": post_excerpt,
        "mode": DRY_RUN_MODE,
        "matched_rules": rules,
        "recent_simulations": recent_sims,
    }
