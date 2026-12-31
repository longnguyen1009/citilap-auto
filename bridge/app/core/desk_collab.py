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
import statistics
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, delete, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import settings
from app.core.desk_sync import DeskSyncBase, record_desk_sync_event
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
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
VALID_DESK_PERMISSIONS = (
    "view",
    "send",
    "view_phone",
    "lookup_phone",
    "read_attachments",
    "assign",
    "ai",
    "admin",
    "export",
)
VALID_ACCOUNT_SCOPE_MODES = ("LEGACY_UNRESTRICTED", "EXPLICIT")
VALID_AVAILABILITY_STATUSES = ("ONLINE", "BUSY_AT_COUNTER", "OFFLINE")
VALID_PRESENCE_STATES = ("viewing", "typing", "idle")
PRESENCE_TTL_SECONDS = 45.0
TYPING_TTL_SECONDS = 5.0
ONLINE_SESSION_MAX_AGE_SECONDS = 45
STICKY_OWNERSHIP_DAYS = 30
VN_TZ = timezone(timedelta(hours=7))

_USERNAME_RE = re.compile(r"^[a-z0-9_.-]{2,48}$")
_VN_PHONE_RE = re.compile(r"(?:\+?84|0)(?:3|5|7|8|9)[0-9]{8}")
_MASK_PHONE_RE = re.compile(r"(?<!\d)(?:\+?84[\s.-]*|0)(?:3|5|7|8|9)(?:[\s.-]*\d){8}(?!\d)")


class TakeoverConflictError(RuntimeError):
    """Raised when a versioned claim/assignment loses a concurrent race or has a stale version."""


def default_permissions_for_role(role: str) -> dict[str, bool]:
    clean = (role or "SALE").strip().upper()
    if clean in ("OWNER", "ADMIN"):
        return {k: True for k in VALID_DESK_PERMISSIONS}
    return {
        "view": True,
        "send": True,
        "view_phone": True,
        "lookup_phone": False,
        "read_attachments": True,
        "assign": True,
        "ai": True,
        "admin": False,
        "export": False,
    }


def empty_permissions() -> dict[str, bool]:
    return {k: False for k in VALID_DESK_PERMISSIONS}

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


class DeskUserPolicy(DeskSyncBase):
    """Explicit per-user RBAC permission grants & account scope mode (non-destructive companion table)."""

    __tablename__ = "desk_user_policies"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    permissions_json: Mapped[str] = mapped_column(Text, default="{}")
    account_scope_mode: Mapped[str] = mapped_column(String(24), default="LEGACY_UNRESTRICTED")
    policy_version: Mapped[int] = mapped_column(Integer, default=1)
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


class DeskSaleToken(DeskSyncBase):
    __tablename__ = "desk_sale_tokens"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)


def reveal_sale_token(db: Session, session_id: str) -> str | None:
    from app.connectors.secrets_store import decrypt_secret

    row = db.execute(
        select(DeskSaleToken.ciphertext, DeskSession.token_sha256)
        .join(DeskSession, DeskSession.id == DeskSaleToken.session_id)
        .join(DeskUser, DeskUser.id == DeskSession.user_id)
        .where(DeskSession.id == session_id, DeskSession.revoked_at.is_(None),
               DeskUser.is_active.is_(True), DeskUser.role == "SALE")
    ).one_or_none()
    if row is None or not row.ciphertext.startswith("enc:"):
        return None
    try:
        token = decrypt_secret(row.ciphertext)
    except (OSError, ValueError):
        return None
    if not token.startswith("ctk_") or not hmac.compare_digest(hash_desk_token(token), row.token_sha256):
        return None
    return token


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


class DeskSavedView(DeskSyncBase):
    """Saved Inbox filter views scoped per authenticated Sale + server origin."""

    __tablename__ = "desk_saved_views"
    __table_args__ = (
        Index("ix_desk_saved_views_user_origin", "user_id", "server_origin"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    server_origin: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str] = mapped_column(String(80))
    filters_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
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
    account_scope_restricted: bool = False
    permissions: dict[str, bool] = field(default_factory=lambda: default_permissions_for_role("OWNER"))
    policy_version: int = 1
    grants_fingerprint: str = ""

    def has_permission(self, permission: str) -> bool:
        if self.is_master_token:
            return True
        return bool(self.permissions.get(permission, False))

    def can_access_account(self, account_id: str | None) -> bool:
        if self.is_master_token:
            return True
        if not self.account_scope_restricted:
            return True
        clean_acc = (account_id or "").strip()
        return bool(clean_acc and clean_acc in self.allowed_account_ids)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "is_master_token": self.is_master_token,
            "availability_status": self.availability_status,
            "allowed_account_ids": list(self.allowed_account_ids),
            "account_scope_mode": "EXPLICIT" if self.account_scope_restricted else "LEGACY_UNRESTRICTED",
            "permissions": {k: self.has_permission(k) for k in VALID_DESK_PERMISSIONS},
            "policy_version": int(self.policy_version),
            "grants_fingerprint": self.grants_fingerprint,
        }


