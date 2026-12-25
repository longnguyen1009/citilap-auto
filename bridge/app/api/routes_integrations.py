"""Chatwoot Webhook Router & Backwards-Compatible External Bridge Integration Endpoints."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, StrictInt, ValidationError
from sqlalchemy.orm import Session

from app.api.auth import require_admin_json_mutation, require_admin_read, verify_admin_auth
from app.api.state import catalog_adapter
from app.config import settings
from app.core.engine import (
    QuotaUsage,
    quota_by_account,
    acquire_account_lock,
    authorize_dispatch,
    complete_task_dispatch,
    is_stop_all_enabled,
    lease_next_task,
    release_account_lock,
)
from app.core.kpi import MessengerAIConsultant
from app.core.models import (
    Account,
    AccountStatus,
    AuditLog,
    ChannelType,
    Conversation,
    DiscoveredPost,
    FacebookGroup,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.sync import handle_chatwoot_message_webhook
from app.db import get_db
from app.transport import FacebookGroupPipeline
from app.transport.chatwoot import (
    ChatwootClient,
    normalize_native_chatwoot_webhook,
    verify_chatwoot_shared_token,
    verify_webhook_hmac_signature,
)
from app.transport.playwright_facebook import (
    GroupPlaywrightDriver,
    PersonalMessengerAdapter,
    PersonalMessengerTier,
    clean_facebook_url,
    extract_vn_phones,
)

router = APIRouter()


class ChatwootWebhookPayload(BaseModel):
    inbox_type: str  # FANPAGE_NATIVE | PERSONAL_API_CHANNEL
    account_id: str
    external_thread_id: str
    external_msg_id: str
    message_type: str  # incoming | outgoing
    private: bool = False
    source_id: str | None = None
    content_text: str = ""
    chatwoot_conversation_id: int | None = None
    chatwoot_message_id: int | None = None
    customer_name: str | None = None


class ExtensionSyncPayload(BaseModel):
    platform: str = "facebook"
    accountId: str = "acc_sale_1"
    label: str | None = None
    cookies: dict[str, Any] = {}
    cookieCount: int = 0
    missing: list[str] = []
    userAgent: str | None = None
    mode: str = "create"


class ExtensionLeadItem(BaseModel):
    author: str | None = None
    authorUrl: str | None = None
    text: str = ""
    postUrl: str | None = None
    phones: list[str] = []
    groupId: str | None = None
    intent: str | None = None
    source: str | None = "extension-feed"
    creationTime: int | float | None = None
    commentCount: int | None = 0


class ExtensionLeadsPayload(BaseModel):
    platform: str = "facebook"
    accountId: str = "acc_sale_1"
    groupId: str | None = None
    source: str = "extension-feed"
    leads: list[ExtensionLeadItem] = []
    stats: dict[str, Any] | None = None


class ExtensionGroupItem(BaseModel):
    groupId: str
    name: str = ""
    url: str | None = None
    memberCount: int | None = None
    privacy: str | None = None


class ExtensionGroupsPayload(BaseModel):
    accountId: str = "acc_sale_1"
    groups: list[ExtensionGroupItem] = []


class BridgeResultPayload(BaseModel):
    taskId: str
    workerId: str
    taskLeaseGeneration: StrictInt
    accountLockGeneration: StrictInt
    result: dict[str, Any] = {}


class ExtensionMessengerMsgItem(BaseModel):
    externalMsgId: str
    text: str = ""
    isOutgoing: bool = False


class ExtensionMessengerObservePayload(BaseModel):
    accountId: str = "acc_sale_1"
    threadId: str
    customerName: str | None = None
    sourceGroupId: str | None = None
    chatwootConversationId: int | None = None
    messages: list[ExtensionMessengerMsgItem] = []


class ExtensionCommentReplyItem(BaseModel):
    replyCommentId: str | None = None
    parentCommentId: str | None = None
    author: str | None = None
    authorId: str | None = None
    authorUrl: str | None = None
    text: str = ""


class ExtensionCommentRepliesPayload(BaseModel):
    accountId: str = "acc_sale_1"
    discoveredPostId: str | None = None
    fbPostId: str | None = None
    postUrl: str | None = None
    comments: list[ExtensionCommentReplyItem] = []


@router.post("/api/webhooks/chatwoot")
async def chatwoot_webhook_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    # IMP-01: Verify webhook authenticity over RAW BYTES before parsing JSON or writing to DB.
    secret = settings.chatwoot_webhook_secret.strip()
    if not secret:
        raise HTTPException(status_code=503, detail="CHATWOOT_WEBHOOK_SECRET_NOT_CONFIGURED")

    raw_body = await request.body()
    auth_mode = settings.chatwoot_webhook_auth_mode.strip().lower()

    if auth_mode == "hmac":
        ok, reason = verify_webhook_hmac_signature(
            raw_body=raw_body,
            signature_header=request.headers.get("X-Chatwoot-Signature"),
            secret=secret,
            timestamp_header=request.headers.get("X-Chatwoot-Timestamp"),
            require_timestamp=True,
        )
        if not ok:
            raise HTTPException(status_code=401, detail=reason)
    elif auth_mode == "v3_14_shared_token":
        ok, reason = verify_chatwoot_shared_token(
            provided_token=request.query_params.get("webhook_token"),
            secret=secret,
        )
        if not ok:
            raise HTTPException(status_code=401, detail=reason)
    else:
        raise HTTPException(
            status_code=503,
            detail=f"UNSUPPORTED_CHATWOOT_WEBHOOK_AUTH_MODE:{auth_mode}",
        )

    try:
        raw_obj = json.loads(raw_body.decode("utf-8"))
        if not isinstance(raw_obj, dict):
            raise ValueError("Webhook body must be a JSON object")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"INVALID_JSON_PAYLOAD:{exc}") from exc

    norm_status, normalized_dict = normalize_native_chatwoot_webhook(raw_obj, db)
    if norm_status.startswith("IGNORED_EVENT") or norm_status == "UNMAPPED_INBOX":
        return {"status": "ignored", "reason": norm_status}

    try:
        payload = ChatwootWebhookPayload.model_validate(normalized_dict)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    outcome = handle_chatwoot_message_webhook(
        db,
        inbox_type=payload.inbox_type,
        account_id=payload.account_id,
        external_thread_id=payload.external_thread_id,
        external_msg_id=payload.external_msg_id,
        message_type=payload.message_type,
        private=payload.private,
        source_id=payload.source_id,
        content_text=payload.content_text,
        chatwoot_conversation_id=payload.chatwoot_conversation_id,
        chatwoot_message_id=payload.chatwoot_message_id,
        customer_name=payload.customer_name,
    )

    # Real-time 2-way dispatch & AI Co-pilot inside Chatwoot (skipped in offline heuristic test mode)
    if settings.ai_provider_mode != "heuristic_fallback":
        acc = db.get(Account, payload.account_id)
        if outcome.action == "HUMAN_DISPATCH_QUEUED" and acc is not None:
            if acc.channel_type == "ZALO" or acc.id.startswith("acc_pancake_"):
                try:
                    from app.core.worker import worker_manager

                    worker_manager.orchestrator.run_account_tick(db, account_id=acc.id)
                except Exception:
                    pass
        elif outcome.action == "INGESTED_INBOUND" and outcome.conversation_id and acc is not None:
            conv = db.get(Conversation, outcome.conversation_id)
            if (conv is not None and conv.handoff_state == HandoffState.AI_AUTO.value
                    and acc.messenger_mode == MessengerMode.AI_AUTO.value):
                # Ingestion already persisted the turn or its batch. Only the worker should call AI.
                from app.core.realtime_bus import wake_connector_outbound

                wake_connector_outbound()
            elif conv is not None and conv.handoff_state in (HandoffState.AI_DRAFT.value, HandoffState.AI_AUTO.value):
                try:
                    consultant = MessengerAIConsultant(
                        catalog_adapter=catalog_adapter,
                        chatwoot_client=ChatwootClient(dry_run=not bool(settings.chatwoot_api_access_token.strip())),
                    )
                    db.info["ai_read_only"] = True
                    await run_in_threadpool(
                        consultant.handle_customer_turn,
                        db,
                        conversation_id=conv.id,
                        customer_text=payload.content_text,
                    )
                except Exception:
                    pass

    return {
        "status": "ok",
        "action": outcome.action,
        "conversation_id": outcome.conversation_id,
        "message_id": outcome.message_id,
        "created_task_id": outcome.created_task_id,
        "handoff_state": outcome.handoff_state,
        "handoff_version": outcome.handoff_version,
        "context_version": outcome.context_version,
    }


@router.get("/api/health")
def extension_api_health(
    _auth: str = Depends(require_admin_read),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    snap = catalog_adapter.get_snapshot()
    accounts = db.query(Account).order_by(Account.id).all()
    usage = quota_by_account(db)
    return {
        "ok": True,
        "status": "ok",
        "pid": os.getpid(),
        "stop_all": is_stop_all_enabled(db),
        "catalog_version": snap.snapshot_version,
        "accounts": [
            {
                "id": a.id,
                "name": a.name,
                "persona_id": a.persona_id,
                "group_mode": a.group_mode,
                "messenger_mode": a.messenger_mode,
                "status": a.status,
                "stop_flag": a.stop_flag,
                **usage.get(a.id, QuotaUsage())._asdict(),
                "max_comments_per_hour": a.max_comments_per_hour,
                "max_comments_per_day": a.max_comments_per_day,
                "max_posts_per_day": a.max_posts_per_day,
            }
            for a in accounts
        ],
    }


@router.post("/api/extension/sync")
def extension_sync_account_endpoint(
    payload: ExtensionSyncPayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    acc = db.get(Account, payload.accountId)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account {payload.accountId} not found")

    logged_in = len(payload.missing) == 0 and (
        payload.cookieCount > 0 or len(payload.cookies) > 0
    )
    if payload.label and payload.label.strip():
        acc.name = payload.label.strip()[:128]

    db.add(
        AuditLog(
            actor=f"extension:{payload.accountId}",
            action="EXTENSION_ACCOUNT_SYNC",
            account_id=acc.id,
            result="LOGGED_IN" if logged_in else "MISSING_COOKIES",
            details_json=json.dumps(
                {
                    "platform": payload.platform,
                    "cookie_count": payload.cookieCount or len(payload.cookies),
                    "missing": payload.missing,
                    "c_user": payload.cookies.get("c_user") if isinstance(payload.cookies, dict) else None,
                },
                ensure_ascii=False,
            ),
            created_at=utcnow(),
        )
    )
    db.commit()
    return {
        "ok": True,
        "updated": True,
        "loggedIn": logged_in,
        "account": {
            "id": acc.id,
            "label": acc.name,
            "name": acc.name,
            "persona_id": acc.persona_id,
            "status": acc.status,
            "group_mode": acc.group_mode,
        },
    }


def _resolve_or_create_extension_group(
    db: Session,
    *,
    raw_group_id: str | None,
    account_id: str,
) -> FacebookGroup:
    gid = (raw_group_id or "").strip() or "grp_sv"
    grp = db.get(FacebookGroup, gid)
    if grp is not None:
        return grp
    by_fb_id = db.query(FacebookGroup).filter(FacebookGroup.fb_group_id == gid).first()
    if by_fb_id is not None:
        return by_fb_id
    new_internal_id = gid if gid.startswith("grp_") else f"grp_ext_{gid[:32]}"
    existing = db.get(FacebookGroup, new_internal_id)
    if existing is not None:
        return existing
    new_grp = FacebookGroup(
        id=new_internal_id,
        fb_group_id=gid,
        name=f"Group Facebook {gid}",
        allow_comment=True,
        allow_post=True,
        assigned_account_id=account_id,
        created_at=utcnow(),
    )
    db.add(new_grp)
    db.commit()
    return new_grp


@router.post("/api/extension/leads")
def extension_push_leads_endpoint(
    payload: ExtensionLeadsPayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    acc = db.get(Account, payload.accountId)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account {payload.accountId} not found")

    grp = _resolve_or_create_extension_group(
        db,
        raw_group_id=payload.groupId,
        account_id=acc.id,
    )
    pipeline = FacebookGroupPipeline(catalog_adapter=catalog_adapter)

    created_count = 0
    with_phone_count = 0
    processed_items: list[dict[str, Any]] = []

    for item in payload.leads:
        text_val = (item.text or "").strip()
        if not text_val:
            continue
        cleaned_post_url = clean_facebook_url(item.postUrl)
        fb_post_id: str | None = None
        if cleaned_post_url:
            m_post = re.search(r"(?:/posts/|/permalink/|story_fbid=)(\d{6,25})", cleaned_post_url)
            if m_post:
                fb_post_id = m_post.group(1)
        if not fb_post_id and text_val:
            digest = hashlib.sha256(f"{grp.id}|{item.author or ''}|{text_val[:160]}".encode("utf-8")).hexdigest()[:12]
            fb_post_id = f"ext_post_{digest}"

        already_exists = (
            db.query(DiscoveredPost).filter(DiscoveredPost.fb_post_id == fb_post_id).first() is not None
            if fb_post_id
            else False
        )

        author_id: str | None = None
        if item.authorUrl:
            m_uid = re.search(r"(?:/user/|profile\.php\?id=)(\d{6,25})", item.authorUrl)
            if m_uid:
                author_id = m_uid.group(1)
            else:
                m_slug = re.search(r"facebook\.com/([A-Za-z0-9._-]{3,64})", item.authorUrl)
                if m_slug and m_slug.group(1) not in {"groups", "profile.php", "people", "posts", "permalink.php"}:
                    author_id = f"fb_user_{m_slug.group(1)}"
        if not author_id and item.author:
            slug = re.sub(r"[^a-z0-9]+", "_", item.author.lower()).strip("_")
            if slug:
                author_id = f"fb_author_{slug[:36]}"

        phones = list(dict.fromkeys([*(item.phones or []), *extract_vn_phones(f"{text_val} {item.author or ''}")]))
        if phones:
            with_phone_count += 1

        effective_account_id = grp.assigned_account_id or acc.id
        post, task = pipeline.process_scanned_post(
            db,
            group_id=grp.id,
            account_id=effective_account_id,
            fb_post_id=fb_post_id,
            author_id=author_id,
            author_name=item.author,
            content_text=text_val,
            post_url=cleaned_post_url,
            created_timestamp=item.creationTime if item.creationTime else int(utcnow().timestamp()) - 120,
            existing_sales_comments_count=int(item.commentCount or 0),
        )
        if not already_exists:
            created_count += 1

        processed_items.append(
            {
                "discovered_post_id": post.id,
                "fb_post_id": post.fb_post_id,
                "author_name": post.author_name,
                "status": post.status,
                "lead_score": post.lead_score,
                "phones": phones,
                "content_text": post.content_text,
                "rendered_comment_text": post.rendered_comment_text,
                "created_task_id": task.id if task else None,
            }
        )

    return {
        "ok": True,
        "received": len(payload.leads),
        "created": created_count,
        "withPhone": with_phone_count,
        "groupId": grp.id,
        "items": processed_items,
    }


@router.post("/api/extension/groups")
def extension_sync_groups_endpoint(
    payload: ExtensionGroupsPayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    added = 0
    for g in payload.groups[:100]:
        fb_gid = (g.groupId or "").strip()
        if not fb_gid:
            continue
        existing = db.query(FacebookGroup).filter(FacebookGroup.fb_group_id == fb_gid).first()
        if existing is None:
            internal_id = f"grp_{fb_gid[:36]}"
            if db.get(FacebookGroup, internal_id) is None:
                db.add(
                    FacebookGroup(
                        id=internal_id,
                        fb_group_id=fb_gid,
                        name=(g.name or f"Group {fb_gid}")[:250],
                        allow_comment=True,
                        allow_post=True,
                        assigned_account_id=payload.accountId,
                        created_at=utcnow(),
                    )
                )
                added += 1
    db.commit()
    return {"ok": True, "received": len(payload.groups), "added": added}


def _bridge_mutation(request: Request) -> str:
    if re.fullmatch(r"chrome-extension://[a-p]{32}", request.headers.get("origin", "")):
        if verify_admin_auth(request) != "header_token":
            raise HTTPException(status_code=403, detail="EXTENSION_TOKEN_REQUIRED")
        return "header_token"
    return require_admin_json_mutation(request)


def _release_extension_turn(db: Session, account_id: str, worker_id: str, generation: int) -> None:
    # One request owns one turn. Release only before handoff or after its matching result.
    def finished(aid: str, owner: str, gen: int) -> bool:
        return db.query(Task.id).filter(
            Task.account_id == aid, Task.lease_owner == owner,
            Task.status.in_([TaskStatus.LEASED.value, TaskStatus.SENDING.value]),
        ).first() is None

    release_account_lock(db, account_id, worker_id, generation, fence_callback=finished)


@router.post("/api/bridge/next")
def extension_poll_next_bridge_task(
    account_id: str,
    kind: Literal["scan", "dm"] | None = None,
    platform: Literal["facebook"] = "facebook",
    _auth: str = Depends(_bridge_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if is_stop_all_enabled(db):
        return {"ok": True, "task": None, "reason": "STOP_ALL_ENABLED"}

    acc = db.get(Account, account_id)
    if not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        return {"ok": True, "task": None, "reason": "ACCOUNT_INACTIVE_OR_STOPPED"}

    from app.core.worker import is_connector_outbound_target

    if acc.channel_type != ChannelType.PERSONAL.value or is_connector_outbound_target(
        channel_type=acc.channel_type, account_id=account_id
    ):
        return {"ok": True, "task": None, "reason": "UNSUPPORTED_ACCOUNT"}

    def supported(task: Task) -> bool:
        if task.type == TaskType.GROUP_COMMENT:
            return True
        conv = db.get(Conversation, task.conversation_id) if task.conversation_id else None
        if not conv or conv.account_id != account_id or conv.channel_type != ChannelType.PERSONAL:
            return False
        try:
            payload = json.loads(task.payload_json)
        except (TypeError, ValueError):
            return False
        return (
            isinstance(payload, dict) and "_trial_mid" not in payload
            and bool(conv.external_thread_id.strip())
            and payload.get("external_thread_id") == conv.external_thread_id
            and isinstance(payload.get("text"), str) and bool(payload["text"].strip())
            and not is_connector_outbound_target(
                channel_type=conv.channel_type, account_id=account_id, external_thread_id=conv.external_thread_id
            )
        )

    types = {"scan": TaskType.GROUP_COMMENT.value, "dm": TaskType.MESSENGER_SEND.value}
    worker_id = f"ext_worker_{uuid.uuid4().hex}"
    acquired_lock = acquire_account_lock(db, account_id=account_id, worker_id=worker_id)
    if acquired_lock is None:
        return {"ok": True, "task": None, "reason": "ACCOUNT_LOCK_BUSY"}
    lock_gen = acquired_lock.lock_generation

    leased = lease_next_task(
        db, account_id=account_id, worker_id=worker_id,
        allowed_types=[types[kind]] if kind else list(types.values()),
        can_lease=supported,
    )
    if leased is None and kind is None:
        leased = lease_next_task(db, account_id=account_id, worker_id=worker_id, allowed_types=[types["scan"]])
    if leased is None:
        _release_extension_turn(db, account_id, worker_id, lock_gen)
        return {"ok": True, "task": None}

    validator = catalog_adapter.make_task_validator(task=db.get(Task, leased.task_id))
    authorized, auth_reason = authorize_dispatch(
        db,
        task_id=leased.task_id,
        worker_id=worker_id,
        task_lease_generation=leased.lease_generation,
        account_lock_generation=lock_gen,
        pre_send_catalog_validator=validator,
    )
    if not authorized:
        _release_extension_turn(db, account_id, worker_id, lock_gen)
        return {"ok": True, "task": None, "reason": auth_reason}

    task_row = db.get(Task, leased.task_id)
    if task_row is None:
        return {"ok": True, "task": None}

    try:
        payload_obj = json.loads(task_row.payload_json or "{}")
    except Exception:
        payload_obj = {}

    if task_row.type == "MESSENGER_SEND":
        return {
            "ok": True,
            "task": {
                "id": task_row.id,
                "kind": "dm",
                "accountId": account_id,
                "workerId": worker_id,
                "taskLeaseGeneration": leased.lease_generation,
                "accountLockGeneration": lock_gen,
                "dm": {
                    "threadId": payload_obj.get("external_thread_id"),
                    "userId": payload_obj.get("external_thread_id"),
                    "author": payload_obj.get("customer_name"),
                    "text": payload_obj.get("text", ""),
                },
            },
        }

    fb_post_id = payload_obj.get("fb_post_id") or ""
    post_url = payload_obj.get("post_url")
    if not post_url and task_row.discovered_post_id:
        linked_post = db.get(DiscoveredPost, task_row.discovered_post_id)
        if linked_post and linked_post.post_url:
            post_url = linked_post.post_url
    if not post_url and fb_post_id:
        post_url = f"https://www.facebook.com/{fb_post_id}"
    return {
        "ok": True,
        "task": {
            "id": task_row.id,
            "kind": "scan",
            "action": "bump",
            "accountId": account_id,
            "workerId": worker_id,
            "taskLeaseGeneration": leased.lease_generation,
            "accountLockGeneration": lock_gen,
            "options": {
                "url": post_url,
                "message": payload_obj.get("text", ""),
            },
        },
    }


@router.post("/api/bridge/result")
def extension_report_bridge_task_result(
    payload: BridgeResultPayload,
    _auth: str = Depends(_bridge_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    task = db.get(Task, payload.taskId)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    worker_id = payload.workerId
    if not worker_id.startswith("ext_worker_") or task.type not in (TaskType.GROUP_COMMENT, TaskType.MESSENGER_SEND):
        raise HTTPException(status_code=409, detail="NOT_EXTENSION_TASK")
    lease_gen = payload.taskLeaseGeneration
    lock_gen = payload.accountLockGeneration

    res = payload.result or {}
    is_ok = bool(res.get("ok")) and (res.get("sent", True) is not False)
    outcome = TaskStatus.SUCCEEDED if is_ok else TaskStatus.UNCERTAIN
    err_msg = None if is_ok else str(res.get("error") or res.get("remaining") or "EXTENSION_EXECUTION_UNCERTAIN")
    ext_exec_id = str(res.get("external_id") or f"ext_exec_{task.id}")
    if task.type == TaskType.GROUP_COMMENT.value:
        post = db.get(DiscoveredPost, task.discovered_post_id) if task.discovered_post_id else None
        if (not is_ok or not post or not ext_exec_id.isascii() or not ext_exec_id.isdecimal()
                or ext_exec_id == post.fb_post_id or res.get("pending")):
            is_ok = False
            outcome = TaskStatus.UNCERTAIN
            err_msg = err_msg or "COMMENT_ID_UNVERIFIED"
            ext_exec_id = ""

    try:
        complete_task_dispatch(
            db,
            task_id=task.id,
            outcome=outcome,
            worker_id=worker_id,
            task_lease_generation=lease_gen,
            account_lock_generation=lock_gen,
            external_msg_id=ext_exec_id,
            error_message=err_msg,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _release_extension_turn(db, task.account_id, worker_id, lock_gen)

    return {"ok": True, "taskId": task.id, "status": outcome.value}


@router.post("/api/extension/messenger-observe")
def extension_observe_messenger_endpoint(
    payload: ExtensionMessengerObservePayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    acc = db.get(Account, payload.accountId)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account {payload.accountId} not found")
    thread_id = (payload.threadId or "").strip()
    if not thread_id:
        raise HTTPException(status_code=400, detail="threadId is required")

    adapter = PersonalMessengerAdapter(tier=PersonalMessengerTier.N2_TWO_WAY_REPLY)
    ingested_count = 0
    last_conv_id: str | None = None
    last_handoff: str | None = None
    ai_actions: list[dict[str, Any]] = []

    for msg_item in payload.messages[:30]:
        text_val = (msg_item.text or "").strip()
        ext_mid = (msg_item.externalMsgId or "").strip()
        if not text_val or not ext_mid:
            continue
        obs = adapter.handle_observed_dom_message(
            db,
            account_id=acc.id,
            external_thread_id=thread_id,
            external_msg_id=ext_mid,
            content_text=text_val,
            is_outgoing_on_dom=bool(msg_item.isOutgoing),
            customer_name=payload.customerName,
            source_group_id=payload.sourceGroupId,
            chatwoot_conversation_id=payload.chatwootConversationId,
        )
        last_conv_id = obs.get("conversation_id") or last_conv_id
        last_handoff = obs.get("handoff_state") or last_handoff
        if obs.get("status") in ("INGESTED_INBOUND", "UNKNOWN_OUTGOING_FAILSAFE_HUMAN_ACTIVE"):
            ingested_count += 1

        if obs.get("status") == "INGESTED_INBOUND" and not msg_item.isOutgoing and last_conv_id:
            conv = db.get(Conversation, last_conv_id)
            if conv is not None and conv.handoff_state in (
                HandoffState.AI_DRAFT.value,
                HandoffState.AI_AUTO.value,
            ):
                consultant = MessengerAIConsultant(
                    catalog_adapter=catalog_adapter,
                    chatwoot_client=ChatwootClient(dry_run=True),
                )
                ai_res = consultant.handle_customer_turn(
                    db,
                    conversation_id=conv.id,
                    customer_text=text_val,
                )
                ai_actions.append(ai_res)
                draft_txt = ai_res.get("draft_text") or ai_res.get("rendered_text")
                if draft_txt:
                    prefix = (
                        "[AI NHÁP PRIVATE NOTE — CHƯA GỬI KHÁCH]\n"
                        if ai_res.get("action") == "AI_DRAFT_PRIVATE_NOTE_CREATED"
                        else "[AI TỰ ĐỘNG TRẢ LỜI (AI_AUTO)]\n"
                    )
                    db.add(
                        Message(
                            id=f"msg_ai_{uuid.uuid4().hex[:10]}",
                            conversation_id=conv.id,
                            channel_type=conv.channel_type,
                            account_id=conv.account_id,
                            external_msg_id=f"m_ai_ext_{uuid.uuid4().hex[:8]}",
                            sender_origin=SenderOrigin.AI.value,
                            source_id=f"br:ext_ai:{uuid.uuid4().hex[:8]}",
                            content_text=f"{prefix}{draft_txt}",
                        )
                    )
                    db.commit()

    return {
        "ok": True,
        "accountId": acc.id,
        "threadId": thread_id,
        "received": len(payload.messages),
        "ingested": ingested_count,
        "conversation_id": last_conv_id,
        "handoff_state": last_handoff,
        "ai_actions": ai_actions,
    }


@router.post("/api/extension/comment-replies")
def extension_detect_comment_replies_endpoint(
    payload: ExtensionCommentRepliesPayload,
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    post: DiscoveredPost | None = None
    if payload.discoveredPostId:
        post = db.get(DiscoveredPost, payload.discoveredPostId.strip())
    if post is None and payload.fbPostId:
        post = (
            db.query(DiscoveredPost)
            .filter(DiscoveredPost.fb_post_id == payload.fbPostId.strip())
            .first()
        )
    if post is None and payload.postUrl:
        cleaned_url = clean_facebook_url(payload.postUrl)
        if cleaned_url:
            m_pid = re.search(r"(?:/posts/|/permalink/|story_fbid=)(\d{6,25})", cleaned_url)
            if m_pid:
                post = (
                    db.query(DiscoveredPost)
                    .filter(DiscoveredPost.fb_post_id == m_pid.group(1))
                    .first()
                )
            if post is None:
                post = (
                    db.query(DiscoveredPost)
                    .filter(DiscoveredPost.post_url == cleaned_url)
                    .first()
                )

    if post is None or post.assigned_account_id != payload.accountId:
        return {
            "ok": True,
            "matched_replies": 0,
            "discovered_post_id": None,
            "has_customer_reply": False,
        }

    observed_replies: list[dict[str, str]] = []
    for c in payload.comments[:80]:
        text_val = (c.text or "").strip()
        if not text_val:
            continue
        aid = (c.authorId or "").strip() or None
        if not aid and c.authorUrl:
            m_uid = re.search(r"(?:/user/|profile\.php\?id=)(\d{6,25})", c.authorUrl)
            if m_uid:
                aid = m_uid.group(1)
            else:
                m_slug = re.search(r"facebook\.com/([A-Za-z0-9._-]{3,64})", c.authorUrl)
                if m_slug and m_slug.group(1) not in {"groups", "profile.php", "people", "posts", "permalink.php"}:
                    aid = f"fb_user_{m_slug.group(1)}"
        if not post.external_comment_id and not aid and c.author and post.author_name and c.author.strip().lower() == post.author_name.strip().lower():
            aid = post.author_id
        if not aid and c.author:
            slug = re.sub(r"[^a-z0-9]+", "_", c.author.lower()).strip("_")
            if slug:
                aid = f"fb_author_{slug[:36]}"
        observed_replies.append({
            "author_id": aid or "", "text": text_val,
            "parent": c.parentCommentId or "", "id": c.replyCommentId or "",
        })

    driver = GroupPlaywrightDriver()
    matched = driver.detect_customer_reply_on_comment(
        db,
        discovered_post_id=post.id,
        observed_replies=observed_replies,
    )
    db.refresh(post)
    return {
        "ok": True,
        "matched_replies": 1 if matched else 0,
        "discovered_post_id": post.id,
        "fb_post_id": post.fb_post_id,
        "has_customer_reply": bool(post.has_customer_reply),
    }


@router.post("/api/custom-ops")
def extension_save_custom_op_endpoint(
    op: dict[str, Any],
    _auth: str = Depends(require_admin_json_mutation),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    op_id = f"op_{uuid.uuid4().hex[:10]}"
    db.add(
        AuditLog(
            actor="extension_recorder",
            action="EXTENSION_CUSTOM_OP_SAVED",
            result=op_id,
            details_json=json.dumps(op, ensure_ascii=False)[:4000],
            created_at=utcnow(),
        )
    )
    db.commit()
    return {"ok": True, "id": op_id}


@router.post("/api/webhooks/vietqr-bank")
async def vietqr_bank_webhook_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fail-closed HMAC-SHA256 webhook for bank/VietQR deposit reconciliation (P1.2).

    Never auto-confirms or auto-messages customers.
    """
    from app.autosale.sales_tools import SalesToolError, ingest_bank_deposit_event

    secret = (settings.vietqr_bank_webhook_secret or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="VIETQR_BANK_WEBHOOK_SECRET_NOT_CONFIGURED")

    raw_body = await request.body()
    sig_header = (request.headers.get("X-VietQR-Signature") or "").strip()
    if not sig_header:
        raise HTTPException(status_code=401, detail="MISSING_VIETQR_SIGNATURE")
    provided_sig = sig_header[7:].strip().lower() if sig_header.lower().startswith("sha256=") else sig_header.lower()
    expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise HTTPException(status_code=401, detail="INVALID_VIETQR_SIGNATURE")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a JSON object")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"INVALID_JSON_PAYLOAD:{exc}") from exc

    raw_amount = payload.get("amount_vnd") if "amount_vnd" in payload else payload.get("amount", 0)
    try:
        parsed_amount = int(raw_amount) if raw_amount is not None else 0
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="INVALID_AMOUNT_VND") from exc

    try:
        record = ingest_bank_deposit_event(
            db,
            external_tx_id=str(payload.get("external_tx_id") or payload.get("transaction_id") or ""),
            amount_vnd=parsed_amount,
            memo=str(payload.get("memo") or payload.get("description") or payload.get("content") or ""),
            bank_code=str(payload.get("bank_code") or ""),
            bank_account_no=str(payload.get("bank_account_no") or ""),
            raw_payload=payload,
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "reconciliation": record}


