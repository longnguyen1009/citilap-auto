"""Shared v2 Inbox vertical slice; v1 remains available during rollout."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.routes_desk import (
    DeskSendRequest, _desk_receipt, desk_send_message_endpoint, desk_thread_messages_endpoint,
    require_desk_mutation, require_desk_read,
)
from app.core.desk_collab import (
    DeskPrincipal, ensure_principal_permission, get_authorized_conversation_for_principal,
    revalidate_desk_principal,
)
from app.core.models import InboxSendRequest, Task, TaskType
from app.core.phone_lookup import (
    PhoneLookupConnector, insert_ignore, lookup_phone, open_lookup_conversation,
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


class SendBody(StrictBody):
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    text: str = Field(default="", max_length=16000)
    reply_to_id: str = Field(default="", max_length=64)
    media_ids: list[str] = Field(default_factory=list, max_length=4)
    expected_context_version: int = Field(ge=0, strict=True)
    expected_handoff_version: int = Field(ge=0, strict=True)


def get_phone_lookup_connector() -> PhoneLookupConnector | None:
    """Fail closed until the reviewed native lookup-only adapter is installed."""
    return None


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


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
    key = "v2_" + hashlib.sha256(json.dumps([principal.user_id, conv.account_id, payload.request_id]).encode()).hexdigest()[:60]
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
