"""Multi-Sale RBAC, Live Presence, Typing Yield, Smart Routing, SLA Escalation & Team KPI.

All tables inherit from `DeskSyncBase` so frozen Alembic baseline metadata (`Base.metadata`)
remains strictly aligned with revision `0020`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import Boolean, DateTime, Integer, String, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import settings
from app.core.desk_sync import DeskSyncBase, record_desk_sync_event
from app.core.models import (
    Account,
    AccountStatus,
    Conversation,
    ConversationTagAssignment,
    HandoffState,
    Message,
    OutboundDispatch,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)

VALID_DESK_ROLES = ("OWNER", "ADMIN", "SALE")
VALID_AVAILABILITY_STATUSES = ("ONLINE", "BUSY_AT_COUNTER", "OFFLINE")
VALID_PRESENCE_STATES = ("viewing", "typing", "idle")
PRESENCE_TTL_SECONDS = 15.0
ONLINE_SESSION_MAX_AGE_SECONDS = 900
STICKY_OWNERSHIP_DAYS = 30
VN_TZ = timezone(timedelta(hours=7))

_USERNAME_RE = re.compile(r"^[a-z0-9_.-]{2,48}$")
_VN_PHONE_RE = re.compile(r"(?:\+?84|0)(?:3|5|7|8|9)[0-9]{8}")

_PRESENCE_LOCK = threading.Lock()
_PRESENCE_BY_CONV: dict[str, dict[str, dict[str, Any]]] = {}
_AI_CANCEL_GENERATION_BY_CONV: dict[str, int] = {}


class DeskUser(DeskSyncBase):
    """Per-Sale / Admin / Owner account for multi-client CitiLap Desk deployments."""

    __tablename__ = "desk_users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(80))
    role: Mapped[str] = mapped_column(String(16), default="SALE")
    persona_id: Mapped[str] = mapped_column(String(32), default="sale_1")
    availability_status: Mapped[str] = mapped_column(String(24), default="ONLINE")
    allowed_accounts_json: Mapped[str] = mapped_column(Text, default="[]")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DeskSession(DeskSyncBase):
    """Hashed per-device bearer token session bound to a `DeskUser`."""

    __tablename__ = "desk_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    device_label: Mapped[str] = mapped_column(String(80), default="Desk")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DeskDraftLearningCandidate(DeskSyncBase):
    """PII-redacted record of AI draft vs Sale final sent text for reviewable WON learning."""

    __tablename__ = "desk_draft_learning_candidates"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    sale_user_id: Mapped[str] = mapped_column(String(64), index=True)
    sale_display_name: Mapped[str] = mapped_column(String(80), default="")
    persona_id: Mapped[str] = mapped_column(String(32), default="ALL")
    was_verbatim: Mapped[bool] = mapped_column(Boolean, default=False)
    redacted_customer_text: Mapped[str] = mapped_column(Text, default="")
    redacted_ai_draft_text: Mapped[str] = mapped_column(Text, default="")
    redacted_final_sent_text: Mapped[str] = mapped_column(Text, default="")
    staged_kb_example_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConversationAssignment(DeskSyncBase):
    """Ownership, SLA timer, night-shift queue flag, and dual AI/Sale KPI attribution."""

    __tablename__ = "desk_conversation_assignments"

    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assigned_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    assigned_display_name: Mapped[str] = mapped_column(String(80), default="")
    assignment_reason: Mapped[str] = mapped_column(String(32), default="")
    handoff_reason: Mapped[str] = mapped_column(String(160), default="")
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sla_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    first_human_response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reassigned_count: Mapped[int] = mapped_column(Integer, default=0)
    is_night_shift_queued: Mapped[bool] = mapped_column(Boolean, default=False)
    first_responder_type: Mapped[str] = mapped_column(String(16), default="")
    closed_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_draft_approved_count: Mapped[int] = mapped_column(Integer, default=0)
    human_message_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@dataclass(frozen=True)
class DeskPrincipal:
    user_id: str
    username: str
    display_name: str
    role: str
    auth_kind: str
    is_master_token: bool = False
    session_id: str | None = None
    availability_status: str = "ONLINE"
    allowed_account_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "is_master_token": self.is_master_token,
            "availability_status": self.availability_status,
            "allowed_account_ids": list(self.allowed_account_ids),
        }


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def hash_desk_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def parse_allowed_accounts(raw_json: str | None) -> tuple[str, ...]:
    if not raw_json:
        return ()
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(dict.fromkeys(str(x).strip() for x in parsed if isinstance(x, str) and str(x).strip()))


def serialize_desk_user(user: DeskUser, *, sessions: list[DeskSession] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "persona_id": user.persona_id,
        "availability_status": user.availability_status,
        "allowed_account_ids": list(parse_allowed_accounts(user.allowed_accounts_json)),
        "is_active": bool(user.is_active),
        "created_at": (_as_utc(user.created_at) or utcnow()).isoformat(),
        "updated_at": (_as_utc(user.updated_at) or utcnow()).isoformat(),
    }
    if sessions is not None:
        out["sessions"] = [
            {
                "id": s.id,
                "device_label": s.device_label,
                "last_seen_at": (_as_utc(s.last_seen_at) or utcnow()).isoformat(),
                "revoked_at": rev_dt.isoformat() if (rev_dt := _as_utc(s.revoked_at)) is not None else None,
                "is_active": s.revoked_at is None,
            }
            for s in sessions
        ]
    return out


def serialize_assignment(row: ConversationAssignment | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "assigned_user_id": row.assigned_user_id or "",
        "assigned_display_name": row.assigned_display_name or "",
        "assignment_reason": row.assignment_reason or "",
        "handoff_reason": row.handoff_reason or "",
        "assigned_at": asgn_dt.isoformat() if (asgn_dt := _as_utc(row.assigned_at)) is not None else None,
        "sla_deadline_at": sla_dt.isoformat() if (sla_dt := _as_utc(row.sla_deadline_at)) is not None else None,
        "first_human_response_at": (
            fhr_dt.isoformat() if (fhr_dt := _as_utc(row.first_human_response_at)) is not None else None
        ),
        "reassigned_count": int(row.reassigned_count or 0),
        "is_night_shift_queued": bool(row.is_night_shift_queued),
        "first_responder_type": row.first_responder_type or "",
        "closed_by_user_id": row.closed_by_user_id or "",
        "ai_draft_approved_count": int(row.ai_draft_approved_count or 0),
        "human_message_count": int(row.human_message_count or 0),
    }


def _extract_candidate_token(request: Request) -> tuple[str | None, str]:
    x_token = request.headers.get("X-Admin-Token")
    if x_token and x_token.strip():
        return x_token.strip(), "header_token"
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer = auth_header[len("Bearer ") :].strip()
        if bearer:
            return bearer, "bearer_token"
    return None, ""


def authenticate_desk_principal(
    request: Request,
    db: Session,
    *,
    is_mutation: bool = False,
) -> DeskPrincipal:
    """Fail-closed Desk authentication supporting Master admin token AND per-Sale `DeskSession` tokens."""
    from app.api.auth import (
        SESSION_COOKIE_NAME,
        is_valid_session_cookie,
        require_admin_secret,
        verify_admin_form_csrf,
        verify_same_origin,
    )

    secret = require_admin_secret()

    x_token = request.headers.get("X-Admin-Token")
    if x_token and hmac.compare_digest(x_token.strip(), secret):
        if is_mutation:
            verify_same_origin(request)
        return DeskPrincipal(
            user_id="usr_master_owner",
            username=settings.admin_username,
            display_name="Chủ shop",
            role="OWNER",
            auth_kind="header_token",
            is_master_token=True,
        )

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer = auth_header[len("Bearer ") :].strip()
        if bearer and hmac.compare_digest(bearer, secret):
            if is_mutation:
                verify_same_origin(request)
            return DeskPrincipal(
                user_id="usr_master_owner",
                username=settings.admin_username,
                display_name="Chủ shop",
                role="OWNER",
                auth_kind="bearer_token",
                is_master_token=True,
            )
    elif auth_header.startswith("Basic "):
        b64_part = auth_header[len("Basic ") :].strip()
        try:
            decoded = base64.b64decode(b64_part, validate=True).decode("utf-8")
            user, password = decoded.split(":", 1)
        except Exception:
            user, password = "", ""
        if hmac.compare_digest(user, settings.admin_username) and hmac.compare_digest(password, secret):
            if is_mutation:
                verify_same_origin(request)
                verify_admin_form_csrf(request, None)
            return DeskPrincipal(
                user_id="usr_master_owner",
                username=settings.admin_username,
                display_name="Chủ shop",
                role="OWNER",
                auth_kind="basic",
                is_master_token=True,
            )

    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if is_valid_session_cookie(session_cookie, secret):
        if is_mutation:
            verify_same_origin(request)
            verify_admin_form_csrf(request, None)
        return DeskPrincipal(
            user_id="usr_master_owner",
            username=settings.admin_username,
            display_name="Chủ shop",
            role="OWNER",
            auth_kind="session_cookie",
            is_master_token=True,
        )

    candidate_tok, tok_kind = _extract_candidate_token(request)
    if candidate_tok:
        from app.core.desk_sync import ensure_desk_sync_tables

        ensure_desk_sync_tables(db)
        tok_hash = hash_desk_token(candidate_tok)
        row = db.execute(
            select(DeskSession, DeskUser)
            .join(DeskUser, DeskUser.id == DeskSession.user_id)
            .where(
                DeskSession.token_sha256 == tok_hash,
                DeskSession.revoked_at.is_(None),
                DeskUser.is_active.is_(True),
            )
        ).first()
        if row is not None:
            if is_mutation:
                verify_same_origin(request)
            sess_row, user_row = row
            now = utcnow()
            last_seen = _as_utc(sess_row.last_seen_at)
            if last_seen is None or (now - last_seen).total_seconds() >= 30:
                sess_row.last_seen_at = now
                try:
                    db.commit()
                except Exception:
                    db.rollback()
            return DeskPrincipal(
                user_id=user_row.id,
                username=user_row.username,
                display_name=user_row.display_name,
                role=user_row.role if user_row.role in VALID_DESK_ROLES else "SALE",
                auth_kind=f"desk_{tok_kind}",
                is_master_token=False,
                session_id=sess_row.id,
                availability_status=(
                    user_row.availability_status
                    if user_row.availability_status in VALID_AVAILABILITY_STATUSES
                    else "ONLINE"
                ),
                allowed_account_ids=parse_allowed_accounts(user_row.allowed_accounts_json),
            )

    raise HTTPException(
        status_code=401,
        detail="ADMIN_AUTH_REQUIRED",
        headers={"WWW-Authenticate": 'Basic realm="CitiLap Bridge Admin"'},
    )


def ensure_principal_account_access(principal: DeskPrincipal, account_id: str | None) -> None:
    if principal.role != "SALE" or not principal.allowed_account_ids:
        return
    clean_acc = (account_id or "").strip()
    if not clean_acc or clean_acc not in principal.allowed_account_ids:
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")


def require_desk_owner_or_admin(principal: DeskPrincipal) -> None:
    if principal.role not in ("OWNER", "ADMIN"):
        raise HTTPException(status_code=403, detail="FORBIDDEN_ROLE")


def resolve_effective_sender_name(principal: DeskPrincipal, requested_name: str | None, fallback: str = "Sale") -> str:
    """Master tokens keep payload sender names for legacy compatibility; Sale tokens are server-authoritative."""
    if not principal.is_master_token:
        clean_auth = re.sub(r"[:|\r\n]+", " ", (principal.display_name or principal.username).strip())[:48]
        return clean_auth or fallback
    clean_req = re.sub(r"[:|\r\n]+", " ", (requested_name or "").strip())[:48]
    return clean_req or fallback


def create_desk_user(
    db: Session,
    *,
    username: str,
    display_name: str,
    role: str = "SALE",
    persona_id: str = "sale_1",
    allowed_account_ids: list[str] | None = None,
    issue_initial_token: bool = True,
    device_label: str = "Desk",
) -> tuple[DeskUser, DeskSession | None, str | None]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    clean_user = (username or "").strip().lower()
    if not _USERNAME_RE.fullmatch(clean_user):
        raise ValueError("Tên đăng nhập phải từ 2–48 ký tự (chữ thường, số, _, ., -).")
    clean_name = (display_name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Tên hiển thị không được trống.")
    clean_role = (role or "SALE").strip().upper()
    if clean_role not in VALID_DESK_ROLES:
        raise ValueError("Vai trò không hợp lệ (OWNER | ADMIN | SALE).")
    allowed = list(dict.fromkeys(str(a).strip() for a in (allowed_account_ids or []) if str(a).strip()))

    existing = db.execute(select(DeskUser).where(DeskUser.username == clean_user)).scalar_one_or_none()
    if existing is not None:
        raise ValueError("Tên đăng nhập đã tồn tại.")

    now = utcnow()
    user = DeskUser(
        id=f"usr_{uuid.uuid4().hex[:10]}",
        username=clean_user,
        display_name=clean_name,
        role=clean_role,
        persona_id=(persona_id or "sale_1").strip()[:32] or "sale_1",
        availability_status="ONLINE",
        allowed_accounts_json=json.dumps(allowed, ensure_ascii=False),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()

    sess: DeskSession | None = None
    raw_token: str | None = None
    if issue_initial_token:
        sess, raw_token = issue_desk_session_token(db, user_id=user.id, device_label=device_label, commit=False)
    db.commit()
    db.refresh(user)
    if sess is not None:
        db.refresh(sess)
    return user, sess, raw_token


def issue_desk_session_token(
    db: Session,
    *,
    user_id: str,
    device_label: str = "Desk",
    commit: bool = True,
) -> tuple[DeskSession, str]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    user = db.get(DeskUser, user_id)
    if user is None or not user.is_active:
        raise ValueError("Người dùng không tồn tại hoặc đã bị khóa.")
    raw_token = f"ctk_{secrets.token_urlsafe(32)}"
    now = utcnow()
    sess = DeskSession(
        id=f"dsess_{uuid.uuid4().hex[:10]}",
        user_id=user.id,
        token_sha256=hash_desk_token(raw_token),
        device_label=(device_label or "Desk").strip()[:80] or "Desk",
        last_seen_at=now,
        revoked_at=None,
        created_at=now,
    )
    db.add(sess)
    if commit:
        db.commit()
        db.refresh(sess)
    else:
        db.flush()
    return sess, raw_token


def revoke_desk_session(db: Session, session_id: str) -> DeskSession | None:
    sess = db.get(DeskSession, session_id)
    if sess is None:
        return None
    if sess.revoked_at is None:
        sess.revoked_at = utcnow()
        db.commit()
        db.refresh(sess)
    return sess


def revoke_all_user_sessions(db: Session, user_id: str, *, deactivate_user: bool = False) -> int:
    user = db.get(DeskUser, user_id)
    if user is None:
        raise ValueError("Không tìm thấy người dùng.")
    now = utcnow()
    sessions = (
        db.execute(
            select(DeskSession).where(DeskSession.user_id == user_id, DeskSession.revoked_at.is_(None))
        )
        .scalars()
        .all()
    )
    for s in sessions:
        s.revoked_at = now
    if deactivate_user:
        user.is_active = False
        user.availability_status = "OFFLINE"
        user.updated_at = now
    db.commit()
    return len(sessions)


def set_user_availability(db: Session, user_id: str, status: str) -> DeskUser | None:
    clean_status = (status or "").strip().upper()
    if clean_status not in VALID_AVAILABILITY_STATUSES:
        raise ValueError("Trạng thái không hợp lệ (ONLINE | BUSY_AT_COUNTER | OFFLINE).")
    user = db.get(DeskUser, user_id)
    if user is None:
        return None
    user.availability_status = clean_status
    user.updated_at = utcnow()
    db.commit()
    db.refresh(user)
    return user


# --- Ephemeral Live Presence & Real-Time Typing Yield ---


def reset_presence_for_test() -> None:
    with _PRESENCE_LOCK:
        _PRESENCE_BY_CONV.clear()
        _AI_CANCEL_GENERATION_BY_CONV.clear()


def bump_ai_cancel_token(conversation_id: str) -> int:
    if not conversation_id:
        return 0
    with _PRESENCE_LOCK:
        next_val = _AI_CANCEL_GENERATION_BY_CONV.get(conversation_id, 0) + 1
        _AI_CANCEL_GENERATION_BY_CONV[conversation_id] = next_val
        return next_val


def get_ai_cancel_token(conversation_id: str) -> int:
    if not conversation_id:
        return 0
    with _PRESENCE_LOCK:
        return _AI_CANCEL_GENERATION_BY_CONV.get(conversation_id, 0)


def _prune_presence_locked(conversation_id: str, now_mono: float) -> list[dict[str, Any]]:
    bucket = _PRESENCE_BY_CONV.get(conversation_id)
    if not bucket:
        return []
    expired = [uid for uid, info in bucket.items() if float(info.get("expires_mono", 0.0)) <= now_mono]
    for uid in expired:
        bucket.pop(uid, None)
    if not bucket:
        _PRESENCE_BY_CONV.pop(conversation_id, None)
        return []
    return [
        {
            "user_id": info["user_id"],
            "display_name": info["display_name"],
            "state": info["state"],
            "updated_at": info["updated_at"],
        }
        for info in sorted(bucket.values(), key=lambda x: x["display_name"])
    ]


def get_conversation_presence(
    conversation_id: str,
    *,
    now_mono: float | None = None,
) -> list[dict[str, Any]]:
    if not conversation_id:
        return []
    mono = time.monotonic() if now_mono is None else now_mono
    with _PRESENCE_LOCK:
        return _prune_presence_locked(conversation_id, mono)


def set_conversation_presence(
    conversation_id: str,
    *,
    user_id: str,
    display_name: str,
    state: str,
    ttl_seconds: float = PRESENCE_TTL_SECONDS,
    now_mono: float | None = None,
) -> list[dict[str, Any]]:
    clean_state = (state or "viewing").strip().lower()
    if clean_state not in VALID_PRESENCE_STATES:
        raise ValueError("INVALID_PRESENCE_STATE")
    mono = time.monotonic() if now_mono is None else now_mono
    with _PRESENCE_LOCK:
        bucket = _PRESENCE_BY_CONV.setdefault(conversation_id, {})
        if clean_state == "idle":
            bucket.pop(user_id, None)
        else:
            bucket[user_id] = {
                "user_id": user_id,
                "display_name": display_name,
                "state": clean_state,
                "updated_at": utcnow().isoformat(),
                "expires_mono": mono + max(1.0, float(ttl_seconds)),
            }
        return _prune_presence_locked(conversation_id, mono)


# --- Smart Multi-Sale Routing, SLA Escalation, Night-Shift & KPI Attribution ---


def get_online_eligible_sales(
    db: Session,
    *,
    account_id: str | None = None,
    now: datetime | None = None,
) -> list[DeskUser]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    cutoff = cur_now - timedelta(seconds=ONLINE_SESSION_MAX_AGE_SECONDS)
    active_user_ids = {
        uid
        for (uid,) in db.execute(
            select(DeskSession.user_id).where(
                DeskSession.revoked_at.is_(None),
                DeskSession.last_seen_at >= cutoff,
            )
        ).all()
    }
    if not active_user_ids:
        return []
    users = (
        db.execute(
            select(DeskUser)
            .where(
                DeskUser.id.in_(active_user_ids),
                DeskUser.is_active.is_(True),
                DeskUser.availability_status == "ONLINE",
            )
            .order_by(DeskUser.username.asc())
        )
        .scalars()
        .all()
    )
    out: list[DeskUser] = []
    for u in users:
        allowed = parse_allowed_accounts(u.allowed_accounts_json)
        if account_id and u.role == "SALE" and allowed and account_id not in allowed:
            continue
        out.append(u)
    return out


def _pick_least_loaded_sale(
    db: Session,
    candidates: list[DeskUser],
    *,
    exclude_user_id: str | None = None,
) -> DeskUser | None:
    pool = [u for u in candidates if u.id != exclude_user_id]
    if not pool:
        return None
    cand_ids = [u.id for u in pool]
    load_rows = db.execute(
        select(
            ConversationAssignment.assigned_user_id,
            func.count(ConversationAssignment.conversation_id),
            func.max(ConversationAssignment.assigned_at),
        )
        .join(Conversation, Conversation.id == ConversationAssignment.conversation_id)
        .where(
            ConversationAssignment.assigned_user_id.in_(cand_ids),
            Conversation.handoff_state == HandoffState.WAITING_HUMAN.value,
        )
        .group_by(ConversationAssignment.assigned_user_id)
    ).all()
    open_count: dict[str, int] = {uid: 0 for uid in cand_ids}
    last_assigned: dict[str, datetime] = {}
    for uid, cnt, max_dt in load_rows:
        if uid in open_count:
            open_count[uid] = int(cnt or 0)
            if max_dt is not None:
                last_assigned[uid] = _as_utc(max_dt) or utcnow()
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    pool.sort(key=lambda u: (open_count[u.id], last_assigned.get(u.id, epoch), u.username))
    return pool[0]


def _find_sticky_owner_user_id(
    db: Session,
    conv: Conversation,
    *,
    online_ids: set[str],
    now: datetime,
) -> str | None:
    cutoff = now - timedelta(days=STICKY_OWNERSHIP_DAYS)
    own = db.get(ConversationAssignment, conv.id)
    if (
        own is not None
        and own.assigned_user_id
        and own.assigned_user_id in online_ids
        and (_as_utc(own.updated_at) or now) >= cutoff
    ):
        return own.assigned_user_id

    try:
        from app.autosale.identity_links import list_identity_links

        links = list_identity_links(db, conv.id)
    except Exception:
        links = []
    linked_conv_ids: list[str] = []
    for lnk in links:
        if str(lnk.get("status") or "").upper() != "VERIFIED":
            continue
        other_id = str(lnk.get("other_conversation_id") or "").strip()
        if not other_id:
            a = str(lnk.get("source_conversation_id") or "").strip()
            b = str(lnk.get("target_conversation_id") or "").strip()
            other_id = b if a == conv.id else a
        if other_id and other_id != conv.id:
            linked_conv_ids.append(other_id)
    if not linked_conv_ids:
        return None
    linked_rows = (
        db.execute(
            select(ConversationAssignment)
            .where(
                ConversationAssignment.conversation_id.in_(linked_conv_ids),
                ConversationAssignment.assigned_user_id.in_(online_ids),
                ConversationAssignment.updated_at >= cutoff,
            )
            .order_by(ConversationAssignment.updated_at.desc())
            .limit(1)
        )
        .scalars()
        .all()
    )
    return linked_rows[0].assigned_user_id if linked_rows else None


def _is_outside_shop_hours(now_utc: datetime) -> bool:
    vn_hour = now_utc.astimezone(VN_TZ).hour
    start_h = int(settings.shop_work_start_hour_vn)
    end_h = int(settings.shop_work_end_hour_vn)
    return not (start_h <= vn_hour < end_h)


def _tag_phone_if_present(db: Session, conv: Conversation) -> bool:
    latest = (
        db.execute(
            select(Message)
            .where(
                Message.conversation_id == conv.id,
                Message.sender_origin == SenderOrigin.CUSTOMER.value,
            )
            .order_by(Message.created_at.desc())
            .limit(1)
        )
        .scalar_one_or_none()
    )
    if latest is None or not latest.content_text:
        return False
    if not _VN_PHONE_RE.search(latest.content_text):
        return False
    existing = db.execute(
        select(ConversationTagAssignment).where(
            ConversationTagAssignment.conversation_id == conv.id,
            ConversationTagAssignment.tag_key == "co-sdt",
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(
            ConversationTagAssignment(
                id=f"ctag_{uuid.uuid4().hex[:10]}",
                conversation_id=conv.id,
                tag_key="co-sdt",
                tag_label="Có SĐT khách",
                tag_color="#10b981",
                created_at=utcnow(),
            )
        )
        db.flush()
    return True


def _queue_night_shift_holding_message(db: Session, conv: Conversation) -> str | None:
    from app.core.engine import is_stop_all_enabled

    if is_stop_all_enabled(db):
        return None
    acc = db.get(Account, conv.account_id)
    if acc is None or acc.status != AccountStatus.ACTIVE.value or acc.stop_flag:
        return None
    idem_key = f"night_hold:{conv.id}:{conv.context_version}"
    existing = db.execute(select(Task).where(Task.idempotency_key == idem_key)).scalar_one_or_none()
    if existing is not None:
        return existing.id

    hold_text = (
        "Dạ em đã ghi nhận yêu cầu của anh/chị ạ. Hiện đã hết ca trực kỹ thuật tại showroom, "
        "anh/chị để lại SĐT hoặc Zalo nhé — đúng 08:30 sáng mai bạn Sale phụ trách vào ca sẽ "
        "kiểm tra máy trực tiếp trên kệ và gửi video test chi tiết cho anh/chị đầu tiên ạ!"
    )
    task_id = f"tsk_night_{uuid.uuid4().hex[:10]}"
    disp_id = f"dsp_night_{uuid.uuid4().hex[:10]}"
    now = utcnow()
    db.add(
        Task(
            id=task_id,
            account_id=acc.id,
            conversation_id=conv.id,
            origin=TaskOrigin.AI.value,
            type=TaskType.MESSENGER_SEND.value,
            priority=4,
            idempotency_key=idem_key,
            status=TaskStatus.PENDING.value,
            payload_json=json.dumps(
                {
                    "text": hold_text,
                    "external_thread_id": conv.external_thread_id,
                    "night_shift_hold": True,
                },
                ensure_ascii=False,
            ),
            expected_handoff_v=conv.handoff_version,
            expected_context_v=conv.context_version,
            expected_policy_v=settings.current_policy_version,
            created_at=now,
        )
    )
    db.flush()
    db.add(
        OutboundDispatch(
            dispatch_id=disp_id,
            task_id=task_id,
            channel_type=conv.channel_type,
            account_id=acc.id,
            source_id=f"br:night:{task_id}",
            external_msg_id=None,
            delivery_status="queued",
            created_at=now,
        )
    )
    db.flush()
    return task_id


def assign_waiting_human_conversation(
    db: Session,
    conv: Conversation,
    *,
    handoff_reason: str = "",
    now: datetime | None = None,
    commit: bool = True,
) -> ConversationAssignment:
    """Assign a `WAITING_HUMAN` conversation using Sticky Owner -> Weighted Round-Robin -> Night-Shift Queue."""
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    row = db.get(ConversationAssignment, conv.id)
    if row is None:
        row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
        db.add(row)

    online_sales = get_online_eligible_sales(db, account_id=conv.account_id, now=cur_now)
    online_by_id = {u.id: u for u in online_sales}
    night_mode = bool(settings.night_shift_autopilot_enabled) and (
        len(online_sales) == 0 or _is_outside_shop_hours(cur_now)
    )

    if night_mode:
        row.assigned_user_id = None
        row.assigned_display_name = ""
        row.assignment_reason = "morning_queue"
        row.handoff_reason = (handoff_reason or row.handoff_reason or "")[:160]
        row.assigned_at = cur_now
        row.sla_deadline_at = None
        row.is_night_shift_queued = True
        row.updated_at = cur_now
        _tag_phone_if_present(db, conv)
        _queue_night_shift_holding_message(db, conv)
    else:
        sticky_uid = _find_sticky_owner_user_id(db, conv, online_ids=set(online_by_id), now=cur_now)
        chosen: DeskUser | None = None
        reason = "unassigned"
        if sticky_uid and sticky_uid in online_by_id:
            chosen = online_by_id[sticky_uid]
            reason = "sticky_history"
        else:
            chosen = _pick_least_loaded_sale(db, online_sales)
            if chosen is not None:
                reason = "round_robin"

        if chosen is not None:
            row.assigned_user_id = chosen.id
            row.assigned_display_name = chosen.display_name
            row.assignment_reason = reason
            row.assigned_at = cur_now
            row.sla_deadline_at = cur_now + timedelta(seconds=int(settings.sale_handoff_sla_seconds))
            row.is_night_shift_queued = False
        else:
            row.assigned_user_id = None
            row.assigned_display_name = ""
            row.assignment_reason = "unassigned"
            row.assigned_at = cur_now
            row.sla_deadline_at = None
        row.handoff_reason = (handoff_reason or row.handoff_reason or "")[:160]
        row.updated_at = cur_now

    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_router",
        payload={
            "handoff_state": conv.handoff_state,
            "assigned_user_id": row.assigned_user_id or "",
            "assigned_display_name": row.assigned_display_name or "",
            "assignment_reason": row.assignment_reason,
            "is_night_shift_queued": bool(row.is_night_shift_queued),
        },
    )
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row


def escalate_overdue_waiting_conversations(
    db: Session,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Rotate overdue `WAITING_HUMAN` assignments and drain morning-queued threads when Sales come online."""
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    rotated: list[str] = []

    rows = (
        db.execute(
            select(ConversationAssignment, Conversation)
            .join(Conversation, Conversation.id == ConversationAssignment.conversation_id)
            .where(
                Conversation.handoff_state == HandoffState.WAITING_HUMAN.value,
                ConversationAssignment.first_human_response_at.is_(None),
            )
        )
        .all()
    )
    for row, conv in rows:
        online_sales = get_online_eligible_sales(db, account_id=conv.account_id, now=cur_now)
        if not online_sales:
            continue

        if row.is_night_shift_queued:
            assign_waiting_human_conversation(
                db,
                conv,
                handoff_reason=row.handoff_reason,
                now=cur_now,
                commit=False,
            )
            rotated.append(conv.id)
            continue

        deadline = _as_utc(row.sla_deadline_at)
        if deadline is not None and deadline <= cur_now:
            next_sale = _pick_least_loaded_sale(db, online_sales, exclude_user_id=row.assigned_user_id)
            if next_sale is not None:
                row.assigned_user_id = next_sale.id
                row.assigned_display_name = next_sale.display_name
                row.assignment_reason = "sla_reassigned"
                row.assigned_at = cur_now
                row.sla_deadline_at = cur_now + timedelta(seconds=int(settings.sale_handoff_sla_seconds))
                row.reassigned_count = int(row.reassigned_count or 0) + 1
                row.updated_at = cur_now
                record_desk_sync_event(
                    db,
                    event_type="thread.updated",
                    conversation_id=conv.id,
                    account_id=conv.account_id,
                    entity_id=conv.id,
                    source="sla_escalation",
                    payload={
                        "assigned_user_id": next_sale.id,
                        "assigned_display_name": next_sale.display_name,
                        "assignment_reason": "sla_reassigned",
                        "reassigned_count": row.reassigned_count,
                    },
                )
                rotated.append(conv.id)

    if rotated:
        db.commit()
    return rotated


