"""P3.2: Opt-in Privacy-Safe PWA & Push Subscription Registry.

All tables inherit from `DeskSyncBase` so frozen baseline Alembic migrations (`0001`/`0002`)
and `Base.metadata` remain strictly untouched.

Hard safety invariants (`docs/68-citilap-auto-phase17-roadmap.md`):
- Explicit `opt_in=True` is mandatory before storing any push subscription.
- Instant revocation per user, session, or endpoint.
- Lock-screen push payloads are strictly generic (`contains_pii=False`) and accept NO
  customer names, phone numbers, or message text by construction.
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.autosale.sales_tools import SalesToolError
from app.core.desk_collab import DeskPrincipal
from app.core.desk_sync import DeskSyncBase, ensure_desk_sync_tables
from app.core.models import AuditLog, utcnow


class DeskPushSubscription(DeskSyncBase):
    """Opt-in Web Push subscription tied strictly to a Desk/Web user and session."""

    __tablename__ = "desk_push_subscriptions"
    __table_args__ = (
        Index("ix_desk_push_user_optin", "user_id", "opted_in"),
        Index("ix_desk_push_session", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    endpoint: Mapped[str] = mapped_column(String(512), unique=True)
    p256dh: Mapped[str] = mapped_column(String(256), default="")
    auth_secret: Mapped[str] = mapped_column(String(128), default="")
    opted_in: Mapped[bool] = mapped_column(Boolean, default=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def serialize_push_subscription(row: DeskPushSubscription) -> dict[str, Any]:
    return {
        "id": row.id,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "endpoint": row.endpoint,
        "opted_in": bool(row.opted_in),
        "revoked_at": format_utc_iso_timestamp(_as_utc(row.revoked_at)) if row.revoked_at else None,
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
        "updated_at": format_utc_iso_timestamp(_as_utc(row.updated_at)),
    }


def register_push_subscription(
    db: Session,
    *,
    principal: DeskPrincipal,
    endpoint: str,
    p256dh: str,
    auth_secret: str,
    opt_in: bool = False,
) -> dict[str, Any]:
    """Register or re-enable an explicit opt-in HTTPS Web Push subscription."""
    ensure_desk_sync_tables(db)
    if opt_in is not True:
        raise SalesToolError(
            status_code=422,
            code="PUSH_OPT_IN_REQUIRED",
            detail="Cần xác nhận đồng ý nhận thông báo (opt_in=true) trước khi đăng ký.",
        )
    clean_ep = str(endpoint or "").strip()
    if not clean_ep.startswith("https://") or len(clean_ep) > 512:
        raise SalesToolError(
            status_code=422,
            code="INVALID_PUSH_ENDPOINT",
            detail="Endpoint thông báo đẩy phải dùng HTTPS và dài tối đa 512 ký tự.",
        )
    clean_p256 = str(p256dh or "").strip()[:256]
    clean_auth = str(auth_secret or "").strip()[:128]
    if not clean_p256 or not clean_auth:
        raise SalesToolError(
            status_code=422,
            code="MISSING_PUSH_KEYS",
            detail="Thiếu khóa mã hóa thông báo đẩy (p256dh/auth_secret).",
        )

    now_utc = utcnow()
    existing = (
        db.query(DeskPushSubscription)
        .filter(DeskPushSubscription.endpoint == clean_ep)
        .first()
    )
    if existing is None:
        row = DeskPushSubscription(
            id=f"push_{uuid.uuid4().hex[:14]}",
            user_id=principal.user_id,
            session_id=principal.session_id,
            endpoint=clean_ep,
            p256dh=clean_p256,
            auth_secret=clean_auth,
            opted_in=True,
            revoked_at=None,
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(row)
    else:
        row = existing
        row.user_id = principal.user_id
        row.session_id = principal.session_id
        row.p256dh = clean_p256
        row.auth_secret = clean_auth
        row.opted_in = True
        row.revoked_at = None
        row.updated_at = now_utc

    db.add(
        AuditLog(
            actor=principal.username[:64],
            action="PUSH_SUBSCRIPTION_OPTED_IN",
            account_id=None,
            result="OK",
            details_json=json.dumps(
                {"subscription_id": row.id, "user_id": principal.user_id, "session_id": principal.session_id},
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return serialize_push_subscription(row)


def revoke_push_subscriptions(
    db: Session,
    *,
    user_id: str,
    endpoint: str | None = None,
    session_id: str | None = None,
    actor: str = "user",
) -> int:
    """Revoke matching active push subscriptions immediately."""
    ensure_desk_sync_tables(db)
    q = db.query(DeskPushSubscription).filter(
        DeskPushSubscription.user_id == user_id,
        DeskPushSubscription.opted_in.is_(True),
    )
    clean_ep = (endpoint or "").strip()
    if clean_ep:
        q = q.filter(DeskPushSubscription.endpoint == clean_ep)
    clean_sess = (session_id or "").strip()
    if clean_sess:
        q = q.filter(DeskPushSubscription.session_id == clean_sess)
    rows = q.all()
    if not rows:
        return 0
    now_utc = utcnow()
    for row in rows:
        row.opted_in = False
        row.revoked_at = now_utc
        row.updated_at = now_utc
    db.add(
        AuditLog(
            actor=(actor or "user")[:64],
            action="PUSH_SUBSCRIPTION_REVOKED",
            account_id=None,
            result="OK",
            details_json=json.dumps(
                {"user_id": user_id, "revoked_count": len(rows)},
                ensure_ascii=False,
            ),
            created_at=now_utc,
        )
    )
    db.commit()
    return len(rows)


def build_lockscreen_safe_push_payload(*, unread_count: int = 1) -> dict[str, Any]:
    """Build a strictly generic notification payload with zero PII for lock screens."""
    count = max(1, int(unread_count))
    return {
        "title": "CitiLap Auto",
        "body": f"Bạn có {count} cập nhật mới trong hộp chat",
        "tag": "citilap-inbox-update",
        "data": {"url": "/inbox"},
        "contains_pii": False,
    }
