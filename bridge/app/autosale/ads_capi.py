"""P2.3: Verified Ads Context & Test-Mode CAPI Purchase Attribution.

All tables inherit from `DeskSyncBase` so frozen baseline Alembic migrations (`0001`/`0002`)
and `Base.metadata` remain strictly untouched.

Hard safety invariants (`docs/68-citilap-auto-phase17-roadmap.md`):
- Display ONLY verified ad context from `ConversationContext.evidence_json` or `source_tag`
  (`src:ad:...`, `src:ctwa:...`). Never fabricate ad attribution.
- `Purchase` events MUST derive strictly from real settled transactions:
  - `CONFIRMED_DEPOSIT` (`DepositReconciliation.status == "CONFIRMED"`, `amount_vnd > 0`)
  - `RECONCILED_COD_SHIPMENT` (`SalesShipment.status == "DELIVERED"` and `cod_status == "RECONCILED"`)
  NEVER from `SalesOrderDraft` or `Conversation.lead_outcome == "WON"`.
- Policy-approved data only (`policy_approved=True`), SHA-256 hashed phone (zero raw PII in payload),
  mandatory `test_event_code`, `sent_to_live_capi=False`, and deterministic `event_id` deduplication.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.autosale.sales_tools import (
    DepositReconciliation,
    SalesOrderDraft,
    SalesShipment,
    SalesToolError,
)
from app.core.desk_sync import DeskSyncBase, ensure_desk_sync_tables
from app.core.models import AuditLog, Conversation, ConversationContext, utcnow

VALID_REAL_REVENUE_SOURCES: frozenset[str] = frozenset(
    {"CONFIRMED_DEPOSIT", "RECONCILED_COD_SHIPMENT"}
)
CAPI_TEST_MODE = "TEST_DRY_RUN"
_SAFE_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")
_DIGITS_ONLY_RE = re.compile(r"\D+")


class CapiPurchaseEvent(DeskSyncBase):
    """Staged test-mode CAPI Purchase event backed strictly by a settled transaction."""

    __tablename__ = "desk_capi_purchase_events"
    __table_args__ = (
        Index("ix_desk_capi_conv_created", "conversation_id", "created_at"),
        Index("ix_desk_capi_acc_status", "account_id", "status"),
        Index("ix_desk_capi_source", "source_type", "source_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    ad_id: Mapped[str] = mapped_column(String(128), default="")
    campaign_id: Mapped[str] = mapped_column(String(128), default="")
    ctwa_clid: Mapped[str] = mapped_column(String(256), default="")
    source_type: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[str] = mapped_column(String(64))
    value_vnd: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(8), default="VND")
    mode: Mapped[str] = mapped_column(String(24), default=CAPI_TEST_MODE)
    test_event_code: Mapped[str] = mapped_column(String(64), default="")
    consent_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    hashed_phone_sha256: Mapped[str] = mapped_column(String(64), default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(24), default="STAGED_TEST")
    sent_to_live_capi: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(64), default="owner")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _hash_phone_sha256(raw_phone: str | None) -> str:
    digits = _DIGITS_ONLY_RE.sub("", str(raw_phone or ""))
    if not digits:
        return ""
    # Normalize VN local prefix 0... -> 84... before hashing per Meta CAPI guidance
    if digits.startswith("0") and len(digits) >= 9:
        digits = f"84{digits[1:]}"
    return hashlib.sha256(digits.encode("utf-8")).hexdigest()


def serialize_capi_event(row: CapiPurchaseEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "event_id": row.event_id,
        "conversation_id": row.conversation_id,
        "account_id": row.account_id,
        "ad_id": row.ad_id or "",
        "campaign_id": row.campaign_id or "",
        "ctwa_clid": row.ctwa_clid or "",
        "source_type": row.source_type,
        "source_id": row.source_id,
        "value_vnd": int(row.value_vnd or 0),
        "currency": row.currency or "VND",
        "mode": row.mode or CAPI_TEST_MODE,
        "test_event_code": row.test_event_code or "",
        "consent_approved": bool(row.consent_approved),
        "hashed_phone_sha256": row.hashed_phone_sha256 or "",
        "payload": _safe_json_dict(row.payload_json),
        "status": row.status,
        "sent_to_live_capi": bool(row.sent_to_live_capi),
        "created_by": row.created_by or "",
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
    }


def extract_verified_ad_context(db: Session, conv: Conversation) -> dict[str, Any] | None:
    """Extract verified ad identifiers only. Returns None when no verified ad metadata exists."""
    ensure_desk_sync_tables(db)
    ctx = db.get(ConversationContext, conv.id)
    evidence = _safe_json_dict(ctx.evidence_json if ctx is not None else None)
    ad_id = str(evidence.get("ad_id") or "").strip()
    campaign_id = str(evidence.get("campaign_id") or "").strip()
    ad_title = str(evidence.get("ad_title") or "").strip()
    ctwa_clid = str(evidence.get("ctwa_clid") or "").strip()
    referral_source = str(evidence.get("referral_source") or "").strip()

    src_tag = str(conv.source_tag or "").strip()
    if not ad_id and src_tag.startswith("src:ad:"):
        ad_id = src_tag[len("src:ad:") :].strip()
    if not ctwa_clid and src_tag.startswith("src:ctwa:"):
        ctwa_clid = src_tag[len("src:ctwa:") :].strip()

    if not any((ad_id, campaign_id, ctwa_clid)):
        return None

    events = (
        db.query(CapiPurchaseEvent)
        .filter(CapiPurchaseEvent.conversation_id == conv.id)
        .order_by(CapiPurchaseEvent.created_at.desc())
        .limit(10)
        .all()
    )
    return {
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "ad_id": ad_id,
        "campaign_id": campaign_id,
        "ad_title": ad_title,
        "ctwa_clid": ctwa_clid,
        "referral_source": referral_source,
        "verified": True,
        "staged_purchase_events": [serialize_capi_event(e) for e in events],
    }


def stage_capi_test_purchase_event(
    db: Session,
    *,
    conversation_id: str,
    source_type: str,
    source_id: str,
    policy_approved: bool,
    test_event_code: str,
    actor: str = "owner",
    event_id: str = "",
) -> tuple[dict[str, Any], bool]:
    """Stage a test-mode CAPI Purchase event backed strictly by a settled transaction.

    Never sends to live Meta CAPI (`sent_to_live_capi=False`).
    Never accepts `ORDER_DRAFT` or `CONVERSATION_WON` as revenue.
    """
    ensure_desk_sync_tables(db)
    clean_source_type = str(source_type or "").strip().upper()
    if clean_source_type not in VALID_REAL_REVENUE_SOURCES:
        raise SalesToolError(
            status_code=422,
            code="INVALID_REVENUE_SOURCE",
            detail=(
                "CAPI Purchase chỉ chấp nhận giao dịch thật đã tất toán "
                "(CONFIRMED_DEPOSIT hoặc RECONCILED_COD_SHIPMENT). Không dùng đơn nháp hay trạng thái WON."
            ),
        )
    if policy_approved is not True:
        raise SalesToolError(
            status_code=422,
            code="POLICY_CONSENT_REQUIRED",
            detail="Cần xác nhận policy_approved=true trước khi tạo sự kiện CAPI test.",
        )
    clean_test_code = str(test_event_code or "").strip()[:64]
    if not clean_test_code:
        raise SalesToolError(
            status_code=422,
            code="TEST_EVENT_CODE_REQUIRED",
            detail="Bắt buộc có test_event_code trong chế độ CAPI test.",
        )
    clean_conv_id = str(conversation_id or "").strip()
    clean_source_id = str(source_id or "").strip()
    if not clean_source_id:
        raise SalesToolError(
            status_code=422,
            code="MISSING_SOURCE_ID",
            detail="Thiếu mã giao dịch nguồn (source_id).",
        )

    conv = db.get(Conversation, clean_conv_id)
    if conv is None:
        raise SalesToolError(
            status_code=404,
            code="CONVERSATION_NOT_FOUND",
            detail="Không tìm thấy hội thoại.",
        )

    raw_phone: str | None = None
    value_vnd = 0
    if clean_source_type == "CONFIRMED_DEPOSIT":
        dep = db.get(DepositReconciliation, clean_source_id)
        if dep is None:
            raise SalesToolError(
                status_code=404,
                code="DEPOSIT_NOT_FOUND",
                detail="Không tìm thấy bản ghi đối soát cọc.",
            )
        if dep.conversation_id != conv.id:
            raise SalesToolError(
                status_code=409,
                code="WRONG_SOURCE_CONVERSATION",
                detail="Bản ghi cọc không thuộc hội thoại này.",
            )
        if dep.status != "CONFIRMED" or int(dep.amount_vnd or 0) <= 0:
            raise SalesToolError(
                status_code=409,
                code="DEPOSIT_NOT_CONFIRMED",
                detail=f"Giao dịch cọc chưa ở trạng thái CONFIRMED (hiện tại: {dep.status}).",
            )
        value_vnd = int(dep.amount_vnd)
        if dep.matched_order_draft_id:
            draft = db.get(SalesOrderDraft, dep.matched_order_draft_id)
            if draft is not None:
                raw_phone = draft.customer_phone
    else:
        shp = db.get(SalesShipment, clean_source_id)
        if shp is None:
            raise SalesToolError(
                status_code=404,
                code="SHIPMENT_NOT_FOUND",
                detail="Không tìm thấy vận đơn.",
            )
        if shp.conversation_id != conv.id:
            raise SalesToolError(
                status_code=409,
                code="WRONG_SOURCE_CONVERSATION",
                detail="Vận đơn không thuộc hội thoại này.",
            )
        if shp.status != "DELIVERED" or shp.cod_status != "RECONCILED":
            raise SalesToolError(
                status_code=409,
                code="SHIPMENT_NOT_RECONCILED",
                detail=(
                    f"Vận đơn chưa giao thành công & đối soát COD "
                    f"(status={shp.status}, cod_status={shp.cod_status})."
                ),
            )
        value_vnd = int(shp.confirmed_deposit_vnd or 0) + int(shp.cod_amount_vnd or 0)
        if value_vnd <= 0:
            raise SalesToolError(
                status_code=409,
                code="INVALID_REVENUE_VALUE",
                detail="Giá trị doanh thu thực của vận đơn phải > 0.",
            )
        raw_phone = shp.recipient_phone

    det_event_id = (event_id or "").strip() or f"capi_purchase:{clean_source_type}:{clean_source_id}"
    if not _SAFE_EVENT_ID_RE.fullmatch(det_event_id):
        raise SalesToolError(
            status_code=422,
            code="INVALID_EVENT_ID",
            detail="Mã chống trùng event_id không hợp lệ.",
        )

    existing = db.scalar(select(CapiPurchaseEvent).where(CapiPurchaseEvent.event_id == det_event_id))
    if existing is not None:
        return serialize_capi_event(existing), True

    ad_ctx = extract_verified_ad_context(db, conv) or {}
    hashed_phone = _hash_phone_sha256(raw_phone)
    now_utc = utcnow()
    user_data: dict[str, Any] = {}
    if hashed_phone:
        user_data["ph"] = [hashed_phone]
    if ad_ctx.get("ctwa_clid"):
        user_data["ctwa_clid"] = ad_ctx["ctwa_clid"]

    capi_payload: dict[str, Any] = {
        "event_name": "Purchase",
        "event_id": det_event_id,
        "event_time": int(now_utc.timestamp()),
        "action_source": "business_messaging",
        "test_event_code": clean_test_code,
        "user_data": user_data,
        "custom_data": {
            "currency": "VND",
            "value": value_vnd,
            "revenue_source_type": clean_source_type,
            "revenue_source_id": clean_source_id,
        },
    }

    row = CapiPurchaseEvent(
        id=f"capi_{uuid.uuid4().hex[:14]}",
        event_id=det_event_id,
        conversation_id=conv.id,
        account_id=conv.account_id,
        ad_id=str(ad_ctx.get("ad_id") or "")[:128],
        campaign_id=str(ad_ctx.get("campaign_id") or "")[:128],
        ctwa_clid=str(ad_ctx.get("ctwa_clid") or "")[:256],
        source_type=clean_source_type,
        source_id=clean_source_id,
        value_vnd=value_vnd,
        currency="VND",
        mode=CAPI_TEST_MODE,
        test_event_code=clean_test_code,
        consent_approved=True,
        hashed_phone_sha256=hashed_phone,
        payload_json=json.dumps(capi_payload, ensure_ascii=False),
        status="STAGED_TEST",
        sent_to_live_capi=False,
        created_by=(actor or "owner")[:64],
        created_at=now_utc,
    )
    db.add(row)
    try:
        db.flush()
        db.add(
            AuditLog(
                actor=(actor or "owner")[:64],
                action="CAPI_TEST_PURCHASE_STAGED",
                account_id=conv.account_id,
                result="OK",
                details_json=json.dumps(
                    {
                        "event_id": det_event_id,
                        "source_type": clean_source_type,
                        "source_id": clean_source_id,
                        "value_vnd": value_vnd,
                        "test_event_code": clean_test_code,
                        "sent_to_live_capi": False,
                    },
                    ensure_ascii=False,
                ),
                created_at=now_utc,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        reloaded = db.scalar(select(CapiPurchaseEvent).where(CapiPurchaseEvent.event_id == det_event_id))
        if reloaded is not None:
            return serialize_capi_event(reloaded), True
        raise

    return serialize_capi_event(row), False


def list_capi_purchase_events(
    db: Session,
    *,
    account_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    ensure_desk_sync_tables(db)
    q = db.query(CapiPurchaseEvent)
    clean_acc = (account_id or "").strip()
    if clean_acc:
        q = q.filter(CapiPurchaseEvent.account_id == clean_acc)
    rows = q.order_by(CapiPurchaseEvent.created_at.desc()).limit(max(1, min(int(limit), 500))).all()
    return [serialize_capi_event(r) for r in rows]
