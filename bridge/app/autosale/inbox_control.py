"""Per-account and per-connector AI policies, plus verified-customer single-owner guards.

Independent of existing account and conversation permissions; never widens manual Sale
permissions or existing account defaults.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.models import (
    Account,
    AuditLog,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    SystemFlag,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)

MODES = {
    "inherit": "Theo cấu hình hiện tại",
    "review": "Sale duyệt",
    "pilot": "Tự động có điều kiện",
}

PROFILES = {
    "inherit": "Theo cấu hình hiện tại",
    "sales_pilot": "Bán hàng thử nghiệm (Nháp trước)",
    "tech_support": "Kỹ thuật (Chỉ gợi ý)",
    "warranty": "Bảo hành (Tắt tự gửi)",
}

_ACTIVE_AI_TASK_STATUSES = (
    TaskStatus.PENDING.value,
    TaskStatus.LEASED.value,
    TaskStatus.SENDING.value,
    TaskStatus.UNCERTAIN.value,
)


@dataclass(frozen=True)
class EffectiveAIPolicy:
    mode: str  # inherit | review | pilot
    profile: str  # inherit | sales_pilot | tech_support | warranty
    allow_auto_send: bool
    allow_draft: bool
    block_reason: str | None
    updated_at: datetime | None
    version: str
    connection_id: str | None = None


def _key(account_id: str) -> str:
    return "inbox_v5_" + sha256(account_id.encode()).hexdigest()[:40]


def _conn_key(connection_id: str) -> str:
    return "inbox_v5_conn_" + sha256(connection_id.encode()).hexdigest()[:35]


def _parse_flag(flag: SystemFlag | None) -> tuple[str, str]:
    """Return `(mode, profile)` parsed fail-closed from a SystemFlag."""
    if flag is None or not flag.value:
        return "inherit", "inherit"
    parts = str(flag.value).split(":")
    raw_mode = parts[0] if parts else "inherit"
    mode = raw_mode if raw_mode in MODES else "review"
    raw_profile = parts[2] if len(parts) >= 3 and parts[2] else "inherit"
    profile = raw_profile if raw_profile in PROFILES else "warranty"
    return mode, profile


def _mode(flag: SystemFlag | None) -> str:
    return _parse_flag(flag)[0]


def _profile(flag: SystemFlag | None) -> str:
    return _parse_flag(flag)[1]


def _encode_flag(mode: str, profile: str) -> str:
    tok = uuid4().hex
    if profile == "inherit":
        return f"{mode}:{tok}"
    return f"{mode}:{tok}:{profile}"


def mode_for(db: Session, account_id: str) -> str:
    return _mode(db.get(SystemFlag, _key(account_id), populate_existing=True))


def profile_for(db: Session, account_id: str, connection_id: str | None = None) -> str:
    _, acc_prof = _parse_flag(db.get(SystemFlag, _key(account_id), populate_existing=True))
    if connection_id:
        _, conn_prof = _parse_flag(db.get(SystemFlag, _conn_key(connection_id), populate_existing=True))
        return _strictest_profile(acc_prof, conn_prof)
    return acc_prof


_PROFILE_STRICTNESS = {
    "inherit": 0,
    "sales_pilot": 1,
    "tech_support": 2,
    "warranty": 3,
}

_MODE_STRICTNESS = {
    "inherit": 0,
    "pilot": 1,
    "review": 2,
}


def _strictest_profile(a: str, b: str) -> str:
    return a if _PROFILE_STRICTNESS.get(a, 3) >= _PROFILE_STRICTNESS.get(b, 3) else b


def _strictest_mode(a: str, b: str) -> str:
    return a if _MODE_STRICTNESS.get(a, 2) >= _MODE_STRICTNESS.get(b, 2) else b


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def effective_ai_policy(
    db: Session,
    account_id: str,
    *,
    connection_id: str | None = None,
) -> EffectiveAIPolicy:
    """Resolve effective AI policy for an account + optional/bound connectors (strictest wins).

    Never widens existing defaults: unconfigured accounts remain `(inherit, inherit)`.
    - `warranty`: strictly NO auto-send (manual Sale unaffected).
    - `tech_support`: suggestions/draft only, strictly NO auto-send.
    - `sales_pilot`: draft-first; only allows conditional auto-send when mode == `pilot`.
    - `review`: draft/review only, strictly NO auto-send.
    """
    acc_flag = db.get(SystemFlag, _key(account_id), populate_existing=True)
    mode, profile = _parse_flag(acc_flag)
    latest_updated: datetime | None = _utc(acc_flag.updated_at) if acc_flag else None
    versions: list[str] = [acc_flag.value if acc_flag else "default"]

    conn_ids: list[str] = []
    if connection_id:
        conn_ids.append(connection_id)
    else:
        bound_conns = (
            db.query(ExternalConnection.id)
            .filter(
                ExternalConnection.account_id == account_id,
                ExternalConnection.enabled.is_(True),
            )
            .order_by(ExternalConnection.id.asc())
            .all()
        )
        conn_ids = [cid for (cid,) in bound_conns if cid]

    for cid in conn_ids:
        cflag = db.get(SystemFlag, _conn_key(cid), populate_existing=True)
        if cflag is None:
            continue
        cmode, cprof = _parse_flag(cflag)
        mode = _strictest_mode(mode, cmode)
        profile = _strictest_profile(profile, cprof)
        c_upd = _utc(cflag.updated_at)
        if c_upd is not None and (latest_updated is None or c_upd > latest_updated):
            latest_updated = c_upd
        versions.append(cflag.value)

    block_reason: str | None = None
    allow_auto_send = True
    allow_draft = True

    if profile == "warranty":
        allow_auto_send = False
        allow_draft = False
        block_reason = "INBOX_V5_WARRANTY_NO_AUTO"
    elif profile == "tech_support":
        allow_auto_send = False
        allow_draft = True
        block_reason = "INBOX_V5_TECH_SUGGEST_ONLY"
    elif mode == "review":
        allow_auto_send = False
        allow_draft = True
        block_reason = "INBOX_V5_REVIEW"
    elif profile == "sales_pilot" and mode != "pilot":
        allow_auto_send = False
        allow_draft = True
        block_reason = "INBOX_V5_PILOT_DRAFT_ONLY"

    return EffectiveAIPolicy(
        mode=mode,
        profile=profile,
        allow_auto_send=allow_auto_send,
        allow_draft=allow_draft,
        block_reason=block_reason,
        updated_at=latest_updated,
        version="|".join(versions),
        connection_id=connection_id,
    )


def configure(
    db: Session,
    account_id: str,
    mode: str,
    expected: str,
    *,
    profile: str | None = None,
    actor: str = "admin",
) -> bool:
    """Serialize with dispatch's Account lock, including on SQLite. Caller commits."""
    if mode not in MODES:
        raise ValueError("Chế độ không hợp lệ.")
    if profile is not None and profile not in PROFILES:
        raise ValueError("Hồ sơ kênh AI không hợp lệ.")
    if not db.query(Account).filter(Account.id == account_id).update(
        {Account.id: Account.id}, synchronize_session=False
    ):
        raise ValueError("Không tìm thấy tài khoản.")
    key = _key(account_id)
    flag = db.get(SystemFlag, key, populate_existing=True)
    current_expected = flag.value if flag else "default"
    if expected != current_expected:
        raise ValueError("Cấu hình vừa thay đổi. Vui lòng xem lại trước khi lưu.")
    before_mode, before_profile = _parse_flag(flag)
    target_profile = before_profile if profile is None else profile
    if mode == before_mode and target_profile == before_profile and flag is not None:
        return False
    if flag is None:
        flag = SystemFlag(key=key)
        db.add(flag)
    new_val = _encode_flag(mode, target_profile)
    flag.value = new_val
    flag.updated_at = utcnow()
    clean_actor = (actor or "admin").strip()[:64] or "admin"
    db.add(
        AuditLog(
            actor=clean_actor,
            action="INBOX_V5_MODE",
            account_id=account_id,
            result=mode,
            details_json=json.dumps(
                {
                    "before": before_mode,
                    "after": mode,
                    "profile_before": before_profile,
                    "profile_after": target_profile,
                    "expected_version": expected,
                    "new_version": new_val,
                },
                ensure_ascii=False,
            ),
        )
    )
    db.flush()
    return True


