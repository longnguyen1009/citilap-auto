"""Account-scoped Zalo reaction commands. Provider summaries stay separate from command receipts."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import timedelta
from typing import get_args

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.connector_contract import ReactionIcon
from app.core.desk_collab import (
    ConversationAssignment, DeskPrincipal, DeskSession, DeskUser, DeskUserPolicy,
    build_principal_from_user, ensure_principal_permission, get_authorized_conversation_for_principal,
)
from app.core.desk_sync import record_desk_sync_event
from app.core.message_history import parse_message_metadata_dict
from app.core.message_parity import extract_cli_msg_id, is_recalled_message_meta
from app.core.models import (
    Account, ConversationContext, ExternalConnection, Message, MessageContent, Task,
    TaskType, utcnow,
)


class ReactionRequest(BaseModel, extra="forbid"):
    icon: ReactionIcon
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{16,64}$")
    previous_task_id: str = Field(max_length=64)
    expected_handoff_version: int = Field(ge=0)
    expected_context_version: int = Field(ge=0)


def _dict(raw):
    try:
        obj = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def relay_ready(conn: ExternalConnection | None) -> bool:
    if not conn or conn.connector_type != "zalo_ctdozlite" or not conn.enabled or conn.status != "CONNECTED":
        return False
    proof = _dict(conn.health_json).get("reaction_v1")
    return bool(
        _dict(conn.meta_json).get("relay_mode") is True and isinstance(proof, dict)
        and proof.get("uin") == conn.external_id and conn.account_id == f"acc_zalo_{conn.external_id}"
        and type(proof.get("at")) is int and 0 <= time.time() - proof["at"] < 90
    )


def managed_child(conn):
    from app.config import settings
    from app.connectors.ctdozlite_supervisor import extract_valid_enrollment
    from app.core.worker import worker_manager

    if (not conn or not conn.enabled or conn.status != "CONNECTED" or settings.bridge_process_role != "all"
            or conn.connector_type != "zalo_ctdozlite" or _dict(conn.meta_json).get("relay_mode")
            or conn.account_id != f"acc_zalo_{conn.external_id}"):
        return None
    binding = extract_valid_enrollment(conn)
    if not binding:
        return None
    child = worker_manager.zalo_supervisor.get_owned_child(conn.id)
    if (child and child.binding == binding and child.uin == conn.external_id and child.reaction_token
            and child.reaction_verified_at is not None and 0 <= time.monotonic() - child.reaction_verified_at <= 60
            and child.process.poll() is None):
        return child
    return None


def reaction_ready(conn):
    return relay_ready(conn) or managed_child(conn) is not None


def _post_managed(child, body):
    import httpx

    with httpx.Client(trust_env=False, follow_redirects=False, timeout=25) as client:
        response = client.post(
            f"http://127.0.0.1:{child.port}/api/v1/managed/reaction",
            headers={"Authorization": f"Bearer {child.reaction_token}"}, json=body,
        )
        if response.status_code != 200:
            return False
        receipt = response.json()
        return (isinstance(receipt, dict) and receipt.get("reaction_ack") is True
                and receipt.get("is_group") is body["is_group"] and receipt == {**body, "reaction_ack": True})


def is_managed_reaction(task):
    target = _dict(task.payload_json).get("target")
    return isinstance(target, dict) and bool(target.get("managed_launch"))


def dispatch_managed(db, connection_id):
    """Dispatch one command on the same verified process that accepted the request."""
    from app.connectors.managed_phone_lookup import SupervisedPhoneLookup
    from app.core.engine import acquire_account_lock, authorize_dispatch, complete_task_dispatch
    from app.core.engine import lease_next_task, release_account_lock
    from app.core.models import TaskStatus
    from app.core.worker import worker_manager

    conn = db.get(ExternalConnection, connection_id)
    child = managed_child(conn)
    if not child:
        return
    aid = conn.account_id
    kind = TaskType.ZALO_REACTION.value
    pending = db.scalar(select(Task.id).where(Task.account_id == aid, Task.type == kind, Task.status == "PENDING").limit(1))
    if not pending:
        return
    # Reuse the supervisor's unique binding, PID, quarantine and account checks.
    verifier = SupervisedPhoneLookup(db, worker_manager.zalo_supervisor)
    if not verifier.available(aid, connection_id):
        return
    owner = "managed_reaction:" + uuid.uuid4().hex
    lock = acquire_account_lock(db, aid, owner, ttl_seconds=90)
    if not lock:
        return
    generation = lock.lock_generation
    try:
        lease = lease_next_task(db, aid, owner, lease_seconds=90, allowed_types=[kind],
                                can_lease=is_managed_reaction, candidate_limit=32)
        if not lease:
            return
        task = db.get(Task, lease.task_id, populate_existing=True)
        data = _dict(task.payload_json)
        target = data["target"]
        ok, _ = authorize_dispatch(db, lease.task_id, owner, lease.lease_generation, generation)
        if not ok:
            return
        outcome = TaskStatus.UNCERTAIN
        try:
            _, ref, peer = target["external_thread_id"].split(":", 2)
            body = {"uin": target["uin"], "thread": peer, "is_group": target["is_group"],
                    "reaction": {**target["ids"], "icon": data["icon"]}}
            if (data != _dict(db.get(Task, lease.task_id, populate_existing=True).payload_json)
                    or ref != connection_id or target["managed_launch"] != child.launch_id
                    or not verifier.available(aid, ref) or managed_child(conn) is not child):
                outcome = TaskStatus.FAILED
            elif _post_managed(child, body):
                outcome = TaskStatus.SUCCEEDED
        except Exception:
            db.rollback()
        done = complete_task_dispatch(db, lease.task_id, outcome, worker_id=owner,
                                      task_lease_generation=lease.lease_generation, account_lock_generation=generation)
        record_desk_sync_event(db, event_type="reaction.updated", conversation_id=done.conversation_id,
                               account_id=aid, entity_id=data["mid"], source="managed_zalo",
                               payload={"message_id": data["mid"], "refresh_required": True}, commit=True)
    finally:
        db.rollback()
        release_account_lock(db, aid, owner, generation, fence_callback=lambda *_: True)


def observe_relay(db: Session, connection: ExternalConnection) -> None:
    # Only called after the Host and unique UIN binding have been authenticated.
    health = _dict(connection.health_json)
    if not health and (connection.health_json or "").strip() not in ("", "{}"):
        return
    if relay_ready(connection) and time.time() - health["reaction_v1"]["at"] < 30:
        return
    # Compare-and-set avoids reverting concurrent health updates or account rebinding.
    health["reaction_v1"] = {"at": int(time.time()), "uin": connection.external_id}
    db.query(ExternalConnection).filter_by(
        id=connection.id, account_id=connection.account_id, external_id=connection.external_id,
        health_json=connection.health_json,
    ).update({"health_json": json.dumps(health)}, synchronize_session=False)
    db.commit()
    db.expire(connection, ["health_json"])


def wire_ids(msg, meta):
    if not meta or meta.content_kind not in ("TEXT", "IMAGE") or not msg:
        return None
    info = parse_message_metadata_dict(meta)
    if is_recalled_message_meta(meta, info) or any(info.get(k) for k in (
        "deleted", "is_deleted", "isDeleted", "deleted_at", "deletedAt",
    )):
        return None
    ids = (msg.external_msg_id, extract_cli_msg_id(info))
    if any(not re.fullmatch(r"[1-9][0-9]{0,19}", value or "") or int(value) >= 2**64 for value in ids):
        return None
    if ids[0] == ids[1]:
        return None
    return {"message_id": ids[0], "client_id": ids[1]}


def _prefix(mid):
    return "rx:" + hashlib.sha256(mid.encode()).hexdigest() + ":"


def latest(db, conv, mids):
    if not mids or conv.channel_type != "ZALO":
        return {}
    keys = {_prefix(mid): mid for mid in mids}
    prefix = func.substr(Task.idempotency_key, 1, 68)
    ranked = select(
        Task.id, prefix.label("key"),
        func.row_number().over(partition_by=prefix, order_by=(Task.created_at.desc(), Task.id.desc())).label("n"),
    ).where(
        Task.account_id == conv.account_id, Task.conversation_id == conv.id,
        Task.type == TaskType.ZALO_REACTION.value, prefix.in_(keys),
    ).subquery()
    rows = db.execute(select(Task, ranked.c.key).join(ranked, ranked.c.id == Task.id)
                      .where(ranked.c.n == 1).execution_options(populate_existing=True))
    return {keys[key]: task for task, key in rows}


def state(task):
    if not task:
        return None
    return {"task_id": task.id, "status": task.status, "icon": _dict(task.payload_json).get("icon")}


def _target(db, conv, mid, principal):
    from app.autosale.inbox_projection import build_thread_contract

    ensure_principal_permission(principal, "view")
    ensure_principal_permission(principal, "send")
    if not principal.can_access_account(conv.account_id):
        raise HTTPException(403, "ACCOUNT_FORBIDDEN")
    assignment = db.get(ConversationAssignment, conv.id, populate_existing=True)
    if (principal.role == "SALE" and conv.handoff_state == "HUMAN_ACTIVE" and assignment
            and assignment.assigned_user_id and assignment.assigned_user_id != principal.user_id):
        raise HTTPException(409, "Hội thoại do đồng nghiệp khác phụ trách.")
    parts = conv.external_thread_id.split(":", 2)
    if (conv.channel_type != "ZALO" or len(parts) != 3 or parts[0] != "zalo"
            or not re.fullmatch(r"[1-9][0-9]{0,23}", parts[2])):
        raise HTTPException(422, "Nguồn không hỗ trợ cảm xúc.")
    conn = db.get(ExternalConnection, parts[1], populate_existing=True)
    ctx = db.get(ConversationContext, conv.id, populate_existing=True)
    if not reaction_ready(conn) or not ctx or ctx.peer_kind not in ("PERSON", "GROUP") or ctx.native_thread_id != parts[2]:
        raise HTTPException(409, "Chưa xác minh được đích hoặc phiên bản relay.")
    acc = db.get(Account, conv.account_id, populate_existing=True)
    contract = build_thread_contract(conv, acc, ctx, [conn], False)
    if not contract["capabilities"]["reaction"]:
        raise HTTPException(403, "Tài khoản không thể thả cảm xúc.")
    msg = db.get(Message, mid, populate_existing=True)
    meta = db.get(MessageContent, mid, populate_existing=True)
    if not msg or msg.account_id != conv.account_id or msg.conversation_id != conv.id or msg.channel_type != "ZALO":
        raise HTTPException(404, "Không tìm thấy tin nhắn.")
    from app.core.message_history import _build_message_delivery_map

    delivery = _build_message_delivery_map(db, conv, account=acc, stop_all=False).get(mid)
    if delivery and delivery[0] != "sent":
        raise HTTPException(409, "Tin gốc chưa gửi thành công.")
    ids = wire_ids(msg, meta)
    if not ids or (meta.content_kind == "IMAGE" and not principal.has_permission("read_attachments")):
        raise HTTPException(422, "Không thể thả cảm xúc cho tin này.")
    return {"ids": ids, "external_thread_id": conv.external_thread_id, "uin": conn.external_id,
            "is_group": ctx.peer_kind == "GROUP",
            **({"managed_launch": child.launch_id} if (child := managed_child(conn)) else {})}


def _fingerprint(sid):
    return hashlib.sha256((sid or "").encode()).hexdigest()


def reaction_still_authorized(db, conv, task):
    data = _dict(task.payload_json)
    if data.get("icon") not in get_args(ReactionIcon):
        return False
    if (task.origin != "HUMAN" or task.account_id != conv.account_id or not data.get("mid")
            or task.expected_context_v != conv.context_version or task.expected_handoff_v != conv.handoff_version):
        return False
    uid = data.get("actor")
    if uid == "usr_master_owner" and data.get("master") is True:
        principal = DeskPrincipal(uid, "", "", "OWNER", "master", is_master_token=True)
    else:
        user = db.get(DeskUser, uid, populate_existing=True)
        if not user or not user.is_active:
            return False
        sessions = db.scalars(select(DeskSession.id).where(DeskSession.user_id == uid, DeskSession.revoked_at.is_(None)))
        if not any(_fingerprint(sid) == data.get("session") for sid in sessions):
            return False
        principal = build_principal_from_user(user, db.get(DeskUserPolicy, uid, populate_existing=True), auth_kind="desk")
    try:
        return data.get("target") == _target(db, conv, data["mid"], principal)
    except HTTPException:
        return False


def enqueue(db, principal, cid, mid, payload: ReactionRequest):
    from app.core.engine import is_stop_all_enabled

    if is_stop_all_enabled(db, for_share=True):
        raise HTTPException(423, "STOP_ALL")
    conv = get_authorized_conversation_for_principal(db, principal, cid, with_for_update=True, populate_existing=True)
    target = _target(db, conv, mid, principal)
    key = _prefix(mid) + payload.request_id
    data = {"actor": principal.user_id, "master": principal.is_master_token, "session": _fingerprint(principal.session_id),
            "target": target, "mid": mid, "icon": payload.icon, "request": payload.model_dump()}
    prior = db.scalar(select(Task).where(Task.idempotency_key == key))
    if prior:
        if prior.conversation_id != cid or prior.account_id != conv.account_id or _dict(prior.payload_json) != data:
            raise HTTPException(409, "Mã yêu cầu đã sử dụng.")
        return state(prior)
    last = latest(db, conv, [mid]).get(mid)
    if (payload.previous_task_id != (last.id if last else "") or payload.expected_context_version != conv.context_version
            or payload.expected_handoff_version != conv.handoff_version):
        raise HTTPException(409, "Hội thoại đã thay đổi, hãy tải lại.")
    if last and last.status in ("PENDING", "LEASED", "SENDING", "UNCERTAIN", "QUARANTINED_RESTORE"):
        raise HTTPException(409, "Cảm xúc trước chưa có kết quả, không gửi lại.")
    task = Task(
        id=uuid.uuid4().hex, account_id=conv.account_id, conversation_id=cid,
        origin="HUMAN", type=TaskType.ZALO_REACTION.value, priority=0, idempotency_key=key,
        expected_handoff_v=conv.handoff_version, expected_context_v=conv.context_version,
        payload_json=json.dumps(data), deadline_at=utcnow() + timedelta(seconds=60),
    )
    db.add(task)
    try:
        record_desk_sync_event(db, event_type="reaction.updated", conversation_id=cid, account_id=conv.account_id,
                               entity_id=mid, source="bridge", payload={"message_id": mid, "refresh_required": True},
                               commit=True)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Hãy tải lại trạng thái cảm xúc.") from None
    return state(task)
