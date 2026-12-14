"""Read-only follow-up visits, deduplicated replies and internal sales reminders."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.ai.client import redact_pii
from app.core.engine import normalize_stable_author_id
from app.core.models import (
    Account,
    DiscoveredPost,
    FacebookGroup,
    HuntReply,
    Task,
    TaskSchedule,
    utcnow,
)
from app.hunting.advisor import fold
from app.hunting.context import CLOSED

VISITS = (15, 120, 1440)
LABELS = {
    "visit": "Hẹn xem máy",
    "photo": "Xin ảnh",
    "inbox": "Muốn trao đổi riêng",
    "price": "Hỏi giá",
    "stock": "Hỏi còn hàng",
    "advice": "Cần tư vấn",
    "closed": "Đã dừng",
    "stop": "Không liên hệ",
}
DRAFTS = {
    "visit": "Bạn tiện qua xem máy vào khung giờ nào để mình kiểm tra trước nhé?",
    "photo": "Bạn muốn xem kỹ phần màn hình, bàn phím hay ngoại hình máy để mình kiểm tra và gửi đúng góc nhé?",
    "inbox": "Bạn nhắn CitiLap mã máy đang xem để mình tư vấn riêng nhé. Bạn không cần để số điện thoại ở đây.",
    "price": "Bạn đang xem phiên bản nào để mình đối chiếu giá đúng cấu hình nhé?",
    "stock": "Bạn cần máy ở khu vực nào để mình kiểm tra đúng mẫu và tình trạng kho nhé?",
    "advice": "Bạn ưu tiên điểm nào nhất để mình kiểm tra kỹ hơn cho bạn?",
}
STATES = {"OPEN": "Cần xử lý", "LATER": "Đã hẹn", "DONE": "Đã xử lý", "CLOSED": "Đã dừng"}


def classify(text: str) -> str:
    low = fold(text)
    if re.search(
        r"\b(?:dung|khong duoc|ngung|stop|thoi dung) (?:lien he|ib|inbox|nhan tin|goi|lam phien)|\bkhong (?:muon|nhan) (?:tin nhan|quang cao|tu van)",
        low,
    ):
        return "stop"
    if CLOSED.search(text) or re.search(
        r"\b(?:da mua|da chot|het nhu cau|khong can nua|mua duoc roi)\b", low
    ):
        return "closed"
    if re.search(r"\bảnh\b", text, re.I):
        return "photo"
    for kind, pattern in (
        ("visit", "qua xem|qua shop|dia chi|den xem|xem truc tiep|qua lay"),
        ("photo", "xin anh|gui anh|anh that|xem anh|hinh that|video|clip"),
        ("inbox", "ib|inbox|nhan rieng|zalo"),
        ("stock", "con hang|con may|san khong|con khong"),
        ("price", "gia|bao nhieu|bao nhieu tien|bn|deal"),
    ):
        if re.search(r"\b(?:" + pattern + r")\b", low):
            return kind
    return "advice"


def stopped(db: Session, author: str) -> bool:
    return db.query(HuntReply.id).filter_by(author_key=author, kind="stop").first() is not None


def link(db: Session, p: DiscoveredPost) -> str:
    g = db.get(FacebookGroup, p.group_id)
    if (
        not g
        or not re.fullmatch(r"[a-zA-Z0-9._-]+", g.fb_group_id)
        or not (p.fb_post_id or "").isdigit()
        or not (p.external_comment_id or "").isdigit()
    ):
        return ""
    return f"https://www.facebook.com/groups/{g.fb_group_id}/posts/{p.fb_post_id}/?comment_id={p.external_comment_id}"


def schedule(db: Session, p: DiscoveredPost, account: str, now: datetime) -> None:
    url = link(db, p)
    if (
        not url
        or not normalize_stable_author_id(p.author_id)
        or (p.author_id or "").startswith(("fb_author_", "fb_approved_"))
        or p.assigned_account_id != account
    ):
        return
    for minutes in VISITS:
        due = now + timedelta(minutes=minutes)
        key = f"hunt-check:{p.id}:{p.external_comment_id}:{minutes}"
        if db.query(Task.id).filter_by(idempotency_key=key).first():
            continue
        task = Task(
            id="rc_" + uuid.uuid4().hex,
            account_id=account,
            type="GROUP_REPLY_CHECK",
            origin="AI",
            priority=6,
            discovered_post_id=p.id,
            idempotency_key=key,
            payload_json=json.dumps(
                dict(
                    discovered_post_id=p.id,
                    fb_post_id=p.fb_post_id,
                    parent=p.external_comment_id,
                    post_url=url,
                    due_at=due.isoformat(),
                    visit=minutes,
                )
            ),
        )
        db.add(task)
        db.flush()
        db.add(TaskSchedule(task_id=task.id, due_at=due))


def visit_allowed(db: Session, task: Task) -> bool:
    if not task.idempotency_key.startswith("hunt-check:"):
        return True
    p = (
        db.get(DiscoveredPost, task.discovered_post_id, populate_existing=True)
        if task.discovered_post_id
        else None
    )
    a = db.get(Account, task.account_id)
    if (
        not p
        or not a
        or p.assigned_account_id != a.id
        or a.group_mode not in ("AI_AUTO", "AI_DRAFT")
        or p.status != "COMMENTED"
    ):
        return False
    g = db.get(FacebookGroup, p.group_id)
    data = json.loads(task.payload_json)
    if (
        not g
        or g.assigned_account_id not in (None, a.id)
        or not g.allow_comment
        or not p.author_id
        or stopped(db, p.author_id)
    ):
        return False
    if (
        data.get("parent") != p.external_comment_id
        or data.get("post_url") != link(db, p)
        or data.get("discovered_post_id") != p.id
    ):
        return False
    from app.hunting.journey import closed as deal_closed

    if deal_closed(db, p.id) or db.query(HuntReply.id).filter_by(post_id=p.id, state="CLOSED").first():
        return False
    # When a worker resumes after a long break, skip superseded visits.
    return (
        not db.query(Task.id)
        .join(TaskSchedule, TaskSchedule.task_id == Task.id)
        .filter(
            Task.discovered_post_id == p.id,
            Task.id != task.id,
            Task.type == "GROUP_REPLY_CHECK",
            TaskSchedule.due_at <= utcnow(),
            TaskSchedule.due_at > datetime.fromisoformat(data["due_at"]),
        )
        .first()
    )


def observe(db: Session, p: DiscoveredPost, replies: list[dict[str, str]]) -> list[HuntReply]:
    from app.hunting.journey import closed as deal_closed

    db.refresh(p, with_for_update=True)
    author = normalize_stable_author_id(p.author_id)
    if (
        not author
        or author.startswith(("fb_author_", "fb_approved_"))
        or not p.assigned_account_id
        or not p.external_comment_id
        or not p.external_comment_id.isdecimal()
    ):
        return []
    if (
        p.status != "COMMENTED"
        or deal_closed(db, p.id)
        or stopped(db, author)
        or db.query(HuntReply.id).filter_by(post_id=p.id, state="CLOSED").first()
    ):
        return []
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    now = utcnow()
    added: list[str] = []
    batch = sorted(replies[:80], key=lambda item: classify(str(item.get("text") or "")) in ("stop", "closed"))
    for reply in batch:
        raw = " ".join(str(reply.get("text") or "").split())[:1500]
        if not raw or reply.get("parent") != p.external_comment_id or reply.get("author_id") != author:
            continue
        rid = str(reply.get("id") or "")
        if rid and (not rid.isdecimal() or rid == p.external_comment_id):
            continue
        key = ("r" if rid else "t") + hashlib.sha256(
            json.dumps([p.id, p.external_comment_id, author, rid or raw]).encode()
        ).hexdigest()[:63]
        kind = classify(raw)
        closed = kind in ("stop", "closed")
        body = redact_pii(raw)
        # Older extension payloads omit reply IDs. Merge identical text across sources.
        duplicates = db.query(HuntReply.id).filter_by(post_id=p.id, body=body)
        if rid:
            duplicates = duplicates.filter(HuntReply.id.startswith("t"))
        if duplicates.first():
            continue
        result = db.scalar(
            insert(HuntReply)
            .values(
                id=key,
                post_id=p.id,
                author_key=author,
                account_id=p.assigned_account_id,
                body=body,
                kind=kind,
                state="CLOSED" if closed else "OPEN",
                due_at=now + timedelta(minutes=5 if kind in ("visit", "inbox") else 15),
                created_at=now + timedelta(microseconds=len(added)),
                updated_at=now,
            )
            .on_conflict_do_nothing()
            .returning(HuntReply.id)
        )
        if not result:
            continue
        p.has_customer_reply = True
        if closed:
            scope = HuntReply.author_key == author if kind == "stop" else HuntReply.post_id == p.id
            db.execute(
                update(HuntReply)
                .where(scope, HuntReply.state.in_(["OPEN", "LATER"]))
                .values(state="CLOSED", updated_at=now)
            )
            db.execute(
                update(Task)
                .where(
                    Task.discovered_post_id == p.id,
                    Task.type == "GROUP_REPLY_CHECK",
                    Task.status == "PENDING",
                )
                .values(status="CANCELLED_STALE", error_message="CUSTOMER_CLOSED")
            )
        added.append(key)
    return (
        db.query(HuntReply).filter(HuntReply.id.in_(added)).order_by(HuntReply.created_at).all()
        if added
        else []
    )


def clock(dt: datetime) -> str:
    return (dt.replace(tzinfo=UTC) + timedelta(hours=7)).strftime("%d/%m %H:%M")


def describe(r: HuntReply, p: DiscoveredPost) -> dict[str, Any]:
    return dict(
        id=r.id,
        post_id=r.post_id,
        name=p.author_name or "Khách Facebook",
        body=r.body,
        kind=LABELS.get(r.kind, "Phản hồi khác"),
        state=STATES[r.state],
        active=r.state in ("OPEN", "LATER"),
        due=clock(r.due_at),
        overdue=r.due_at.replace(tzinfo=UTC) <= utcnow(),
        at=clock(r.created_at),
        draft=DRAFTS.get(r.kind, ""),
    )


def queue(db: Session, account: str) -> list[dict[str, Any]]:
    rows = (
        db.query(HuntReply, DiscoveredPost)
        .join(DiscoveredPost, DiscoveredPost.id == HuntReply.post_id)
        .filter(HuntReply.account_id == account, DiscoveredPost.assigned_account_id == account,
                HuntReply.state.in_(["OPEN", "LATER"]))
        .order_by(HuntReply.due_at, HuntReply.id)
        .limit(8)
    )
    return [describe(r, p) for r, p in rows]


def history(db: Session, p: DiscoveredPost) -> dict[str, Any]:
    author = normalize_stable_author_id(p.author_id)
    rows = (
        db.query(HuntReply, DiscoveredPost)
        .join(DiscoveredPost, DiscoveredPost.id == HuntReply.post_id)
        .filter(HuntReply.author_key == author)
        .order_by((HuntReply.post_id == p.id).desc(), HuntReply.created_at.desc())
        .limit(20)
    )
    next_due = (
        db.query(TaskSchedule.due_at)
        .join(Task, Task.id == TaskSchedule.task_id)
        .filter(Task.discovered_post_id == p.id, Task.type == "GROUP_REPLY_CHECK", Task.status == "PENDING")
        .order_by(TaskSchedule.due_at)
        .limit(1)
        .scalar()
    )
    from app.hunting.cases import sources

    duplicates = sources(db, [p])[p.id]
    previous = []
    if author and not author.startswith(("fb_author_", "fb_approved_")):
        for old in (
            db.query(DiscoveredPost)
            .filter(
                DiscoveredPost.author_id == author,
                DiscoveredPost.id != p.id,
                ~DiscoveredPost.id.in_([row["id"] for row in duplicates]),
                DiscoveredPost.opportunity_id.is_not(None),
            )
            .order_by(DiscoveredPost.created_at.desc())
            .limit(5)
        ):
            previous.append(
                dict(id=old.id, time=clock(old.created_at), text=redact_pii(old.content_text)[:180])
            )
    return dict(
        duplicates=duplicates, previous=previous, summary=redact_pii(p.content_text or "")[:500],
        events=[describe(r, post) for r, post in rows],
        url=link(db, p),
        next=clock(next_due) if next_due else "",
    )


def resolve(db: Session, key: str, action: str) -> bool:
    now = utcnow()
    if action not in ("done", "later"):
        return False
    changed = db.scalar(
        update(HuntReply)
        .where(HuntReply.id == key, HuntReply.state.in_(["OPEN", "LATER"]))
        .values(
            state="DONE" if action == "done" else "LATER", updated_at=now, due_at=now + timedelta(hours=2)
        )
        .returning(HuntReply.id)
    )
    db.commit()
    return bool(changed)
