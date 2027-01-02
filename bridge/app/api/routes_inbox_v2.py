"""Shared v2 Inbox vertical slice; v1 remains available during rollout."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, literal, select
from sqlalchemy.orm import Session

from app.api.routes_desk import (
    DeskSendRequest, _desk_receipt, desk_list_threads_endpoint, desk_send_message_endpoint, desk_thread_messages_endpoint,
    require_desk_mutation, require_desk_read,
)
from app.core.desk_collab import (
    DeskPrincipal, ensure_principal_account_access, ensure_principal_permission, get_authorized_conversation_for_principal,
    mask_phone_numbers,
    revalidate_desk_principal,
)
from app.core.models import Account, InboxSendRequest, Task, TaskStatus, TaskType
from app.core.phone_lookup import (
    PhoneLookupConnector, connection_for_account, insert_ignore, lookup_phone, open_lookup_conversation,
)
from app.db import get_db

router = APIRouter(prefix="/api/inbox/v2", tags=["unified-inbox-v2"])


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PhoneLookupBody(StrictBody):
    account_id: str = Field(min_length=1, max_length=64)
    phone: str
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class OpenLookupBody(StrictBody):
    account_id: str = Field(min_length=1, max_length=64)
    lookup_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class CRMSearchBody(StrictBody):
    account_id: str = Field(min_length=1, max_length=64)
    query: str = Field(min_length=1, max_length=200)


class SendBody(StrictBody):
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    text: str = Field(default="", max_length=16000)
    reply_to_id: str = Field(default="", max_length=64)
    media_ids: list[str] = Field(default_factory=list, max_length=4)
    expected_context_version: int = Field(ge=0, strict=True)
    expected_handoff_version: int = Field(ge=0, strict=True)


def get_phone_lookup_connector(db: Session = Depends(get_db)) -> PhoneLookupConnector | None:
    from app.config import settings
    from app.connectors.managed_phone_lookup import SupervisedPhoneLookup
    from app.core.worker import worker_manager

    if settings.bridge_process_role != "all":
        return None
    return SupervisedPhoneLookup(db, worker_manager.zalo_supervisor)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.get("/bootstrap")
def bootstrap_endpoint(
    response: Response, principal: DeskPrincipal = Depends(require_desk_read), db: Session = Depends(get_db),
    connector: PhoneLookupConnector | None = Depends(get_phone_lookup_connector),
) -> dict:
    _no_store(response)
    ensure_principal_permission(principal, "view")
    employee = not principal.is_master_token and bool(principal.session_id)
    phone_grant = employee and principal.has_permission("lookup_phone") and principal.has_permission("view_phone")
    accounts = []
    for acc in db.query(Account).order_by(Account.name, Account.id).all():
        if not principal.can_access_account(acc.id):
            continue
        lookup_available = False
        reason = ""
        if phone_grant and connector is not None and acc.channel_type == "ZALO":
            try:
                conn = connection_for_account(db, acc.id)
                available = getattr(connector, "available", None)
                lookup_available = available is None or available(acc.id, conn.id)
                if not lookup_available:
                    from app.connectors.ctdozlite import _safe_meta_dict
                    supervisor = _safe_meta_dict(conn.health_json).get("supervisor")
                    if isinstance(supervisor, dict) and supervisor.get("reason") in (
                        "REBOOT_RECOVERY_NOT_ENABLED", "NEEDS_QR"
                    ):
                        reason = supervisor["reason"]
            except HTTPException:
                pass
        accounts.append({"id": acc.id, "name": acc.name if principal.has_permission("view_phone") else mask_phone_numbers(acc.name),
                         "channel_type": acc.channel_type, "lookup_available": lookup_available,
                         **({"lookup_reason": reason} if reason else {})})
    return {"user_id": principal.user_id, "policy_version": principal.policy_version,
            "grants_fingerprint": principal.grants_fingerprint, "accounts": accounts,
            "permissions": {"view": True, "send": employee and principal.has_permission("send"),
                            "lookup_phone": phone_grant}}


@router.post("/crm/search")
def crm_search_endpoint(
    payload: CRMSearchBody, response: Response,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict:
    """Reuse scoped CRM search. POST keeps the query out of URL/access logs."""
    _no_store(response)
    ensure_principal_permission(principal, "view")
    ensure_principal_account_access(principal, payload.account_id)
    if not payload.query.strip():
        raise HTTPException(422, "EMPTY_CRM_QUERY")
    result = desk_list_threads_endpoint(account_id=payload.account_id, q=payload.query.strip(),
                                         limit=60, offset=0, cursor="", principal=principal, db=db)
    return {"threads": [{"id": row["id"], "account_id": row["account_id"], "customer_name": row["customer_name"]}
                        for row in result.get("threads", [])],
            "has_more": bool(result.get("has_more", False))}


@router.post("/zalo/phone-lookups")
def phone_lookup_endpoint(
    payload: PhoneLookupBody, response: Response,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
    connector: PhoneLookupConnector | None = Depends(get_phone_lookup_connector),
) -> dict:
    _no_store(response)
    return lookup_phone(db, principal, payload.account_id, payload.phone, payload.request_id, connector)


@router.post("/zalo/open-conversation")
def open_conversation_endpoint(
    payload: OpenLookupBody, response: Response,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict:
    _no_store(response)
    return open_lookup_conversation(db, principal, payload.account_id, payload.lookup_id)


@router.get("/conversations/{conversation_id}/messages")
def history_endpoint(
    conversation_id: str, response: Response, limit: int = Query(default=100, ge=1, le=300),
    before: str | None = None, after: str | None = None,
    principal: DeskPrincipal = Depends(require_desk_read), db: Session = Depends(get_db),
) -> dict:
    _no_store(response)
    return desk_thread_messages_endpoint(
        conversation_id=conversation_id, limit=limit, mark_read=False, before=before, after=after,
        overlap=0, client_request_id="", principal=principal, db=db,
    )


def _send_key(user_id: str, account_id: str, request_id: str) -> str:
    return "v2_" + hashlib.sha256(json.dumps([user_id, account_id, request_id]).encode()).hexdigest()[:60]


@router.get("/conversations/{conversation_id}/operations")
def recover_operations_endpoint(
    conversation_id: str, response: Response,
    request_id: str | None = Query(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$"),
    principal: DeskPrincipal = Depends(require_desk_read), db: Session = Depends(get_db),
) -> dict:
    """Read own durable operations after reload; never issue a dispatch."""
    _no_store(response)
    if principal.is_master_token or not principal.session_id:
        raise HTTPException(403, "EMPLOYEE_SESSION_REQUIRED")
    ensure_principal_permission(principal, "view")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    pending = (TaskStatus.PENDING.value, TaskStatus.LEASED.value, TaskStatus.SENDING.value,
               TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value)
    query = select(InboxSendRequest, Task).join(
        Task, Task.idempotency_key == literal(f"desk:{conv.id}:") + InboxSendRequest.key,
    ).where(
        InboxSendRequest.user_id == principal.user_id, InboxSendRequest.account_id == conv.account_id,
        InboxSendRequest.conversation_id == conv.id, Task.account_id == conv.account_id,
        Task.conversation_id == conv.id, Task.origin == "HUMAN", Task.type == TaskType.MESSENGER_SEND.value,
    )
    if request_id:
        query = query.where(InboxSendRequest.key == _send_key(principal.user_id, conv.account_id, request_id))
    rows = db.execute(query.order_by(
        case((Task.status.in_(pending), 0), else_=1), Task.created_at.desc(), Task.id.desc(),
    ).limit(10).execution_options(populate_existing=True)).all()
    operations = []
    for reservation, task in rows:
        receipt = _desk_receipt(db, conv, reservation.key)
        status = (receipt["delivery_status"] if receipt is not None and receipt["created_task_id"] == task.id
                  else "reconciliation_required")
        operations.append({"operation_id": task.id, "request_id": reservation.request_id,
                           "delivery_status": status})
    # A missing exact request is not proof of non-execution: the first submit
    # might still be committing. The caller must not guess or allocate a new ID.
    return {"conversation_id": conv.id, "account_id": conv.account_id, "operations": operations,
            "reconciliation_required": bool(request_id and not operations)}


@router.post("/conversations/{conversation_id}/messages")
def send_endpoint(
    conversation_id: str, payload: SendBody, response: Response,
    principal: DeskPrincipal = Depends(require_desk_mutation), db: Session = Depends(get_db),
) -> dict:
    _no_store(response)
    if principal.is_master_token or not principal.session_id:
        raise HTTPException(403, "EMPLOYEE_SESSION_REQUIRED")
    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "send")
    conv = get_authorized_conversation_for_principal(db, principal, conversation_id)
    # Namespace the v1 durable idempotency key by employee and account, and
    # bind it to exactly one conversation/body before entering the old queue.
    key = _send_key(principal.user_id, conv.account_id, payload.request_id)
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    insert_ignore(db, InboxSendRequest, {
        "key": key, "user_id": principal.user_id, "account_id": conv.account_id,
        "conversation_id": conv.id, "request_id": payload.request_id, "digest": digest,
    }, ["key"])
    row = db.get(InboxSendRequest, key, populate_existing=True)
    if row is None or (row.user_id, row.account_id, row.conversation_id, row.digest) != (
        principal.user_id, conv.account_id, conv.id, digest,
    ):
        db.rollback()
        raise HTTPException(409, "REQUEST_ID_CONFLICT")
    db.commit()
    live = revalidate_desk_principal(db, principal)
    if live is None or live.grants_fingerprint != principal.grants_fingerprint:
        raise HTTPException(403, "SEND_POLICY_CHANGED")
    principal = live
    # The same request may be replayed only through the existing queue and
    # fencing code, never through a separate native send path.
    result = desk_send_message_endpoint(
        conversation_id=conversation_id, principal=principal, db=db,
        payload=DeskSendRequest(
            client_request_id=key, text=payload.text, reply_to_id=payload.reply_to_id,
            media_asset_ids=payload.media_ids, expected_handoff_version=payload.expected_handoff_version,
            expected_context_version=payload.expected_context_version,
        ),
    )
    return {**result, "client_request_id": payload.request_id, "request_id": payload.request_id,
            "operation_id": result["created_task_id"]}


@router.get("/operations/{operation_id}")
def operation_endpoint(
    operation_id: str, response: Response, principal: DeskPrincipal = Depends(require_desk_read),
    db: Session = Depends(get_db),
) -> dict:
    _no_store(response)
    ensure_principal_permission(principal, "view")
    task = db.get(Task, operation_id, populate_existing=True)
    if task is None or not task.conversation_id or task.type != TaskType.MESSENGER_SEND.value:
        raise HTTPException(403, "OPERATION_FORBIDDEN")
    conv = get_authorized_conversation_for_principal(db, principal, task.conversation_id)
    prefix = f"desk:{conv.id}:v2_"
    if task.account_id != conv.account_id or not task.idempotency_key.startswith(prefix):
        raise HTTPException(403, "OPERATION_FORBIDDEN")
    key = task.idempotency_key.removeprefix(f"desk:{conv.id}:")
    row = db.get(InboxSendRequest, key, populate_existing=True)
    if row is None or (row.user_id, row.account_id, row.conversation_id) != (
        principal.user_id, conv.account_id, conv.id,
    ):
        raise HTTPException(403, "OPERATION_FORBIDDEN")
    receipt = _desk_receipt(db, conv, key)
    if receipt is None or receipt["created_task_id"] != task.id:
        raise HTTPException(409, "RECEIPT_UNAVAILABLE")
    return {**receipt, "client_request_id": row.request_id, "request_id": row.request_id, "operation_id": task.id}