def claim_conversation_for_principal(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    now: datetime | None = None,
) -> ConversationAssignment:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    row = db.get(ConversationAssignment, conv.id)
    if row is None:
        row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
        db.add(row)
    row.assigned_user_id = principal.user_id
    row.assigned_display_name = principal.display_name
    row.assignment_reason = "manual_takeover"
    row.assigned_at = cur_now
    row.sla_deadline_at = None
    row.is_night_shift_queued = False
    row.updated_at = cur_now

    if conv.handoff_state != HandoffState.HUMAN_ACTIVE.value:
        conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
        conv.handoff_version = (conv.handoff_version or 0) + 1
    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_claim",
        payload={
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
            "assigned_user_id": row.assigned_user_id,
            "assigned_display_name": row.assigned_display_name,
            "assignment_reason": "manual_takeover",
        },
    )
    db.commit()
    db.refresh(row)
    return row


def list_assignable_desk_users(db: Session) -> list[dict[str, Any]]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    users = (
        db.execute(
            select(DeskUser)
            .where(DeskUser.is_active.is_(True))
            .order_by(DeskUser.role.asc(), DeskUser.display_name.asc())
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name,
            "role": u.role,
            "availability_status": u.availability_status,
        }
        for u in users
    ]


def load_assignments_and_presence_map(
    db: Session,
    conv_ids: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    clean_ids = [cid for cid in conv_ids if cid]
    assignments: dict[str, dict[str, Any]] = {}
    presence: dict[str, list[dict[str, Any]]] = {}
    if not clean_ids:
        return assignments, presence
    rows = (
        db.execute(
            select(ConversationAssignment).where(
                ConversationAssignment.conversation_id.in_(clean_ids)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        ser = serialize_assignment(row)
        if ser is not None:
            assignments[row.conversation_id] = ser
    for cid in clean_ids:
        active_p = get_conversation_presence(cid)
        if active_p:
            presence[cid] = active_p
    return assignments, presence


def assign_conversation_from_admin_web(
    db: Session,
    conv: Conversation,
    *,
    target_user_id: str,
    actor_name: str = "Chủ shop",
    now: datetime | None = None,
) -> ConversationAssignment:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    bump_ai_cancel_token(conv.id)
    clean_target = (target_user_id or "").strip()
    if clean_target in ("", "__owner__"):
        owner = DeskPrincipal(
            user_id="usr_master_owner",
            username=settings.admin_username,
            display_name=actor_name,
            role="OWNER",
            auth_kind="session_cookie",
            is_master_token=True,
        )
        return claim_conversation_for_principal(db, conv, owner, now=now)

    target_user = db.get(DeskUser, clean_target)
    if target_user is None or not target_user.is_active:
        raise ValueError("DESK_USER_NOT_FOUND")

    from sqlalchemy import update as sa_update

    cur_now = _as_utc(now) or utcnow()
    cancelled_ids = db.scalars(
        sa_update(Task)
        .where(
            Task.conversation_id == conv.id,
            Task.origin == TaskOrigin.AI.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .values(
            status=TaskStatus.CANCELLED_STALE.value,
            error_message="Cancelled by web_inbox_assign",
        )
        .returning(Task.id)
    ).all()
    if cancelled_ids:
        db.execute(
            sa_update(OutboundDispatch)
            .where(
                OutboundDispatch.task_id.in_(cancelled_ids),
                OutboundDispatch.delivery_status == "queued",
            )
            .values(delivery_status="cancelled")
        )

    conv.handoff_state = HandoffState.WAITING_HUMAN.value
    conv.handoff_version = (conv.handoff_version or 0) + 1
    row = db.get(ConversationAssignment, conv.id)
    if row is None:
        row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
        db.add(row)
    row.assigned_user_id = target_user.id
    row.assigned_display_name = target_user.display_name
    row.assignment_reason = "admin_web_assign"
    row.assigned_at = cur_now
    row.sla_deadline_at = cur_now + timedelta(seconds=int(settings.sale_handoff_sla_seconds))
    row.is_night_shift_queued = False
    row.updated_at = cur_now
    ser = serialize_assignment(row) or {}
    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="web_inbox_assign",
        payload={
            "conversation_id": conv.id,
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
            **ser,
        },
        commit=True,
        defer_broadcast=True,
    )
    db.refresh(row)
    return row


def record_ai_first_responder(db: Session, conversation_id: str) -> None:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    row = db.get(ConversationAssignment, conversation_id)
    now = utcnow()
    if row is None:
        row = ConversationAssignment(
            conversation_id=conversation_id,
            first_responder_type="AI",
            updated_at=now,
        )
        db.add(row)
    elif not row.first_responder_type:
        row.first_responder_type = "AI"
        row.updated_at = now
    db.flush()


def record_human_send_attribution(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    approved_ai_draft: bool = False,
    now: datetime | None = None,
) -> None:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    row = db.get(ConversationAssignment, conv.id)
    if row is None:
        row = ConversationAssignment(
            conversation_id=conv.id,
            assigned_user_id=principal.user_id,
            assigned_display_name=principal.display_name,
            assignment_reason="manual_takeover",
            assigned_at=cur_now,
            first_responder_type="SALE",
            updated_at=cur_now,
        )
        db.add(row)
    if not row.assigned_user_id:
        row.assigned_user_id = principal.user_id
        row.assigned_display_name = principal.display_name
        row.assignment_reason = row.assignment_reason or "manual_takeover"
        row.assigned_at = row.assigned_at or cur_now
    if row.first_human_response_at is None:
        row.first_human_response_at = cur_now
    if not row.first_responder_type:
        row.first_responder_type = "SALE"
    row.is_night_shift_queued = False
    row.sla_deadline_at = None
    row.human_message_count = int(row.human_message_count or 0) + 1
    if approved_ai_draft:
        row.ai_draft_approved_count = int(row.ai_draft_approved_count or 0) + 1
    row.updated_at = cur_now
    db.flush()


def capture_ai_draft_feedback_on_send(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    sent_text: str,
    approved_verbatim: bool,
    prior_ai_draft_text: str | None,
) -> DeskDraftLearningCandidate | None:
    """Capture PII-redacted AI draft vs Sale sent text for KPI & reviewable WON exemplar learning."""
    from app.ai.client import redact_pii, strip_historical_prices
    from app.core.desk_sync import ensure_desk_sync_tables

    draft_clean = (prior_ai_draft_text or "").strip()
    sent_clean = (sent_text or "").strip()
    if not draft_clean or not sent_clean:
        return None
    ensure_desk_sync_tables(db)
    latest_cust = db.execute(
        select(Message)
        .where(
            Message.conversation_id == conv.id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    cust_raw = (latest_cust.content_text or "").strip() if latest_cust else ""
    safe_cust = strip_historical_prices(redact_pii(cust_raw))[:1000] if cust_raw else ""
    safe_draft = strip_historical_prices(redact_pii(draft_clean))[:1500]
    safe_sent = strip_historical_prices(redact_pii(sent_clean))[:1500]
    persona_id = "ALL"
    if not principal.is_master_token:
        user_row = db.get(DeskUser, principal.user_id)
        if user_row is not None and (user_row.persona_id or "").strip():
            persona_id = user_row.persona_id.strip()[:32]
    is_verbatim = bool(approved_verbatim) or (draft_clean == sent_clean)
    cand = DeskDraftLearningCandidate(
        id=f"dlc_{uuid.uuid4().hex[:14]}",
        conversation_id=conv.id,
        sale_user_id=principal.user_id,
        sale_display_name=principal.display_name,
        persona_id=persona_id,
        was_verbatim=is_verbatim,
        redacted_customer_text=safe_cust,
        redacted_ai_draft_text=safe_draft,
        redacted_final_sent_text=safe_sent,
        created_at=utcnow(),
    )
    db.add(cand)
    db.flush()
    return cand


def _stage_won_draft_edit_exemplars(db: Session, conversation_id: str) -> int:
    """Quarantine edited AI draft sends from WON deals as unapproved `DRAFT_EDIT_WON` KB candidates."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from app.autosale.semantic_memory import _build_sparse_vector
    from app.core.models import KBExample

    cands = (
        db.execute(
            select(DeskDraftLearningCandidate).where(
                DeskDraftLearningCandidate.conversation_id == conversation_id,
                DeskDraftLearningCandidate.was_verbatim.is_(False),
                DeskDraftLearningCandidate.staged_kb_example_id.is_(None),
            )
        )
        .scalars()
        .all()
    )
    staged = 0
    insert_fn = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    for cand in cands:
        q_txt = (cand.redacted_customer_text or "").strip()
        a_txt = (cand.redacted_final_sent_text or "").strip()
        if not q_txt or not a_txt:
            continue
        persona = (cand.persona_id or "ALL").strip() or "ALL"
        digest = hashlib.sha256(f"{persona}|{q_txt}|{a_txt}".casefold().encode("utf-8")).hexdigest()[:36]
        kb_id = f"editwon_{digest}"
        vec_json = json.dumps(_build_sparse_vector(f"{q_txt} {a_txt}"), ensure_ascii=False)
        db.execute(
            insert_fn(KBExample)
            .values(
                id=kb_id,
                persona_id=persona,
                category="DRAFT_EDIT_WON",
                is_approved=False,
                approved_by=None,
                customer_question=q_txt[:1000],
                sale_answer=a_txt[:1500],
                keywords_json=json.dumps([f"source:{cand.id}"], ensure_ascii=False),
                embedding_json=vec_json,
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        cand.staged_kb_example_id = kb_id
        staged += 1
    if staged:
        db.flush()
    return staged


def record_outcome_attribution(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    outcome: str,
) -> None:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    if outcome not in ("WON", "LOST"):
        return
    row = db.get(ConversationAssignment, conv.id)
    now = utcnow()
    if row is None:
        row = ConversationAssignment(
            conversation_id=conv.id,
            assigned_user_id=principal.user_id,
            assigned_display_name=principal.display_name,
            closed_by_user_id=principal.user_id,
            updated_at=now,
        )
        db.add(row)
    else:
        row.closed_by_user_id = principal.user_id
        row.updated_at = now
    db.flush()
    if outcome == "WON":
        _stage_won_draft_edit_exemplars(db, conv.id)


def compute_team_kpi_report(db: Session) -> dict[str, Any]:
    from app.core.desk_sync import ensure_desk_sync_tables
    from app.core.models import KBExample

    ensure_desk_sync_tables(db)
    users = db.execute(select(DeskUser).order_by(DeskUser.username.asc())).scalars().all()
    user_map = {u.id: u for u in users}
    rows = db.execute(
        select(ConversationAssignment, Conversation).join(
            Conversation, Conversation.id == ConversationAssignment.conversation_id
        )
    ).all()
    edited_rows = db.execute(
        select(
            DeskDraftLearningCandidate.sale_user_id,
            DeskDraftLearningCandidate.sale_display_name,
            func.count(DeskDraftLearningCandidate.id),
        )
        .where(DeskDraftLearningCandidate.was_verbatim.is_(False))
        .group_by(DeskDraftLearningCandidate.sale_user_id, DeskDraftLearningCandidate.sale_display_name)
    ).all()
    pending_won_candidates = int(
        db.query(func.count(KBExample.id))
        .filter(
            KBExample.category == "DRAFT_EDIT_WON",
            KBExample.is_approved.is_(False),
            KBExample.approved_by.is_(None),
        )
        .scalar()
        or 0
    )

    ai_first_count = 0
    night_queued_count = 0
    per_sale: dict[str, dict[str, Any]] = {}

    def _bucket(uid: str, name: str) -> dict[str, Any]:
        if uid not in per_sale:
            u = user_map.get(uid)
            per_sale[uid] = {
                "user_id": uid,
                "display_name": (u.display_name if u else name) or uid,
                "availability_status": u.availability_status if u else "OFFLINE",
                "assigned_count": 0,
                "human_messages": 0,
                "ai_drafts_approved": 0,
                "ai_drafts_edited": 0,
                "won_count": 0,
                "lost_count": 0,
                "sla_reassigned_out_count": 0,
                "response_seconds": [],
            }
        return per_sale[uid]

    for a, conv in rows:
        if a.first_responder_type == "AI":
            ai_first_count += 1
        if a.is_night_shift_queued:
            night_queued_count += 1
        if a.assigned_user_id:
            b = _bucket(a.assigned_user_id, a.assigned_display_name)
            b["assigned_count"] += 1
            b["human_messages"] += int(a.human_message_count or 0)
            b["ai_drafts_approved"] += int(a.ai_draft_approved_count or 0)
            b["sla_reassigned_out_count"] += int(a.reassigned_count or 0)
            if a.assigned_at and a.first_human_response_at:
                delta = (_as_utc(a.first_human_response_at) - _as_utc(a.assigned_at)).total_seconds()  # type: ignore[operator]
                if delta >= 0:
                    b["response_seconds"].append(delta)
        if a.closed_by_user_id:
            cb = _bucket(a.closed_by_user_id, a.assigned_display_name)
            if conv.lead_outcome == "WON":
                cb["won_count"] += 1
            elif conv.lead_outcome == "LOST":
                cb["lost_count"] += 1

    for uid, name, cnt in edited_rows:
        if uid:
            eb = _bucket(str(uid), str(name or ""))
            eb["ai_drafts_edited"] += int(cnt or 0)

    sales_summary: list[dict[str, Any]] = []
    for item in per_sale.values():
        secs = sorted(item.pop("response_seconds"))
        if secs:
            item["median_response_seconds"] = round(secs[len(secs) // 2], 1)
            p95_idx = min(len(secs) - 1, max(0, math.ceil(0.95 * len(secs)) - 1))
            item["p95_response_seconds"] = round(secs[p95_idx], 1)
        else:
            item["median_response_seconds"] = None
            item["p95_response_seconds"] = None
        total_drafts = int(item["ai_drafts_approved"]) + int(item["ai_drafts_edited"])
        item["ai_draft_verbatim_rate"] = (
            round(int(item["ai_drafts_approved"]) / total_drafts, 3) if total_drafts > 0 else None
        )
        sales_summary.append(item)
    sales_summary.sort(key=lambda x: (-x["won_count"], -x["assigned_count"], x["display_name"]))

    return {
        "ok": True,
        "ai_first_responder_count": ai_first_count,
        "night_shift_queued_count": night_queued_count,
        "online_sales_count": len(get_online_eligible_sales(db)),
        "pending_won_exemplar_candidates_count": pending_won_candidates,
        "sales": sales_summary,
    }


# --- Step 3: One-Time Minted Token Box & Persisted Multi-Sale Runtime Policy ---

_MINTED_TOKEN_LOCK = threading.Lock()
_MINTED_TOKENS: dict[str, dict[str, Any]] = {}
MULTISALE_POLICY_FLAG_KEY = "DESK_MULTISALE_POLICY_JSON"


def stash_one_time_minted_token(
    *,
    username: str,
    display_name: str,
    raw_token: str,
    device_label: str = "Desk",
    ttl_seconds: float = 60.0,
) -> str:
    """Stash a newly minted `ctk_...` token briefly under an opaque nonce (never in redirect URLs)."""
    nonce = secrets.token_urlsafe(18)
    now_mono = time.monotonic()
    with _MINTED_TOKEN_LOCK:
        expired = [k for k, v in _MINTED_TOKENS.items() if float(v.get("expires_mono", 0.0)) <= now_mono]
        for k in expired:
            _MINTED_TOKENS.pop(k, None)
        _MINTED_TOKENS[nonce] = {
            "username": username,
            "display_name": display_name,
            "device_label": device_label,
            "token": raw_token,
            "expires_mono": now_mono + max(5.0, float(ttl_seconds)),
        }
    return nonce


def pop_one_time_minted_token(nonce: str | None) -> dict[str, str] | None:
    """Read and permanently delete a stashed one-time minted token."""
    clean = (nonce or "").strip()
    if not clean:
        return None
    now_mono = time.monotonic()
    with _MINTED_TOKEN_LOCK:
        entry = _MINTED_TOKENS.pop(clean, None)
    if entry is None or float(entry.get("expires_mono", 0.0)) <= now_mono:
        return None
    return {
        "username": str(entry.get("username") or ""),
        "display_name": str(entry.get("display_name") or ""),
        "device_label": str(entry.get("device_label") or ""),
        "token": str(entry.get("token") or ""),
    }


def save_multisale_runtime_policy(
    db: Session,
    *,
    night_shift_enabled: bool,
    start_hour_vn: int,
    end_hour_vn: int,
    sla_seconds: int,
) -> dict[str, Any]:
    """Persist multi-sale night-shift & SLA routing policy in `SystemFlag` and update in-memory settings."""
    from app.core.models import SystemFlag

    clean_start = max(0, min(23, int(start_hour_vn)))
    clean_end = max(1, min(24, int(end_hour_vn)))
    clean_sla = max(30, min(3600, int(sla_seconds)))
    policy: dict[str, Any] = {
        "night_shift_autopilot_enabled": bool(night_shift_enabled),
        "shop_work_start_hour_vn": clean_start,
        "shop_work_end_hour_vn": clean_end,
        "sale_handoff_sla_seconds": clean_sla,
    }
    row = db.get(SystemFlag, MULTISALE_POLICY_FLAG_KEY)
    now = utcnow()
    if row is None:
        db.add(
            SystemFlag(
                key=MULTISALE_POLICY_FLAG_KEY,
                value=json.dumps(policy, ensure_ascii=False),
                updated_at=now,
            )
        )
    else:
        row.value = json.dumps(policy, ensure_ascii=False)
        row.updated_at = now
    db.commit()

    settings.night_shift_autopilot_enabled = policy["night_shift_autopilot_enabled"]
    settings.shop_work_start_hour_vn = policy["shop_work_start_hour_vn"]
    settings.shop_work_end_hour_vn = policy["shop_work_end_hour_vn"]
    settings.sale_handoff_sla_seconds = policy["sale_handoff_sla_seconds"]
    return policy


def load_multisale_runtime_policy(db: Session) -> dict[str, Any] | None:
    """Restore persisted multi-sale night-shift & SLA routing policy into in-memory `settings` if present."""
    from app.core.models import SystemFlag

    row = db.get(SystemFlag, MULTISALE_POLICY_FLAG_KEY)
    if row is None or not row.value:
        return None
    try:
        data = json.loads(row.value)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if "night_shift_autopilot_enabled" in data:
        settings.night_shift_autopilot_enabled = bool(data["night_shift_autopilot_enabled"])
    if "shop_work_start_hour_vn" in data:
        settings.shop_work_start_hour_vn = max(0, min(23, int(data["shop_work_start_hour_vn"])))
    if "shop_work_end_hour_vn" in data:
        settings.shop_work_end_hour_vn = max(1, min(24, int(data["shop_work_end_hour_vn"])))
    if "sale_handoff_sla_seconds" in data:
        settings.sale_handoff_sla_seconds = max(30, min(3600, int(data["sale_handoff_sla_seconds"])))
    return data
