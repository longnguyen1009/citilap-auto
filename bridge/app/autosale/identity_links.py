"""Evidence-backed CustomerIdentityLink reference layer and Authorized Customer 360.

Links two distinct conversations ONLY via verifiable hard evidence
(`CustomerPhoneIdentity.phone_norm`, exact `Conversation.order_code`, or an
audited manual Sale link). NEVER matches by customer name, avatar, or free text,
and NEVER mutates `Conversation.id`, `external_thread_id`, `account_id`, or
outbound send routing.

Only `VERIFIED` links feed the combined Customer 360 view. Candidate phones,
inferred matches, `PROPOSED` links, and `REJECTED` links never merge into the
combined Customer 360 projection.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import deque
from typing import Any

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Session

from app.ai.client import redact_pii
from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.brain.learner import secret_hits
from app.core.desk_collab import ConversationAssignment, mask_phone_numbers
from app.core.models import (
    Account,
    AttributionWonOrder,
    AuditLog,
    ChannelType,
    Conversation,
    ConversationContext,
    CustomerIdentityLink,
    CustomerPhoneIdentity,
    CustomerProfile,
    DealPipelineItem,
    DiscoveredPost,
    Message,
    SenderOrigin,
    utcnow,
)

VALID_IDENTITY_LINK_METHODS = frozenset({"PHONE_MATCH", "ORDER_CODE", "MANUAL_SALE"})
VALID_IDENTITY_LINK_STATUSES = frozenset({"PROPOSED", "VERIFIED", "REJECTED"})
_MAX_VERIFIED_COMPONENT_NODES = 50
_VN_PHONE_SCAN_RE = re.compile(r"(?<!\d)(?:\+?84|0)(?:3|5|7|8|9)(?:[\s.\-]?\d){8}(?!\d)")


class StaleIdentityLinkError(ValueError):
    """Raised when an identity-link mutation targets a stale state/version or dangling row."""


def canonical_pair_key(conv_a: str, conv_b: str) -> str:
    a, b = sorted(((conv_a or "").strip(), (conv_b or "").strip()))
    return f"{a}|{b}"


def mask_phone_for_evidence(phone_norm: str) -> str:
    digits = re.sub(r"\D", "", str(phone_norm or ""))
    if len(digits) < 4:
        return "***"
    return f"***{digits[-4:]}"


def _extract_vn_phones_readonly(text: str | None) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for m in _VN_PHONE_SCAN_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if digits.startswith("84") and len(digits) == 11:
            digits = "0" + digits[2:]
        if len(digits) == 10 and digits.startswith("0") and digits not in out:
            out.append(digits)
    return out


def _channel_short(conv: Conversation) -> str:
    if (conv.external_thread_id or "").startswith("pancake:"):
        return "Pancake"
    mapping = {
        ChannelType.PERSONAL.value: "Messenger",
        ChannelType.FANPAGE.value: "Fanpage",
        ChannelType.ZALO.value: "Zalo",
        ChannelType.TIKTOK.value: "TikTok",
        ChannelType.WEBSITE.value: "Website",
    }
    return mapping.get(conv.channel_type, str(conv.channel_type or "OTHER"))


def _parse_evidence(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _mask_text_if_needed(value: str | None, *, can_view_phone: bool) -> str:
    raw = str(value or "")
    if not raw or can_view_phone:
        return raw
    return mask_phone_numbers(raw)


def _sanitize_evidence(ev: dict[str, Any], *, can_view_phone: bool) -> dict[str, Any]:
    if can_view_phone:
        return dict(ev)
    out: dict[str, Any] = {}
    for k, v in ev.items():
        if k == "masked_phones" and isinstance(v, list):
            out[k] = ["***" for _ in v]
        elif isinstance(v, str):
            out[k] = mask_phone_numbers(v)
        elif isinstance(v, list):
            out[k] = [mask_phone_numbers(x) if isinstance(x, str) else x for x in v]
        elif isinstance(v, dict):
            out[k] = _sanitize_evidence(v, can_view_phone=False)
        else:
            out[k] = v
    return out


def _normalize_allowed_accounts(allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None) -> set[str] | None:
    if allowed_account_ids is None:
        return None
    return {str(a).strip() for a in allowed_account_ids if str(a).strip()}


def _is_account_allowed(account_id: str | None, allowed: set[str] | None) -> bool:
    if allowed is None:
        return True
    clean = str(account_id or "").strip()
    return bool(clean and clean in allowed)


def _serialize_link(
    link: CustomerIdentityLink,
    *,
    viewer_conversation_id: str | None = None,
    peers_by_id: dict[str, Conversation] | None = None,
    accounts_by_id: dict[str, str] | None = None,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    peer_id = ""
    if viewer_conversation_id:
        peer_id = (
            link.target_conversation_id
            if link.source_conversation_id == viewer_conversation_id
            else link.source_conversation_id
        )
    peer = peers_by_id.get(peer_id) if (peers_by_id and peer_id) else None
    raw_peer_name = (peer.customer_name or peer.external_thread_id) if peer else ""
    safe_peer_name = raw_peer_name if can_view_phone else mask_phone_numbers(raw_peer_name)
    peer_acc_id = peer.account_id if peer else ""
    peer_acc_name = (accounts_by_id.get(peer_acc_id, peer_acc_id) if accounts_by_id else peer_acc_id) if peer else ""
    ev = _sanitize_evidence(_parse_evidence(link.evidence_json), can_view_phone=can_view_phone)
    return {
        "id": link.id,
        "source_conversation_id": link.source_conversation_id,
        "target_conversation_id": link.target_conversation_id,
        "peer_conversation_id": peer_id or link.target_conversation_id,
        "peer_customer_name": safe_peer_name,
        "peer_channel_type": peer.channel_type if peer else "",
        "peer_channel_short": _channel_short(peer) if peer else "",
        "peer_account_id": peer_acc_id,
        "peer_account_name": _mask_text_if_needed(peer_acc_name, can_view_phone=can_view_phone),
        "peer_external_thread_id": peer.external_thread_id if peer else "",
        "canonical_pair_key": link.canonical_pair_key,
        "method": link.method,
        "confidence": float(link.confidence or 0.0),
        "evidence": ev,
        "status": link.status,
        "verified_by": link.verified_by,
        "verified_at": format_utc_iso_timestamp(link.verified_at),
        "created_at": format_utc_iso_timestamp(link.created_at),
        "updated_at": format_utc_iso_timestamp(link.updated_at),
    }


def is_group_conversation(db: Session, conversation_id: str) -> bool:
    # Inbound sync may have just classified the thread in a session with autoflush off.
    for row in db.new:
        if isinstance(row, ConversationContext) and row.conversation_id == conversation_id:
            return row.peer_kind == "GROUP"
    context = db.get(ConversationContext, conversation_id)
    return context is not None and context.peer_kind == "GROUP"


def _group_ids(db: Session):
    return db.query(ConversationContext.conversation_id).filter(ConversationContext.peer_kind == "GROUP")


def list_identity_links(
    db: Session,
    conversation_id: str,
    *,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
) -> list[dict[str, Any]]:
    """STRICTLY read-only listing of authorized, non-stale identity links referencing `conversation_id`."""
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    root = db.get(Conversation, conversation_id)
    if root is None or not _is_account_allowed(root.account_id, allowed) or is_group_conversation(db, root.id):
        return []

    rows = (
        db.query(CustomerIdentityLink)
        .filter(
            or_(
                CustomerIdentityLink.source_conversation_id == conversation_id,
                CustomerIdentityLink.target_conversation_id == conversation_id,
            )
        )
        .order_by(CustomerIdentityLink.updated_at.desc(), CustomerIdentityLink.id.desc())
        .all()
    )
    if not rows:
        return []
    peer_ids = list(
        {
            r.target_conversation_id
            if r.source_conversation_id == conversation_id
            else r.source_conversation_id
            for r in rows
            if r.source_conversation_id != r.target_conversation_id
        }
    )
    peers_by_id = (
        {
            c.id: c
            for c in db.query(Conversation).filter(
                Conversation.id.in_(peer_ids), Conversation.id.notin_(_group_ids(db))
            ).all()
        }
        if peer_ids
        else {}
    )
    acc_ids = {c.account_id for c in peers_by_id.values() if c.account_id}
    accounts_by_id = (
        {
            a.id: (a.name or a.id)
            for a in db.query(Account).filter(Account.id.in_(list(acc_ids))).all()
        }
        if acc_ids
        else {}
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        if r.source_conversation_id == r.target_conversation_id:
            continue
        peer_id = (
            r.target_conversation_id
            if r.source_conversation_id == conversation_id
            else r.source_conversation_id
        )
        peer = peers_by_id.get(peer_id)
        if peer is None:
            # Skip stale/dangling links whose target conversation no longer exists.
            continue
        if not _is_account_allowed(peer.account_id, allowed):
            continue
        out.append(
            _serialize_link(
                r,
                viewer_conversation_id=conversation_id,
                peers_by_id=peers_by_id,
                accounts_by_id=accounts_by_id,
                can_view_phone=can_view_phone,
            )
        )
    return out


def collect_verified_component_ids(
    db: Session,
    seed_conversation_ids: list[str] | set[str],
    *,
    max_nodes: int = _MAX_VERIFIED_COMPONENT_NODES,
) -> list[str]:
    """Return all conversation IDs reachable via VERIFIED edges from `seed_conversation_ids` (cycle-safe)."""
    visited: set[str] = {str(cid).strip() for cid in seed_conversation_ids if str(cid).strip()}
    if not visited:
        return []
    frontier = set(visited)
    while frontier and len(visited) < max_nodes:
        edges = (
            db.query(
                CustomerIdentityLink.source_conversation_id,
                CustomerIdentityLink.target_conversation_id,
            )
            .filter(
                CustomerIdentityLink.status == "VERIFIED",
                or_(
                    CustomerIdentityLink.source_conversation_id.in_(list(frontier)),
                    CustomerIdentityLink.target_conversation_id.in_(list(frontier)),
                ),
            )
            .all()
        )
        next_frontier: set[str] = set()
        for src_id, dst_id in edges:
            if not src_id or not dst_id or src_id == dst_id:
                continue
            if src_id in frontier and dst_id not in visited:
                next_frontier.add(dst_id)
            if dst_id in frontier and src_id not in visited:
                next_frontier.add(src_id)
        if not next_frontier:
            break
        remaining = max_nodes - len(visited)
        accepted = sorted(next_frontier)[:remaining]
        visited.update(accepted)
        frontier = set(accepted)
    return sorted(visited)


def collect_verified_linked_conversations(
    db: Session,
    conversation_id: str,
    *,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    max_nodes: int = _MAX_VERIFIED_COMPONENT_NODES,
) -> tuple[list[Conversation], dict[str, int], dict[str, list[str]]]:
    """BFS over VERIFIED links starting at `conversation_id`, strictly enforcing account ACL at every hop.

    Never traverses through an unauthorized intermediate conversation, never loops on cycles,
    and ignores self-links and stale/dangling links.
    Returns `(peer_conversations, hop_distance_by_id, link_ids_by_peer_id)`.
    """
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    root = db.get(Conversation, conversation_id)
    if root is None or not _is_account_allowed(root.account_id, allowed) or is_group_conversation(db, root.id):
        return [], {}, {}

    visited: set[str] = {root.id}
    hop_distance: dict[str, int] = {root.id: 0}
    link_ids_by_peer: dict[str, list[str]] = {}
    peers_by_id: dict[str, Conversation] = {}
    queue: deque[str] = deque([root.id])

    while queue and len(visited) < max_nodes:
        level_ids = list(queue)
        queue.clear()
        edges = (
            db.query(CustomerIdentityLink)
            .filter(
                CustomerIdentityLink.status == "VERIFIED",
                or_(
                    CustomerIdentityLink.source_conversation_id.in_(level_ids),
                    CustomerIdentityLink.target_conversation_id.in_(level_ids),
                ),
            )
            .order_by(CustomerIdentityLink.updated_at.desc(), CustomerIdentityLink.id.asc())
            .all()
        )
        candidate_peer_ids: set[str] = set()
        edge_pairs: list[tuple[str, str, str]] = []
        level_set = set(level_ids)
        for edge in edges:
            src_id = edge.source_conversation_id
            dst_id = edge.target_conversation_id
            if not src_id or not dst_id or src_id == dst_id:
                continue
            if src_id in level_set:
                edge_pairs.append((src_id, dst_id, edge.id))
                if dst_id not in visited:
                    candidate_peer_ids.add(dst_id)
            if dst_id in level_set:
                edge_pairs.append((dst_id, src_id, edge.id))
                if src_id not in visited:
                    candidate_peer_ids.add(src_id)

        loaded_candidates: dict[str, Conversation] = (
            {
                c.id: c
                for c in db.query(Conversation).filter(
                    Conversation.id.in_(list(candidate_peer_ids)), Conversation.id.notin_(_group_ids(db))
                ).all()
            }
            if candidate_peer_ids
            else {}
        )
        for cur_id, peer_id, link_id in edge_pairs:
            if peer_id == root.id:
                continue
            peer_conv = peers_by_id.get(peer_id) or loaded_candidates.get(peer_id)
            if peer_conv is None:
                continue
            # Strictly enforce account access on every hop: never traverse through forbidden nodes.
            if not _is_account_allowed(peer_conv.account_id, allowed):
                continue
            lids = link_ids_by_peer.setdefault(peer_id, [])
            if link_id not in lids:
                lids.append(link_id)
            if peer_id not in visited and len(visited) < max_nodes:
                visited.add(peer_id)
                hop_distance[peer_id] = hop_distance[cur_id] + 1
                peers_by_id[peer_id] = peer_conv
                queue.append(peer_id)

    ordered_peers = sorted(
        peers_by_id.values(),
        key=lambda c: (hop_distance.get(c.id, 999), -(c.created_at.timestamp() if c.created_at else 0.0), c.id),
    )
    return ordered_peers, hop_distance, link_ids_by_peer


def propose_evidence_links_for_conversation(
    db: Session,
    conversation_id: str,
    *,
    actor: str = "system",
    actor_user_id: str | None = None,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    """Scan hard evidence (phone_norm & order_code) and idempotently propose links.

    NEVER matches on customer_name, display name, avatar, or free message text.
    NEVER overwrites an existing VERIFIED or REJECTED link back to PROPOSED.
    Respects `allowed_account_ids` on both sides when provided.
    """
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise LookupError("Conversation not found")
    if not _is_account_allowed(conv.account_id, allowed):
        raise PermissionError("ACCOUNT_FORBIDDEN")

    clean_actor = (actor or "system").strip()[:64] or "system"
    if is_group_conversation(db, conv.id):
        return {
            "ok": True, "conversation_id": conv.id, "created_count": 0, "created_link_ids": [],
            "links": [], "affected_conversation_ids": [],
        }
    candidates: dict[str, dict[str, Any]] = {}

    # 1. Exact CustomerPhoneIdentity.phone_norm match across distinct conversations.
    src_phones = (
        db.query(CustomerPhoneIdentity)
        .filter(
            CustomerPhoneIdentity.conversation_id == conv.id,
            CustomerPhoneIdentity.phone_norm != "",
        )
        .all()
    )
    phone_norms = sorted({(p.phone_norm or "").strip() for p in src_phones if (p.phone_norm or "").strip()})
    src_phone_ids_by_norm: dict[str, list[str]] = {}
    for p in src_phones:
        pn = (p.phone_norm or "").strip()
        if pn:
            src_phone_ids_by_norm.setdefault(pn, []).append(p.id)

    if phone_norms:
        matched_rows = (
            db.query(CustomerPhoneIdentity)
            .filter(
                CustomerPhoneIdentity.phone_norm.in_(phone_norms),
                CustomerPhoneIdentity.conversation_id.is_not(None),
                CustomerPhoneIdentity.conversation_id != conv.id,
                CustomerPhoneIdentity.conversation_id.notin_(_group_ids(db)),
            )
            .all()
        )
        peer_ids = sorted({str(r.conversation_id) for r in matched_rows if r.conversation_id})
        existing_peers = (
            {
                row.id: row
                for row in db.query(Conversation).filter(Conversation.id.in_(peer_ids)).all()
                if _is_account_allowed(row.account_id, allowed)
            }
            if peer_ids
            else {}
        )
        for r in matched_rows:
            pid = str(r.conversation_id or "")
            if pid not in existing_peers:
                continue
            pn = (r.phone_norm or "").strip()
            entry = candidates.setdefault(
                pid,
                {
                    "method": "PHONE_MATCH",
                    "confidence": 0.92,
                    "masked_phones": set(),
                    "phone_identity_ids": set(),
                    "order_code": "",
                },
            )
            entry["masked_phones"].add(mask_phone_for_evidence(pn))
            entry["phone_identity_ids"].add(r.id)
            for src_pid in src_phone_ids_by_norm.get(pn, ()):
                entry["phone_identity_ids"].add(src_pid)

    # 2. Exact non-empty Conversation.order_code match across distinct conversations.
    clean_order = (conv.order_code or "").strip()
    if clean_order:
        order_peers = (
            db.query(Conversation)
            .filter(
                Conversation.id != conv.id,
                Conversation.order_code.is_not(None),
                Conversation.id.notin_(_group_ids(db)),
                func.trim(Conversation.order_code) == clean_order,
            )
            .all()
        )
        for peer_conv in order_peers:
            if not _is_account_allowed(peer_conv.account_id, allowed):
                continue
            entry = candidates.setdefault(
                peer_conv.id,
                {
                    "method": "ORDER_CODE",
                    "confidence": 0.95,
                    "masked_phones": set(),
                    "phone_identity_ids": set(),
                    "order_code": "",
                },
            )
            entry["method"] = "ORDER_CODE"
            entry["confidence"] = 0.95
            entry["order_code"] = clean_order

    now = utcnow()
    created_ids: list[str] = []
    affected_peer_ids: set[str] = set()
    for peer_id in sorted(candidates):
        cand = candidates[peer_id]
        evidence: dict[str, Any] = {}
        if cand["order_code"]:
            evidence["order_code"] = cand["order_code"]
        if cand["masked_phones"]:
            evidence["masked_phones"] = sorted(cand["masked_phones"])
        if cand["phone_identity_ids"]:
            evidence["phone_identity_ids"] = sorted(cand["phone_identity_ids"])

        pair_key = canonical_pair_key(conv.id, peer_id)
        existing = (
            db.query(CustomerIdentityLink)
            .filter(CustomerIdentityLink.canonical_pair_key == pair_key)
            .first()
        )
        if existing is None:
            link_id = f"idlink_{uuid.uuid4().hex[:12]}"
            db.add(
                CustomerIdentityLink(
                    id=link_id,
                    source_conversation_id=conv.id,
                    target_conversation_id=peer_id,
                    canonical_pair_key=pair_key,
                    method=str(cand["method"]),
                    confidence=float(cand["confidence"]),
                    evidence_json=json.dumps(evidence, ensure_ascii=False),
                    status="PROPOSED",
                    verified_by=None,
                    verified_at=None,
                    created_at=now,
                    updated_at=now,
                )
            )
            created_ids.append(link_id)
            affected_peer_ids.add(peer_id)
        elif existing.status in ("VERIFIED", "REJECTED"):
            continue
        else:
            old_ev = _parse_evidence(existing.evidence_json)
            merged_ev = {**old_ev}
            if evidence.get("order_code"):
                merged_ev["order_code"] = evidence["order_code"]
            if evidence.get("masked_phones"):
                merged_ev["masked_phones"] = sorted(
                    set(merged_ev.get("masked_phones") or []) | set(evidence["masked_phones"])
                )
            if evidence.get("phone_identity_ids"):
                merged_ev["phone_identity_ids"] = sorted(
                    set(merged_ev.get("phone_identity_ids") or []) | set(evidence["phone_identity_ids"])
                )
            changed = False
            if float(cand["confidence"]) > float(existing.confidence or 0.0):
                existing.method = str(cand["method"])
                existing.confidence = float(cand["confidence"])
                changed = True
            new_ev_json = json.dumps(merged_ev, ensure_ascii=False)
            if new_ev_json != (existing.evidence_json or "{}"):
                existing.evidence_json = new_ev_json
                changed = True
            if changed:
                existing.updated_at = now
                affected_peer_ids.add(peer_id)

    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_PROPOSE",
            account_id=conv.account_id,
            result="PROPOSED" if created_ids else "NO_NEW_LINKS",
            details_json=json.dumps(
                {
                    "conversation_id": conv.id,
                    "actor_user_id": actor_user_id,
                    "candidate_count": len(candidates),
                    "created_count": len(created_ids),
                    "created_link_ids": created_ids,
                    "affected_peer_ids": sorted(affected_peer_ids),
                },
                ensure_ascii=False,
            ),
            created_at=now,
        )
    )
    db.commit()
    affected_ids = sorted({conv.id, *affected_peer_ids})
    return {
        "ok": True,
        "conversation_id": conv.id,
        "created_count": len(created_ids),
        "created_link_ids": created_ids,
        "links": list_identity_links(
            db,
            conv.id,
            allowed_account_ids=allowed,
            can_view_phone=can_view_phone,
        ),
        "affected_conversation_ids": affected_ids,
    }


def create_manual_identity_link(
    db: Session,
    source_conversation_id: str,
    target_conversation_id: str,
    *,
    evidence_note: str,
    actor: str,
    actor_user_id: str | None = None,
    verified: bool = False,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    """Create or annotate a manual Sale identity link with PII redaction, secret check, and two-sided ACL."""
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    src = (source_conversation_id or "").strip()
    dst = (target_conversation_id or "").strip()
    if not src or not dst:
        raise ValueError("Thiếu mã hội thoại nguồn hoặc đích.")
    if src == dst:
        raise ValueError("Không thể liên kết một hội thoại với chính nó.")

    src_conv = db.get(Conversation, src)
    dst_conv = db.get(Conversation, dst)
    if src_conv is None or dst_conv is None:
        raise LookupError("Conversation not found")
    if not _is_account_allowed(src_conv.account_id, allowed) or not _is_account_allowed(dst_conv.account_id, allowed):
        raise PermissionError("ACCOUNT_FORBIDDEN")
    if is_group_conversation(db, src) or is_group_conversation(db, dst):
        raise ValueError("GROUP_NOT_CUSTOMER")

    clean_note = (evidence_note or "").strip()
    if not clean_note:
        raise ValueError("Ghi chú bằng chứng không được để trống.")
    if secret_hits(clean_note):
        raise ValueError("Ghi chú bằng chứng chứa chuỗi bí mật không được phép lưu.")
    safe_note = redact_pii(clean_note)[:500]
    clean_actor = (actor or "").strip()[:64]
    if not clean_actor:
        raise ValueError("Thiếu tên người thực hiện (actor).")

    pair_key = canonical_pair_key(src, dst)
    now = utcnow()
    existing = (
        db.query(CustomerIdentityLink)
        .filter(CustomerIdentityLink.canonical_pair_key == pair_key)
        .first()
    )
    created = False
    prev_status: str | None = existing.status if existing is not None else None
    affected_before = collect_verified_component_ids(db, {src, dst})

    if existing is None:
        link = CustomerIdentityLink(
            id=f"idlink_{uuid.uuid4().hex[:12]}",
            source_conversation_id=src,
            target_conversation_id=dst,
            canonical_pair_key=pair_key,
            method="MANUAL_SALE",
            confidence=1.0 if verified else 0.7,
            evidence_json=json.dumps({"note": safe_note}, ensure_ascii=False),
            status="VERIFIED" if verified else "PROPOSED",
            verified_by=clean_actor if verified else None,
            verified_at=now if verified else None,
            created_at=now,
            updated_at=now,
        )
        db.add(link)
        created = True
    else:
        link = existing
        ev = _parse_evidence(link.evidence_json)
        if link.status == "PROPOSED":
            ev["note"] = safe_note
            link.evidence_json = json.dumps(ev, ensure_ascii=False)
            if verified:
                link.status = "VERIFIED"
                link.confidence = 1.0
                link.verified_by = clean_actor
                link.verified_at = now
            link.updated_at = now
        elif verified and link.status == "REJECTED":
            # Explicit authorized relink from REJECTED -> VERIFIED.
            ev["note"] = safe_note
            link.evidence_json = json.dumps(ev, ensure_ascii=False)
            link.status = "VERIFIED"
            link.confidence = 1.0
            link.verified_by = clean_actor
            link.verified_at = now
            link.updated_at = now
        elif verified and link.status == "VERIFIED":
            # Idempotent repeated confirmation.
            if ev.get("note") != safe_note:
                ev["note"] = safe_note
                link.evidence_json = json.dumps(ev, ensure_ascii=False)
                link.updated_at = now

    audit_details = json.dumps(
        {
            "link_id": link.id,
            "actor_user_id": actor_user_id,
            "source_conversation_id": src,
            "target_conversation_id": dst,
            "source_account_id": src_conv.account_id,
            "target_account_id": dst_conv.account_id,
            "previous_status": prev_status,
            "created": created,
            "status": link.status,
        },
        ensure_ascii=False,
    )
    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_MANUAL_CREATE",
            account_id=src_conv.account_id,
            result=link.status,
            details_json=audit_details,
            created_at=now,
        )
    )
    if dst_conv.account_id != src_conv.account_id:
        db.add(
            AuditLog(
                actor=clean_actor,
                action="IDENTITY_LINK_MANUAL_CREATE",
                account_id=dst_conv.account_id,
                result=link.status,
                details_json=audit_details,
                created_at=now,
            )
        )
    db.commit()
    db.refresh(link)
    affected_after = collect_verified_component_ids(db, {src, dst})
    affected_ids = sorted(set(affected_before) | set(affected_after) | {src, dst})
    serialized = _serialize_link(
        link,
        viewer_conversation_id=src,
        peers_by_id={dst_conv.id: dst_conv},
        can_view_phone=can_view_phone,
    )
    return {
        "ok": True,
        "conversation_id": src,
        "created": created,
        "link": serialized,
        "links": list_identity_links(
            db,
            src,
            allowed_account_ids=allowed,
            can_view_phone=can_view_phone,
        ),
        "affected_conversation_ids": affected_ids,
    }


def update_identity_link_status(
    db: Session,
    link_id: str,
    *,
    status: str,
    actor: str,
    actor_user_id: str | None = None,
    note: str = "",
    expected_status: str | None = None,
    expected_updated_at: str | None = None,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    """Transition an identity link status (`PROPOSED` | `VERIFIED` | `REJECTED`) with audit trail and stale guard."""
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    clean_status = (status or "").strip().upper()
    if clean_status not in VALID_IDENTITY_LINK_STATUSES:
        raise ValueError("Trạng thái liên kết không hợp lệ.")
    clean_actor = (actor or "").strip()[:64]
    if not clean_actor:
        raise ValueError("Thiếu tên người thực hiện (actor).")

    clean_note = (note or "").strip()
    safe_note = ""
    if clean_note:
        if secret_hits(clean_note):
            raise ValueError("Ghi chú xác nhận chứa chuỗi bí mật không được phép lưu.")
        safe_note = redact_pii(clean_note)[:500]

    link = db.get(CustomerIdentityLink, link_id)
    if link is None:
        raise LookupError("Identity link not found")
    if link.source_conversation_id == link.target_conversation_id:
        raise StaleIdentityLinkError("STALE_SELF_IDENTITY_LINK")

    src_conv = db.get(Conversation, link.source_conversation_id)
    dst_conv = db.get(Conversation, link.target_conversation_id)
    if src_conv is None or dst_conv is None:
        raise StaleIdentityLinkError("STALE_DANGLING_IDENTITY_LINK")
    if not _is_account_allowed(src_conv.account_id, allowed) or not _is_account_allowed(dst_conv.account_id, allowed):
        raise PermissionError("ACCOUNT_FORBIDDEN")
    if clean_status != "REJECTED" and (
        is_group_conversation(db, src_conv.id) or is_group_conversation(db, dst_conv.id)
    ):
        raise ValueError("GROUP_NOT_CUSTOMER")

    if expected_status is not None and expected_status.strip():
        if link.status != expected_status.strip().upper():
            raise StaleIdentityLinkError("STALE_IDENTITY_LINK_STATE")
    if expected_updated_at is not None and expected_updated_at.strip():
        cur_updated = format_utc_iso_timestamp(link.updated_at) or ""
        if cur_updated != expected_updated_at.strip():
            raise StaleIdentityLinkError("STALE_IDENTITY_LINK_VERSION")

    affected_before = collect_verified_component_ids(db, {src_conv.id, dst_conv.id})
    now = utcnow()
    prev_status = link.status
    changed = prev_status != clean_status

    if changed:
        link.status = clean_status
        if clean_status in ("VERIFIED", "REJECTED"):
            link.verified_by = clean_actor
            link.verified_at = now
        else:
            link.verified_by = None
            link.verified_at = None
        link.updated_at = now

    if safe_note:
        ev = _parse_evidence(link.evidence_json)
        if ev.get("review_note") != safe_note:
            ev["review_note"] = safe_note
            link.evidence_json = json.dumps(ev, ensure_ascii=False)
            link.updated_at = now
            changed = True

    operation = "NOOP"
    if prev_status == "VERIFIED" and clean_status == "REJECTED":
        operation = "UNLINK"
    elif prev_status == "REJECTED" and clean_status == "VERIFIED":
        operation = "RELINK"
    elif clean_status == "VERIFIED" and prev_status != "VERIFIED":
        operation = "VERIFY"
    elif clean_status == "REJECTED" and prev_status != "REJECTED":
        operation = "REJECT"
    elif clean_status == "PROPOSED" and prev_status != "PROPOSED":
        operation = "REOPEN_PROPOSED"

    status_audit_details = json.dumps(
        {
            "link_id": link.id,
            "actor_user_id": actor_user_id,
            "source_conversation_id": link.source_conversation_id,
            "target_conversation_id": link.target_conversation_id,
            "source_account_id": src_conv.account_id,
            "target_account_id": dst_conv.account_id,
            "previous_status": prev_status,
            "status": clean_status,
            "operation": operation,
            "changed": changed,
        },
        ensure_ascii=False,
    )
    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_STATUS",
            account_id=src_conv.account_id,
            result=clean_status,
            details_json=status_audit_details,
            created_at=now,
        )
    )
    if dst_conv.account_id != src_conv.account_id:
        db.add(
            AuditLog(
                actor=clean_actor,
                action="IDENTITY_LINK_STATUS",
                account_id=dst_conv.account_id,
                result=clean_status,
                details_json=status_audit_details,
                created_at=now,
            )
        )
    db.commit()
    db.refresh(link)
    affected_after = collect_verified_component_ids(db, {src_conv.id, dst_conv.id})
    affected_ids = sorted(set(affected_before) | set(affected_after) | {src_conv.id, dst_conv.id})
    peers = {c.id: c for c in (src_conv, dst_conv)}
    return {
        "ok": True,
        "changed": changed,
        "operation": operation,
        "link": _serialize_link(
            link,
            viewer_conversation_id=link.source_conversation_id,
            peers_by_id=peers,
            can_view_phone=can_view_phone,
        ),
        "affected_conversation_ids": affected_ids,
    }


def _format_budget_display(target_vnd: int | None, ceiling_vnd: int | None) -> str | None:
    def _fmt(v: int) -> str:
        if v >= 1_000_000:
            mil = v / 1_000_000.0
            return f"{mil:.1f} triệu".replace(".0 ", " ")
        return f"{v:,}đ".replace(",", ".")

    if target_vnd and ceiling_vnd and ceiling_vnd != target_vnd:
        return f"~{_fmt(target_vnd)} (tối đa {_fmt(ceiling_vnd)})"
    if ceiling_vnd:
        return f"Tối đa {_fmt(ceiling_vnd)}"
    if target_vnd:
        return f"~{_fmt(target_vnd)}"
    return None


def _extract_needs_and_budget(db: Session, conv_id: str) -> tuple[list[str], int | None, int | None]:
    try:
        from app.autosale.advisor_memory import recall
        from app.laptop_advisor import TASKS

        facts = recall(db, conv_id)
    except Exception:
        return [], None, None
    needs: list[str] = []
    for key in facts.get("needs") or []:
        if key in TASKS:
            lbl = str(TASKS[key][0]).strip()
            if lbl and lbl not in needs:
                needs.append(lbl)
    target = facts.get("target")
    ceiling = facts.get("ceiling")
    target_int = int(target) if isinstance(target, (int, float)) and int(target) > 0 else None
    ceiling_int = int(ceiling) if isinstance(ceiling, (int, float)) and int(ceiling) > 0 else None
    return needs, target_int, ceiling_int


def build_authorized_customer_360(
    db: Session,
    conversation_id: str,
    *,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
    include_group_posts: bool = True,
) -> dict[str, Any]:
    """Build strictly read-only, permission-scoped Customer 360 projection.

    - ONLY `VERIFIED` links (direct or indirect through authorized hops) feed the combined view.
    - Candidate phones, same customer name, avatar, `PROPOSED`, and `REJECTED` links NEVER merge.
    - Never mutates Conversation, Message, or CustomerPhoneIdentity rows.
    - Respects `allowed_account_ids` on every hop and `can_view_phone` phone masking.
    - Empty fields remain unavailable (`[]` or `None`).
    """
    allowed = _normalize_allowed_accounts(allowed_account_ids)
    empty_res: dict[str, Any] = {
        "conversation_id": conversation_id,
        "is_combined": False,
        "verified_link_count": 0,
        "proposed_link_count": 0,
        "rejected_link_count": 0,
        "phone_masked": not can_view_phone,
        "phones": [],
        "current_needs": [],
        "budget": None,
        "owner": None,
        "linked_owners": [],
        "linked_profiles": [],
        "linked_conversations": [],
        "visible_history": [],
        "linked_orders": [],
        "deals": [],
        "linked_group_posts": [],
        "links": [],
        "projection_fingerprint": "",
    }
    root = db.get(Conversation, conversation_id)
    if root is None or not _is_account_allowed(root.account_id, allowed) or is_group_conversation(db, root.id):
        return empty_res

    verified_peers, hop_distance, link_ids_by_peer = collect_verified_linked_conversations(
        db,
        root.id,
        allowed_account_ids=allowed,
    )
    direct_links = list_identity_links(
        db,
        root.id,
        allowed_account_ids=allowed,
        can_view_phone=can_view_phone,
    )
    proposed_count = sum(1 for lnk in direct_links if lnk.get("status") == "PROPOSED")
    rejected_count = sum(1 for lnk in direct_links if lnk.get("status") == "REJECTED")

    all_convs = [root, *verified_peers]
    all_conv_ids = [c.id for c in all_convs]
    acc_ids = list({c.account_id for c in all_convs if c.account_id})
    accounts_by_id = (
        {
            a.id: _mask_text_if_needed(a.name or a.id, can_view_phone=can_view_phone)
            for a in db.query(Account).filter(Account.id.in_(acc_ids)).all()
        }
        if acc_ids
        else {}
    )

    conn_inspector = inspect(db.connection())
    has_phone_tbl = conn_inspector.has_table(CustomerPhoneIdentity.__tablename__)
    has_profile_tbl = conn_inspector.has_table(CustomerProfile.__tablename__)
    has_deal_tbl = conn_inspector.has_table(DealPipelineItem.__tablename__)
    has_assign_tbl = conn_inspector.has_table(ConversationAssignment.__tablename__)
    has_won_tbl = conn_inspector.has_table(AttributionWonOrder.__tablename__)
    has_post_tbl = conn_inspector.has_table(DiscoveredPost.__tablename__)

    # 1. Phones strictly from root + authorized VERIFIED peers (read-only; never writes to DB).
    phones_by_conv: dict[str, list[str]] = {cid: [] for cid in all_conv_ids}
    raw_phones_all: list[str] = []
    if has_phone_tbl:
        phone_rows = (
            db.query(CustomerPhoneIdentity)
            .filter(
                CustomerPhoneIdentity.conversation_id.in_(all_conv_ids),
                CustomerPhoneIdentity.phone_norm != "",
            )
            .order_by(CustomerPhoneIdentity.created_at.desc())
            .all()
        )
        for pr in phone_rows:
            cid = str(pr.conversation_id or "")
            pn = (pr.phone_norm or "").strip()
            if cid in phones_by_conv and pn:
                if pn not in phones_by_conv[cid]:
                    phones_by_conv[cid].append(pn)
                if pn not in raw_phones_all:
                    raw_phones_all.append(pn)

    # Read-only fallback scan on root's own customer messages if no phone rows recorded yet.
    if not phones_by_conv[root.id]:
        root_msgs = (
            db.query(Message.content_text)
            .filter(
                Message.conversation_id == root.id,
                Message.sender_origin == SenderOrigin.CUSTOMER.value,
            )
            .order_by(Message.created_at.desc())
            .limit(30)
            .all()
        )
        for (txt,) in root_msgs:
            for ph in _extract_vn_phones_readonly(txt):
                if ph not in phones_by_conv[root.id]:
                    phones_by_conv[root.id].append(ph)
                if ph not in raw_phones_all:
                    raw_phones_all.append(ph)

    visible_phones = (
        list(raw_phones_all)
        if can_view_phone
        else list(dict.fromkeys(mask_phone_for_evidence(p) for p in raw_phones_all))
    )

    # 2. Owners (ConversationAssignment) per authorized conversation.
    assignments_by_conv: dict[str, ConversationAssignment] = {}
    if has_assign_tbl:
        for row in (
            db.query(ConversationAssignment)
            .filter(ConversationAssignment.conversation_id.in_(all_conv_ids))
            .all()
        ):
            assignments_by_conv[row.conversation_id] = row

    def _serialize_owner(cid: str) -> dict[str, Any] | None:
        a = assignments_by_conv.get(cid)
        if a is None or not (a.assigned_user_id or a.assigned_display_name):
            return None
        return {
            "assigned_user_id": a.assigned_user_id,
            "assigned_display_name": _mask_text_if_needed(a.assigned_display_name, can_view_phone=can_view_phone),
            "assignment_reason": a.assignment_reason or "",
            "assigned_at": format_utc_iso_timestamp(a.assigned_at),
        }

    root_owner = _serialize_owner(root.id)
    linked_owners: list[dict[str, Any]] = []
    for peer in verified_peers:
        p_owner = _serialize_owner(peer.id)
        if p_owner is not None:
            linked_owners.append(
                {
                    "conversation_id": peer.id,
                    "account_id": peer.account_id,
                    "account_name": accounts_by_id.get(peer.account_id, peer.account_id),
                    "channel_short": _channel_short(peer),
                    **p_owner,
                }
            )

    # 3. Distilled CustomerProfiles + Needs + Budget across root + authorized VERIFIED peers.
    profiles_by_conv: dict[str, CustomerProfile] = {}
    if has_profile_tbl:
        for prof in (
            db.query(CustomerProfile)
            .filter(CustomerProfile.conversation_id.in_(all_conv_ids))
            .all()
        ):
            profiles_by_conv[prof.conversation_id] = prof

    aggregated_needs: list[str] = []
    best_target: int | None = None
    best_ceiling: int | None = None
    per_conv_needs: dict[str, list[str]] = {}
    per_conv_budget: dict[str, dict[str, Any] | None] = {}

    for c in all_convs:
        c_needs, c_target, c_ceiling = _extract_needs_and_budget(db, c.id)
        per_conv_needs[c.id] = c_needs
        b_disp = _format_budget_display(c_target, c_ceiling)
        per_conv_budget[c.id] = (
            {"target_vnd": c_target, "ceiling_vnd": c_ceiling, "display": b_disp}
            if b_disp
            else None
        )
        for n in c_needs:
            if n not in aggregated_needs:
                aggregated_needs.append(n)
        if best_target is None and c_target is not None:
            best_target = c_target
        if best_ceiling is None and c_ceiling is not None:
            best_ceiling = c_ceiling

    agg_budget_disp = _format_budget_display(best_target, best_ceiling)
    aggregated_budget = (
        {"target_vnd": best_target, "ceiling_vnd": best_ceiling, "display": agg_budget_disp}
        if agg_budget_disp
        else None
    )

    # 4. Linked Conversations & Linked Profiles (VERIFIED + authorized ONLY).
    linked_conversations: list[dict[str, Any]] = []
    linked_profiles: list[dict[str, Any]] = []
    for peer in verified_peers:
        ch_short = _channel_short(peer)
        acc_name = accounts_by_id.get(peer.account_id, peer.account_id)
        raw_name = peer.customer_name or peer.external_thread_id
        safe_name = _mask_text_if_needed(raw_name, can_view_phone=can_view_phone)
        safe_order_code = _mask_text_if_needed(peer.order_code, can_view_phone=can_view_phone)
        peer_phones = phones_by_conv.get(peer.id) or []
        peer_phone_val = (
            peer_phones[0]
            if (peer_phones and can_view_phone)
            else (mask_phone_for_evidence(peer_phones[0]) if peer_phones else "")
        )
        p_owner = _serialize_owner(peer.id)
        peer_prof = profiles_by_conv.get(peer.id)
        raw_prof_txt = (peer_prof.profile_text or "").strip() if peer_prof is not None else ""
        safe_prof_txt = _mask_text_if_needed(raw_prof_txt, can_view_phone=can_view_phone)
        if not can_read_attachments and safe_prof_txt:
            from app.autosale.inbox_media import restricted_text

            safe_prof_txt = restricted_text(safe_prof_txt, False)
        source_badge = f"{ch_short} · {acc_name}"
        hop = hop_distance.get(peer.id, 1)

        linked_conversations.append(
            {
                "conversation_id": peer.id,
                "customer_name": safe_name,
                "channel_type": peer.channel_type,
                "channel_short": ch_short,
                "account_id": peer.account_id,
                "account_name": acc_name,
                "external_thread_id": peer.external_thread_id,
                "source_badge": source_badge,
                "handoff_state": peer.handoff_state,
                "lead_outcome": peer.lead_outcome or "",
                "order_code": safe_order_code,
                "owner": p_owner,
                "hop_distance": hop,
                "link_ids": list(link_ids_by_peer.get(peer.id, [])),
                "phone": peer_phone_val,
            }
        )
        linked_profiles.append(
            {
                "conversation_id": peer.id,
                "customer_name": safe_name,
                "channel_type": peer.channel_type,
                "channel_short": ch_short,
                "account_id": peer.account_id,
                "account_name": acc_name,
                "external_thread_id": peer.external_thread_id,
                "source_badge": source_badge,
                "handoff_state": peer.handoff_state,
                "lead_outcome": peer.lead_outcome or "",
                "order_code": safe_order_code,
                "owner": p_owner,
                "profile_text": safe_prof_txt or None,
                "needs": [
                    _mask_text_if_needed(n, can_view_phone=can_view_phone)
                    for n in per_conv_needs.get(peer.id, [])
                ],
                "budget": per_conv_budget.get(peer.id),
                "hop_distance": hop,
                "link_ids": list(link_ids_by_peer.get(peer.id, [])),
                "updated_at": format_utc_iso_timestamp(peer_prof.updated_at) if peer_prof is not None else None,
            }
        )

    # 5. Visible History across root + authorized VERIFIED peers (preserving source per row).
    visible_history: list[dict[str, Any]] = []
    conv_by_id = {c.id: c for c in all_convs}
    raw_history_rows: list[Message] = []
    for c in all_convs:
        per_msgs = (
            db.query(Message)
            .filter(Message.conversation_id == c.id, Message.account_id == c.account_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(5)
            .all()
        )
        raw_history_rows.extend(per_msgs)
    raw_history_rows.sort(
        key=lambda m: (m.created_at.timestamp() if m.created_at else 0.0, m.id),
        reverse=True,
    )
    for m in raw_history_rows[:20]:
        c_obj = conv_by_id.get(m.conversation_id)
        if c_obj is None:
            continue
        raw_txt = (m.content_text or "").strip()
        if not raw_txt:
            continue
        safe_txt = raw_txt if can_view_phone else mask_phone_numbers(raw_txt)
        if not can_read_attachments:
            from app.autosale.inbox_media import restricted_text

            safe_txt = restricted_text(safe_txt, False)
        visible_history.append(
            {
                "message_id": m.id,
                "conversation_id": c_obj.id,
                "account_id": c_obj.account_id,
                "account_name": accounts_by_id.get(c_obj.account_id, c_obj.account_id),
                "channel_type": c_obj.channel_type,
                "channel_short": _channel_short(c_obj),
                "external_thread_id": c_obj.external_thread_id,
                "sender_origin": m.sender_origin,
                "content_text": safe_txt[:240],
                "created_at": format_utc_iso_timestamp(m.created_at),
            }
        )

    # 6. Existing Linked Orders & Deals restricted strictly to root + authorized VERIFIED peers.
    linked_orders: list[dict[str, Any]] = []
    deals_out: list[dict[str, Any]] = []
    seen_order_keys: set[tuple[str, str, str]] = set()

    for c in all_convs:
        oc = (c.order_code or "").strip()
        if oc:
            key = ("ORDER_CODE", c.id, oc)
            if key not in seen_order_keys:
                seen_order_keys.add(key)
                safe_oc = _mask_text_if_needed(oc, can_view_phone=can_view_phone)
                linked_orders.append(
                    {
                        "kind": "ORDER_CODE",
                        "id": f"order:{c.id}:{safe_oc}",
                        "conversation_id": c.id,
                        "account_id": c.account_id,
                        "account_name": accounts_by_id.get(c.account_id, c.account_id),
                        "channel_type": c.channel_type,
                        "channel_short": _channel_short(c),
                        "order_code": safe_oc,
                        "sku": "",
                        "stage_key": c.lead_outcome or "",
                        "amount_vnd": None,
                        "updated_at": None,  # Conversation creation does not date the order.
                    }
                )

    deal_post_ids: list[str] = []
    if has_deal_tbl:
        deal_rows = (
            db.query(DealPipelineItem)
            .filter(DealPipelineItem.conversation_id.in_(all_conv_ids))
            .order_by(DealPipelineItem.updated_at.desc(), DealPipelineItem.id.desc())
            .all()
        )
        for d in deal_rows:
            c_obj = conv_by_id.get(str(d.conversation_id or ""))
            if c_obj is None or d.account_id != c_obj.account_id or not _is_account_allowed(d.account_id, allowed):
                continue
            if d.discovered_post_id:
                deal_post_ids.append(str(d.discovered_post_id))
            deals_out.append(
                {
                    "id": d.id,
                    "conversation_id": c_obj.id,
                    "account_id": c_obj.account_id,
                    "channel_short": _channel_short(c_obj),
                    "stage_key": d.stage_key,
                    "sku": _mask_text_if_needed(d.sku, can_view_phone=can_view_phone),
                    "deal_value_vnd": int(d.deal_value_vnd or 0),
                }
            )
            linked_orders.append(
                {
                    "kind": "DEAL",
                    "id": d.id,
                    "conversation_id": c_obj.id,
                    "account_id": c_obj.account_id,
                    "account_name": accounts_by_id.get(c_obj.account_id, c_obj.account_id),
                    "channel_type": c_obj.channel_type,
                    "channel_short": _channel_short(c_obj),
                    "order_code": _mask_text_if_needed(c_obj.order_code, can_view_phone=can_view_phone),
                    "sku": _mask_text_if_needed(d.sku, can_view_phone=can_view_phone),
                    "stage_key": d.stage_key,
                    "amount_vnd": int(d.deal_value_vnd or 0) if d.deal_value_vnd else None,
                    "updated_at": format_utc_iso_timestamp(d.updated_at),
                }
            )

    if has_won_tbl:
        won_rows = (
            db.query(AttributionWonOrder)
            .filter(AttributionWonOrder.conversation_id.in_(all_conv_ids))
            .order_by(AttributionWonOrder.created_at.desc(), AttributionWonOrder.id.desc())
            .all()
        )
        for w in won_rows:
            c_obj = conv_by_id.get(w.conversation_id)
            if c_obj is None:
                continue
            raw_won_code = w.order_code or w.order_key
            key = ("WON_ORDER", c_obj.id, raw_won_code)
            if key in seen_order_keys:
                continue
            seen_order_keys.add(key)
            linked_orders.append(
                {
                    "kind": "WON_ORDER",
                    "id": w.id,
                    "conversation_id": c_obj.id,
                    "account_id": c_obj.account_id,
                    "account_name": accounts_by_id.get(c_obj.account_id, c_obj.account_id),
                    "channel_type": c_obj.channel_type,
                    "channel_short": _channel_short(c_obj),
                    "order_code": _mask_text_if_needed(raw_won_code, can_view_phone=can_view_phone),
                    "sku": "",
                    "stage_key": "WON",
                    "amount_vnd": None,
                    "updated_at": format_utc_iso_timestamp(w.created_at),
                }
            )

    # 7. Group posts strictly require a verified relationship & authorized account.
    # NEVER associate DiscoveredPost rows using unverified candidate phones alone.
    linked_group_posts: list[dict[str, Any]] = []
    if include_group_posts and has_post_tbl:
        seen_post_ids: set[str] = set()
        # 7a. Direct authoritative DealPipelineItem.discovered_post_id links on authorized component.
        for dp_id in deal_post_ids:
            if dp_id in seen_post_ids:
                continue
            p_obj = db.get(DiscoveredPost, dp_id)
            if p_obj is None:
                continue
            if allowed is not None and not _is_account_allowed(p_obj.assigned_account_id, allowed):
                continue
            seen_post_ids.add(p_obj.id)
            safe_snippet = _mask_text_if_needed(p_obj.content_text or "", can_view_phone=can_view_phone)
            if not can_read_attachments and safe_snippet:
                from app.autosale.inbox_media import restricted_text

                safe_snippet = restricted_text(safe_snippet, False)
            linked_group_posts.append(
                {
                    "post_id": p_obj.id,
                    "group_id": p_obj.group_id,
                    "snippet": safe_snippet[:110],
                    "post_url": p_obj.post_url or "",
                    "phone": "",
                }
            )

        # 7b. Verified phone-linked group posts ONLY for exact phone_norm values backed by
        # valid CustomerPhoneIdentity rows for BOTH authorized endpoints of a VERIFIED link.
        # Never promote component-wide candidate phones, masked suffixes, or malformed/stale evidence.
        verified_exact_phones: set[str] = set()
        if verified_peers and has_phone_tbl:
            verified_link_ids = sorted(
                {lid for lids in link_ids_by_peer.values() for lid in lids if lid}
            )
            if verified_link_ids:
                ver_link_rows = (
                    db.query(CustomerIdentityLink)
                    .filter(
                        CustomerIdentityLink.id.in_(verified_link_ids),
                        CustomerIdentityLink.status == "VERIFIED",
                    )
                    .all()
                )
                all_ev_phone_ids: set[str] = set()
                link_ev_ids: list[tuple[str, str, set[str]]] = []
                for vl in ver_link_rows:
                    src_id = str(vl.source_conversation_id or "").strip()
                    dst_id = str(vl.target_conversation_id or "").strip()
                    if not src_id or not dst_id or src_id == dst_id:
                        continue
                    if src_id not in conv_by_id or dst_id not in conv_by_id:
                        continue
                    ev = _parse_evidence(vl.evidence_json)
                    raw_ev_ids = ev.get("phone_identity_ids")
                    if not isinstance(raw_ev_ids, list) or not raw_ev_ids:
                        continue
                    clean_ev_ids = {
                        str(pid).strip()
                        for pid in raw_ev_ids
                        if isinstance(pid, str) and pid.strip()
                    }
                    if len(clean_ev_ids) < 2:
                        continue
                    all_ev_phone_ids.update(clean_ev_ids)
                    link_ev_ids.append((src_id, dst_id, clean_ev_ids))

                if all_ev_phone_ids:
                    ev_phone_rows = (
                        db.query(CustomerPhoneIdentity)
                        .filter(
                            CustomerPhoneIdentity.id.in_(sorted(all_ev_phone_ids)),
                            CustomerPhoneIdentity.conversation_id.is_not(None),
                            CustomerPhoneIdentity.phone_norm != "",
                        )
                        .all()
                    )
                    ev_rows_by_id = {r.id: r for r in ev_phone_rows}
                    for src_id, dst_id, clean_ev_ids in link_ev_ids:
                        endpoints_by_phone: dict[str, set[str]] = {}
                        for pid in clean_ev_ids:
                            phone_row = ev_rows_by_id.get(pid)
                            if phone_row is None:
                                continue
                            row_cid = str(phone_row.conversation_id or "").strip()
                            row_phone = (phone_row.phone_norm or "").strip()
                            if not row_phone or row_cid not in (src_id, dst_id):
                                continue
                            endpoints_by_phone.setdefault(row_phone, set()).add(row_cid)
                        for phone_norm, ep_set in endpoints_by_phone.items():
                            if src_id in ep_set and dst_id in ep_set:
                                verified_exact_phones.add(phone_norm)

        if verified_exact_phones and has_phone_tbl:
            post_phone_rows = (
                db.query(CustomerPhoneIdentity)
                .filter(
                    CustomerPhoneIdentity.phone_norm.in_(sorted(verified_exact_phones)),
                    CustomerPhoneIdentity.discovered_post_id.is_not(None),
                )
                .order_by(CustomerPhoneIdentity.created_at.desc())
                .all()
            )
            for pr in post_phone_rows:
                if not pr.discovered_post_id or pr.discovered_post_id in seen_post_ids:
                    continue
                p_obj = db.get(DiscoveredPost, pr.discovered_post_id)
                if p_obj is None:
                    continue
                if allowed is not None and not _is_account_allowed(p_obj.assigned_account_id, allowed):
                    continue
                seen_post_ids.add(p_obj.id)
                safe_snippet = _mask_text_if_needed(p_obj.content_text or "", can_view_phone=can_view_phone)
                if not can_read_attachments and safe_snippet:
                    from app.autosale.inbox_media import restricted_text

                    safe_snippet = restricted_text(safe_snippet, False)
                linked_group_posts.append(
                    {
                        "post_id": p_obj.id,
                        "group_id": p_obj.group_id,
                        "snippet": safe_snippet[:110],
                        "post_url": p_obj.post_url or "",
                        "phone": pr.phone_norm if can_view_phone else mask_phone_for_evidence(pr.phone_norm),
                    }
                )

    fp_parts = [
        root.id,
        str(can_view_phone),
        str(can_read_attachments),
        ",".join(sorted(allowed)) if allowed is not None else "*",
        ",".join(f"{c.id}:{c.context_version}:{c.handoff_version}" for c in all_convs),
        ",".join(f"{lnk['id']}:{lnk['status']}:{lnk['updated_at']}" for lnk in direct_links),
    ]
    fingerprint = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:16]

    return {
        "conversation_id": root.id,
        "is_combined": bool(verified_peers),
        "verified_link_count": len(verified_peers),
        "proposed_link_count": proposed_count,
        "rejected_link_count": rejected_count,
        "phone_masked": not can_view_phone,
        "phones": visible_phones,
        "current_needs": [
            _mask_text_if_needed(n, can_view_phone=can_view_phone) for n in aggregated_needs
        ],
        "budget": aggregated_budget,
        "owner": root_owner,
        "linked_owners": linked_owners,
        "linked_profiles": linked_profiles,
        "linked_conversations": linked_conversations,
        "visible_history": visible_history,
        "linked_orders": linked_orders,
        "deals": deals_out,
        "linked_group_posts": linked_group_posts,
        "links": direct_links,
        "projection_fingerprint": fingerprint,
    }
