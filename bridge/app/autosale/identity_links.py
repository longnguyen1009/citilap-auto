"""Evidence-backed CustomerIdentityLink reference layer.

Links two distinct conversations ONLY via verifiable hard evidence
(`CustomerPhoneIdentity.phone_norm`, exact `Conversation.order_code`, or an
audited manual Sale link). NEVER matches by customer name or free text, and
NEVER mutates `Conversation.id`, `external_thread_id`, `account_id`, or
outbound send routing.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.ai.client import redact_pii
from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.brain.learner import secret_hits
from app.core.models import (
    AuditLog,
    Conversation,
    CustomerIdentityLink,
    CustomerPhoneIdentity,
    utcnow,
)

VALID_IDENTITY_LINK_METHODS = frozenset({"PHONE_MATCH", "ORDER_CODE", "MANUAL_SALE"})
VALID_IDENTITY_LINK_STATUSES = frozenset({"PROPOSED", "VERIFIED", "REJECTED"})


def canonical_pair_key(conv_a: str, conv_b: str) -> str:
    a, b = sorted(((conv_a or "").strip(), (conv_b or "").strip()))
    return f"{a}|{b}"


def mask_phone_for_evidence(phone_norm: str) -> str:
    digits = re.sub(r"\D", "", str(phone_norm or ""))
    if len(digits) < 4:
        return "***"
    return f"***{digits[-4:]}"


def _parse_evidence(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _serialize_link(
    link: CustomerIdentityLink,
    *,
    viewer_conversation_id: str | None = None,
    peers_by_id: dict[str, Conversation] | None = None,
) -> dict[str, Any]:
    peer_id = ""
    if viewer_conversation_id:
        peer_id = (
            link.target_conversation_id
            if link.source_conversation_id == viewer_conversation_id
            else link.source_conversation_id
        )
    peer = peers_by_id.get(peer_id) if (peers_by_id and peer_id) else None
    return {
        "id": link.id,
        "source_conversation_id": link.source_conversation_id,
        "target_conversation_id": link.target_conversation_id,
        "peer_conversation_id": peer_id or link.target_conversation_id,
        "peer_customer_name": (peer.customer_name or peer.external_thread_id) if peer else "",
        "peer_channel_type": peer.channel_type if peer else "",
        "peer_account_id": peer.account_id if peer else "",
        "peer_external_thread_id": peer.external_thread_id if peer else "",
        "canonical_pair_key": link.canonical_pair_key,
        "method": link.method,
        "confidence": float(link.confidence or 0.0),
        "evidence": _parse_evidence(link.evidence_json),
        "status": link.status,
        "verified_by": link.verified_by,
        "verified_at": format_utc_iso_timestamp(link.verified_at),
        "created_at": format_utc_iso_timestamp(link.created_at),
        "updated_at": format_utc_iso_timestamp(link.updated_at),
    }


def list_identity_links(db: Session, conversation_id: str) -> list[dict[str, Any]]:
    """STRICTLY read-only listing of identity links referencing `conversation_id`."""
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
        }
    )
    peers_by_id = {
        c.id: c
        for c in db.query(Conversation).filter(Conversation.id.in_(peer_ids)).all()
    }
    return [
        _serialize_link(r, viewer_conversation_id=conversation_id, peers_by_id=peers_by_id)
        for r in rows
    ]


def propose_evidence_links_for_conversation(
    db: Session,
    conversation_id: str,
    *,
    actor: str = "system",
) -> dict[str, Any]:
    """Scan hard evidence (phone_norm & order_code) and idempotently propose links.

    NEVER matches on customer_name, display name, or free message text.
    NEVER overwrites an existing VERIFIED or REJECTED link back to PROPOSED.
    """
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise LookupError("Conversation not found")

    clean_actor = (actor or "system").strip()[:64] or "system"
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
            )
            .all()
        )
        peer_ids = sorted({str(r.conversation_id) for r in matched_rows if r.conversation_id})
        existing_peer_ids = (
            {
                row[0]
                for row in db.query(Conversation.id).filter(Conversation.id.in_(peer_ids)).all()
            }
            if peer_ids
            else set()
        )
        for r in matched_rows:
            pid = str(r.conversation_id or "")
            if pid not in existing_peer_ids:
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
            db.query(Conversation.id)
            .filter(
                Conversation.id != conv.id,
                Conversation.order_code.is_not(None),
                func.trim(Conversation.order_code) == clean_order,
            )
            .all()
        )
        for (pid,) in order_peers:
            entry = candidates.setdefault(
                pid,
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
        elif existing.status in ("VERIFIED", "REJECTED"):
            continue
        else:
            # Existing PROPOSED link: upgrade method/confidence/evidence only when strictly better/richer.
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

    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_PROPOSE",
            account_id=conv.account_id,
            result="PROPOSED" if created_ids else "NO_NEW_LINKS",
            details_json=json.dumps(
                {
                    "conversation_id": conv.id,
                    "candidate_count": len(candidates),
                    "created_count": len(created_ids),
                    "created_link_ids": created_ids,
                },
                ensure_ascii=False,
            ),
            created_at=now,
        )
    )
    db.commit()
    return {
        "ok": True,
        "conversation_id": conv.id,
        "created_count": len(created_ids),
        "created_link_ids": created_ids,
        "links": list_identity_links(db, conv.id),
    }


def create_manual_identity_link(
    db: Session,
    source_conversation_id: str,
    target_conversation_id: str,
    *,
    evidence_note: str,
    actor: str,
    verified: bool = False,
) -> dict[str, Any]:
    """Create or annotate a manual Sale identity link with PII redaction and secret check."""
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
        if link.status == "PROPOSED":
            ev = _parse_evidence(link.evidence_json)
            ev["note"] = safe_note
            link.evidence_json = json.dumps(ev, ensure_ascii=False)
            if verified:
                link.status = "VERIFIED"
                link.confidence = 1.0
                link.verified_by = clean_actor
                link.verified_at = now
            link.updated_at = now
        # Existing VERIFIED / REJECTED link is preserved when verified=False.

    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_MANUAL_CREATE",
            account_id=src_conv.account_id,
            result=link.status,
            details_json=json.dumps(
                {
                    "link_id": link.id,
                    "source_conversation_id": src,
                    "target_conversation_id": dst,
                    "created": created,
                    "status": link.status,
                },
                ensure_ascii=False,
            ),
            created_at=now,
        )
    )
    db.commit()
    db.refresh(link)
    serialized = _serialize_link(link, viewer_conversation_id=src, peers_by_id={dst_conv.id: dst_conv})
    return {
        "ok": True,
        "conversation_id": src,
        "created": created,
        "link": serialized,
        "links": list_identity_links(db, src),
    }


def update_identity_link_status(
    db: Session,
    link_id: str,
    *,
    status: str,
    actor: str,
    note: str = "",
) -> dict[str, Any]:
    """Transition an identity link status (`PROPOSED` | `VERIFIED` | `REJECTED`) with audit trail."""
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

    now = utcnow()
    prev_status = link.status
    link.status = clean_status
    if clean_status in ("VERIFIED", "REJECTED"):
        link.verified_by = clean_actor
        link.verified_at = now
    else:
        link.verified_by = None
        link.verified_at = None

    if safe_note:
        ev = _parse_evidence(link.evidence_json)
        ev["review_note"] = safe_note
        link.evidence_json = json.dumps(ev, ensure_ascii=False)
    link.updated_at = now

    src_conv = db.get(Conversation, link.source_conversation_id)
    dst_conv = db.get(Conversation, link.target_conversation_id)
    db.add(
        AuditLog(
            actor=clean_actor,
            action="IDENTITY_LINK_STATUS",
            account_id=src_conv.account_id if src_conv else None,
            result=clean_status,
            details_json=json.dumps(
                {
                    "link_id": link.id,
                    "source_conversation_id": link.source_conversation_id,
                    "target_conversation_id": link.target_conversation_id,
                    "previous_status": prev_status,
                    "status": clean_status,
                },
                ensure_ascii=False,
            ),
            created_at=now,
        )
    )
    db.commit()
    db.refresh(link)
    peers = {c.id: c for c in (src_conv, dst_conv) if c is not None}
    return {
        "ok": True,
        "link": _serialize_link(link, viewer_conversation_id=link.source_conversation_id, peers_by_id=peers),
    }