def compute_grants_fingerprint(
    *,
    user_id: str,
    role: str,
    account_scope_restricted: bool,
    allowed_account_ids: tuple[str, ...],
    permissions: dict[str, bool],
    policy_version: int,
) -> str:
    canonical = json.dumps(
        {
            "u": user_id,
            "r": role,
            "s": bool(account_scope_restricted),
            "a": sorted(allowed_account_ids),
            "p": {k: bool(permissions.get(k, False)) for k in VALID_DESK_PERMISSIONS},
            "v": int(policy_version),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def hash_desk_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def parse_allowed_accounts_strict(raw_json: str | None) -> tuple[tuple[str, ...], bool]:
    """Parse `allowed_accounts_json` strictly.

    Returns `(account_ids, is_malformed)`. Malformed JSON, non-list values,
    empty strings, or non-string entries set `is_malformed=True` so callers
    fail closed and NEVER widen malformed grants.
    """
    if raw_json is None:
        return (), False
    if not isinstance(raw_json, str) or not raw_json.strip():
        return (), True
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return (), True
    if not isinstance(parsed, list):
        return (), True
    out: list[str] = []
    for item in parsed:
        if not isinstance(item, str) or not item.strip():
            return (), True
        out.append(item.strip())
    return tuple(dict.fromkeys(out)), False


def parse_allowed_accounts(raw_json: str | None) -> tuple[str, ...]:
    ids, is_malformed = parse_allowed_accounts_strict(raw_json)
    return () if is_malformed else ids


def parse_permissions_strict(
    raw_json: str | None,
    *,
    role: str,
    has_policy_row: bool,
) -> tuple[dict[str, bool], bool]:
    """Parse explicit permission grants strictly; malformed JSON fails closed to all-False."""
    if not has_policy_row:
        return default_permissions_for_role(role), False
    if not isinstance(raw_json, str) or not raw_json.strip():
        return empty_permissions(), True
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return empty_permissions(), True
    if not isinstance(parsed, dict):
        return empty_permissions(), True
    out = empty_permissions()
    for key, val in parsed.items():
        if key not in VALID_DESK_PERMISSIONS:
            return empty_permissions(), True
        if not isinstance(val, bool):
            return empty_permissions(), True
        out[key] = val
    return out, False


def resolve_user_effective_grants(
    user_row: DeskUser,
    policy_row: DeskUserPolicy | None,
) -> tuple[tuple[str, ...], bool, dict[str, bool], int]:
    """Compute `(allowed_account_ids, account_scope_restricted, permissions, policy_version)` fail-closed."""
    role = user_row.role if user_row.role in VALID_DESK_ROLES else "SALE"
    allowed_ids, accounts_malformed = parse_allowed_accounts_strict(user_row.allowed_accounts_json)
    has_policy = policy_row is not None
    scope_mode = (
        str(policy_row.account_scope_mode or "").strip().upper()
        if policy_row is not None
        else "LEGACY_UNRESTRICTED"
    )
    scope_mode_malformed = has_policy and scope_mode not in VALID_ACCOUNT_SCOPE_MODES
    perms, perms_malformed = parse_permissions_strict(
        policy_row.permissions_json if policy_row is not None else None,
        role=role,
        has_policy_row=has_policy,
    )
    if accounts_malformed or scope_mode_malformed:
        allowed_ids = ()
        account_scope_restricted = True
    elif scope_mode == "EXPLICIT":
        account_scope_restricted = True
    else:
        account_scope_restricted = bool(allowed_ids)

    if role == "SALE":
        perms["admin"] = False
    if perms_malformed:
        perms = empty_permissions()
    policy_version = int(policy_row.policy_version or 1) if policy_row is not None else 1
    return allowed_ids, account_scope_restricted, perms, policy_version


def build_principal_from_user(
    user_row: DeskUser,
    policy_row: DeskUserPolicy | None,
    *,
    auth_kind: str,
    session_id: str | None = None,
) -> DeskPrincipal:
    role = user_row.role if user_row.role in VALID_DESK_ROLES else "SALE"
    allowed_ids, restricted, perms, policy_version = resolve_user_effective_grants(user_row, policy_row)
    fp = compute_grants_fingerprint(
        user_id=user_row.id,
        role=role,
        account_scope_restricted=restricted,
        allowed_account_ids=allowed_ids,
        permissions=perms,
        policy_version=policy_version,
    )
    return DeskPrincipal(
        user_id=user_row.id,
        username=user_row.username,
        display_name=user_row.display_name,
        role=role,
        auth_kind=auth_kind,
        is_master_token=False,
        session_id=session_id,
        availability_status=(
            user_row.availability_status
            if user_row.availability_status in VALID_AVAILABILITY_STATUSES
            else "ONLINE"
        ),
        allowed_account_ids=allowed_ids,
        account_scope_restricted=restricted,
        permissions=perms,
        policy_version=policy_version,
        grants_fingerprint=fp,
    )


def mask_phone_numbers(text: str) -> str:
    if not text:
        return ""
    return _MASK_PHONE_RE.sub("[SĐT đã ẩn]", text)


def is_phone_like_query(q: str) -> bool:
    digits = re.sub(r"\D+", "", q or "")
    return len(digits) >= 7


def _redact_phone_in_payload(obj: Any) -> Any:
    if isinstance(obj, str):
        return mask_phone_numbers(obj)
    if isinstance(obj, list):
        return [_redact_phone_in_payload(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_phone_in_payload(v) for k, v in obj.items()}
    return obj


def _strip_sensitive_sync_fields(data: dict[str, Any], principal: DeskPrincipal) -> dict[str, Any]:
    from app.autosale.inbox_media import public_media_fields

    out = public_media_fields(data)
    if not principal.has_permission("ai"):
        for k in ("ai_draft_text", "ai_activity"):
            if k in out:
                out[k] = "" if k == "ai_draft_text" else None
    if not principal.has_permission("read_attachments"):
        from app.autosale.inbox_media import restricted_text

        out.pop("sender_avatar_url", None)
        for key in ("content_text", "caption_text", "last_message_text"):
            if isinstance(out.get(key), str):
                out[key] = restricted_text(out[key], False)
        for k in ("media_urls", "attachments"):
            if k in out:
                out[k] = []
        for k in ("asset_id", "desk_url", "thumb_url", "thumbnail_url", "url", "call_metadata"):
            if k in out:
                out[k] = None
        if isinstance(out.get("media_metadata"), dict):
            safe_mm = {
                mk: mv
                for mk, mv in out["media_metadata"].items()
                if mk in ("duration_seconds", "width", "height", "size_bytes", "album_count", "mime_type")
            }
            out["media_metadata"] = safe_mm or None
        if isinstance(out.get("reply_to"), dict):
            safe_rt: dict[str, Any] = {}
            for rk in ("id", "external_msg_id", "sender_name", "content_kind", "is_recalled", "preview_only"):
                if rk in out["reply_to"]:
                    safe_rt[rk] = out["reply_to"][rk]
            if isinstance(out["reply_to"].get("content_text"), str):
                safe_rt["content_text"] = restricted_text(out["reply_to"]["content_text"], False)
            if safe_rt.get("preview_only") is True and not str(safe_rt.get("content_text") or "").strip():
                out["reply_to"] = None
            else:
                out["reply_to"] = safe_rt if safe_rt else None
        elif "reply_to" in out and out["reply_to"] is not None:
            if not isinstance(out["reply_to"], str):
                out["reply_to"] = None
    if not principal.has_permission("view_phone"):
        if isinstance(out.get("media_metadata"), dict) and isinstance(
            out["media_metadata"].get("album_layout"), dict
        ):
            aid = str(out["media_metadata"]["album_layout"].get("id") or "")
            if mask_phone_numbers(aid) != aid:
                mm_copy = dict(out["media_metadata"])
                mm_copy.pop("album_layout", None)
                out["media_metadata"] = mm_copy or None
        out = _redact_phone_in_payload(out)
    return out


def filter_and_sanitize_sync_event_for_principal(
    db: Session | None,
    ev: dict[str, Any],
    principal: DeskPrincipal,
) -> dict[str, Any] | None:
    """Enforce strict account scoping (including account-less events) and field redaction on sync/SSE events."""
    if not principal.has_permission("view"):
        return None
    if ev.get("event_type") == "auth.changed" or ev.get("source") == "desk_auth_change":
        return None
    if principal.account_scope_restricted:
        acc_id = str(ev.get("account_id") or "").strip()
        if not acc_id:
            conv_id = str(ev.get("conversation_id") or ev.get("conv_id") or "").strip()
            if conv_id and db is not None:
                conv_acc = db.scalar(select(Conversation.account_id).where(Conversation.id == conv_id))
                acc_id = str(conv_acc or "").strip()
        if not acc_id or not principal.can_access_account(acc_id):
            return None
    if ev.get("event_type") == "read_watermark.updated":
        payload = ev.get("data") or {}
        reader = payload.get("reader_user_id") if isinstance(payload, dict) else None
        if reader != (None if principal.is_master_token else principal.user_id):
            return None
    sanitized = dict(ev)
    if isinstance(sanitized.get("data"), dict):
        sanitized["data"] = _strip_sensitive_sync_fields(sanitized["data"], principal)
    return sanitized


def serialize_desk_user(
    user: DeskUser,
    *,
    sessions: list[DeskSession] | None = None,
    policy: DeskUserPolicy | None = None,
) -> dict[str, Any]:
    allowed_ids, restricted, perms, policy_version = resolve_user_effective_grants(user, policy)
    out: dict[str, Any] = {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "persona_id": user.persona_id,
        "availability_status": user.availability_status,
        "allowed_account_ids": list(allowed_ids),
        "account_scope_mode": "EXPLICIT" if restricted else "LEGACY_UNRESTRICTED",
        "permissions": dict(perms),
        "policy_version": int(policy_version),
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

    def _master_principal(kind: str) -> DeskPrincipal:
        perms = default_permissions_for_role("OWNER")
        fp = compute_grants_fingerprint(
            user_id="usr_master_owner",
            role="OWNER",
            account_scope_restricted=False,
            allowed_account_ids=(),
            permissions=perms,
            policy_version=1,
        )
        return DeskPrincipal(
            user_id="usr_master_owner",
            username=settings.admin_username,
            display_name="Chủ shop",
            role="OWNER",
            auth_kind=kind,
            is_master_token=True,
            account_scope_restricted=False,
            permissions=perms,
            policy_version=1,
            grants_fingerprint=fp,
        )

    x_token = request.headers.get("X-Admin-Token")
    if x_token and hmac.compare_digest(x_token.strip(), secret):
        if is_mutation:
            verify_same_origin(request)
        return _master_principal("header_token")

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer = auth_header[len("Bearer ") :].strip()
        if bearer and hmac.compare_digest(bearer, secret):
            if is_mutation:
                verify_same_origin(request)
            return _master_principal("bearer_token")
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
            return _master_principal("basic")

    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if is_valid_session_cookie(session_cookie, secret):
        if is_mutation:
            verify_same_origin(request)
            verify_admin_form_csrf(request, None)
        return _master_principal("session_cookie")

    from app.api.auth import SALE_SESSION_COOKIE_NAME, parse_sale_session_cookie

    sale_cookie = request.cookies.get(SALE_SESSION_COOKIE_NAME)
    sale_session_id = parse_sale_session_cookie(sale_cookie, secret)
    if sale_session_id:
        from app.core.desk_sync import ensure_desk_sync_tables

        ensure_desk_sync_tables(db)
        row = db.execute(
            select(DeskSession, DeskUser)
            .join(DeskUser, DeskUser.id == DeskSession.user_id)
            .where(
                DeskSession.id == sale_session_id,
                DeskSession.revoked_at.is_(None),
                DeskUser.is_active.is_(True),
            )
            .execution_options(populate_existing=True)
        ).first()
        if row is not None:
            if is_mutation:
                verify_same_origin(request)
                verify_admin_form_csrf(request, None)
            sess_row, user_row = row
            now = utcnow()
            last_seen = _as_utc(sess_row.last_seen_at)
            if last_seen is None or (now - last_seen).total_seconds() >= 15:
                sess_row.last_seen_at = now
                try:
                    db.commit()
                except Exception:
                    db.rollback()
            policy_row = db.get(DeskUserPolicy, user_row.id, populate_existing=True)
            return build_principal_from_user(
                user_row,
                policy_row,
                auth_kind="desk_sale_cookie",
                session_id=sess_row.id,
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
            .execution_options(populate_existing=True)
        ).first()
        if row is not None:
            if is_mutation:
                verify_same_origin(request)
            sess_row, user_row = row
            now = utcnow()
            last_seen = _as_utc(sess_row.last_seen_at)
            if last_seen is None or (now - last_seen).total_seconds() >= 15:
                sess_row.last_seen_at = now
                try:
                    db.commit()
                except Exception:
                    db.rollback()
            policy_row = db.get(DeskUserPolicy, user_row.id, populate_existing=True)
            return build_principal_from_user(
                user_row,
                policy_row,
                auth_kind=f"desk_{tok_kind}",
                session_id=sess_row.id,
            )

    raise HTTPException(
        status_code=401,
        detail="ADMIN_AUTH_REQUIRED",
        headers={"WWW-Authenticate": 'Basic realm="CitiLap Bridge Admin"'},
    )


def revalidate_desk_principal(db: Session, principal: DeskPrincipal) -> DeskPrincipal | None:
    """Re-verify an authenticated principal against live DB state (for long-lived SSE streams)."""
    if principal.is_master_token:
        if not settings.admin_api_token.strip():
            return None
        return principal
    if not principal.session_id:
        return None
    # Authentication already requires the Desk schema. Re-read grants on every
    # frame without probing or creating tables on this read-only path.
    row = db.execute(
        select(DeskSession, DeskUser)
        .join(DeskUser, DeskUser.id == DeskSession.user_id)
        .where(
            DeskSession.id == principal.session_id,
            DeskSession.revoked_at.is_(None),
            DeskUser.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    ).first()
    if row is None:
        return None
    sess_row, user_row = row
    policy_row = db.get(DeskUserPolicy, user_row.id, populate_existing=True)
    return build_principal_from_user(
        user_row,
        policy_row,
        auth_kind=principal.auth_kind,
        session_id=sess_row.id,
    )


def ensure_principal_permission(principal: DeskPrincipal, permission: str) -> None:
    if not principal.has_permission(permission):
        raise HTTPException(status_code=403, detail=f"PERMISSION_DENIED:{permission}")


def ensure_principal_account_access(principal: DeskPrincipal, account_id: str | None) -> None:
    if not principal.can_access_account(account_id):
        raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")


def resolve_web_inbox_principal(request: Request, db: Session) -> DeskPrincipal:
    """Authenticate Master Admin or Desk Sale session for Web `/inbox` and verify `view` permission."""
    principal = authenticate_desk_principal(request, db, is_mutation=False)
    ensure_principal_permission(principal, "view")
    return principal


def get_authorized_conversation_for_principal(
    db: Session,
    principal: DeskPrincipal,
    conversation_id: str,
    *,
    with_for_update: bool = False,
    populate_existing: bool = False,
) -> Conversation:
    """Load a conversation and enforce account scope without leaking existence (403 vs 404)."""
    conv = db.get(
        Conversation,
        conversation_id,
        with_for_update=with_for_update,
        populate_existing=populate_existing,
    )
    if conv is None:
        if principal.account_scope_restricted:
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")
        raise HTTPException(status_code=404, detail="Conversation not found")
    ensure_principal_account_access(principal, conv.account_id)
    return conv


_SEND_CAPABILITY_KEYS = (
    "send_text",
    "send_media",
    "send_image",
    "send_file",
    "spec_card",
    "private_reply",
    "approve_draft",
    "quote",
    "reaction",
)


def apply_principal_capabilities_to_contract(
    contract: dict[str, Any],
    principal: DeskPrincipal,
) -> dict[str, Any]:
    """Gate displayed thread capabilities strictly by principal's explicit permissions."""
    caps = dict(contract.get("capabilities") or {})
    updated = dict(contract)
    if not principal.has_permission("send"):
        for key in _SEND_CAPABILITY_KEYS:
            caps[key] = False
        if not str(updated.get("send_block_reason") or "").strip():
            updated["send_block_reason"] = "Tài khoản không có quyền gửi tin."
    if not principal.has_permission("ai"):
        caps["approve_draft"] = False
    if not principal.has_permission("read_attachments"):
        for key in ("send_media", "send_image", "send_file"):
            caps[key] = False
    updated["capabilities"] = caps
    return updated


def require_desk_owner_or_admin(principal: DeskPrincipal) -> None:
    if not principal.has_permission("admin"):
        raise HTTPException(status_code=403, detail="FORBIDDEN_ROLE")


def is_unrestricted_owner(principal: DeskPrincipal) -> bool:
    if principal.is_master_token:
        return True
    return (
        principal.role == "OWNER"
        and not principal.account_scope_restricted
        and all(principal.has_permission(k) for k in VALID_DESK_PERMISSIONS)
    )


def ensure_can_manage_desk_target(
    actor: DeskPrincipal,
    *,
    target_user: DeskUser | None = None,
    target_policy: DeskUserPolicy | None = None,
    target_role: str | None = None,
    requested_allowed_accounts: list[str] | None = None,
    requested_explicit_scope: bool | None = None,
    requested_permissions: dict[str, bool] | None = None,
    is_self_policy_mutation: bool = False,
) -> None:
    """Enforce strict non-escalation and account-scope bounds on admin user/session/policy mutations."""
    require_desk_owner_or_admin(actor)
    if is_unrestricted_owner(actor):
        return

    if is_self_policy_mutation:
        raise HTTPException(status_code=403, detail="FORBIDDEN_SELF_POLICY_MUTATION")

    clean_req_role = (target_role or "").strip().upper() if target_role is not None else ""
    if clean_req_role == "OWNER":
        raise HTTPException(status_code=403, detail="FORBIDDEN_OWNER_MANAGEMENT")
    if target_user is not None and (target_user.role or "").strip().upper() == "OWNER":
        raise HTTPException(status_code=403, detail="FORBIDDEN_OWNER_MANAGEMENT")

    actor_allowed = set(actor.allowed_account_ids)
    if target_user is not None and actor.account_scope_restricted:
        t_allowed, t_restricted, _, _ = resolve_user_effective_grants(target_user, target_policy)
        if not t_restricted or not set(t_allowed).issubset(actor_allowed):
            raise HTTPException(status_code=403, detail="ACCOUNT_FORBIDDEN")

    if actor.account_scope_restricted:
        if requested_explicit_scope is False:
            raise HTTPException(status_code=403, detail="FORBIDDEN_SCOPE_ESCALATION")
        if requested_allowed_accounts is not None:
            req_clean = [str(a).strip() for a in requested_allowed_accounts if str(a).strip()]
            if any(a not in actor_allowed for a in req_clean):
                raise HTTPException(status_code=403, detail="FORBIDDEN_SCOPE_ESCALATION")
            if not req_clean and requested_explicit_scope is not True:
                raise HTTPException(status_code=403, detail="FORBIDDEN_SCOPE_ESCALATION")
        elif target_user is None and requested_explicit_scope is not True:
            raise HTTPException(status_code=403, detail="FORBIDDEN_SCOPE_ESCALATION")

    effective_perms: dict[str, bool] | None = None
    if requested_permissions is not None:
        effective_perms = {k: bool(v) for k, v in requested_permissions.items()}
    elif target_user is None:
        effective_perms = default_permissions_for_role(clean_req_role or "SALE")

    if effective_perms is not None:
        for perm_key, granted in effective_perms.items():
            if granted and not actor.has_permission(perm_key):
                raise HTTPException(status_code=403, detail=f"FORBIDDEN_PERMISSION_ESCALATION:{perm_key}")


def resolve_effective_sender_name(principal: DeskPrincipal, requested_name: str | None, fallback: str = "Sale") -> str:
    """Master tokens keep payload sender names for legacy compatibility; Sale tokens are server-authoritative."""
    if not principal.is_master_token:
        clean_auth = re.sub(r"[:|\r\n]+", " ", (principal.display_name or principal.username).strip())[:48]
        return clean_auth or fallback
    clean_req = re.sub(r"[:|\r\n]+", " ", (requested_name or "").strip())[:48]
    return clean_req or fallback


def _notify_auth_policy_changed(user_id: str | None = None) -> None:
    """Wake up active SSE subscribers so they immediately re-authenticate without leaking data."""
    try:
        from app.core.realtime_bus import publish_inbox_event

        publish_inbox_event(
            conv_id="",
            source="desk_auth_change",
            event_type="auth.changed",
            imported=0,
            sync_event={
                "event_type": "auth.changed",
                "source": "desk_auth_change",
                "conversation_id": "",
                "account_id": "",
                "data": {},
            },
        )
    except Exception:
        pass


def _validate_explicit_permissions(raw_perms: dict[str, Any]) -> dict[str, bool]:
    if not isinstance(raw_perms, dict):
        raise ValueError("Danh sách quyền không hợp lệ.")
    out = empty_permissions()
    for key, val in raw_perms.items():
        if key not in VALID_DESK_PERMISSIONS:
            raise ValueError(f"Quyền không hợp lệ: {key}")
        if not isinstance(val, bool):
            raise ValueError(f"Giá trị quyền '{key}' phải là true/false.")
        out[key] = val
    return out


def create_desk_user(
    db: Session,
    *,
    username: str,
    display_name: str,
    role: str = "SALE",
    persona_id: str = "sale_1",
    allowed_account_ids: list[str] | None = None,
    permissions: dict[str, bool] | None = None,
    explicit_account_scope: bool | None = None,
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

    if permissions is not None or explicit_account_scope is not None:
        validated_perms = (
            _validate_explicit_permissions(permissions)
            if permissions is not None
            else default_permissions_for_role(clean_role)
        )
        scope_mode = (
            "EXPLICIT"
            if (explicit_account_scope is True or (explicit_account_scope is None and bool(allowed)))
            else "LEGACY_UNRESTRICTED"
        )
        db.add(
            DeskUserPolicy(
                user_id=user.id,
                permissions_json=json.dumps(validated_perms, ensure_ascii=False, sort_keys=True),
                account_scope_mode=scope_mode,
                policy_version=1,
                updated_at=now,
            )
        )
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


def update_desk_user_policy(
    db: Session,
    user_id: str,
    *,
    allowed_account_ids: list[str] | None = None,
    explicit_account_scope: bool | None = None,
    permissions: dict[str, bool] | None = None,
    role: str | None = None,
    is_active: bool | None = None,
) -> tuple[DeskUser, DeskUserPolicy]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    user = db.get(DeskUser, user_id)
    if user is None:
        raise ValueError("Không tìm thấy người dùng.")
    now = utcnow()
    if role is not None:
        clean_role = role.strip().upper()
        if clean_role not in VALID_DESK_ROLES:
            raise ValueError("Vai trò không hợp lệ (OWNER | ADMIN | SALE).")
        if user.role == "SALE" and clean_role != "SALE":
            session_ids = select(DeskSession.id).where(DeskSession.user_id == user.id)
            db.execute(delete(DeskSaleToken).where(DeskSaleToken.session_id.in_(session_ids)))
        user.role = clean_role
    if is_active is not None:
        user.is_active = bool(is_active)
        if not user.is_active:
            user.availability_status = "OFFLINE"

    policy = db.get(DeskUserPolicy, user.id)
    if policy is None:
        cur_perms = default_permissions_for_role(user.role)
        cur_allowed, malformed = parse_allowed_accounts_strict(user.allowed_accounts_json)
        cur_mode = "EXPLICIT" if (malformed or bool(cur_allowed)) else "LEGACY_UNRESTRICTED"
        policy = DeskUserPolicy(
            user_id=user.id,
            permissions_json=json.dumps(cur_perms, ensure_ascii=False, sort_keys=True),
            account_scope_mode=cur_mode,
            policy_version=1,
            updated_at=now,
        )
        db.add(policy)
        db.flush()

    if allowed_account_ids is not None:
        allowed = list(dict.fromkeys(str(a).strip() for a in allowed_account_ids if str(a).strip()))
        user.allowed_accounts_json = json.dumps(allowed, ensure_ascii=False)
        if explicit_account_scope is None:
            # Explicit policy update with account list (even empty) stays EXPLICIT and never widens.
            policy.account_scope_mode = "EXPLICIT"
    if explicit_account_scope is not None:
        policy.account_scope_mode = "EXPLICIT" if explicit_account_scope else "LEGACY_UNRESTRICTED"
    if permissions is not None:
        validated = _validate_explicit_permissions(permissions)
        policy.permissions_json = json.dumps(validated, ensure_ascii=False, sort_keys=True)

    policy.policy_version = int(policy.policy_version or 1) + 1
    policy.updated_at = now
    user.updated_at = now
    db.commit()
    db.refresh(user)
    db.refresh(policy)
    _notify_auth_policy_changed(user.id)
    return user, policy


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
    if user.role == "SALE":
        from app.connectors.secrets_store import encrypt_secret

        try:
            ciphertext = encrypt_secret(raw_token)
        except (OSError, ValueError):
            raise ValueError("Không thể mã hóa token Sale trên máy chủ.") from None
        db.add(DeskSaleToken(session_id=sess.id, ciphertext=ciphertext))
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
        db.execute(delete(DeskSaleToken).where(DeskSaleToken.session_id == sess.id))
        db.flush()
        remaining_active = db.scalar(
            select(func.count(DeskSession.id)).where(
                DeskSession.user_id == sess.user_id,
                DeskSession.revoked_at.is_(None),
            )
        )
        if not remaining_active:
            db.execute(delete(DeskSavedView).where(DeskSavedView.user_id == sess.user_id))
        db.commit()
        db.refresh(sess)
        _notify_auth_policy_changed(sess.user_id)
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
    if sessions:
        db.execute(delete(DeskSaleToken).where(DeskSaleToken.session_id.in_([s.id for s in sessions])))
    for s in sessions:
        s.revoked_at = now
    if deactivate_user:
        user.is_active = False
        user.availability_status = "OFFLINE"
        user.updated_at = now
    db.execute(delete(DeskSavedView).where(DeskSavedView.user_id == user_id))
    db.commit()
    _notify_auth_policy_changed(user_id)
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


def guard_reply_versions(
    db: Session, conv: Conversation, principal: DeskPrincipal | None,
    expected_context_version: int | None, expected_handoff_version: int | None,
) -> None:
    """Hold the conversation through enqueue, including on SQLite where FOR UPDATE is ignored."""
    from sqlalchemy import update

    cv = conv.context_version if expected_context_version is None else expected_context_version
    hv = conv.handoff_version if expected_handoff_version is None else expected_handoff_version
    if db.get_bind().dialect.name == "sqlite":
        matched = db.scalar(
            update(Conversation).where(
                Conversation.id == conv.id, Conversation.context_version == cv,
                Conversation.handoff_version == hv, Conversation.account_id == conv.account_id,
            ).values(context_version=Conversation.context_version)
            .returning(Conversation.id).execution_options(synchronize_session=False)
        )
    else:
        matched = db.scalar(select(Conversation.id).where(
            Conversation.id == conv.id, Conversation.context_version == cv,
            Conversation.handoff_version == hv, Conversation.account_id == conv.account_id,
        ).with_for_update())
    if not matched or conv.context_version != cv or conv.handoff_version != hv:
        raise HTTPException(409, "Hội thoại đã thay đổi. Giữ nháp và xem lại tin mới trước khi gửi.")
    if principal and principal.role == "SALE" and conv.handoff_state == HandoffState.HUMAN_ACTIVE.value:
        assignment = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if assignment and assignment.assigned_user_id and assignment.assigned_user_id != principal.user_id:
            raise HTTPException(409, "Đồng nghiệp đang phụ trách hội thoại. Hãy xem lại trước khi gửi.")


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
    by_user: dict[str, dict[str, Any]] = {}
    for entry in bucket.values():
        if entry["state"] == "typing" and entry["typing_until"] <= now_mono:
            entry["state"] = "viewing"
        uid = entry["user_id"]
        if uid not in by_user or entry["state"] == "typing":
            by_user[uid] = entry
    return [
        {
            "user_id": info["user_id"],
            "display_name": info["display_name"],
            "state": info["state"],
            "updated_at": info["updated_at"],
        }
        for info in sorted(by_user.values(), key=lambda x: x["display_name"])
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
    client_id: str = "",
    now_mono: float | None = None,
) -> list[dict[str, Any]]:
    clean_state = (state or "viewing").strip().lower()
    if clean_state not in VALID_PRESENCE_STATES:
        raise ValueError("INVALID_PRESENCE_STATE")
    mono = time.monotonic() if now_mono is None else now_mono
    with _PRESENCE_LOCK:
        bucket = _PRESENCE_BY_CONV.setdefault(conversation_id, {})
        key = json.dumps([user_id, client_id[:128]])
        if clean_state == "idle":
            bucket.pop(key, None)
        else:
            bucket[key] = {
                "user_id": user_id,
                "typing_until": mono + TYPING_TTL_SECONDS,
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
    allowed_account_ids: tuple[str, ...] | None = None,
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
                DeskSession.last_seen_at > cutoff,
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
    policies_by_uid = {
        p.user_id: p
        for p in db.execute(
            select(DeskUserPolicy).where(DeskUserPolicy.user_id.in_([u.id for u in users]))
        )
        .scalars()
        .all()
    } if users else {}
    out: list[DeskUser] = []
    for u in users:
        allowed, restricted, perms, _pv = resolve_user_effective_grants(u, policies_by_uid.get(u.id))
        if not perms.get("view") or not perms.get("send"):
            continue
        if account_id and restricted and account_id not in allowed:
            continue
        if allowed_account_ids is not None and (
            not allowed_account_ids or (restricted and set(allowed_account_ids).isdisjoint(allowed))
        ):
            continue
        out.append(u)
    return out


def _expertise_flag_key(user_id: str) -> str:
    return "desk_exp_" + hashlib.sha256((user_id or "").encode("utf-8")).hexdigest()[:40]


VALID_SALE_EXPERTISE = ("sales", "tech_support", "warranty")


def set_user_expertise(
    db: Session,
    user_id: str,
    specialties: list[str] | tuple[str, ...] | set[str],
    *,
    commit: bool = True,
) -> tuple[str, ...]:
    """Store optional per-Sale expertise tags in SystemFlag without altering baseline tables."""
    from app.core.models import SystemFlag

    clean = tuple(
        sorted({str(s).strip().lower() for s in specialties if str(s).strip().lower() in VALID_SALE_EXPERTISE})
    )
    key = _expertise_flag_key(user_id)
    row = db.get(SystemFlag, key, populate_existing=True)
    if row is None:
        row = SystemFlag(key=key, value=json.dumps(list(clean)), updated_at=utcnow())
        db.add(row)
    else:
        row.value = json.dumps(list(clean))
        row.updated_at = utcnow()
    if commit:
        db.commit()
    else:
        db.flush()
    return clean


def get_user_expertise(db: Session, user: DeskUser) -> set[str]:
    from app.core.models import SystemFlag

    tags: set[str] = set()
    persona = (user.persona_id or "").strip().lower()
    if persona in VALID_SALE_EXPERTISE:
        tags.add(persona)
    elif persona.startswith("tech"):
        tags.add("tech_support")
    elif persona.startswith("warranty") or persona.startswith("bh"):
        tags.add("warranty")
    elif persona.startswith("sale"):
        tags.add("sales")

    flag = db.get(SystemFlag, _expertise_flag_key(user.id), populate_existing=True)
    if flag and flag.value:
        try:
            parsed = json.loads(flag.value)
            if isinstance(parsed, list):
                for item in parsed:
                    s = str(item).strip().lower()
                    if s in VALID_SALE_EXPERTISE:
                        tags.add(s)
        except ValueError:
            pass
    return tags


def _required_expertise_for_account(db: Session, account_id: str) -> str | None:
    try:
        from app.autosale.inbox_control import effective_ai_policy

        prof = effective_ai_policy(db, account_id).profile
    except Exception:
        return None
    if prof == "tech_support":
        return "tech_support"
    if prof == "warranty":
        return "warranty"
    if prof == "sales_pilot":
        return "sales"
    return None


def _pick_least_loaded_sale(
    db: Session,
    candidates: list[DeskUser],
    *,
    exclude_user_id: str | None = None,
    required_expertise: str | None = None,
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
    expertise_rank: dict[str, int] = {}
    if required_expertise:
        for u in pool:
            expertise_rank[u.id] = 0 if required_expertise in get_user_expertise(db, u) else 1
    else:
        for u in pool:
            expertise_rank[u.id] = 0
    pool.sort(
        key=lambda u: (
            expertise_rank[u.id],
            open_count[u.id],
            last_assigned.get(u.id, epoch),
            u.username,
        )
    )
    return pool[0]


def _find_sticky_owner_user_id(
    db: Session,
    conv: Conversation,
    *,
    online_ids: set[str],
    now: datetime,
) -> str | None:
    cutoff = now - timedelta(days=STICKY_OWNERSHIP_DAYS)
    own = db.get(ConversationAssignment, conv.id, populate_existing=True)
    if (
        own is not None
        and own.assigned_user_id
        and own.assigned_user_id in online_ids
        and (_as_utc(own.updated_at) or now) >= cutoff
    ):
        return own.assigned_user_id

    try:
        from app.autosale.identity_links import collect_verified_linked_conversations

        linked_peers, _, _ = collect_verified_linked_conversations(db, conv.id)
    except Exception:
        linked_peers = []
    linked_conv_ids = [p.id for p in linked_peers if p.id and p.id != conv.id]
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
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    return linked_rows[0].assigned_user_id if linked_rows else None


def _is_outside_shop_hours(now_utc: datetime) -> bool:
    vn_hour = now_utc.astimezone(VN_TZ).hour
    start_h = int(settings.shop_work_start_hour_vn)
    end_h = int(settings.shop_work_end_hour_vn)
    if start_h > end_h:
        return end_h <= vn_hour < start_h
    return not (start_h <= vn_hour < end_h)


def _waiting_deadline(db: Session, conv: Conversation, row: ConversationAssignment, now: datetime) -> datetime:
    """Only a new unanswered customer turn starts a new first-response clock."""
    answered = _as_utc(db.scalar(select(func.max(Message.created_at)).where(
        Message.conversation_id == conv.id,
        Message.sender_origin == SenderOrigin.HUMAN_CHATWOOT.value,
    )))
    query = select(func.min(Message.created_at)).where(
        Message.conversation_id == conv.id, Message.sender_origin == SenderOrigin.CUSTOMER.value,
    )
    if answered:
        query = query.where(Message.created_at > answered)
    first = _as_utc(db.scalar(query))
    previous = _as_utc(row.sla_deadline_at)
    prior_response = _as_utc(row.first_human_response_at)
    if first and prior_response and first > prior_response:
        # Manual handover can reuse the previous turn's assignment.
        row.first_human_response_at = None
        previous = None
    if previous and (not answered or answered < (_as_utc(row.assigned_at) or now)):
        return previous
    start = min(first or now, now)
    if _is_outside_shop_hours(start):
        local = start.astimezone(VN_TZ)
        opening = local.replace(hour=settings.shop_work_start_hour_vn, minute=0, second=0, microsecond=0)
        if opening < local:
            opening += timedelta(days=1)
        start = opening.astimezone(UTC)
    return start + timedelta(seconds=settings.sale_handoff_sla_seconds)


def _available_sales(db: Session, conv: Conversation, online: list[DeskUser], *, lock: bool = True) -> list[DeskUser]:
    if not online:
        return []
    ids = [u.id for u in online]
    if lock and db.get_bind().dialect.name == "postgresql":
        db.scalars(select(DeskUser.id).where(DeskUser.id.in_(ids)).order_by(DeskUser.id).with_for_update()).all()
    full = set(db.scalars(
        select(ConversationAssignment.assigned_user_id)
        .join(Conversation, Conversation.id == ConversationAssignment.conversation_id)
        .where(ConversationAssignment.assigned_user_id.in_(ids), Conversation.id != conv.id,
               Conversation.handoff_state == HandoffState.WAITING_HUMAN.value)
        .group_by(ConversationAssignment.assigned_user_id)
        .having(func.count() >= settings.sale_max_waiting_conversations)
    ))
    return [u for u in online if u.id not in full]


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

    if conv.handoff_state != HandoffState.WAITING_HUMAN.value or is_stop_all_enabled(db):
        return None
    acc = db.get(Account, conv.account_id)
    if acc is None or acc.status != AccountStatus.ACTIVE.value or acc.stop_flag:
        return None
    idem_key = f"night_hold:{conv.id}:{conv.context_version}"
    existing = db.execute(select(Task).where(Task.idempotency_key == idem_key)).scalar_one_or_none()
    if existing is not None:
        return existing.id

    hold_text = "Dạ em đã ghi nhận yêu cầu của anh/chị. Hiện cửa hàng ngoài giờ trực, Sale sẽ xem lại khi vào ca ạ."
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
    """Assign a `WAITING_HUMAN` conversation using Verified-Cluster Lock -> Sticky Owner (30d) -> Expertise+Load -> Night-Shift Queue."""
    from app.autosale.inbox_control import lock_verified_customer_cluster
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    lock_verified_customer_cluster(db, conv.id)
    fresh_conv = db.get(Conversation, conv.id, populate_existing=True)
    if fresh_conv is not None:
        conv = fresh_conv

    row = db.get(ConversationAssignment, conv.id, populate_existing=True)
    if row is None:
        row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
        db.add(row)

    # Guard against competing takeover: never overwrite a HUMAN_ACTIVE claim.
    if conv.handoff_state == HandoffState.HUMAN_ACTIVE.value:
        if commit:
            db.commit()
            db.refresh(row)
        else:
            db.flush()
        return row

    online_sales = _available_sales(db, conv, get_online_eligible_sales(db, account_id=conv.account_id, now=cur_now))
    online_by_id = {u.id: u for u in online_sales}
    night_mode = _is_outside_shop_hours(cur_now)
    deadline = _waiting_deadline(db, conv, row, cur_now)
    was_night = row.is_night_shift_queued

    if night_mode:
        row.assigned_user_id = None
        row.assigned_display_name = ""
        row.assignment_reason = "morning_queue"
        row.handoff_reason = (handoff_reason or row.handoff_reason or "")[:160]
        row.assigned_at = cur_now
        row.updated_at = cur_now
        if settings.night_shift_autopilot_enabled and not was_night:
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
            req_exp = _required_expertise_for_account(db, conv.account_id)
            chosen = _pick_least_loaded_sale(db, online_sales, required_expertise=req_exp)
            if chosen is not None:
                reason = "round_robin"

        if chosen is not None:
            row.assigned_user_id = chosen.id
            row.assigned_display_name = chosen.display_name
            row.assignment_reason = reason
            row.assigned_at = cur_now
        else:
            row.assigned_user_id = None
            row.assigned_display_name = ""
            row.assignment_reason = "waiting_capacity"
            row.assigned_at = cur_now
        row.handoff_reason = (handoff_reason or row.handoff_reason or "")[:160]
        row.updated_at = cur_now

    # Sticky lookup reloads the assignment. Apply shared fields after that refresh.
    if conv.handoff_state == HandoffState.WAITING_HUMAN.value:
        row.first_human_response_at = None
    row.sla_deadline_at = deadline
    row.is_night_shift_queued = night_mode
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
            "sla_deadline_at": deadline.isoformat(),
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
    allowed_account_ids: tuple[str, ...] | None = None,
) -> list[str]:
    """Rotate overdue `WAITING_HUMAN` assignments (180s default) with competing-update guard, and drain morning queue."""
    from sqlalchemy import update as sa_update

    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    rotated: list[str] = []
    queue_changed = False

    stmt = (
        select(ConversationAssignment, Conversation)
        .join(Conversation, Conversation.id == ConversationAssignment.conversation_id)
        .where(
            Conversation.handoff_state == HandoffState.WAITING_HUMAN.value,
            ConversationAssignment.first_human_response_at.is_(None),
        )
    )
    if allowed_account_ids is not None:
        if not allowed_account_ids:
            return []
        stmt = stmt.where(Conversation.account_id.in_(list(allowed_account_ids)))
    rows = db.execute(stmt).all()
    for row, conv in rows:
        online_sales = get_online_eligible_sales(db, account_id=conv.account_id, now=cur_now)
        outside = _is_outside_shop_hours(cur_now)
        if outside and row.is_night_shift_queued:
            continue
        eligible = {u.id for u in online_sales}
        if outside or row.is_night_shift_queued or row.assigned_user_id not in eligible:
            if not outside and row.assignment_reason == "waiting_capacity" and not _available_sales(
                db, conv, online_sales, lock=False
            ):
                continue
            assigned = assign_waiting_human_conversation(
                db,
                conv,
                handoff_reason=row.handoff_reason,
                now=cur_now,
                commit=False,
            )
            queue_changed = True
            if assigned.assigned_user_id and not assigned.is_night_shift_queued:
                rotated.append(conv.id)
            continue

        deadline = _as_utc(row.sla_deadline_at)
        if deadline is None or deadline > cur_now:
            continue

        # Re-lock conversation + assignment and guard against competing takeover or concurrent rotation.
        fresh_conv = (
            db.execute(
                select(Conversation)
                .where(Conversation.id == conv.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
        fresh_row = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if (
            fresh_conv is None
            or fresh_row is None
            or fresh_conv.handoff_state != HandoffState.WAITING_HUMAN.value
            or fresh_row.first_human_response_at is not None
        ):
            continue
        fresh_deadline = _as_utc(fresh_row.sla_deadline_at)
        if fresh_deadline is None or fresh_deadline > cur_now:
            continue

        prev_uid = fresh_row.assigned_user_id
        prev_reassigned = int(fresh_row.reassigned_count or 0)
        req_exp = _required_expertise_for_account(db, fresh_conv.account_id)
        next_sale = _pick_least_loaded_sale(
            db,
            _available_sales(db, fresh_conv, online_sales),
            exclude_user_id=prev_uid,
            required_expertise=req_exp,
        )
        if next_sale is None:
            continue

        next_deadline = cur_now + timedelta(seconds=int(settings.sale_handoff_sla_seconds))
        next_reassigned = prev_reassigned + 1
        updated_cid = db.scalar(
            sa_update(ConversationAssignment)
            .where(
                ConversationAssignment.conversation_id == fresh_conv.id,
                ConversationAssignment.assigned_user_id == prev_uid,
                ConversationAssignment.reassigned_count == prev_reassigned,
                ConversationAssignment.first_human_response_at.is_(None),
            )
            .values(
                assigned_user_id=next_sale.id,
                assigned_display_name=next_sale.display_name,
                assignment_reason="sla_reassigned",
                assigned_at=cur_now,
                sla_deadline_at=next_deadline,
                reassigned_count=next_reassigned,
                updated_at=cur_now,
            )
            .returning(ConversationAssignment.conversation_id)
        )
        if updated_cid is None:
            continue
        fresh_row.assigned_user_id = next_sale.id
        fresh_row.assigned_display_name = next_sale.display_name
        fresh_row.assignment_reason = "sla_reassigned"
        fresh_row.assigned_at = cur_now
        fresh_row.sla_deadline_at = next_deadline
        fresh_row.reassigned_count = next_reassigned
        fresh_row.updated_at = cur_now

        record_desk_sync_event(
            db,
            event_type="thread.updated",
            conversation_id=fresh_conv.id,
            account_id=fresh_conv.account_id,
            entity_id=fresh_conv.id,
            source="sla_escalation",
            payload={
                "assigned_user_id": next_sale.id,
                "assigned_display_name": next_sale.display_name,
                "assignment_reason": "sla_reassigned",
                "reassigned_count": next_reassigned,
            },
        )
        rotated.append(fresh_conv.id)

    if rotated or queue_changed:
        db.commit()
    return rotated


def claim_conversation_for_principal(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    expected_handoff_version: int | None = None,
    now: datetime | None = None,
) -> ConversationAssignment:
    from sqlalchemy import update as sa_update

    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    cur_now = _as_utc(now) or utcnow()
    prior_state = conv.handoff_state
    target_v = (
        int(expected_handoff_version)
        if expected_handoff_version is not None
        else int(conv.handoff_version or 0)
    )
    next_v = db.scalar(
        sa_update(Conversation)
        .where(
            Conversation.id == conv.id,
            Conversation.handoff_version == target_v,
        )
        .values(
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            handoff_version=target_v + 1,
        )
        .returning(Conversation.handoff_version)
    )
    if next_v is None:
        db.rollback()
        raise TakeoverConflictError(
            "Hội thoại vừa được người khác tiếp quản hoặc thay đổi trạng thái. Hãy tải lại."
        )
    conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
    conv.handoff_version = int(next_v)

    cancelled_ids = db.scalars(
        sa_update(Task)
        .where(
            Task.conversation_id == conv.id,
            Task.origin == TaskOrigin.AI.value,
            Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
        )
        .values(
            status=TaskStatus.CANCELLED_STALE.value,
            error_message="Cancelled by desk_claim",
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

    row = db.get(ConversationAssignment, conv.id, populate_existing=True)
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

    db.add(
        AuditLog(
            actor=principal.user_id[:64],
            action="desk_conversation_claim",
            account_id=conv.account_id,
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "actor_user_id": principal.user_id,
                    "actor_name": principal.display_name,
                    "conversation_id": conv.id,
                    "target_user_id": row.assigned_user_id or "",
                    "target_display_name": row.assigned_display_name or "",
                    "prior_handoff_state": prior_state,
                    "new_handoff_state": conv.handoff_state,
                    "prior_handoff_version": target_v,
                    "new_handoff_version": conv.handoff_version,
                    "assignment_reason": "manual_takeover",
                },
                ensure_ascii=False,
            ),
            created_at=cur_now,
        )
    )
    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="desk_claim",
        payload={
            "actor_user_id": principal.user_id,
            "actor_name": principal.display_name,
            "handoff_state": conv.handoff_state,
            "handoff_version": conv.handoff_version,
            "assigned_user_id": row.assigned_user_id,
            "assigned_display_name": row.assigned_display_name,
            "assignment_reason": "manual_takeover",
        },
    )
    db.commit()
    db.refresh(row)
    # Bump AI cancel token on this conversation and any VERIFIED linked peers so
    # in-flight AI draft/auto-reply on related channels immediately yields to the Sale.
    bump_ai_cancel_token(conv.id)
    try:
        from app.autosale.identity_links import collect_verified_component_ids

        for peer_cid in collect_verified_component_ids(db, [conv.id]):
            if peer_cid != conv.id:
                bump_ai_cancel_token(peer_cid)
    except Exception:
        pass
    return row


def list_assignable_desk_users(db: Session) -> list[dict[str, Any]]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    users = (
        db.execute(
            select(DeskUser, DeskUserPolicy)
            .outerjoin(DeskUserPolicy, DeskUserPolicy.user_id == DeskUser.id)
            .where(DeskUser.is_active.is_(True))
            .order_by(DeskUser.role.asc(), DeskUser.display_name.asc())
        )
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
        for u, policy in users
        if (permissions := resolve_user_effective_grants(u, policy)[2]).get("view") and permissions.get("send")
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
    expected_handoff_version: int | None = None,
    now: datetime | None = None,
) -> ConversationAssignment:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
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
        return claim_conversation_for_principal(
            db,
            conv,
            owner,
            expected_handoff_version=expected_handoff_version,
            now=now,
        )

    target_user = db.get(DeskUser, clean_target)
    if target_user is None or not target_user.is_active:
        raise ValueError("DESK_USER_NOT_FOUND")
    target_policy = db.get(DeskUserPolicy, target_user.id)
    allowed_ids, restricted, perms, _pv = resolve_user_effective_grants(target_user, target_policy)
    if not perms.get("view") or not perms.get("send") or (restricted and conv.account_id not in allowed_ids):
        raise PermissionError("TARGET_SALE_FORBIDDEN_FOR_ACCOUNT")

    from sqlalchemy import update as sa_update

    cur_now = _as_utc(now) or utcnow()
    prior_state = conv.handoff_state
    target_v = (
        int(expected_handoff_version)
        if expected_handoff_version is not None
        else int(conv.handoff_version or 0)
    )
    next_v = db.scalar(
        sa_update(Conversation)
        .where(
            Conversation.id == conv.id,
            Conversation.handoff_version == target_v,
        )
        .values(
            handoff_state=HandoffState.WAITING_HUMAN.value,
            handoff_version=target_v + 1,
        )
        .returning(Conversation.handoff_version)
    )
    if next_v is None:
        db.rollback()
        raise TakeoverConflictError(
            "Hội thoại vừa được người khác tiếp quản hoặc thay đổi trạng thái. Hãy tải lại."
        )
    conv.handoff_state = HandoffState.WAITING_HUMAN.value
    conv.handoff_version = int(next_v)

    bump_ai_cancel_token(conv.id)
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

    row = db.get(ConversationAssignment, conv.id, populate_existing=True)
    if row is None:
        row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
        db.add(row)
    row.assigned_user_id = target_user.id
    row.assigned_display_name = target_user.display_name
    row.assignment_reason = "admin_web_assign"
    row.sla_deadline_at = _waiting_deadline(db, conv, row, cur_now)
    row.assigned_at = cur_now
    row.is_night_shift_queued = False
    row.updated_at = cur_now
    ser = serialize_assignment(row) or {}
    db.add(
        AuditLog(
            actor="usr_master_owner",
            action="web_conversation_assign",
            account_id=conv.account_id,
            result="SUCCEEDED",
            details_json=json.dumps(
                {
                    "actor_user_id": "usr_master_owner",
                    "actor_name": actor_name,
                    "conversation_id": conv.id,
                    "target_user_id": target_user.id,
                    "target_display_name": target_user.display_name,
                    "prior_handoff_state": prior_state,
                    "prior_handoff_version": target_v,
                    "new_handoff_version": conv.handoff_version,
                    "new_handoff_state": conv.handoff_state,
                    "assignment_reason": "admin_web_assign",
                },
                ensure_ascii=False,
            ),
            created_at=cur_now,
        )
    )
    record_desk_sync_event(
        db,
        event_type="thread.updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        entity_id=conv.id,
        source="web_inbox_assign",
        payload={
            "actor_user_id": "usr_master_owner",
            "actor_name": actor_name,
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


def sales_conversation_filters(
    allowed_account_ids: tuple[str, ...] | None,
    created_from: datetime | None,
    created_before: datetime | None,
) -> list[Any]:
    """Filter current metrics by conversation creation time in [from, before)."""
    filters = []
    if allowed_account_ids is not None:
        filters.append(Conversation.account_id.in_(allowed_account_ids))
    if created_from is not None:
        filters.append(Conversation.created_at >= created_from)
    if created_before is not None:
        filters.append(Conversation.created_at < created_before)
    return filters


def compute_team_kpi_report(
    db: Session,
    *,
    allowed_account_ids: tuple[str, ...] | None = None,
    created_from: datetime | None = None,
    created_before: datetime | None = None,
) -> dict[str, Any]:
    from app.core.desk_sync import ensure_desk_sync_tables
    from app.core.models import KBExample

    ensure_desk_sync_tables(db)
    users = db.execute(select(DeskUser).order_by(DeskUser.username.asc())).scalars().all()
    user_map = {u.id: u for u in users}
    rows_stmt = select(ConversationAssignment, Conversation).join(
        Conversation, Conversation.id == ConversationAssignment.conversation_id
    )
    filters = sales_conversation_filters(allowed_account_ids, created_from, created_before)
    rows = db.execute(rows_stmt.where(*filters)).all()
    edited_stmt = (
        select(
            DeskDraftLearningCandidate.sale_user_id,
            DeskDraftLearningCandidate.sale_display_name,
            func.count(DeskDraftLearningCandidate.id),
        )
        .join(Conversation, Conversation.id == DeskDraftLearningCandidate.conversation_id)
        .where(DeskDraftLearningCandidate.was_verbatim.is_(False))
    )
    edited_rows = db.execute(
        edited_stmt.where(*filters).group_by(
            DeskDraftLearningCandidate.sale_user_id,
            DeskDraftLearningCandidate.sale_display_name,
        )
    ).all()
    pending = db.query(func.count(KBExample.id)).filter(
        KBExample.category == "DRAFT_EDIT_WON",
        KBExample.is_approved.is_(False),
        KBExample.approved_by.is_(None),
    )
    if filters:
        pending = pending.filter(
            KBExample.id.in_(
                select(DeskDraftLearningCandidate.staged_kb_example_id)
                .join(Conversation, Conversation.id == DeskDraftLearningCandidate.conversation_id)
                .where(*filters)
            )
        )
    pending_won_candidates = int(pending.scalar() or 0)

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
            item["median_response_seconds"] = round(statistics.median(secs), 1)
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
    sales_summary.sort(key=lambda x: (-x["won_count"], -x["assigned_count"], x["display_name"], x["user_id"]))

    return {
        "ok": True,
        "ai_first_responder_count": ai_first_count,
        "night_shift_queued_count": night_queued_count,
        "online_sales_count": len(get_online_eligible_sales(db, allowed_account_ids=allowed_account_ids)),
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


# ==================== Phase 12: Saved Views & Permission-Checked Bulk Assignment ====================

_SAVED_VIEW_ALLOWED_KEYS = frozenset(
    {"channel", "account_id", "bucket", "who", "peer", "handoff", "outcome", "tag", "unread_only", "q"}
)
_MAX_SAVED_VIEWS_PER_SCOPE = 30
_MAX_BULK_ASSIGN_ITEMS = 50


def normalize_server_origin(raw: str | None) -> str:
    """Normalize a server origin (`scheme://host[:port]`) for strict saved-view scoping."""
    clean = (raw or "").strip()
    if not clean:
        return "local"
    parts = urlsplit(clean)
    if parts.scheme in ("http", "https") and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}"[:255]
    # Fallback for bare host:port
    if "://" not in clean and "/" not in clean:
        return f"http://{clean.lower()}"[:255]
    return clean.lower()[:255]


def sanitize_saved_view_filters(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in sorted(_SAVED_VIEW_ALLOWED_KEYS):
        val = raw.get(key)
        if key == "unread_only":
            if bool(val):
                out[key] = True
            continue
        if isinstance(val, str):
            s = val.strip()[:120]
            if s:
                out[key] = s
    return out


def serialize_saved_view(row: DeskSavedView) -> dict[str, Any]:
    try:
        parsed = json.loads(row.filters_json or "{}")
    except (TypeError, ValueError):
        parsed = {}
    return {
        "id": row.id,
        "user_id": row.user_id,
        "server_origin": row.server_origin,
        "name": row.name,
        "filters": sanitize_saved_view_filters(parsed if isinstance(parsed, dict) else {}),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_saved_views(
    db: Session,
    *,
    user_id: str,
    server_origin: str,
    principal: DeskPrincipal | None = None,
) -> list[dict[str, Any]]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    norm_origin = normalize_server_origin(server_origin)
    rows = (
        db.execute(
            select(DeskSavedView)
            .where(
                DeskSavedView.user_id == user_id,
                DeskSavedView.server_origin == norm_origin,
            )
            .order_by(DeskSavedView.updated_at.desc(), DeskSavedView.id.desc())
        )
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        item = serialize_saved_view(r)
        if principal is not None:
            filters = dict(item.get("filters") or {})
            acc_id = str(filters.get("account_id") or "").strip()
            if acc_id and not principal.can_access_account(acc_id):
                # Drop saved views scoped to an account this principal no longer has permission to view.
                continue
            q_val = str(filters.get("q") or "").strip()
            if q_val and not principal.has_permission("view_phone") and is_phone_like_query(q_val):
                filters.pop("q", None)
                item["filters"] = filters
        out.append(item)
    return out


def create_saved_view(
    db: Session,
    *,
    user_id: str,
    server_origin: str,
    name: str,
    filters: dict[str, Any],
    principal: DeskPrincipal | None = None,
) -> dict[str, Any]:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Tên bộ lọc đã lưu không được trống.")
    norm_origin = normalize_server_origin(server_origin)
    clean_filters = sanitize_saved_view_filters(filters)
    if principal is not None:
        acc_id = str(clean_filters.get("account_id") or "").strip()
        if acc_id and not principal.can_access_account(acc_id):
            raise PermissionError("Không thể lưu bộ lọc cho tài khoản không thuộc quyền xem của bạn.")
        q_val = str(clean_filters.get("q") or "").strip()
        if q_val and not principal.has_permission("view_phone") and is_phone_like_query(q_val):
            raise PermissionError("Không thể lưu bộ lọc tìm theo số điện thoại khi không có quyền xem SĐT.")
    now = utcnow()

    existing = (
        db.execute(
            select(DeskSavedView).where(
                DeskSavedView.user_id == user_id,
                DeskSavedView.server_origin == norm_origin,
                func.lower(DeskSavedView.name) == clean_name.lower(),
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        existing.name = clean_name
        existing.filters_json = json.dumps(clean_filters, ensure_ascii=False)
        existing.updated_at = now
        db.commit()
        db.refresh(existing)
        return serialize_saved_view(existing)

    current_count = int(
        db.scalar(
            select(func.count(DeskSavedView.id)).where(
                DeskSavedView.user_id == user_id,
                DeskSavedView.server_origin == norm_origin,
            )
        )
        or 0
    )
    if current_count >= _MAX_SAVED_VIEWS_PER_SCOPE:
        raise ValueError(f"Tối đa {_MAX_SAVED_VIEWS_PER_SCOPE} bộ lọc đã lưu cho mỗi tài khoản.")

    row = DeskSavedView(
        id=f"sv_{uuid.uuid4().hex[:12]}",
        user_id=user_id,
        server_origin=norm_origin,
        name=clean_name,
        filters_json=json.dumps(clean_filters, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return serialize_saved_view(row)


def delete_saved_view(
    db: Session,
    *,
    user_id: str,
    server_origin: str,
    view_id: str,
) -> bool:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    norm_origin = normalize_server_origin(server_origin)
    row = (
        db.execute(
            select(DeskSavedView).where(
                DeskSavedView.id == view_id,
                DeskSavedView.user_id == user_id,
                DeskSavedView.server_origin == norm_origin,
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def clear_saved_views_for_user(
    db: Session,
    *,
    user_id: str,
    server_origin: str | None = None,
) -> int:
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    stmt = delete(DeskSavedView).where(DeskSavedView.user_id == user_id)
    if server_origin is not None:
        stmt = stmt.where(DeskSavedView.server_origin == normalize_server_origin(server_origin))
    res = db.execute(stmt)
    db.commit()
    return int(getattr(res, "rowcount", 0) or 0)


def bulk_assign_conversations(
    db: Session,
    *,
    actor: DeskPrincipal,
    items: list[dict[str, Any]],
    target_user_id: str,
    confirmed: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Permission-checked, per-row optimistic-concurrency bulk assignment (never sends customer messages)."""
    from sqlalchemy import update as sa_update

    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    ensure_principal_permission(actor, "assign")
    if not confirmed:
        raise ValueError("CONFIRMATION_REQUIRED")
    if not items or len(items) > _MAX_BULK_ASSIGN_ITEMS:
        raise ValueError("INVALID_BATCH_SIZE")

    clean_target = (target_user_id or "").strip()
    target_mode: str  # "owner" | "unassigned" | "user"
    target_user: DeskUser | None = None
    target_allowed_ids: tuple[str, ...] = ()
    target_restricted = False
    target_display_name = ""
    target_uid_resolved: str | None = None

    if clean_target in ("", "__owner__"):
        if not (actor.is_master_token or actor.role in ("OWNER", "ADMIN")):
            raise PermissionError("ACTOR_CANNOT_ASSIGN_OWNER")
        target_mode = "owner"
        target_uid_resolved = "usr_master_owner" if actor.is_master_token else actor.user_id
        target_display_name = actor.display_name or "Chủ shop"
    elif clean_target == "__unassigned__":
        target_mode = "unassigned"
        target_uid_resolved = None
        target_display_name = ""
    else:
        if clean_target == "__self__":
            clean_target = actor.user_id
        if clean_target == "usr_master_owner" and actor.is_master_token:
            target_mode = "owner"
            target_uid_resolved = "usr_master_owner"
            target_display_name = actor.display_name or "Chủ shop"
        else:
            target_user = db.get(DeskUser, clean_target)
            if target_user is None or not target_user.is_active:
                raise LookupError("TARGET_USER_NOT_FOUND")
            target_policy = db.get(DeskUserPolicy, target_user.id)
            target_allowed_ids, target_restricted, target_perms, _pv = resolve_user_effective_grants(
                target_user, target_policy
            )
            if not target_perms.get("view"):
                raise PermissionError("TARGET_USER_LACKS_VIEW")
            if not target_perms.get("send"):
                raise PermissionError("TARGET_USER_LACKS_SEND")
            target_mode = "user"
            target_uid_resolved = target_user.id
            target_display_name = target_user.display_name

    cur_now = _as_utc(now) or utcnow()
    assigned: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    seen_cids: set[str] = set()

    for raw_item in items:
        cid = str(raw_item.get("conversation_id") or "").strip()
        raw_ver = raw_item.get("expected_handoff_version")
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)
        if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 0:
            conflicts.append(
                {
                    "conversation_id": cid,
                    "reason": "invalid_version",
                    "message": "Thiếu hoặc sai phiên bản hội thoại.",
                }
            )
            continue

        conv = db.get(Conversation, cid, populate_existing=True)
        if conv is None:
            conflicts.append(
                {
                    "conversation_id": cid,
                    "reason": "not_found",
                    "message": "Không tìm thấy hội thoại.",
                }
            )
            continue

        if not actor.can_access_account(conv.account_id):
            conflicts.append(
                {
                    "conversation_id": cid,
                    "reason": "actor_forbidden",
                    "message": "Bạn không có quyền truy cập kênh của hội thoại này.",
                }
            )
            continue

        if target_mode == "user" and target_restricted and conv.account_id not in target_allowed_ids:
            conflicts.append(
                {
                    "conversation_id": cid,
                    "reason": "target_forbidden",
                    "message": f"Sale {target_display_name} không được cấp quyền kênh của hội thoại này.",
                }
            )
            continue

        prior_state = conv.handoff_state
        next_state = (
            HandoffState.HUMAN_ACTIVE.value
            if target_mode == "owner"
            else HandoffState.WAITING_HUMAN.value
        )
        next_v = db.scalar(
            sa_update(Conversation)
            .where(
                Conversation.id == conv.id,
                Conversation.handoff_version == raw_ver,
            )
            .values(
                handoff_state=next_state,
                handoff_version=raw_ver + 1,
            )
            .returning(Conversation.handoff_version)
        )
        if next_v is None:
            db.refresh(conv)
            cur_assign = db.get(ConversationAssignment, conv.id, populate_existing=True)
            conflicts.append(
                {
                    "conversation_id": cid,
                    "reason": "version_conflict",
                    "expected_version": raw_ver,
                    "current_version": int(conv.handoff_version or 0),
                    "current_handoff_state": conv.handoff_state,
                    "current_assignee": (cur_assign.assigned_display_name if cur_assign else "") or "",
                    "message": "Hội thoại đã thay đổi trạng thái hoặc người phụ trách trước đó.",
                }
            )
            continue

        conv.handoff_state = next_state
        conv.handoff_version = int(next_v)
        bump_ai_cancel_token(conv.id)

        cancelled_ids = db.scalars(
            sa_update(Task)
            .where(
                Task.conversation_id == conv.id,
                Task.origin == TaskOrigin.AI.value,
                Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
            )
            .values(
                status=TaskStatus.CANCELLED_STALE.value,
                error_message="Cancelled by bulk_assign",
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

        row = db.get(ConversationAssignment, conv.id, populate_existing=True)
        if row is None:
            row = ConversationAssignment(conversation_id=conv.id, updated_at=cur_now)
            db.add(row)
        row.assigned_user_id = target_uid_resolved
        row.assigned_display_name = target_display_name
        row.assignment_reason = (
            "bulk_unassign"
            if target_mode == "unassigned"
            else ("bulk_owner_takeover" if target_mode == "owner" else "bulk_assign")
        )
        row.sla_deadline_at = (
            _waiting_deadline(db, conv, row, cur_now)
            if target_mode == "user"
            else None
        )
        row.assigned_at = cur_now
        row.is_night_shift_queued = False
        row.updated_at = cur_now

        db.add(
            AuditLog(
                actor=actor.user_id[:64],
                action="bulk_conversation_assign",
                account_id=conv.account_id,
                result="SUCCEEDED",
                details_json=json.dumps(
                    {
                        "actor_user_id": actor.user_id,
                        "actor_name": actor.display_name,
                        "conversation_id": conv.id,
                        "target_user_id": row.assigned_user_id or "",
                        "target_display_name": row.assigned_display_name or "",
                        "prior_handoff_state": prior_state,
                        "new_handoff_state": conv.handoff_state,
                        "prior_handoff_version": raw_ver,
                        "new_handoff_version": conv.handoff_version,
                        "assignment_reason": row.assignment_reason,
                    },
                    ensure_ascii=False,
                ),
                created_at=cur_now,
            )
        )
        record_desk_sync_event(
            db,
            event_type="thread.updated",
            conversation_id=conv.id,
            account_id=conv.account_id,
            entity_id=conv.id,
            source="bulk_assign",
            payload={
                "conversation_id": conv.id,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "assigned_user_id": row.assigned_user_id or "",
                "assigned_display_name": row.assigned_display_name or "",
                "assignment_reason": row.assignment_reason,
                "actor_user_id": actor.user_id,
                "actor_name": actor.display_name,
            },
            commit=False,
            defer_broadcast=True,
        )
        assigned.append(
            {
                "conversation_id": conv.id,
                "handoff_state": conv.handoff_state,
                "handoff_version": conv.handoff_version,
                "assignment": serialize_assignment(row),
            }
        )

    if assigned:
        db.commit()

    return {
        "ok": len(conflicts) == 0,
        "partial": len(assigned) > 0 and len(conflicts) > 0,
        "target_user_id": target_uid_resolved or "",
        "target_display_name": target_display_name,
        "assigned_count": len(assigned),
        "conflict_count": len(conflicts),
        "assigned": assigned,
        "conflicts": conflicts,
    }