def configure_connector_policy(
    db: Session,
    connection_id: str,
    *,
    mode: str = "inherit",
    profile: str = "inherit",
    expected: str = "default",
    actor: str = "admin",
) -> dict[str, Any]:
    """Configure per-connector AI policy with optimistic version & actor audit. Caller commits."""
    if mode not in MODES:
        raise ValueError("Chế độ không hợp lệ.")
    if profile not in PROFILES:
        raise ValueError("Hồ sơ kênh AI không hợp lệ.")
    conn = db.get(ExternalConnection, connection_id, populate_existing=True)
    if conn is None:
        raise LookupError("Không tìm thấy kết nối kênh.")
    if conn.account_id:
        db.query(Account).filter(Account.id == conn.account_id).update(
            {Account.id: Account.id}, synchronize_session=False
        )
    db.query(ExternalConnection).filter(ExternalConnection.id == connection_id).update(
        {ExternalConnection.id: ExternalConnection.id}, synchronize_session=False
    )
    key = _conn_key(connection_id)
    flag = db.get(SystemFlag, key, populate_existing=True)
    current_expected = flag.value if flag else "default"
    if expected != current_expected:
        raise ValueError("Cấu hình kết nối vừa thay đổi. Vui lòng xem lại trước khi lưu.")
    before_mode, before_profile = _parse_flag(flag)
    changed = not (mode == before_mode and profile == before_profile and flag is not None)
    if changed:
        if flag is None:
            flag = SystemFlag(key=key)
            db.add(flag)
        new_val = _encode_flag(mode, profile)
        flag.value = new_val
        flag.updated_at = utcnow()
        clean_actor = (actor or "admin").strip()[:64] or "admin"
        db.add(
            AuditLog(
                actor=clean_actor,
                action="CONNECTOR_AI_POLICY",
                account_id=conn.account_id,
                result=f"{profile}:{mode}",
                details_json=json.dumps(
                    {
                        "connection_id": connection_id,
                        "connector_type": conn.connector_type,
                        "before_mode": before_mode,
                        "after_mode": mode,
                        "before_profile": before_profile,
                        "after_profile": profile,
                        "expected_version": expected,
                        "new_version": new_val,
                    },
                    ensure_ascii=False,
                ),
            )
        )
        db.flush()
    else:
        new_val = current_expected
    return {
        "changed": changed,
        "connection_id": connection_id,
        "account_id": conn.account_id,
        "mode": mode,
        "profile": profile,
        "version": new_val,
    }