@router.post("/api/webhooks/carrier-shipment")
async def carrier_shipment_webhook_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fail-closed HMAC-SHA256 webhook for carrier delivery/COD updates (P1.3).

    Never blacklists customers and never auto-messages customers.
    """
    from app.autosale.sales_tools import SalesToolError, ingest_carrier_shipment_event

    secret = (settings.carrier_webhook_secret or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="CARRIER_WEBHOOK_SECRET_NOT_CONFIGURED")

    raw_body = await request.body()
    sig_header = (request.headers.get("X-Carrier-Signature") or "").strip()
    if not sig_header:
        raise HTTPException(status_code=401, detail="MISSING_CARRIER_SIGNATURE")
    provided_sig = sig_header[7:].strip().lower() if sig_header.lower().startswith("sha256=") else sig_header.lower()
    expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise HTTPException(status_code=401, detail="INVALID_CARRIER_SIGNATURE")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a JSON object")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"INVALID_JSON_PAYLOAD:{exc}") from exc

    try:
        shipment = ingest_carrier_shipment_event(
            db,
            tracking_code=str(payload.get("tracking_code") or ""),
            status=str(payload.get("status") or ""),
            carrier_event=str(payload.get("carrier_event") or payload.get("event") or ""),
            cod_collected=bool(payload.get("cod_collected", False)),
        )
    except SalesToolError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.to_http_detail()) from exc
    return {"ok": True, "shipment": shipment}
