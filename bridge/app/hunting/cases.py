"""One open hunting opportunity per stable author, independent of contact reservation."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.hunting.advisor import Advice, LABELS, level, understand
from app.config import settings
from app.core.models import DealPipelineItem, DiscoveredPost, FacebookGroup, HuntCase, HuntContext, HuntReply, Task, TaskStatus, TaskType, utcnow


def claim(db: Session, pid: str, author: str | None, details: dict[str, Any]) -> str | None:
    """Return winning post ID. Commit together with DiscoveredPost, never mark an author as contacted."""
    now = utcnow()
    if author:
        # Do not release an expired claim while its outbound result is still unresolved.
        busy = (
            db.query(DiscoveredPost.fb_post_id)
            .join(Task, Task.discovered_post_id == DiscoveredPost.id)
            .filter(
                Task.type == TaskType.GROUP_COMMENT.value,
                Task.status.in_(["PENDING", "LEASED", "SENDING", "UNCERTAIN"]),
                DiscoveredPost.author_id == author,
            )
        )
        db.execute(
            update(HuntCase)
            .where(HuntCase.author_key == author, HuntCase.expires_at <= now, ~HuntCase.fb_post_id.in_(busy))
            .values(author_key=None),
            execution_options={"synchronize_session": False},
        )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(
        insert(HuntCase)
        .values(
            fb_post_id=pid,
            author_key=author,
            details_json=json.dumps(details, ensure_ascii=False),
            expires_at=now + timedelta(days=max(1, settings.author_cooldown_days)),
        )
        .on_conflict_do_nothing()
    )
    if not author:
        return pid
    return db.query(HuntCase.fb_post_id).filter_by(author_key=author).scalar()


def owner_block(db: Session, post: DiscoveredPost | None, pid: str, author: str, account_id: str) -> str:
    case = db.get(HuntCase, pid, populate_existing=True)
    if case and (not post or post.assigned_account_id != account_id or case.author_key not in (None, author)):
        return "HUNT_OWNER_CHANGED"
    active = db.query(HuntCase.fb_post_id).filter_by(author_key=author).scalar()
    if active and active != pid:
        return "HUNT_AUTHOR_ALREADY_ASSIGNED"
    return ""


def sources(db: Session, posts: list[DiscoveredPost]) -> dict[str, list[dict[str, str]]]:
    # ponytail: exact cross-posts only. Require manual review for rewritten requests.
    authors = {p.author_id for p in posts if p.author_id and p.author_id.isascii() and p.author_id.isdecimal()}
    result: dict[str, list[dict[str, str]]] = {p.id: [] for p in posts}
    if not authors:
        return result
    span = timedelta(hours=72)
    rows = (db.query(DiscoveredPost, FacebookGroup).join(FacebookGroup, FacebookGroup.id == DiscoveredPost.group_id)
            .filter(DiscoveredPost.author_id.in_(authors),
                    DiscoveredPost.created_at.between(min(p.created_at for p in posts) - span,
                                                      max(p.created_at for p in posts) + span))
            .order_by(DiscoveredPost.created_at.desc()))
    for other, group in rows:
        for p in posts:
            if (other.author_id != p.author_id or other.group_id == p.group_id
                    or abs(other.created_at.replace(tzinfo=None) - p.created_at.replace(tzinfo=None)) > span):
                continue
            body = " ".join(p.content_text.casefold().split())
            if body and body == " ".join(other.content_text.casefold().split()):
                url = ""
                if re.fullmatch(r"[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*", group.fb_group_id) and re.fullmatch("[0-9]+", other.fb_post_id or ""):
                    url = f"https://www.facebook.com/groups/{group.fb_group_id}/posts/{other.fb_post_id}/"
                result[p.id].append(dict(id=other.id, group=group.name or group.fb_group_id,
                                         group_id=group.id, status=other.status, url=url))
    return result


def ranked(db: Session, account_id: str) -> list[dict[str, Any]]:
    from app.autosale.pipeline import CLOSED_STAGE_KEYS

    busy = db.query(Task.id).filter(
        Task.type == "GROUP_COMMENT", Task.status.in_(["LEASED", "SENDING", "UNCERTAIN", "SUCCEEDED"]),
        or_(Task.discovered_post_id == DiscoveredPost.id,
            Task.idempotency_key == "comment:" + DiscoveredPost.fb_post_id),
    ).exists()
    items = (
        db.query(DiscoveredPost, HuntCase, HuntContext.notes_json)
        .join(HuntCase, HuntCase.fb_post_id == DiscoveredPost.fb_post_id)
        .outerjoin(HuntContext, (HuntContext.group_id == DiscoveredPost.group_id)
                   & (HuntContext.fb_post_id == DiscoveredPost.fb_post_id))
        .filter(
            DiscoveredPost.assigned_account_id == account_id,
            DiscoveredPost.status.in_(["NEW", "SHADOW_LOGGED"]),
            DiscoveredPost.external_comment_id.is_(None),
            HuntCase.author_key == DiscoveredPost.author_id,
            HuntCase.expires_at > utcnow(), ~busy,
            ~db.query(DealPipelineItem.id).filter(
                DealPipelineItem.discovered_post_id == DiscoveredPost.id,
                DealPipelineItem.stage_key.in_(CLOSED_STAGE_KEYS),
            ).exists(),
            ~DiscoveredPost.id.in_(db.query(HuntReply.post_id).filter_by(state="CLOSED")),
            ~DiscoveredPost.author_id.in_(db.query(HuntReply.author_key).filter_by(kind="stop")),
        )
        .order_by(DiscoveredPost.lead_score.desc(), DiscoveredPost.created_at.desc(), DiscoveredPost.id)
    )
    candidates = []
    for p, case, notes in items:
        evidence = json.loads(notes or "{}")
        need = understand(p.content_text, evidence)
        if (not need.direct or need.ambiguous or need.kind in {"seller", "support", "closed", "price", "trade", "compare"}
                or not p.intent or not (p.intent == "BUY_LAPTOP" or p.intent.startswith("REVIEW:"))):
            continue
        details = json.loads(case.details_json)
        if evidence.get("review"):
            details["review"] = True
        reasons = ["Cần mua gấp" if need.urgent else "Đang tìm mua"]
        if need.budget:
            reasons.append("có ngân sách")
        if details.get("skus"):
            reasons.append("đã gợi ý máy")
        candidates.append(((need.urgent, bool(need.budget), bool(details.get("skus"))), p, details, reasons))
    top = sorted(candidates, key=lambda row: row[0], reverse=True)[:5]
    related = sources(db, [row[1] for row in top])
    return [
        dict(id=p.id, name=p.author_name or "Khách Facebook", score=p.lead_score,
             reason=" · ".join(reasons), groups=1 + len({r["group_id"] for r in related[p.id]}), **details)
        for _, p, details, reasons in top
    ]


def can_transfer(db: Session, post: DiscoveredPost, *, approving: bool = False) -> bool:
    if post.intent == "SKIP:OWNER" or post.external_comment_id or post.status in ("COMMENTED", "UNCERTAIN"):
        return False
    # Lock every attempt, including legacy tasks keyed only by the Facebook post ID.
    target = Task.discovered_post_id == post.id
    if post.fb_post_id:
        target = or_(target, Task.idempotency_key == f"comment:{post.fb_post_id}")
    states = (
        db.query(Task.status)
        .filter(target, Task.type == TaskType.GROUP_COMMENT.value)
        .order_by(Task.id)
        .with_for_update()
        .all()
    )
    return not any(
        (approving and status == TaskStatus.PENDING.value) or status in {
            TaskStatus.LEASED.value,
            TaskStatus.SENDING.value,
            TaskStatus.UNCERTAIN.value,
            TaskStatus.SUCCEEDED.value,
        }
        for (status,) in states
    )


def record(
    db: Session,
    post: DiscoveredPost,
    need: Advice,
    factors: dict[str, int],
    skus: list[str],
    review: bool,
    mode: str,
    emit: Any,
) -> DiscoveredPost:
    pid = post.fb_post_id
    if not pid:
        raise ValueError("Missing post ID")
    details = dict(
        kind=LABELS[need.kind], level=level(sum(factors.values())), points=factors, skus=skus, review=review
    )
    winner = claim(db, pid, post.author_id if mode in ("AI_AUTO", "AI_DRAFT") else None, details)
    existing = db.query(DiscoveredPost).filter_by(fb_post_id=pid).first()
    if existing:
        db.commit()
        return existing
    if winner != pid:
        owner = db.query(DiscoveredPost).filter_by(fb_post_id=winner).first()
        post.assigned_account_id = owner.assigned_account_id if owner else None
        post.status = "SKIPPED"
        post.intent = "SKIP:OWNER"
        post.rendered_comment_text = None
        post.recommended_skus_json = "[]"
        post.opportunity_id = None
    db.add(post)
    db.flush()
    if post.status != "NEW":
        db.commit()
        emit(post)
    return post