def connector_policy_snapshot(db: Session, connection_id: str) -> dict[str, Any]:
    flag = db.get(SystemFlag, _conn_key(connection_id), populate_existing=True)
    mode, profile = _parse_flag(flag)
    return {
        "connection_id": connection_id,
        "mode": mode,
        "profile": profile,
        "expected": flag.value if flag else "default",
    }


def panel(db: Session) -> dict[str, Any]:
    from app.core.engine import is_stop_all_enabled

    flags = {f.key: f for f in db.query(SystemFlag).filter(SystemFlag.key.startswith("inbox_v5_"))}
    conns_by_acc: dict[str, list[dict[str, Any]]] = {}
    for conn in db.query(ExternalConnection).order_by(ExternalConnection.label, ExternalConnection.id):
        if not conn.account_id:
            continue
        cflag = flags.get(_conn_key(conn.id))
        cmode, cprof = _parse_flag(cflag)
        conns_by_acc.setdefault(conn.account_id, []).append(
            {
                "id": conn.id,
                "label": conn.label or conn.id,
                "connector_type": conn.connector_type,
                "enabled": bool(conn.enabled),
                "mode": cmode,
                "profile": cprof,
                "expected": cflag.value if cflag else "default",
            }
        )

    rows = []
    for acc in db.query(Account).order_by(Account.name, Account.id):
        flag = flags.get(_key(acc.id))
        mode, profile = _parse_flag(flag)
        rows.append(
            dict(
                account=acc,
                mode=mode,
                profile=profile,
                expected=flag.value if flag else "default",
                effective=effective_ai_policy(db, acc.id),
                connectors=conns_by_acc.get(acc.id, []),
            )
        )
    return dict(
        rows=rows,
        modes=MODES,
        profiles=PROFILES,
        stopped=is_stop_all_enabled(db),
    )


