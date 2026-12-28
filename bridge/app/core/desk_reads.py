"""Staff watermarks are private to one user and never acknowledge the provider."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import Boolean, DateTime, String, and_, case, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.desk_sync import DeskSyncBase, record_desk_sync_event
from app.core.models import Conversation, ConversationInboxState, Message, SenderOrigin, utcnow


class StaffRead(DeskSyncBase):
    __tablename__ = "desk_staff_reads"
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seen_id: Mapped[str | None] = mapped_column(String(64))
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def join_staff_reads(query: Any, uid: str | None) -> tuple[Any, Any, Any]:
    state = ConversationInboxState
    if not uid or uid == "usr_master_owner":
        return query, state.is_unread.is_(True), state.unread_count
    r = StaffRead
    query = query.outerjoin(r, and_(r.user_id == uid, r.conversation_id == Conversation.id))
    incoming = (
        select(func.count(Message.id))
        .where(
            Message.conversation_id == Conversation.id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
            or_(r.seen_at.is_(None), Message.created_at > r.seen_at,
                and_(Message.created_at == r.seen_at, Message.id > r.seen_id)),
        )
        .correlate(Conversation, r).scalar_subquery()
    )
    # Older imports may carry an unread count without a complete message history.
    initial = case(
        (state.is_unread.is_(True), case((state.unread_count > 0, state.unread_count), else_=1)),
        (state.last_customer_message_at.is_not(None), 1), else_=0,
    )
    count = case(
        (r.user_id.is_(None), initial),
        (and_(r.manual.is_(True), incoming == 0), 1),
        else_=incoming,
    )
    return query, count > 0, count


def staff_states(db: Session, uid: str, ids: list[str], states: dict[str, Any]) -> None:
    if not ids or uid == "usr_master_owner":
        return
    from app.autosale.inbox_pro import format_utc_iso_timestamp

    query = db.query(Conversation.id).outerjoin(
        ConversationInboxState, ConversationInboxState.conversation_id == Conversation.id,
    ).filter(Conversation.id.in_(ids))
    query, _, count = join_staff_reads(query, uid)
    for cid, row, n in query.add_columns(StaffRead, count).populate_existing():
        state = states.setdefault(cid, {})
        state.update(
            is_unread=bool(n), unread_count=int(n or 0),
            marked_unread_manually=bool(row and row.manual),
            last_read_at=format_utc_iso_timestamp(row.read_at if row else None),
            unread_version=format_utc_iso_timestamp(row.updated_at if row else None),
        )


def write_staff_read(
    db: Session, uid: str, conv: Conversation, *, manual: bool = False,
    expected_context_version: int | None = None, expected_unread_version: str | None = None,
    last_seen_message_id: str | None = None,
) -> dict[str, Any]:
    """Caller has authorized and locked the conversation before taking the private lock."""
    from app.autosale.inbox_pro import format_utc_iso_timestamp

    key = (uid, conv.id)
    row = db.get(StaffRead, key, with_for_update=True, populate_existing=True)
    latest = db.scalar(select(Message).where(Message.conversation_id == conv.id)
                       .order_by(Message.created_at.desc(), Message.id.desc()).limit(1))
    if not manual and (
        latest is None or latest.id != last_seen_message_id
        or conv.context_version != expected_context_version
        or format_utc_iso_timestamp(row.updated_at if row else None) != expected_unread_version
    ):
        raise HTTPException(409, "Hội thoại đã thay đổi. Giữ trạng thái chưa đọc.")
    if row is None:
        row = StaffRead(user_id=uid, conversation_id=conv.id)
        db.add(row)
    row.updated_at = utcnow()
    row.manual = manual
    if not manual and latest is not None:
        row.seen_id, row.seen_at, row.read_at = latest.id, latest.created_at, row.updated_at
    db.flush()
    states: dict[str, Any] = {}
    staff_states(db, uid, [conv.id], states)
    result = dict(states[conv.id], conversation_id=conv.id, marked_read=not manual,
                  last_seen_message_id=row.seen_id, provider_read_synced=False)
    ev = record_desk_sync_event(
        db, event_type="read_watermark.updated", conversation_id=conv.id, account_id=conv.account_id,
        entity_id=conv.id, source="staff_read", payload={**result, "reader_user_id": uid}, commit=True,
    )
    return {"ok": True, **result, "sync_cursor": ev["cursor"]}
