"""P0.3: account-bound, session-bound, expiring phone lookup evidence.

Production requires a supervisor-owned managed Desk process. The protocol is injectable in offline tests.
Raw phone is never stored, logged, put in a URL, or published via SSE.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
import uuid
from dataclasses import dataclass
from typing import Literal, Protocol

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors import ctdozlite
from app.core.desk_collab import (
    DeskPrincipal, ensure_principal_account_access, ensure_principal_permission,
    mask_phone_numbers, revalidate_desk_principal,
)
from app.core.models import (
    Account, AccountStatus, Conversation, ConversationContext, ExternalConnection, InboxLookupQuota, InboxPhoneLookup,
)

TTL = 120
USER_LIMIT = 6
ACCOUNT_LIMIT = 12
PHONE_RE = re.compile(r"(?:0|\+?84)([35789][0-9]{8})")


@dataclass(frozen=True)
class PhoneLookupResult:
    status: Literal["FOUND", "NOT_FOUND", "RATE_LIMITED", "OFFLINE"]
    uid: str = ""
    display_name: str = ""


class PhoneLookupConnector(Protocol):
    def lookup(self, account_id: str, connection_id: str, uin: str, phone: str) -> PhoneLookupResult: ...


def normalize_phone(raw: str) -> str:
    # One phone only, permit common separators but not extensions or lists.
    if not re.fullmatch(r"[+0-9 .()-]{9,32}", raw):
        raise HTTPException(422, "INVALID_PHONE")
    clean = re.sub(r"[ .()-]", "", raw)
    match = PHONE_RE.fullmatch(clean)
    if not match:
        raise HTTPException(422, "INVALID_PHONE")
    return "0" + match.group(1)


def _digest(value: str) -> str:
    return hmac.new(settings.admin_api_token.encode(), value.encode(), hashlib.sha256).hexdigest()


def insert_ignore(db: Session, model, values: dict, keys: list[str]) -> bool:
    dialect = db.get_bind().dialect.name
    if dialect not in ("postgresql", "sqlite"):
        raise HTTPException(503, "UNSUPPORTED_LOOKUP_STORAGE")
    ins = pg_insert if dialect == "postgresql" else sqlite_insert
    # Psycopg/SQLAlchemy may report -1 for DML rowcount; RETURNING is
    # the actual proof that this transaction inserted the reservation.
    result = db.execute(ins(model).values(**values).on_conflict_do_nothing(index_elements=keys)
                        .returning(getattr(model, keys[0])))
    return result.scalar_one_or_none() is not None


def require_lookup_scope(principal: DeskPrincipal, account_id: str) -> None:
    # Shared master tokens lack a separate employee session identity.
    if principal.is_master_token or not principal.session_id:
        raise HTTPException(403, "EMPLOYEE_SESSION_REQUIRED")
    for permission in ("view", "view_phone", "lookup_phone"):
        ensure_principal_permission(principal, permission)
    ensure_principal_account_access(principal, account_id)


def connection_for_account(db: Session, account_id: str, *, lock: bool = False) -> ExternalConnection:
    if not re.fullmatch(r"acc_zalo_[1-9][0-9]{0,23}", account_id):
        raise HTTPException(422, "INVALID_ZALO_ACCOUNT")
    account = db.get(Account, account_id, populate_existing=True)
    if account is None or account.channel_type != "ZALO" or account.status != AccountStatus.ACTIVE.value or account.stop_flag:
        raise HTTPException(503, "CONNECTOR_OFFLINE")
    uin = account_id.removeprefix("acc_zalo_")
    query = select(ExternalConnection).where(
        ExternalConnection.account_id == account_id, ExternalConnection.connector_type == "zalo_ctdozlite",
        ExternalConnection.enabled.is_(True),
    ).limit(2).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update()
    rows = db.scalars(query).all()
    if len(rows) != 1 or rows[0].external_id != uin or rows[0].status != "CONNECTED":
        raise HTTPException(503, "CONNECTOR_OFFLINE_OR_AMBIGUOUS")
    # Reject duplicate enabled bindings for the same UIN even under another account.
    matches = db.scalars(select(ExternalConnection.id).where(
        ExternalConnection.external_id == uin, ExternalConnection.connector_type == "zalo_ctdozlite",
        ExternalConnection.enabled.is_(True),
    ).limit(2)).all()
    if matches != [rows[0].id]:
        raise HTTPException(503, "CONNECTOR_OFFLINE_OR_AMBIGUOUS")
    return rows[0]


def _reserve_quota(db: Session, principal: DeskPrincipal, account_id: str, now: int) -> None:
    window = now // 60
    for scope, limit in sorted(((f"user:{principal.user_id}", USER_LIMIT), (f"account:{account_id}", ACCOUNT_LIMIT))):
        key = _digest(f"lookup-quota:{scope}:{window}")
        insert_ignore(db, InboxLookupQuota, {"key": key, "expires_at": (window + 1) * 60, "count": 0}, ["key"])
        result = db.execute(update(InboxLookupQuota).where(
            InboxLookupQuota.key == key, InboxLookupQuota.count < limit,
        ).values(count=InboxLookupQuota.count + 1).returning(InboxLookupQuota.key))
        if result.scalar_one_or_none() is None:
            db.rollback()
            raise HTTPException(429, "LOOKUP_RATE_LIMITED")


def _current(db: Session, principal: DeskPrincipal, account_id: str) -> DeskPrincipal:
    live = revalidate_desk_principal(db, principal)
    if live is None:
        raise HTTPException(403, "SESSION_REVOKED")
    require_lookup_scope(live, account_id)
    if live.grants_fingerprint != principal.grants_fingerprint:
        raise HTTPException(403, "LOOKUP_POLICY_CHANGED")
    return live


def _public(row: InboxPhoneLookup, now: int) -> dict:
    if row.expires_at <= now:
        raise HTTPException(410, "LOOKUP_EXPIRED")
    if row.status == "PENDING":
        raise HTTPException(409, "LOOKUP_PENDING")
    if row.status == "INVALIDATED":
        raise HTTPException(403, "LOOKUP_INVALIDATED")
    if row.status == "RATE_LIMITED":
        raise HTTPException(429, "CONNECTOR_RATE_LIMITED")
    if row.status == "OFFLINE":
        raise HTTPException(503, "CONNECTOR_OFFLINE")
    return {"status": row.status, "lookup_id": row.id, "account_id": row.account_id,
            "display_name": row.display_name if row.status == "FOUND" else "",
            "expires_at": row.expires_at}


def lookup_phone(db: Session, principal: DeskPrincipal, account_id: str, raw_phone: str,
                 request_id: str, connector: PhoneLookupConnector | None) -> dict:
    require_lookup_scope(principal, account_id)
    phone = normalize_phone(raw_phone)
    if connector is None:
        raise HTTPException(503, "LOOKUP_CONNECTOR_UNAVAILABLE")
    conn = connection_for_account(db, account_id)
    conn_id, uin = conn.id, conn.external_id
    available = getattr(connector, "available", None)
    if available is not None and not available(account_id, conn_id):
        raise HTTPException(503, "LOOKUP_CONNECTOR_UNAVAILABLE")
    now = int(time.time())
    digest = _digest(f"lookup:{principal.session_id}:{account_id}:{phone}")
    # Retain expired request tombstones for a short grace period only; no UID or
    # result is returned once expiry passes. Prune expired rows on future requests.
    db.execute(delete(InboxPhoneLookup).where(InboxPhoneLookup.expires_at < now - 300))
    db.execute(delete(InboxLookupQuota).where(InboxLookupQuota.expires_at < now - 60))
    row_id = uuid.uuid4().hex
    inserted = insert_ignore(db, InboxPhoneLookup, {
        "id": row_id, "user_id": principal.user_id, "session_id": principal.session_id,
        "request_id": request_id, "account_id": account_id, "connection_id": conn_id,
        "grants_fingerprint": principal.grants_fingerprint, "request_digest": digest,
        "expires_at": now + TTL, "status": "PENDING", "uid": "", "display_name": "",
    }, ["session_id", "request_id"])
    if not inserted:
        row = db.scalar(select(InboxPhoneLookup).where(
            InboxPhoneLookup.session_id == principal.session_id, InboxPhoneLookup.request_id == request_id,
        ).execution_options(populate_existing=True))
        if row is None or row.user_id != principal.user_id:
            raise HTTPException(409, "LOOKUP_REQUEST_CONFLICT")
        if not hmac.compare_digest(row.request_digest, digest) or row.account_id != account_id:
            raise HTTPException(409, "LOOKUP_REQUEST_CONFLICT")
        if row.grants_fingerprint != principal.grants_fingerprint or row.connection_id != conn_id:
            raise HTTPException(403, "LOOKUP_INVALIDATED")
        output = _public(row, now)
        db.commit()
        return output
    _reserve_quota(db, principal, account_id, now)
    db.commit()  # durable reservation, never hold DB locks during connector call
    try:
        result = connector.lookup(account_id, conn_id, uin, phone)
        if not isinstance(result, PhoneLookupResult) or result.status not in ("FOUND", "NOT_FOUND", "RATE_LIMITED", "OFFLINE"):
            result = PhoneLookupResult("OFFLINE")
    except Exception:
        result = PhoneLookupResult("OFFLINE")
    db.expire_all()
    row = db.get(InboxPhoneLookup, row_id, populate_existing=True, with_for_update=True)
    if row is None:
        raise HTTPException(410, "LOOKUP_EXPIRED")
    try:
        _current(db, principal, account_id)
        current = connection_for_account(db, account_id)
        if current.id != conn_id or row.expires_at <= int(time.time()):
            raise HTTPException(403, "LOOKUP_INVALIDATED")
    except HTTPException:
        row.status = "INVALIDATED"
        db.commit()
        raise
    if result.status == "FOUND" and not ctdozlite._is_valid_native_thread_id(result.uid, is_group=False):
        result = PhoneLookupResult("OFFLINE")
    row.status = result.status
    row.uid = result.uid if result.status == "FOUND" else ""
    # No phone/full profile in the result, regardless of connector payload.
    name = result.display_name if isinstance(result.display_name, str) else ""
    row.display_name = re.sub(r"[\x00-\x1f\x7f]+", " ", name).strip()[:200] if row.uid else ""
    row.display_name = mask_phone_numbers(row.display_name)
    db.commit()
    return _public(row, int(time.time()))


def open_lookup_conversation(db: Session, principal: DeskPrincipal, account_id: str, lookup_id: str) -> dict:
    require_lookup_scope(principal, account_id)
    ensure_principal_permission(principal, "send")
    row = db.get(InboxPhoneLookup, lookup_id, populate_existing=True, with_for_update=True)
    if row is None or row.session_id != principal.session_id or row.user_id != principal.user_id or row.account_id != account_id:
        raise HTTPException(403, "LOOKUP_FORBIDDEN")
    _current(db, principal, account_id)
    if row.grants_fingerprint != principal.grants_fingerprint:
        raise HTTPException(403, "LOOKUP_INVALIDATED")
    _public(row, int(time.time()))
    if row.status != "FOUND" or not row.uid:
        raise HTTPException(409, "LOOKUP_NOT_FOUND")
    conn = connection_for_account(db, account_id, lock=True)
    if conn.id != row.connection_id or not ctdozlite._is_valid_native_thread_id(row.uid, is_group=False):
        raise HTTPException(403, "LOOKUP_INVALIDATED")
    # Never silently reparent a legacy/orphan thread or convert a GROUP into
    # a PERSON when the source's numeric identifiers collide.
    canonical = f"zalo:{conn.id}:{row.uid}"
    for candidate in db.scalars(select(Conversation).where(
        Conversation.account_id == account_id, Conversation.channel_type == "ZALO",
        Conversation.external_thread_id.endswith(f":{row.uid}"),
    )).all():
        if candidate.external_thread_id != canonical:
            raise HTTPException(409, "LOOKUP_TARGET_RECONCILIATION_REQUIRED")
        context = db.get(ConversationContext, candidate.id, populate_existing=True)
        if context is None or context.peer_kind != "PERSON":
            raise HTTPException(409, "LOOKUP_TARGET_RECONCILIATION_REQUIRED")
    try:
        conv, _ = ctdozlite.ensure_thread_conversation(db, conn, thread_id=row.uid,
                                                       thread_name=row.display_name, is_group=False)
    except ctdozlite.NativeError:
        raise HTTPException(422, "INVALID_LOOKUP_TARGET") from None
    db.commit()
    return {"conversation_id": conv.id, "account_id": conv.account_id,
            "context_version": conv.context_version, "handoff_version": conv.handoff_version}