def lock_verified_customer_cluster(db: Session, conversation_id: str) -> list[str]:
    """Acquire deterministic sorted locks across a conversation and its VERIFIED linked peers.

    Serializes concurrent PostgreSQL transactions operating on different verified-linked threads
    of the same customer without deadlock (always locks in sorted Conversation.id order).
    Returns the sorted list of existing Conversation IDs in the verified cluster.
    """
    from app.autosale.identity_links import collect_verified_component_ids

    comp_ids = collect_verified_component_ids(db, [conversation_id])
    if not comp_ids:
        return []
    ordered_ids = sorted(comp_ids)
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "postgresql":
        # Advisory transaction lock keyed by canonical component root prevents race on
        # simultaneous inbound or assignment across separate verified-linked accounts.
        root_digest = sha256(f"verified_cluster:{ordered_ids[0]}".encode("utf-8")).digest()
        lock_key = int.from_bytes(root_digest[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})
        locked_rows = (
            db.execute(
                select(Conversation.id)
                .where(Conversation.id.in_(ordered_ids))
                .order_by(Conversation.id.asc())
                .with_for_update()
            )
            .scalars()
            .all()
        )
        return list(locked_rows)

    # SQLite: acquire write lock in deterministic order without modifying data.
    existing = (
        db.execute(
            select(Conversation.id)
            .where(Conversation.id.in_(ordered_ids))
            .order_by(Conversation.id.asc())
        )
        .scalars()
        .all()
    )
    if existing:
        db.query(Conversation).filter(Conversation.id.in_(list(existing))).update(
            {Conversation.id: Conversation.id}, synchronize_session=False
        )
    return list(existing)


def is_anyone_typing_on_conversation(conversation_id: str) -> bool:
    from app.core.desk_collab import get_conversation_presence

    return any(
        entry.get("state") == "typing"
        for entry in get_conversation_presence(conversation_id)
    )


def evaluate_verified_customer_ai_ownership(
    db: Session,
    conv: Conversation,
    *,
    exclude_task_id: str | None = None,
    allowed_account_ids: set[str] | None = None,
    read_only: bool = False,
) -> tuple[str | None, str | None]:
    """Check if another VERIFIED linked thread already owns active answering for this customer.

    Returns `(reason_code, peer_conversation_id)` when this thread MUST stay draft/blocked
    from AI auto-send; otherwise `(None, None)`.
    Only considers `VERIFIED` links (never `PROPOSED`, `REJECTED`, or unlinked threads).
    When `read_only=True`, expired yield windows are checked without DELETE/flush cleanup.
    """
    from app.autosale.identity_links import collect_verified_linked_conversations
    from app.autosale.inbox_pro import is_conversation_human_yielding

    peers, _, _ = collect_verified_linked_conversations(db, conv.id, allowed_account_ids=allowed_account_ids)
    if not peers:
        return None, None

    peer_ids = [p.id for p in peers if p.id and p.id != conv.id]
    if not peer_ids:
        return None, None

    fresh_peers = (
        db.execute(
            select(Conversation)
            .where(Conversation.id.in_(peer_ids))
            .where(Conversation.account_id.in_(allowed_account_ids) if allowed_account_ids is not None else True)
            .order_by(Conversation.id.asc())
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    for peer in fresh_peers:
        if peer.handoff_state == HandoffState.HUMAN_ACTIVE.value:
            return "PEER_HUMAN_ACTIVE", peer.id
        if is_anyone_typing_on_conversation(peer.id) or is_conversation_human_yielding(
            db,
            peer.id,
            cleanup_expired=not read_only,
        ):
            return "PEER_HUMAN_TYPING", peer.id

    active_stmt = (
        select(Task.conversation_id)
        .where(
            Task.conversation_id.in_(peer_ids),
            Task.origin == TaskOrigin.AI.value,
            Task.type == TaskType.MESSENGER_SEND.value,
            Task.status.in_(_ACTIVE_AI_TASK_STATUSES),
        )
        .order_by(Task.created_at.asc(), Task.id.asc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if exclude_task_id:
        active_stmt = active_stmt.where(Task.id != exclude_task_id)
    if allowed_account_ids is not None:
        active_stmt = active_stmt.where(Task.account_id.in_(allowed_account_ids))
    active_peer_cid = db.execute(active_stmt).scalar_one_or_none()
    if active_peer_cid:
        return "PEER_AI_ACTIVE", str(active_peer_cid)

    return None, None


def dispatch_block(db: Session, task: Task, conv: Conversation | None) -> str | None:
    """Recheck after generation under dispatch locks. The live catalog validator still runs next."""
    from app.autosale.inbox_pro import customer_opted_out, is_conversation_human_yielding

    policy = effective_ai_policy(db, task.account_id)
    mode = policy.mode
    if policy.updated_at is not None and (
        not task.created_at or _utc(task.created_at) <= policy.updated_at  # type: ignore[operator]
    ):
        return "INBOX_V5_CHANGED"
    if policy.block_reason is not None:
        return policy.block_reason

    followup = (task.idempotency_key or "").startswith("followup:")
    care = (task.idempotency_key or "").startswith("care:")
    if (followup or care) and conv is None:
        return "INBOX_V5_CONTEXT"
    if conv is None or conv.account_id != task.account_id:
        return "INBOX_V5_CONTEXT" if mode == "pilot" or conv else None
    if customer_opted_out(db, conv.id):
        return "INBOX_V5_STOP"
    if is_anyone_typing_on_conversation(conv.id):
        return "INBOX_V5_TYPING"
    if is_conversation_human_yielding(db, conv.id):
        return "INBOX_V5_HUMAN_YIELD"

    peer_block, _peer_cid = evaluate_verified_customer_ai_ownership(
        db, conv, exclude_task_id=task.id
    )
    if peer_block is not None:
        return "INBOX_V5_PEER_OWNER_ACTIVE"

    try:
        data = json.loads(task.payload_json or "{}")
    except ValueError:
        return "INBOX_V5_INVALID"
    if not isinstance(data, dict):
        return "INBOX_V5_INVALID"
    if data.get("external_thread_id") and data["external_thread_id"] != conv.external_thread_id:
        return "INBOX_V5_CONTEXT"
    if followup or care:
        from app.autosale.advisor_memory import recall
        from app.core.models import FollowUpSchedule, PostPurchaseCareSchedule

        if mode == "pilot" or (followup and conv.lead_outcome in {"WON", "LOST"}):
            return "INBOX_V5_FOLLOWUP"
        schedule: Any = db.get(
            FollowUpSchedule if followup else PostPurchaseCareSchedule,
            task.idempotency_key.partition(":")[2],
            populate_existing=True,
        )
        if (
            not schedule
            or schedule.status != "QUEUED"
            or schedule.conversation_id != conv.id
            or schedule.account_id != task.account_id
            or data.get("external_thread_id") != conv.external_thread_id
        ):
            return "INBOX_V5_FOLLOWUP"
        if recall(db, conv.id).get("opt_out"):
            return "INBOX_V5_STOP"
    if mode == "inherit":
        return None
    if (conv.lead_outcome or "OPEN") not in {"OPEN", "QUALIFIED"} or None in (
        task.expected_context_v,
        task.expected_handoff_v,
        task.expected_policy_v,
    ):
        return "INBOX_V5_CONTEXT"
    latest = (
        db.query(Message)
        .filter_by(conversation_id=conv.id, account_id=task.account_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    try:
        if not latest or latest.sender_origin != "CUSTOMER" or not latest.content_text or not data["text"].strip():
            return "INBOX_V5_CONTEXT"
        last_text = latest.content_text.strip()
        combined = data["customer_text"].strip()
        mid = data.get("last_customer_message_id")
        if mid is not None and mid != latest.id:
            return "INBOX_V5_CONTEXT"
        if combined != last_text and not (mid == latest.id and combined.endswith("\n" + last_text)):
            return "INBOX_V5_CONTEXT"
        snapshot = json.loads(task.catalog_snapshot_json or "{}")
        skus = json.loads(task.referenced_skus_json or "[]")
        if not isinstance(skus, list) or not skus or set(skus) != set(snapshot):
            return "INBOX_V5_STOCK"
        items = [snapshot[s] for s in skus]
        if any(snapshot[s]["sku"] != s for s in skus):
            return "INBOX_V5_STOCK"
        if any(item["status"] != "CON_HANG" for item in items):
            return "INBOX_V5_STOCK"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "INBOX_V5_INVALID"
    return None
