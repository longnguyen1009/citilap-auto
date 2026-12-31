"""Phase 15: In-Context Sales Tools (Catalog revalidation, Order Drafts, Verified Warranty & Appointments).

All new tables inherit from `DeskSyncBase` so frozen Alembic baseline metadata
(`Base.metadata` / revisions `0001`, `0002`, `0020`) remains strictly untouched.

Hard invariants:
- Prices, stock (`CON_HANG`), specs, and media come strictly from `CatalogAdapter`.
- Installment arithmetic is 100% deterministic Python (`calculate_installment`), never LLM math.
- Media URLs are filtered through the SSRF-hardened HTTPS validator (`_parse_and_validate_https_url`).
- Before quote, Spec-Card, draft create/edit, or draft confirmation, exact SKU, `CON_HANG`,
  and current price/version are revalidated; any changed quote returns `409 QUOTE_CHANGED`
  requiring explicit reconfirmation.
- Order drafts are strictly local (`LOCAL_ONLY_NO_CONNECTOR`), editable only while `DRAFT`,
  explicitly confirmed with idempotency key + content digest + row lock (PG16-safe),
  and never auto-place, reserve, sell, post, or send outbound messages.
- Warranty records & appointments are scoped strictly to authorized `VERIFIED` linked
  conversations within the caller's allowed accounts, with phone masking when `view_phone=False`.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, case, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.autosale.brand_policy import CITILAP_BRAND
from app.autosale.copilot import calculate_installment, compare_skus
from app.autosale.identity_links import collect_verified_linked_conversations, is_group_conversation
from app.autosale.inbox_pro import format_utc_iso_timestamp
from app.catalog.adapter import CatalogAdapter, CatalogItem, CatalogSnapshot, CatalogStatus
from app.catalog.media import _parse_and_validate_https_url
from app.core.desk_collab import (
    ConversationAssignment,
    DeskPrincipal,
    mask_phone_numbers,
)
from app.core.desk_sync import DeskSyncBase, ensure_desk_sync_tables, record_desk_sync_event
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    AttributionWonOrder,
    AuditLog,
    Conversation,
    DealPipelineItem,
    Message,
    PostPurchaseCareSchedule,
    SenderOrigin,
    Task,
    TaskStatus,
    utcnow,
)

VALID_ORDER_DRAFT_STATUSES: frozenset[str] = frozenset({"DRAFT", "CONFIRMED_LOCAL", "CANCELLED"})
VALID_PAYMENT_METHODS: frozenset[str] = frozenset({"CASH", "TRANSFER", "COD", "INSTALLMENT"})
VALID_DELIVERY_MODES: frozenset[str] = frozenset({"SHOWROOM", "COD", "INNER_CITY"})
VALID_INSTALLMENT_TERMS: tuple[int, ...] = (3, 6, 9, 12)
VALID_APPOINTMENT_PURPOSES: frozenset[str] = frozenset(
    {"TEST_MACHINE", "PICKUP", "WARRANTY_CHECK", "TRADE_IN", "CONSULT"}
)
VALID_APPOINTMENT_STATUSES: frozenset[str] = frozenset({"SCHEDULED", "COMPLETED", "CANCELLED"})
VALID_RESERVATION_STATUSES: frozenset[str] = frozenset({"ACTIVE", "EXPIRED", "RELEASED", "CONVERTED_WON"})
VALID_DEPOSIT_STATUSES: frozenset[str] = frozenset(
    {"MATCHED_PENDING_REVIEW", "ACCOUNTING_QUEUE", "CONFIRMED", "REJECTED"}
)
VALID_SHIPMENT_CARRIERS: frozenset[str] = frozenset(
    {"GHTK", "GHN", "VIETTEL_POST", "INNER_CITY", "SHOWROOM_PICKUP"}
)
VALID_SHIPMENT_STATUSES: frozenset[str] = frozenset(
    {"CREATED_LOCAL", "HANDED_OVER", "IN_TRANSIT", "DELIVERED", "FAILED_DELIVERY", "RETURNED", "CANCELLED"}
)
VALID_COD_STATUSES: frozenset[str] = frozenset(
    {"UNCOLLECTED", "COLLECTED_PENDING_RECONCILE", "RECONCILED", "WAIVED"}
)
LOCAL_ONLY_REMOTE_STATUS = "LOCAL_ONLY_NO_CONNECTOR"

_SAFE_IDEM_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")
_SAFE_SERIAL_NO_RE = re.compile(r"^[A-Z0-9][A-Z0-9._/-]{2,63}$")
_DEPOSIT_MEMO_SKU_RE = re.compile(r"\bCOC\s+([A-Z0-9][A-Z0-9._-]{1,63})\b", re.IGNORECASE)
_VN_PHONE_CLEAN_RE = re.compile(r"[^\d+]")


class SalesToolError(ValueError):
    """Structured domain error mapped cleanly to HTTP status codes in Desk & Web routes."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        detail: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})

    def to_http_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.detail}
        if self.extra:
            payload.update(self.extra)
        return payload


class SalesOrderDraft(DeskSyncBase):
    """Editable, explicitly confirmed, idempotent local order draft tied to a source thread."""

    __tablename__ = "desk_sales_order_drafts"
    __table_args__ = (
        Index("ix_desk_sales_order_drafts_conv_created", "conversation_id", "created_at"),
        Index("ix_desk_sales_order_drafts_account_status", "account_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_name: Mapped[str] = mapped_column(String(200), default="")
    customer_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)

    sku: Mapped[str] = mapped_column(String(64), index=True)
    model_name: Mapped[str] = mapped_column(String(200), default="")
    specs_summary: Mapped[str] = mapped_column(Text, default="")
    quoted_price_vnd: Mapped[int] = mapped_column(Integer)
    catalog_snapshot_version: Mapped[str] = mapped_column(String(32), default="")
    catalog_item_version: Mapped[str] = mapped_column(String(32), default="")

    quantity: Mapped[int] = mapped_column(Integer, default=1)
    deposit_vnd: Mapped[int] = mapped_column(Integer, default=0)
    payment_method: Mapped[str] = mapped_column(String(32), default="COD")
    installment_down_payment_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    installment_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_mode: Mapped[str] = mapped_column(String(32), default="SHOWROOM")
    delivery_address: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")

    status: Mapped[str] = mapped_column(String(32), default="DRAFT", index=True)
    remote_sync_status: Mapped[str] = mapped_column(String(48), default=LOCAL_ONLY_REMOTE_STATUS)
    version: Mapped[int] = mapped_column(Integer, default=1)

    confirm_idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    confirm_request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_by_display_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    created_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    updated_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    updated_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SalesAppointment(DeskSyncBase):
    """Internal showroom / warranty / trade-in appointment tied to an authorized conversation."""

    __tablename__ = "desk_sales_appointments"
    __table_args__ = (
        Index("ix_desk_sales_appointments_conv_sched", "conversation_id", "scheduled_at"),
        Index("ix_desk_sales_appointments_account_status", "account_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    customer_name: Mapped[str] = mapped_column(String(200), default="")
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    location: Mapped[str] = mapped_column(String(160), default="")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    purpose: Mapped[str] = mapped_column(String(32), default="TEST_MACHINE")
    note: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="SCHEDULED", index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)

    created_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    created_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    updated_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    updated_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SalesSerialReservation(DeskSyncBase):
    """P1.1: Serial-level soft reservation (`GIU_MAY`) with TTL and atomic release.

    Invariant: At most ONE active non-expired reservation per normalized `serial_no`.
    """

    __tablename__ = "desk_serial_reservations"
    __table_args__ = (
        Index("ix_desk_serial_res_serial_status", "serial_no", "status"),
        Index("ix_desk_serial_res_conv_status", "conversation_id", "status"),
        Index("ix_desk_serial_res_draft_status", "order_draft_id", "status"),
        Index("ix_desk_serial_res_expires_status", "expires_at", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    serial_no: Mapped[str] = mapped_column(String(64), index=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    order_draft_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE", index=True)
    ttl_minutes: Mapped[int] = mapped_column(Integer, default=30)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str] = mapped_column(String(240), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    reserved_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    reserved_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    released_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    released_by_display_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DepositReconciliation(DeskSyncBase):
    """P1.2: VietQR / bank deposit webhook reconciliation & accounting review queue.

    Invariant: NEVER auto-notifies or auto-confirms deposit to customers.
    Ambiguous, duplicate, missing-memo, or wrong-amount transfers always go to `ACCOUNTING_QUEUE`.
    """

    __tablename__ = "desk_deposit_reconciliations"
    __table_args__ = (
        Index("ix_desk_deposit_rec_tx", "external_tx_id"),
        Index("ix_desk_deposit_rec_status_created", "status", "created_at"),
        Index("ix_desk_deposit_rec_conv_created", "conversation_id", "created_at"),
        Index("ix_desk_deposit_rec_account_status", "account_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_tx_id: Mapped[str] = mapped_column(String(128), index=True)
    bank_code: Mapped[str] = mapped_column(String(32), default="")
    bank_account_no: Mapped[str] = mapped_column(String(64), default="")
    amount_vnd: Mapped[int] = mapped_column(Integer)
    memo_raw: Mapped[str] = mapped_column(Text, default="")
    parsed_sku: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    matched_order_draft_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    matched_reservation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), default="ACCOUNTING_QUEUE", index=True)
    queue_reason: Mapped[str] = mapped_column(String(64), default="")
    expected_amount_vnd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    candidate_draft_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    auto_notified_customer: Mapped[bool] = mapped_column(Boolean, default=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str] = mapped_column(Text, default="")
    raw_payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SalesShipment(DeskSyncBase):
    """P1.3: Local shipment & COD reconciliation tied to an order draft & confirmed deposit.

    Invariants:
    - COD = max(0, declared_value_vnd - confirmed_deposit_vnd) (only CONFIRMED deposits count).
    - NEVER labels/tags/blacklists customers on FAILED_DELIVERY or RETURNED.
    - NEVER auto-messages customers (`auto_notified_customer` is always False).
    """

    __tablename__ = "desk_sales_shipments"
    __table_args__ = (
        Index("ix_desk_sales_ship_conv_created", "conversation_id", "created_at"),
        Index("ix_desk_sales_ship_draft_status", "order_draft_id", "status"),
        Index("ix_desk_sales_ship_tracking", "tracking_code"),
        Index("ix_desk_sales_ship_account_status", "account_id", "status"),
        Index("ix_desk_sales_ship_cod_updated", "cod_status", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    order_draft_id: Mapped[str] = mapped_column(String(64), index=True)
    serial_reservation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    carrier: Mapped[str] = mapped_column(String(32), default="GHTK")
    tracking_code: Mapped[str] = mapped_column(String(96), default="", index=True)
    recipient_name: Mapped[str] = mapped_column(String(200), default="")
    recipient_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    delivery_address: Mapped[str] = mapped_column(Text, default="")
    declared_value_vnd: Mapped[int] = mapped_column(Integer, default=0)
    confirmed_deposit_vnd: Mapped[int] = mapped_column(Integer, default=0)
    cod_amount_vnd: Mapped[int] = mapped_column(Integer, default=0)
    shipping_fee_vnd: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="CREATED_LOCAL", index=True)
    cod_status: Mapped[str] = mapped_column(String(32), default="UNCOLLECTED", index=True)
    remote_sync_status: Mapped[str] = mapped_column(String(48), default=LOCAL_ONLY_REMOTE_STATUS)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True, index=True)
    auto_notified_customer: Mapped[bool] = mapped_column(Boolean, default=False)
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_carrier_event: Mapped[str] = mapped_column(String(240), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by_user_id: Mapped[str] = mapped_column(String(64), default="")
    created_by_display_name: Mapped[str] = mapped_column(String(80), default="")
    cod_reconciled_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cod_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _fmt_vnd(amount: int) -> str:
    return f"{int(amount):,}đ".replace(",", ".")


def sanitize_catalog_image_urls(urls: list[str] | tuple[str, ...] | None) -> list[str]:
    """Filter catalog image URLs through the SSRF-hardened HTTPS validator."""
    safe: list[str] = []
    for raw in urls or []:
        ok, norm_or_reason, _host = _parse_and_validate_https_url(str(raw or ""))
        if ok and norm_or_reason not in safe:
            safe.append(norm_or_reason)
    return safe


def _allowed_accounts_for_principal(principal: DeskPrincipal) -> set[str] | None:
    if principal.is_master_token or not principal.account_scope_restricted:
        return None
    return set(principal.allowed_account_ids)


def _audit_sales_action(
    db: Session,
    *,
    actor: str,
    action: str,
    account_id: str,
    entity_type: str,
    entity_id: str,
    detail: dict[str, Any],
) -> None:
    payload = {"entity_type": entity_type, "entity_id": entity_id, **detail}
    db.add(
        AuditLog(
            actor=(actor or "sale")[:64],
            action=action[:128],
            account_id=account_id[:64],
            result="OK",
            details_json=json.dumps(payload, ensure_ascii=False),
            created_at=utcnow(),
        )
    )


def revalidate_catalog_item(
    catalog_adapter: CatalogAdapter,
    sku: str,
    *,
    expected_price_vnd: int | None = None,
    expected_item_version: str | None = None,
) -> tuple[CatalogItem, CatalogSnapshot]:
    """
    Prepare and strictly revalidate a live `CatalogAdapter` SKU before quote, Spec-Card,
    draft creation/edit, or draft confirmation.
    """
    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        err = catalog_adapter.last_refresh_error or "CATALOG_STALE"
        raise SalesToolError(
            status_code=503,
            code="CATALOG_STALE",
            detail=f"Kho máy đang cũ hoặc chưa đồng bộ được ({err}). Tạm khóa báo giá & xác nhận đơn.",
            extra={"requires_reconfirmation": True, "catalog_error": err},
        )
    clean_sku = (sku or "").strip()
    if not clean_sku:
        raise SalesToolError(
            status_code=422,
            code="MISSING_SKU",
            detail="Thiếu mã máy (SKU).",
        )
    item = snap.items_by_sku.get(clean_sku)
    if item is None:
        raise SalesToolError(
            status_code=404,
            code="SKU_NOT_FOUND",
            detail=f"Không tìm thấy mã máy {clean_sku} trong kho hiện tại.",
            extra={"sku": clean_sku, "requires_reconfirmation": True},
        )
    if item.status != CatalogStatus.CON_HANG.value:
        raise SalesToolError(
            status_code=409,
            code="SKU_NOT_SELLABLE",
            detail=f"Mã máy {item.sku} không còn ở trạng thái CON_HANG (hiện tại: {item.status}). Cần kiểm tra lại trước khi báo giá/xác nhận.",
            extra={
                "sku": item.sku,
                "current_status": item.status,
                "current_price_vnd": int(item.price_vnd),
                "current_item_version": item.version,
                "requires_reconfirmation": True,
            },
        )
    if int(item.price_vnd or 0) <= 0 or not (item.model_name or "").strip() or not (item.specs_summary or "").strip():
        raise SalesToolError(
            status_code=422,
            code="INVALID_CATALOG_ITEM",
            detail=f"Dữ liệu kho của mã {item.sku} thiếu thông tin giá/tên máy/cấu hình hợp lệ.",
        )

    if expected_price_vnd is not None and int(expected_price_vnd) != int(item.price_vnd):
        raise SalesToolError(
            status_code=409,
            code="QUOTE_CHANGED",
            detail=(
                f"Giá kho của {item.sku} đã thay đổi từ {_fmt_vnd(int(expected_price_vnd))} "
                f"sang {_fmt_vnd(int(item.price_vnd))}. Vui lòng kiểm tra và xác nhận lại báo giá mới."
            ),
            extra={
                "sku": item.sku,
                "old_price_vnd": int(expected_price_vnd),
                "current_price_vnd": int(item.price_vnd),
                "current_item_version": item.version,
                "current_snapshot_version": snap.snapshot_version,
                "current_status": item.status,
                "requires_reconfirmation": True,
            },
        )
    if expected_item_version is not None and expected_item_version.strip():
        if expected_item_version.strip() != item.version:
            raise SalesToolError(
                status_code=409,
                code="QUOTE_CHANGED",
                detail=(
                    f"Thông tin thương mại của {item.sku} đã cập nhật trong kho "
                    f"(phiên bản mới: {item.version}). Vui lòng xác nhận lại trước khi tiếp tục."
                ),
                extra={
                    "sku": item.sku,
                    "old_item_version": expected_item_version.strip(),
                    "current_item_version": item.version,
                    "current_price_vnd": int(item.price_vnd),
                    "current_snapshot_version": snap.snapshot_version,
                    "current_status": item.status,
                    "requires_reconfirmation": True,
                },
            )
    return item, snap


def search_verified_catalog(
    catalog_adapter: CatalogAdapter,
    *,
    q: str = "",
    only_in_stock: bool = True,
    limit: int = 12,
) -> dict[str, Any]:
    """Search CatalogAdapter with live staleness check and SSRF-safe media URLs."""
    snap = catalog_adapter.prepare_snapshot()
    is_stale = snap is None or catalog_adapter.is_stale()
    if snap is None:
        return {
            "ok": False,
            "catalog_stale": True,
            "catalog_error": catalog_adapter.last_refresh_error or "CATALOG_STALE",
            "snapshot_version": "",
            "count": 0,
            "items": [],
        }

    needle = (q or "").strip().lower()
    capped = max(1, min(50, int(limit or 12)))
    matched: list[dict[str, Any]] = []
    for item in snap.items_by_sku.values():
        if only_in_stock and item.status != CatalogStatus.CON_HANG.value:
            continue
        haystack = " ".join(
            [
                item.sku or "",
                item.model_name or "",
                item.specs_summary or "",
                item.warranty_note or "",
            ]
        ).lower()
        if needle and not all(tok in haystack for tok in needle.split()):
            continue
        safe_images = sanitize_catalog_image_urls(item.image_urls)
        matched.append(
            {
                "sku": item.sku,
                "model_name": item.model_name,
                "status": item.status,
                "price_vnd": int(item.price_vnd),
                "price_display": _fmt_vnd(item.price_vnd),
                "specs_summary": item.specs_summary,
                "warranty_note": item.warranty_note,
                "battery_test": item.battery_test or "",
                "image_urls": safe_images,
                "item_version": item.version,
                "snapshot_version": snap.snapshot_version,
                "spec_card_url": f"/api/autosale/spec-card/{item.sku}?persona_id=sale_1",
            }
        )
        if len(matched) >= capped:
            break
    return {
        "ok": not is_stale,
        "catalog_stale": is_stale,
        "catalog_error": catalog_adapter.last_refresh_error if is_stale else "",
        "snapshot_version": snap.snapshot_version,
        "count": len(matched),
        "items": matched,
    }


def compute_verified_comparison(
    catalog_adapter: CatalogAdapter,
    *,
    sku_a: str,
    sku_b: str,
    expected_price_a_vnd: int | None = None,
    expected_price_b_vnd: int | None = None,
) -> dict[str, Any]:
    """Revalidate both SKUs and return deterministic comparison from CatalogAdapter."""
    item_a, snap = revalidate_catalog_item(
        catalog_adapter, sku_a, expected_price_vnd=expected_price_a_vnd
    )
    item_b, _ = revalidate_catalog_item(
        catalog_adapter, sku_b, expected_price_vnd=expected_price_b_vnd
    )
    res = compare_skus(catalog_adapter, sku_a=item_a.sku, sku_b=item_b.sku)
    if not res.get("ok"):
        raise SalesToolError(
            status_code=409,
            code=str(res.get("error") or "COMPARE_FAILED"),
            detail=f"Không thể so sánh máy: {res.get('error')}",
        )
    res["item_a"]["item_version"] = item_a.version
    res["item_a"]["image_urls"] = sanitize_catalog_image_urls(item_a.image_urls)
    res["item_b"]["item_version"] = item_b.version
    res["item_b"]["image_urls"] = sanitize_catalog_image_urls(item_b.image_urls)
    res["snapshot_version"] = snap.snapshot_version
    return res


def compute_verified_installment(
    catalog_adapter: CatalogAdapter,
    *,
    sku: str,
    down_payment_pct: int = 20,
    terms: tuple[int, ...] = VALID_INSTALLMENT_TERMS,
    expected_price_vnd: int | None = None,
    expected_item_version: str | None = None,
) -> dict[str, Any]:
    """Strict deterministic installment calculation rejecting bad offers/out-of-range inputs."""
    if isinstance(down_payment_pct, bool) or not isinstance(down_payment_pct, int):
        raise SalesToolError(
            status_code=422,
            code="INVALID_DOWN_PAYMENT_PCT",
            detail="Tỷ lệ trả trước phải là số nguyên từ 0% đến 80%.",
        )
    if down_payment_pct < 0 or down_payment_pct > 80:
        raise SalesToolError(
            status_code=422,
            code="INVALID_DOWN_PAYMENT_PCT",
            detail="Tỷ lệ trả trước hợp lệ nằm trong khoảng 0% đến 80%.",
        )
    clean_terms = tuple(int(t) for t in terms if isinstance(t, int) and not isinstance(t, bool))
    if not clean_terms or any(t not in VALID_INSTALLMENT_TERMS for t in clean_terms):
        raise SalesToolError(
            status_code=422,
            code="INVALID_INSTALLMENT_TERMS",
            detail="Kỳ hạn trả góp chỉ hỗ trợ 3, 6, 9 hoặc 12 tháng.",
        )
    item, snap = revalidate_catalog_item(
        catalog_adapter,
        sku,
        expected_price_vnd=expected_price_vnd,
        expected_item_version=expected_item_version,
    )
    res = calculate_installment(
        catalog_adapter,
        sku=item.sku,
        down_payment_pct=down_payment_pct,
        terms=clean_terms,
    )
    if not res.get("ok"):
        raise SalesToolError(
            status_code=409,
            code=str(res.get("error") or "INSTALLMENT_FAILED"),
            detail=f"Không thể tính trả góp: {res.get('error')}",
        )
    res["item_version"] = item.version
    res["snapshot_version"] = snap.snapshot_version
    return res


def _require_customer_thread(db: Session, conv: Conversation) -> None:
    if is_group_conversation(db, conv.id):
        raise SalesToolError(
            status_code=409, code="GROUP_NOT_CUSTOMER",
            detail="Hội thoại nhóm không xác định một khách hàng. Hãy mở chat riêng đã xác minh.",
        )


def _ensure_source_and_lock(
    db: Session,
    conv: Conversation,
    principal: DeskPrincipal,
    *,
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
    require_stop_all_clear: bool = False,
) -> None:
    """Enforce exact source account, account active status, locked-customer ownership, and STOP_ALL/quarantine."""
    if expected_account_id is not None and expected_account_id.strip():
        if expected_account_id.strip() != conv.account_id:
            raise SalesToolError(
                status_code=409,
                code="WRONG_SOURCE_ACCOUNT",
                detail=(
                    f"Sai nguồn tài khoản hội thoại (kỳ vọng {expected_account_id.strip()}, "
                    f"thực tế {conv.account_id}). Không cho phép ghi đè nguồn."
                ),
                extra={"expected_account_id": expected_account_id.strip(), "actual_account_id": conv.account_id},
            )

    acc = db.get(Account, conv.account_id)
    if acc is None or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        raise SalesToolError(
            status_code=403,
            code="ACCOUNT_NOT_ACTIVE",
            detail="Tài khoản nguồn đang tạm dừng hoặc không hoạt động.",
        )

    if expected_assignment_version is not None:
        if int(conv.handoff_version or 0) != int(expected_assignment_version):
            raise SalesToolError(
                status_code=409,
                code="ASSIGNMENT_VERSION_CONFLICT",
                detail="Phiên bản phân công hội thoại đã thay đổi. Vui lòng tải lại trước khi thao tác.",
                extra={"current_assignment_version": int(conv.handoff_version or 0)},
            )

    assign = db.get(ConversationAssignment, conv.id)
    if (
        assign is not None
        and assign.assigned_user_id
        and assign.assigned_user_id != principal.user_id
        and not (principal.is_master_token or principal.role in ("OWNER", "ADMIN"))
    ):
        owner_label = assign.assigned_display_name or assign.assigned_user_id
        raise SalesToolError(
            status_code=409,
            code="CONVERSATION_LOCKED_BY_OTHER_SALE",
            detail=f"Khách hàng này đang được phụ trách bởi {owner_label}. Cần tiếp quản trước khi tạo/xác nhận đơn hoặc đặt lịch.",
            extra={"assigned_user_id": assign.assigned_user_id, "assigned_display_name": owner_label},
        )

    if require_stop_all_clear:
        if is_stop_all_enabled(db):
            raise SalesToolError(
                status_code=423,
                code="STOP_ALL_ENABLED",
                detail="STOP_ALL đang bật — tạm khóa xác nhận đơn nháp.",
            )
        quarantined = (
            db.query(Task.id)
            .filter(
                Task.conversation_id == conv.id,
                Task.status == TaskStatus.QUARANTINED_RESTORE.value,
            )
            .first()
        )
        if quarantined is not None:
            raise SalesToolError(
                status_code=423,
                code="QUARANTINED_RESTORE",
                detail="Hội thoại đang có tác vụ cách ly sau khôi phục (QUARANTINED_RESTORE). Cần đối soát trước.",
            )


def _validate_draft_commercial_fields(
    *,
    quoted_price_vnd: int,
    quantity: int,
    deposit_vnd: int,
    payment_method: str,
    installment_down_payment_pct: int | None,
    installment_months: int | None,
    delivery_mode: str,
    delivery_address: str,
) -> tuple[int, int, str, int | None, int | None, str, str]:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1 or quantity > 20:
        raise SalesToolError(
            status_code=422,
            code="INVALID_QUANTITY",
            detail="Số lượng máy phải từ 1 đến 20.",
        )
    total_vnd = int(quoted_price_vnd) * int(quantity)
    if isinstance(deposit_vnd, bool) or not isinstance(deposit_vnd, int) or deposit_vnd < 0 or deposit_vnd > total_vnd:
        raise SalesToolError(
            status_code=422,
            code="INVALID_DEPOSIT",
            detail=f"Tiền cọc phải từ 0đ đến tối đa tổng giá trị đơn ({_fmt_vnd(total_vnd)}).",
        )
    clean_pm = (payment_method or "COD").strip().upper()
    if clean_pm not in VALID_PAYMENT_METHODS:
        raise SalesToolError(
            status_code=422,
            code="INVALID_PAYMENT_METHOD",
            detail="Phương thức thanh toán không hợp lệ (CASH | TRANSFER | COD | INSTALLMENT).",
        )
    clean_down_pct: int | None = None
    clean_months: int | None = None
    if clean_pm == "INSTALLMENT":
        if (
            installment_down_payment_pct is None
            or isinstance(installment_down_payment_pct, bool)
            or not (0 <= int(installment_down_payment_pct) <= 80)
        ):
            raise SalesToolError(
                status_code=422,
                code="INVALID_DOWN_PAYMENT_PCT",
                detail="Đơn trả góp yêu cầu tỷ lệ trả trước từ 0% đến 80%.",
            )
        if (
            installment_months is None
            or isinstance(installment_months, bool)
            or int(installment_months) not in VALID_INSTALLMENT_TERMS
        ):
            raise SalesToolError(
                status_code=422,
                code="INVALID_INSTALLMENT_TERMS",
                detail="Kỳ hạn trả góp phải là 3, 6, 9 hoặc 12 tháng.",
            )
        clean_down_pct = int(installment_down_payment_pct)
        clean_months = int(installment_months)

    clean_dm = (delivery_mode or "SHOWROOM").strip().upper()
    if clean_dm not in VALID_DELIVERY_MODES:
        raise SalesToolError(
            status_code=422,
            code="INVALID_DELIVERY_MODE",
            detail="Hình thức nhận hàng không hợp lệ (SHOWROOM | COD | INNER_CITY).",
        )
    clean_addr = (delivery_address or "").strip()[:400]
    if clean_dm in ("COD", "INNER_CITY") and not clean_addr:
        raise SalesToolError(
            status_code=422,
            code="MISSING_DELIVERY_ADDRESS",
            detail="Đơn giao tận nơi / COD cần có địa chỉ nhận hàng.",
        )
    return (
        int(quantity),
        int(deposit_vnd),
        clean_pm,
        clean_down_pct,
        clean_months,
        clean_dm,
        clean_addr,
    )


def compute_draft_confirm_digest(draft: SalesOrderDraft) -> str:
    """Canonical SHA-256 digest of a draft's commercial contents for idempotency conflict detection."""
    payload = {
        "draft_id": draft.id,
        "conversation_id": draft.conversation_id,
        "account_id": draft.account_id,
        "sku": draft.sku,
        "quoted_price_vnd": int(draft.quoted_price_vnd),
        "quantity": int(draft.quantity),
        "deposit_vnd": int(draft.deposit_vnd),
        "payment_method": draft.payment_method,
        "installment_down_payment_pct": draft.installment_down_payment_pct,
        "installment_months": draft.installment_months,
        "delivery_mode": draft.delivery_mode,
        "delivery_address": draft.delivery_address or "",
        "note": draft.note or "",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def serialize_order_draft(
    draft: SalesOrderDraft,
    *,
    can_view_phone: bool = True,
    catalog_adapter: CatalogAdapter | None = None,
) -> dict[str, Any]:
    total_vnd = int(draft.quoted_price_vnd) * int(draft.quantity)
    remaining_vnd = max(0, total_vnd - int(draft.deposit_vnd or 0))
    raw_phone = (draft.customer_phone or "").strip()
    display_phone = raw_phone if can_view_phone else (mask_phone_numbers(raw_phone) if raw_phone else "")
    raw_name = (draft.customer_name or "").strip()
    display_name = raw_name if can_view_phone else mask_phone_numbers(raw_name)
    raw_note = (draft.note or "").strip()
    display_note = raw_note if can_view_phone else mask_phone_numbers(raw_note)
    raw_addr = (draft.delivery_address or "").strip()
    display_addr = raw_addr if can_view_phone else mask_phone_numbers(raw_addr)

    installment_plan: dict[str, Any] | None = None
    if (
        draft.payment_method == "INSTALLMENT"
        and draft.installment_down_payment_pct is not None
        and draft.installment_months is not None
    ):
        pct = int(draft.installment_down_payment_pct)
        months = int(draft.installment_months)
        # Deterministic Python calculation matching copilot.calculate_installment
        from app.config import settings

        rate = float(settings.installment_monthly_fee_rate)
        down_vnd = int(round(total_vnd * pct / 100.0))
        principal = max(0, total_vnd - down_vnd)
        total_payable = int(round(principal * (1.0 + rate * months)))
        per_month = int(round(total_payable / months)) if months > 0 else 0
        installment_plan = {
            "down_payment_pct": pct,
            "down_payment_vnd": down_vnd,
            "principal_vnd": principal,
            "months": months,
            "monthly_fee_rate": rate,
            "monthly_vnd": per_month,
            "total_payable_vnd": total_payable,
        }

    live_quote_status = "UNCHECKED"
    live_price_vnd: int | None = None
    requires_reconfirmation = False
    if catalog_adapter is not None and draft.status == "DRAFT":
        snap = catalog_adapter.get_snapshot()
        if snap is None or catalog_adapter.is_stale():
            live_quote_status = "CATALOG_STALE"
            requires_reconfirmation = True
        else:
            live_item = snap.items_by_sku.get(draft.sku)
            if live_item is None:
                live_quote_status = "SKU_MISSING"
                requires_reconfirmation = True
            elif live_item.status != CatalogStatus.CON_HANG.value:
                live_quote_status = f"NOT_SELLABLE:{live_item.status}"
                live_price_vnd = int(live_item.price_vnd)
                requires_reconfirmation = True
            elif int(live_item.price_vnd) != int(draft.quoted_price_vnd) or (
                draft.catalog_item_version and live_item.version != draft.catalog_item_version
            ):
                live_quote_status = "QUOTE_CHANGED"
                live_price_vnd = int(live_item.price_vnd)
                requires_reconfirmation = True
            else:
                live_quote_status = "MATCHED"
                live_price_vnd = int(live_item.price_vnd)

    return {
        "id": draft.id,
        "conversation_id": draft.conversation_id,
        "account_id": draft.account_id,
        "customer_name": display_name,
        "customer_phone": display_phone,
        "sku": draft.sku,
        "model_name": draft.model_name,
        "specs_summary": draft.specs_summary,
        "quoted_price_vnd": int(draft.quoted_price_vnd),
        "quoted_price_display": _fmt_vnd(draft.quoted_price_vnd),
        "catalog_snapshot_version": draft.catalog_snapshot_version,
        "catalog_item_version": draft.catalog_item_version,
        "quantity": int(draft.quantity),
        "total_vnd": total_vnd,
        "total_display": _fmt_vnd(total_vnd),
        "deposit_vnd": int(draft.deposit_vnd or 0),
        "remaining_vnd": remaining_vnd,
        "payment_method": draft.payment_method,
        "installment_down_payment_pct": draft.installment_down_payment_pct,
        "installment_months": draft.installment_months,
        "installment_plan": installment_plan,
        "delivery_mode": draft.delivery_mode,
        "delivery_address": display_addr,
        "note": display_note,
        "status": draft.status,
        "status_label": {
            "DRAFT": "Đơn nháp cục bộ (chưa xác nhận)",
            "CONFIRMED_LOCAL": "Đã xác nhận cục bộ (chưa đồng bộ ngoài)",
            "CANCELLED": "Đã hủy nháp",
        }.get(draft.status, draft.status),
        "remote_sync_status": draft.remote_sync_status or LOCAL_ONLY_REMOTE_STATUS,
        "remote_confirmed": False,
        "version": int(draft.version or 1),
        "live_quote_status": live_quote_status,
        "live_price_vnd": live_price_vnd,
        "requires_reconfirmation": requires_reconfirmation,
        "confirmed_by_user_id": draft.confirmed_by_user_id,
        "confirmed_by_display_name": draft.confirmed_by_display_name,
        "confirmed_at": format_utc_iso_timestamp(draft.confirmed_at),
        "created_by_user_id": draft.created_by_user_id,
        "created_by_display_name": draft.created_by_display_name,
        "updated_by_user_id": draft.updated_by_user_id,
        "updated_by_display_name": draft.updated_by_display_name,
        "created_at": format_utc_iso_timestamp(draft.created_at),
        "updated_at": format_utc_iso_timestamp(draft.updated_at),
    }


def serialize_appointment(
    appt: SalesAppointment,
    *,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    raw_name = (appt.customer_name or "").strip()
    raw_note = (appt.note or "").strip()
    return {
        "id": appt.id,
        "conversation_id": appt.conversation_id,
        "account_id": appt.account_id,
        "customer_name": raw_name if can_view_phone else mask_phone_numbers(raw_name),
        "sku": appt.sku or "",
        "location": appt.location if can_view_phone else mask_phone_numbers(appt.location or ""),
        "scheduled_at": format_utc_iso_timestamp(appt.scheduled_at),
        "purpose": appt.purpose,
        "purpose_label": {
            "TEST_MACHINE": "Hẹn xem & test máy",
            "PICKUP": "Hẹn nhận máy",
            "WARRANTY_CHECK": "Hẹn kiểm tra bảo hành",
            "TRADE_IN": "Hẹn định giá thu cũ",
            "CONSULT": "Hẹn tư vấn",
        }.get(appt.purpose, appt.purpose),
        "note": raw_note if can_view_phone else mask_phone_numbers(raw_note),
        "status": appt.status,
        "status_label": {
            "SCHEDULED": "Đã lên lịch nội bộ",
            "COMPLETED": "Đã hoàn tất",
            "CANCELLED": "Đã hủy lịch",
        }.get(appt.status, appt.status),
        "internal_only": True,
        "version": int(appt.version or 1),
        "created_by_user_id": appt.created_by_user_id,
        "created_by_display_name": appt.created_by_display_name if can_view_phone else mask_phone_numbers(appt.created_by_display_name or ""),
        "updated_by_user_id": appt.updated_by_user_id,
        "updated_by_display_name": appt.updated_by_display_name if can_view_phone else mask_phone_numbers(appt.updated_by_display_name or ""),
        "created_at": format_utc_iso_timestamp(appt.created_at),
        "updated_at": format_utc_iso_timestamp(appt.updated_at),
    }


def create_sales_order_draft(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    catalog_adapter: CatalogAdapter,
    sku: str,
    idempotency_key: str | None = None,
    quantity: int = 1,
    deposit_vnd: int = 0,
    payment_method: str = "COD",
    installment_down_payment_pct: int | None = None,
    installment_months: int | None = None,
    delivery_mode: str = "SHOWROOM",
    delivery_address: str = "",
    customer_name: str = "",
    customer_phone: str = "",
    note: str = "",
    expected_price_vnd: int | None = None,
    expected_item_version: str | None = None,
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> dict[str, Any]:
    """Create a local editable order draft strictly revalidated against CatalogAdapter."""
    ensure_desk_sync_tables(db)
    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=False,
    )
    item, snap = revalidate_catalog_item(
        catalog_adapter,
        sku,
        expected_price_vnd=expected_price_vnd,
        expected_item_version=expected_item_version,
    )
    (
        clean_qty,
        clean_deposit,
        clean_pm,
        clean_down_pct,
        clean_months,
        clean_dm,
        clean_addr,
    ) = _validate_draft_commercial_fields(
        quoted_price_vnd=item.price_vnd,
        quantity=quantity,
        deposit_vnd=deposit_vnd,
        payment_method=payment_method,
        installment_down_payment_pct=installment_down_payment_pct,
        installment_months=installment_months,
        delivery_mode=delivery_mode,
        delivery_address=delivery_address,
    )
    clean_customer = (customer_name or conv.customer_name or "").strip()[:200]
    if not clean_customer:
        raise SalesToolError(
            status_code=422,
            code="MISSING_CUSTOMER_NAME",
            detail="Thiếu tên khách hàng cho đơn nháp.",
        )
    clean_phone = _VN_PHONE_CLEAN_RE.sub("", (customer_phone or "").strip())[:32] or None
    now = utcnow()
    draft_id = f"orddraft_{uuid.uuid4().hex[:12]}"
    if idempotency_key:
        scope = json.dumps([principal.user_id, conv.account_id, conv.id, idempotency_key])
        draft_id = "orddraft_" + hashlib.sha256(scope.encode()).hexdigest()[:32]
    draft = SalesOrderDraft(
        id=draft_id,
        conversation_id=conv.id,
        account_id=conv.account_id,
        customer_name=clean_customer,
        customer_phone=clean_phone,
        sku=item.sku,
        model_name=item.model_name,
        specs_summary=item.specs_summary,
        quoted_price_vnd=int(item.price_vnd),
        catalog_snapshot_version=snap.snapshot_version,
        catalog_item_version=item.version,
        quantity=clean_qty,
        deposit_vnd=clean_deposit,
        payment_method=clean_pm,
        installment_down_payment_pct=clean_down_pct,
        installment_months=clean_months,
        delivery_mode=clean_dm,
        delivery_address=clean_addr,
        note=(note or "").strip()[:1000],
        status="DRAFT",
        remote_sync_status=LOCAL_ONLY_REMOTE_STATUS,
        version=1,
        created_by_user_id=principal.user_id,
        created_by_display_name=principal.display_name,
        updated_by_user_id=principal.user_id,
        updated_by_display_name=principal.display_name,
        created_at=now,
        updated_at=now,
    )

    def replay(prior: SalesOrderDraft) -> dict[str, Any]:
        if (
            prior.created_by_user_id != principal.user_id
            or prior.version != 1
            or prior.status != "DRAFT"
            or prior.customer_name != draft.customer_name
            or prior.customer_phone != draft.customer_phone
            or prior.catalog_item_version != draft.catalog_item_version
            or compute_draft_confirm_digest(prior) != compute_draft_confirm_digest(draft)
        ):
            raise SalesToolError(
                status_code=409,
                code="DRAFT_CREATE_CONFLICT",
                detail="Yêu cầu đã tạo đơn khác hoặc đơn đã thay đổi. Hãy tải lại danh sách đơn.",
            )
        return serialize_order_draft(
            prior, can_view_phone=principal.has_permission("view_phone"), catalog_adapter=catalog_adapter
        )

    if idempotency_key and (prior := db.get(SalesOrderDraft, draft_id)) is not None:
        return replay(prior)
    try:
        db.add(draft)
        db.flush()
    except IntegrityError:
        db.rollback()
        prior = db.get(SalesOrderDraft, draft_id) if idempotency_key else None
        if prior is None:
            raise
        return replay(prior)
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SALES_ORDER_DRAFT_CREATED",
        account_id=conv.account_id,
        entity_type="sales_order_draft",
        entity_id=draft.id,
        detail={
            "conversation_id": conv.id,
            "sku": item.sku,
            "quoted_price_vnd": int(item.price_vnd),
            "quantity": clean_qty,
            "payment_method": clean_pm,
            "remote_sync_status": LOCAL_ONLY_REMOTE_STATUS,
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="sales_draft_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={"draft_id": draft.id, "status": draft.status, "version": draft.version},
    )
    db.commit()
    return serialize_order_draft(
        draft,
        can_view_phone=principal.has_permission("view_phone"),
        catalog_adapter=catalog_adapter,
    )


def _lock_order_draft(db: Session, draft_id: str) -> SalesOrderDraft | None:
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Enter a write transaction before reading
        # the version, without changing any row or firing update triggers.
        db.execute(update(SalesOrderDraft).where(False).values(version=SalesOrderDraft.version))
    return db.get(SalesOrderDraft, draft_id, with_for_update=True, populate_existing=True)


def update_sales_order_draft(
    db: Session,
    *,
    conv: Conversation,
    draft_id: str,
    principal: DeskPrincipal,
    catalog_adapter: CatalogAdapter,
    expected_version: int,
    sku: str | None = None,
    quantity: int | None = None,
    deposit_vnd: int | None = None,
    payment_method: str | None = None,
    installment_down_payment_pct: int | None = None,
    installment_months: int | None = None,
    delivery_mode: str | None = None,
    delivery_address: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    note: str | None = None,
    accept_updated_quote: bool = False,
    expected_price_vnd: int | None = None,
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> dict[str, Any]:
    """Edit a local `DRAFT` order with optimistic concurrency and live CatalogAdapter revalidation."""
    ensure_desk_sync_tables(db)
    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=False,
    )
    draft = _lock_order_draft(db, draft_id)
    if draft is None:
        raise SalesToolError(status_code=404, code="DRAFT_NOT_FOUND", detail="Không tìm thấy đơn nháp.")
    if draft.conversation_id != conv.id or draft.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Đơn nháp không thuộc hội thoại hoặc tài khoản nguồn này.",
        )
    if draft.status != "DRAFT":
        raise SalesToolError(
            status_code=409,
            code="DRAFT_NOT_EDITABLE",
            detail=f"Đơn nháp đang ở trạng thái {draft.status}, không thể chỉnh sửa.",
        )
    if int(draft.version) != int(expected_version):
        raise SalesToolError(
            status_code=409,
            code="DRAFT_VERSION_CONFLICT",
            detail="Đơn nháp đã được cập nhật ở nơi khác. Vui lòng tải lại.",
            extra={"current_version": int(draft.version)},
        )

    target_sku = (sku or draft.sku).strip()
    if target_sku.upper() != draft.sku.upper() and db.scalar(
        select(SalesSerialReservation.id).where(
            SalesSerialReservation.order_draft_id == draft.id,
            SalesSerialReservation.status == "ACTIVE",
            SalesSerialReservation.expires_at > utcnow(),
        ).limit(1)
    ):
        raise SalesToolError(
            status_code=409, code="DRAFT_SERIAL_RESERVED",
            detail="Hãy bỏ giữ serial trước khi đổi SKU của đơn nháp.",
        )
    check_price = expected_price_vnd
    if check_price is None and target_sku.upper() != draft.sku.upper():
        raise SalesToolError(
            status_code=422, code="EXPECTED_PRICE_REQUIRED",
            detail="Kiểm tra giá của SKU mới trước khi cập nhật đơn nháp.",
        )
    if check_price is None and (accept_updated_quote or target_sku.upper() == draft.sku.upper()):
        check_price = int(draft.quoted_price_vnd)
    item, snap = revalidate_catalog_item(
        catalog_adapter,
        target_sku,
        expected_price_vnd=check_price,
    )

    next_qty = draft.quantity if quantity is None else quantity
    next_deposit = draft.deposit_vnd if deposit_vnd is None else deposit_vnd
    next_pm = draft.payment_method if payment_method is None else payment_method
    next_down_pct = (
        draft.installment_down_payment_pct
        if installment_down_payment_pct is None
        else installment_down_payment_pct
    )
    next_months = draft.installment_months if installment_months is None else installment_months
    next_dm = draft.delivery_mode if delivery_mode is None else delivery_mode
    next_addr = draft.delivery_address if delivery_address is None else delivery_address

    (
        clean_qty,
        clean_deposit,
        clean_pm,
        clean_down_pct,
        clean_months,
        clean_dm,
        clean_addr,
    ) = _validate_draft_commercial_fields(
        quoted_price_vnd=item.price_vnd,
        quantity=next_qty,
        deposit_vnd=next_deposit,
        payment_method=next_pm,
        installment_down_payment_pct=next_down_pct,
        installment_months=next_months,
        delivery_mode=next_dm,
        delivery_address=next_addr,
    )
    if customer_name is not None:
        clean_cust = customer_name.strip()[:200]
        if not clean_cust:
            raise SalesToolError(
                status_code=422,
                code="MISSING_CUSTOMER_NAME",
                detail="Tên khách hàng không được để trống.",
            )
        draft.customer_name = clean_cust
    if customer_phone is not None:
        draft.customer_phone = _VN_PHONE_CLEAN_RE.sub("", customer_phone.strip())[:32] or None
    if note is not None:
        draft.note = note.strip()[:1000]

    draft.sku = item.sku
    draft.model_name = item.model_name
    draft.specs_summary = item.specs_summary
    draft.quoted_price_vnd = int(item.price_vnd)
    draft.catalog_snapshot_version = snap.snapshot_version
    draft.catalog_item_version = item.version
    draft.quantity = clean_qty
    draft.deposit_vnd = clean_deposit
    draft.payment_method = clean_pm
    draft.installment_down_payment_pct = clean_down_pct
    draft.installment_months = clean_months
    draft.delivery_mode = clean_dm
    draft.delivery_address = clean_addr
    draft.version = int(draft.version) + 1
    draft.updated_by_user_id = principal.user_id
    draft.updated_by_display_name = principal.display_name
    draft.updated_at = utcnow()

    _audit_sales_action(
        db,
        actor=principal.username,
        action="SALES_ORDER_DRAFT_UPDATED",
        account_id=conv.account_id,
        entity_type="sales_order_draft",
        entity_id=draft.id,
        detail={
            "conversation_id": conv.id,
            "sku": draft.sku,
            "quoted_price_vnd": int(draft.quoted_price_vnd),
            "version": int(draft.version),
            "accept_updated_quote": bool(accept_updated_quote),
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="sales_draft_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={"draft_id": draft.id, "status": draft.status, "version": draft.version},
    )
    db.commit()
    return serialize_order_draft(
        draft,
        can_view_phone=principal.has_permission("view_phone"),
        catalog_adapter=catalog_adapter,
    )


def confirm_sales_order_draft(
    db: Session,
    *,
    conv: Conversation,
    draft_id: str,
    principal: DeskPrincipal,
    catalog_adapter: CatalogAdapter,
    confirm_explicit: bool,
    idempotency_key: str,
    expected_version: int,
    expected_price_vnd: int,
    expected_item_version: str | None = None,
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Explicitly confirm a local order draft with idempotency key + content digest + row lock.
    Returns `(serialized_draft, idempotent_replay_bool)`.
    Never claims remote/admin confirmation (`remote_sync_status = LOCAL_ONLY_NO_CONNECTOR`).
    """
    ensure_desk_sync_tables(db)
    if not confirm_explicit:
        raise SalesToolError(
            status_code=422,
            code="EXPLICIT_CONFIRMATION_REQUIRED",
            detail="Cần tích xác nhận rõ ràng trước khi chốt đơn nháp cục bộ.",
        )
    clean_key = (idempotency_key or "").strip()
    if not clean_key or not _SAFE_IDEM_KEY_RE.fullmatch(clean_key):
        raise SalesToolError(
            status_code=422,
            code="INVALID_IDEMPOTENCY_KEY",
            detail="Thiếu hoặc sai định dạng mã chống trùng (idempotency_key).",
        )

    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=True,
    )

    # Lock target draft row first so concurrent PG16 transactions serialize cleanly.
    draft = _lock_order_draft(db, draft_id)
    if draft is None:
        raise SalesToolError(status_code=404, code="DRAFT_NOT_FOUND", detail="Không tìm thấy đơn nháp.")
    if draft.conversation_id != conv.id or draft.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Đơn nháp không thuộc hội thoại hoặc tài khoản nguồn này.",
        )

    digest = compute_draft_confirm_digest(draft)

    # Check if this draft was already confirmed (possibly by a racing concurrent transaction).
    if draft.status == "CONFIRMED_LOCAL":
        if (
            draft.confirm_idempotency_key == clean_key
            and draft.confirm_request_digest == digest
            and int(draft.quoted_price_vnd) == int(expected_price_vnd)
        ):
            return (
                serialize_order_draft(
                    draft,
                    can_view_phone=principal.has_permission("view_phone"),
                    catalog_adapter=catalog_adapter,
                ),
                True,
            )
        raise SalesToolError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            detail="Đơn nháp đã được xác nhận với nội dung hoặc mã xác nhận khác.",
            extra={"draft_id": draft.id, "status": draft.status, "version": int(draft.version)},
        )

    if draft.status != "DRAFT":
        raise SalesToolError(
            status_code=409,
            code="DRAFT_NOT_CONFIRMABLE",
            detail=f"Không thể xác nhận đơn nháp đang ở trạng thái {draft.status}.",
        )

    # Check if another draft already used this idempotency key.
    existing_by_key = db.scalar(
        select(SalesOrderDraft).where(SalesOrderDraft.confirm_idempotency_key == clean_key)
    )
    if existing_by_key is not None:
        if (
            existing_by_key.id == draft.id
            and existing_by_key.confirm_request_digest == digest
            and int(existing_by_key.quoted_price_vnd) == int(expected_price_vnd)
        ):
            return (
                serialize_order_draft(
                    existing_by_key,
                    can_view_phone=principal.has_permission("view_phone"),
                    catalog_adapter=catalog_adapter,
                ),
                True,
            )
        raise SalesToolError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            detail="Mã chống trùng (idempotency_key) đã được dùng cho nội dung hoặc đơn nháp khác.",
        )

    if int(draft.version) != int(expected_version):
        raise SalesToolError(
            status_code=409,
            code="DRAFT_VERSION_CONFLICT",
            detail="Đơn nháp đã thay đổi phiên bản. Vui lòng tải lại trước khi xác nhận.",
            extra={"current_version": int(draft.version)},
        )

    # Revalidate live catalog price, CON_HANG status, and item version right before confirmation!
    item, snap = revalidate_catalog_item(
        catalog_adapter,
        draft.sku,
        expected_price_vnd=expected_price_vnd,
        expected_item_version=expected_item_version or draft.catalog_item_version or None,
    )
    if int(draft.quoted_price_vnd) != int(item.price_vnd):
        raise SalesToolError(
            status_code=409,
            code="QUOTE_CHANGED",
            detail=(
                f"Giá trong đơn nháp ({_fmt_vnd(draft.quoted_price_vnd)}) lệch với giá kho hiện tại "
                f"({_fmt_vnd(item.price_vnd)}). Cần cập nhật lại báo giá và xác nhận lại."
            ),
            extra={
                "sku": draft.sku,
                "old_price_vnd": int(draft.quoted_price_vnd),
                "current_price_vnd": int(item.price_vnd),
                "current_item_version": item.version,
                "current_snapshot_version": snap.snapshot_version,
                "requires_reconfirmation": True,
            },
        )

    now = utcnow()
    draft.status = "CONFIRMED_LOCAL"
    draft.remote_sync_status = LOCAL_ONLY_REMOTE_STATUS
    draft.confirm_idempotency_key = clean_key
    draft.confirm_request_digest = digest
    draft.confirmed_by_user_id = principal.user_id
    draft.confirmed_by_display_name = principal.display_name
    draft.confirmed_at = now
    draft.version = int(draft.version) + 1
    draft.updated_by_user_id = principal.user_id
    draft.updated_by_display_name = principal.display_name
    draft.updated_at = now

    try:
        db.flush()
        _audit_sales_action(
            db,
            actor=principal.username,
            action="SALES_ORDER_DRAFT_CONFIRMED_LOCAL",
            account_id=conv.account_id,
            entity_type="sales_order_draft",
            entity_id=draft.id,
            detail={
                "conversation_id": conv.id,
                "sku": draft.sku,
                "quoted_price_vnd": int(draft.quoted_price_vnd),
                "quantity": int(draft.quantity),
                "idempotency_key": clean_key,
                "digest": digest,
                "remote_sync_status": LOCAL_ONLY_REMOTE_STATUS,
                "actor_user_id": principal.user_id,
            },
        )
        record_desk_sync_event(
            db,
            event_type="sales_draft_updated",
            conversation_id=conv.id,
            account_id=conv.account_id,
            payload={"draft_id": draft.id, "status": draft.status, "version": draft.version},
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        reloaded = db.scalar(
            select(SalesOrderDraft).where(SalesOrderDraft.confirm_idempotency_key == clean_key)
        )
        if (
            reloaded is not None
            and reloaded.id == draft_id
            and reloaded.conversation_id == conv.id
            and reloaded.confirm_request_digest == digest
            and int(reloaded.quoted_price_vnd) == int(expected_price_vnd)
        ):
            return (
                serialize_order_draft(
                    reloaded,
                    can_view_phone=principal.has_permission("view_phone"),
                    catalog_adapter=catalog_adapter,
                ),
                True,
            )
        raise SalesToolError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            detail="Mã chống trùng (idempotency_key) đã được xác nhận cho nội dung hoặc đơn nháp khác.",
        )

    return (
        serialize_order_draft(
            draft,
            can_view_phone=principal.has_permission("view_phone"),
            catalog_adapter=catalog_adapter,
        ),
        False,
    )


def cancel_sales_order_draft(
    db: Session,
    *,
    conv: Conversation,
    draft_id: str,
    principal: DeskPrincipal,
    expected_version: int,
    reason: str = "",
    expected_account_id: str | None = None,
) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        require_stop_all_clear=False,
    )
    draft = _lock_order_draft(db, draft_id)
    if draft is None:
        raise SalesToolError(status_code=404, code="DRAFT_NOT_FOUND", detail="Không tìm thấy đơn nháp.")
    if draft.conversation_id != conv.id or draft.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Đơn nháp không thuộc hội thoại hoặc tài khoản nguồn này.",
        )
    if draft.status == "CANCELLED":
        return serialize_order_draft(draft, can_view_phone=principal.has_permission("view_phone"))
    if draft.status != "DRAFT":
        raise SalesToolError(
            status_code=409, code="DRAFT_NOT_EDITABLE",
            detail="Chỉ có thể hủy đơn đang ở trạng thái nháp.",
        )
    if int(draft.version) != int(expected_version):
        raise SalesToolError(
            status_code=409,
            code="DRAFT_VERSION_CONFLICT",
            detail="Đơn nháp đã thay đổi phiên bản. Vui lòng tải lại.",
            extra={"current_version": int(draft.version)},
        )
    draft.status = "CANCELLED"
    draft.version = int(draft.version) + 1
    draft.updated_by_user_id = principal.user_id
    draft.updated_by_display_name = principal.display_name
    draft.updated_at = utcnow()
    # P1.1: Automatically release any active serial soft reservation linked to this cancelled draft.
    released_serial_ids = _release_active_reservations_for_draft(
        db,
        draft_id=draft.id,
        conversation_id=conv.id,
        account_id=conv.account_id,
        actor_user_id=principal.user_id,
        actor_display_name=principal.display_name,
        actor_username=principal.username,
        reason="ORDER_DRAFT_CANCELLED",
    )
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SALES_ORDER_DRAFT_CANCELLED",
        account_id=conv.account_id,
        entity_type="sales_order_draft",
        entity_id=draft.id,
        detail={
            "conversation_id": conv.id,
            "reason": (reason or "").strip()[:240],
            "version": int(draft.version),
            "released_serial_reservation_ids": released_serial_ids,
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="sales_draft_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={"draft_id": draft.id, "status": draft.status, "version": draft.version},
    )
    db.commit()
    return serialize_order_draft(draft, can_view_phone=principal.has_permission("view_phone"))


def _parse_iso_datetime(raw: str) -> datetime:
    clean = (raw or "").strip()
    if not clean:
        raise SalesToolError(
            status_code=422,
            code="MISSING_SCHEDULED_AT",
            detail="Thiếu thời gian hẹn (scheduled_at).",
        )
    try:
        dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SalesToolError(
            status_code=422,
            code="INVALID_SCHEDULED_AT",
            detail="Thời gian hẹn không đúng định dạng ISO-8601.",
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def create_internal_appointment(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    scheduled_at: str,
    location: str,
    purpose: str = "TEST_MACHINE",
    sku: str | None = None,
    note: str = "",
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> dict[str, Any]:
    """Schedule an internal showroom/warranty appointment tied to an authorized thread (zero external send)."""
    ensure_desk_sync_tables(db)
    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=False,
    )
    dt = _parse_iso_datetime(scheduled_at)
    clean_loc = (location or "").strip()[:160]
    if not clean_loc:
        raise SalesToolError(
            status_code=422,
            code="MISSING_LOCATION",
            detail="Thiếu địa điểm / showroom hẹn khách.",
        )
    clean_purpose = (purpose or "TEST_MACHINE").strip().upper()
    if clean_purpose not in VALID_APPOINTMENT_PURPOSES:
        raise SalesToolError(
            status_code=422,
            code="INVALID_APPOINTMENT_PURPOSE",
            detail="Mục đích lịch hẹn không hợp lệ.",
        )
    now = utcnow()
    appt = SalesAppointment(
        id=f"appt_{uuid.uuid4().hex[:12]}",
        conversation_id=conv.id,
        account_id=conv.account_id,
        customer_name=(conv.customer_name or conv.external_thread_id or "")[:200],
        sku=(sku or "").strip()[:64] or None,
        location=clean_loc,
        scheduled_at=dt,
        purpose=clean_purpose,
        note=(note or "").strip()[:1000],
        status="SCHEDULED",
        version=1,
        created_by_user_id=principal.user_id,
        created_by_display_name=principal.display_name,
        updated_by_user_id=principal.user_id,
        updated_by_display_name=principal.display_name,
        created_at=now,
        updated_at=now,
    )
    db.add(appt)
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SALES_APPOINTMENT_CREATED",
        account_id=conv.account_id,
        entity_type="sales_appointment",
        entity_id=appt.id,
        detail={
            "conversation_id": conv.id,
            "scheduled_at": dt.isoformat(),
            "location": clean_loc,
            "purpose": clean_purpose,
            "sku": appt.sku,
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="sales_appointment_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={"appointment_id": appt.id, "status": appt.status, "version": appt.version},
    )
    db.commit()
    return serialize_appointment(appt, can_view_phone=principal.has_permission("view_phone"))


def update_internal_appointment(
    db: Session,
    *,
    conv: Conversation,
    appointment_id: str,
    principal: DeskPrincipal,
    expected_version: int,
    status: str | None = None,
    scheduled_at: str | None = None,
    location: str | None = None,
    note: str | None = None,
    expected_account_id: str | None = None,
) -> dict[str, Any]:
    ensure_desk_sync_tables(db)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        require_stop_all_clear=False,
    )
    appt = db.get(SalesAppointment, appointment_id, with_for_update=True, populate_existing=True)
    if appt is None:
        raise SalesToolError(status_code=404, code="APPOINTMENT_NOT_FOUND", detail="Không tìm thấy lịch hẹn.")
    if appt.conversation_id != conv.id or appt.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Lịch hẹn không thuộc hội thoại hoặc tài khoản nguồn này.",
        )

    def version_conflict(current: int | None) -> SalesToolError:
        return SalesToolError(
            status_code=409,
            code="APPOINTMENT_VERSION_CONFLICT",
            detail="Lịch hẹn đã thay đổi phiên bản. Vui lòng tải lại.",
            extra={"current_version": current} if current is not None else {},
        )

    if int(appt.version) != int(expected_version):
        raise version_conflict(appt.version)
    changes: dict[str, Any] = {}
    if status is not None:
        clean_st = status.strip().upper()
        if clean_st not in VALID_APPOINTMENT_STATUSES:
            raise SalesToolError(
                status_code=422,
                code="INVALID_APPOINTMENT_STATUS",
                detail="Trạng thái lịch hẹn không hợp lệ (SCHEDULED | COMPLETED | CANCELLED).",
            )
        changes["status"] = clean_st
    if scheduled_at is not None:
        changes["scheduled_at"] = _parse_iso_datetime(scheduled_at)
    if location is not None:
        clean_loc = location.strip()[:160]
        if not clean_loc:
            raise SalesToolError(
                status_code=422, code="MISSING_LOCATION", detail="Địa điểm hẹn không được để trống."
            )
        changes["location"] = clean_loc
    if note is not None:
        changes["note"] = note.strip()[:1000]

    # SQLite ignores FOR UPDATE. Keep the ORM row clean until the conditional
    # write wins, then use that exact row for the audit and sync event.
    source = (
        SalesAppointment.id == appointment_id,
        SalesAppointment.conversation_id == conv.id,
        SalesAppointment.account_id == conv.account_id,
    )
    updated = db.scalar(
        update(SalesAppointment)
        .where(*source, SalesAppointment.version == expected_version)
        .values(
            **changes,
            version=SalesAppointment.version + 1,
            updated_by_user_id=principal.user_id,
            updated_by_display_name=principal.display_name,
            updated_at=utcnow(),
        )
        .returning(SalesAppointment)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if updated is None:
        current = db.scalar(select(SalesAppointment.version).where(*source))
        db.rollback()
        raise version_conflict(current)
    appt = updated
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SALES_APPOINTMENT_UPDATED",
        account_id=conv.account_id,
        entity_type="sales_appointment",
        entity_id=appt.id,
        detail={
            "conversation_id": conv.id,
            "status": appt.status,
            "version": int(appt.version),
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="sales_appointment_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={"appointment_id": appt.id, "status": appt.status, "version": appt.version},
    )
    db.commit()
    return serialize_appointment(appt, can_view_phone=principal.has_permission("view_phone"))


def get_authorized_sales_context(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    catalog_adapter: CatalogAdapter,
) -> dict[str, Any]:
    """
    Build strictly authorized in-context sales panel data for `conv`:
    - Order drafts (scoped to `conv` + authorized `VERIFIED` linked threads)
    - Actual verified warranty records from WON orders, DealPipelineItem(WON),
      PostPurchaseCareSchedule, and AttributionWonOrder (scoped to authorized `VERIFIED` threads)
    - Internal appointments (scoped to authorized `VERIFIED` threads)
    - Canonical shop warranty policy & showroom options (never fabricated as customer records)
    - Live catalog freshness status
    """
    ensure_desk_sync_tables(db)
    allowed_accounts = _allowed_accounts_for_principal(principal)
    can_view_phone = principal.has_permission("view_phone")

    peer_convs, _hops, _link_ids = collect_verified_linked_conversations(
        db,
        conv.id,
        allowed_account_ids=allowed_accounts,
    )
    linked_convs: list[Conversation] = [conv, *[c for c in peer_convs if c.id != conv.id]]
    if is_group_conversation(db, conv.id):
        linked_convs = []
    authorized_conv_ids = [c.id for c in linked_convs]
    conv_by_id = {c.id: c for c in linked_convs}

    # 1. Order drafts across authorized verified conversations (preserving source thread/account)
    draft_rows = (
        db.query(SalesOrderDraft)
        .filter(SalesOrderDraft.conversation_id.in_(authorized_conv_ids))
        .order_by(SalesOrderDraft.updated_at.desc())
        .limit(30)
        .all()
    )
    drafts = [
        serialize_order_draft(d, can_view_phone=can_view_phone, catalog_adapter=catalog_adapter)
        for d in draft_rows
        if (allowed_accounts is None or d.account_id in allowed_accounts)
        and d.conversation_id in conv_by_id
        and d.account_id == conv_by_id[d.conversation_id].account_id
    ]

    # 2. Internal appointments across authorized verified conversations
    # Apply source binding and scope before LIMIT. Old completed visits must
    # not crowd today's reminders out of the in-conversation panel.
    now = utcnow()
    due = SalesAppointment.scheduled_at
    scheduled = SalesAppointment.status == "SCHEDULED"
    visible_ids = [c.id for c in linked_convs if allowed_accounts is None or c.account_id in allowed_accounts]
    priority = case(
        (scheduled & due.between(now - timedelta(minutes=1), now + timedelta(minutes=30)), 0),
        (scheduled & due.between(now - timedelta(days=1), now), 1),
        (scheduled & (due > now), 2),
        else_=3,
    )
    appt_rows = (
        db.query(SalesAppointment)
        .join(Conversation, Conversation.id == SalesAppointment.conversation_id)
        .filter(SalesAppointment.conversation_id.in_(visible_ids), SalesAppointment.account_id == Conversation.account_id)
        .order_by(priority, case((scheduled & (due >= now), due)).asc().nulls_last(), due.desc(), SalesAppointment.id)
        .limit(30)
        .all()
    )
    appointments = [
        serialize_appointment(a, can_view_phone=can_view_phone)
        for a in appt_rows
        if allowed_accounts is None or a.account_id in allowed_accounts
    ]

    # 3. Actual verified warranty records ONLY (never fabricate customer warranty when absent)
    def visible_text(value: str | None) -> str:
        return (value or "") if can_view_phone else mask_phone_numbers(value or "")

    warranty_records: list[dict[str, Any]] = []
    seen_warranty_keys: set[str] = set()

    won_deals = (
        db.query(DealPipelineItem)
        .filter(
            DealPipelineItem.conversation_id.in_(authorized_conv_ids),
            DealPipelineItem.stage_key == "WON",
        )
        .order_by(DealPipelineItem.closed_at.desc())
        .all()
    )
    for deal in won_deals:
        if allowed_accounts is not None and deal.account_id not in allowed_accounts:
            continue
        c_row = conv_by_id.get(deal.conversation_id or "")
        if c_row is None or c_row.account_id != deal.account_id:
            continue
        wkey = f"deal:{deal.id}"
        if wkey in seen_warranty_keys:
            continue
        seen_warranty_keys.add(wkey)
        warranty_records.append(
            {
                "source_type": "WON_DEAL",
                "record_id": deal.id,
                "conversation_id": deal.conversation_id,
                "account_id": deal.account_id,
                "order_code": visible_text(c_row.order_code),
                "sku": visible_text(deal.sku),
                "deal_value_vnd": int(deal.deal_value_vnd or 0),
                "purchased_at": format_utc_iso_timestamp(deal.closed_at or deal.updated_at),
                "warranty_policy_summary": CITILAP_BRAND["warranty"]["used_laptop"],
                "return_policy_summary": CITILAP_BRAND["warranty"]["return_note"],
                "verified": True,
            }
        )

    for c_row in linked_convs:
        if c_row.lead_outcome == "WON" and (c_row.order_code or "").strip():
            wkey = f"conv_won:{c_row.id}:{c_row.order_code}"
            if wkey not in seen_warranty_keys:
                seen_warranty_keys.add(wkey)
                warranty_records.append(
                    {
                        "source_type": "CONVERSATION_WON_ORDER",
                        "record_id": c_row.id,
                        "conversation_id": c_row.id,
                        "account_id": c_row.account_id,
                        "order_code": visible_text(c_row.order_code).strip(),
                        "sku": "",
                        "deal_value_vnd": 0,
                        "purchased_at": None,
                        "warranty_policy_summary": CITILAP_BRAND["warranty"]["used_laptop"],
                        "return_policy_summary": CITILAP_BRAND["warranty"]["return_note"],
                        "verified": True,
                    }
                )

    care_rows = (
        db.query(PostPurchaseCareSchedule)
        .filter(PostPurchaseCareSchedule.conversation_id.in_(authorized_conv_ids))
        .order_by(PostPurchaseCareSchedule.due_at.asc())
        .all()
    )
    care_schedules: list[dict[str, Any]] = []
    for care in care_rows:
        if allowed_accounts is not None and care.account_id not in allowed_accounts:
            continue
        source = conv_by_id.get(care.conversation_id)
        if source is None or source.account_id != care.account_id:
            continue
        care_schedules.append(
            {
                "id": care.id,
                "conversation_id": care.conversation_id,
                "account_id": care.account_id,
                "order_code": visible_text(care.order_code),
                "sku": visible_text(care.sku),
                "milestone_type": care.milestone_type,
                "due_at": format_utc_iso_timestamp(care.due_at),
                "status": care.status,
            }
        )

    attr_won = (
        db.query(AttributionWonOrder)
        .filter(AttributionWonOrder.conversation_id.in_(authorized_conv_ids))
        .order_by(AttributionWonOrder.created_at.desc())
        .all()
    )
    for aw in attr_won:
        c_row = conv_by_id.get(aw.conversation_id)
        if c_row is None or (allowed_accounts is not None and c_row.account_id not in allowed_accounts):
            continue
        wkey = f"attr:{aw.id}"
        if wkey not in seen_warranty_keys:
            seen_warranty_keys.add(wkey)
            warranty_records.append(
                {
                    "source_type": "ATTRIBUTION_WON_ORDER",
                    "record_id": aw.id,
                    "conversation_id": aw.conversation_id,
                    "account_id": c_row.account_id,
                    "order_code": visible_text(aw.order_code or aw.order_key),
                    "sku": "",
                    "deal_value_vnd": 0,
                    "purchased_at": format_utc_iso_timestamp(aw.created_at),
                    "warranty_policy_summary": CITILAP_BRAND["warranty"]["used_laptop"],
                    "return_policy_summary": CITILAP_BRAND["warranty"]["return_note"],
                    "verified": True,
                }
            )

    snap = catalog_adapter.prepare_snapshot()
    catalog_stale = snap is None or catalog_adapter.is_stale()
    assign = db.get(ConversationAssignment, conv.id)

    # P1.1: Expire stale serial reservations before listing
    if authorized_conv_ids:
        expire_stale_serial_reservations(db, conversation_ids=authorized_conv_ids)
    res_rows = (
        db.query(SalesSerialReservation)
        .filter(SalesSerialReservation.conversation_id.in_(authorized_conv_ids))
        .order_by(SalesSerialReservation.updated_at.desc())
        .limit(30)
        .all()
    )
    serial_reservations = [
        serialize_serial_reservation(r)
        for r in res_rows
        if allowed_accounts is None or r.account_id in allowed_accounts
    ]

    # P1.2: Scoped deposit reconciliations for authorized linked conversations
    dep_rows = (
        db.query(DepositReconciliation)
        .filter(DepositReconciliation.conversation_id.in_(authorized_conv_ids))
        .order_by(DepositReconciliation.created_at.desc())
        .limit(30)
        .all()
    )
    deposit_reconciliations = [
        serialize_deposit_reconciliation(d, can_view_phone=can_view_phone)
        for d in dep_rows
        if allowed_accounts is None or (d.account_id is not None and d.account_id in allowed_accounts)
    ]

    # P1.3: Scoped shipments for authorized linked conversations
    ship_rows = (
        db.query(SalesShipment)
        .filter(SalesShipment.conversation_id.in_(authorized_conv_ids))
        .order_by(SalesShipment.created_at.desc())
        .limit(30)
        .all()
    )
    shipments = [
        serialize_shipment(s, can_view_phone=can_view_phone)
        for s in ship_rows
        if allowed_accounts is None or s.account_id in allowed_accounts
    ]

    # P2.1: Honest channel reply policy window & capabilities matrix
    channel_policy = compute_channel_reply_policy(db, conv)

    # P2.2: Original post context card for comment/post-sourced threads
    from app.autosale.comment_tools import build_comment_origin_card

    comment_origin_card = build_comment_origin_card(db, conv, can_view_phone=can_view_phone)

    # P2.3: Verified ad context (never fabricated)
    from app.autosale.ads_capi import extract_verified_ad_context

    verified_ad_context = extract_verified_ad_context(db, conv)

    stop_all_now = is_stop_all_enabled(db)
    appointment_account = (
        db.execute(
            select(Account)
            .where(Account.id == conv.account_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )

    # P2.4: Strictly read-only, account-scoped AI autonomy & decision visibility
    from app.autosale.ai_visibility import build_ai_autonomy_visibility

    ai_autonomy = build_ai_autonomy_visibility(
        db,
        conv=conv,
        principal=principal,
        channel_policy=channel_policy,
        account=appointment_account,
        stop_all=stop_all_now,
    )

    return {
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "assignment_version": int(conv.handoff_version or 0),
        "assigned_user_id": assign.assigned_user_id if assign else None,
        "assigned_display_name": assign.assigned_display_name if assign else "",
        "stop_all": stop_all_now,
        "catalog_stale": catalog_stale,
        "catalog_snapshot_version": snap.snapshot_version if snap else "",
        "remote_order_connector": LOCAL_ONLY_REMOTE_STATUS,
        "order_drafts": drafts,
        "serial_reservations": serial_reservations,
        "deposit_reconciliations": deposit_reconciliations,
        "shipments": shipments,
        "channel_policy": channel_policy,
        "comment_origin_card": comment_origin_card,
        "verified_ad_context": verified_ad_context,
        "ai_autonomy": ai_autonomy,
        "has_verified_warranty_records": bool(warranty_records or care_schedules),
        "warranty_records": warranty_records,
        "post_purchase_care": care_schedules,
        "shop_warranty_policy": CITILAP_BRAND["warranty"],
        "showrooms": CITILAP_BRAND.get("stores") or [],
        "appointments": appointments,
        "can_print_appointments": bool(authorized_conv_ids and principal.has_permission("export")),
        "can_manage_appointments": bool(
            authorized_conv_ids and appointment_account and not appointment_account.stop_flag
            and appointment_account.status == AccountStatus.ACTIVE.value and principal.has_permission("send")
            and (not assign or not assign.assigned_user_id or assign.assigned_user_id == principal.user_id
                 or principal.is_master_token or principal.role in ("OWNER", "ADMIN"))
        ),
    }


# ==================== P1.1: Serial-Level Soft Reservation ====================


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def normalize_serial_no(raw: str) -> str:
    clean = re.sub(r"\s+", "", str(raw or "").strip().upper())
    if not clean or not _SAFE_SERIAL_NO_RE.fullmatch(clean):
        raise SalesToolError(
            status_code=422,
            code="INVALID_SERIAL_NO",
            detail="Số Serial không hợp lệ (3-64 ký tự chữ hoa, số, ., _, -, /).",
        )
    return clean


def serialize_serial_reservation(row: SalesSerialReservation) -> dict[str, Any]:
    return {
        "id": row.id,
        "serial_no": row.serial_no,
        "sku": row.sku,
        "conversation_id": row.conversation_id,
        "account_id": row.account_id,
        "order_draft_id": row.order_draft_id,
        "status": row.status,
        "ttl_minutes": int(row.ttl_minutes or 30),
        "expires_at": format_utc_iso_timestamp(_as_utc(row.expires_at)),
        "released_at": format_utc_iso_timestamp(_as_utc(row.released_at)) if row.released_at else None,
        "release_reason": row.release_reason or "",
        "note": row.note or "",
        "version": int(row.version or 1),
        "reserved_by_user_id": row.reserved_by_user_id,
        "reserved_by_display_name": row.reserved_by_display_name,
        "released_by_user_id": row.released_by_user_id,
        "released_by_display_name": row.released_by_display_name,
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
        "updated_at": format_utc_iso_timestamp(_as_utc(row.updated_at)),
    }


def _finish_active_serial(
    db: Session,
    row: SalesSerialReservation,
    *,
    now: datetime,
    reason: str,
    expire: bool = False,
    user_id: str | None = None,
    display_name: str | None = None,
) -> SalesSerialReservation | None:
    """Only the winner may publish the transition. The caller owns the transaction."""
    claim = update(SalesSerialReservation).where(
        SalesSerialReservation.id == row.id,
        SalesSerialReservation.account_id == row.account_id,
        SalesSerialReservation.conversation_id == row.conversation_id,
        SalesSerialReservation.order_draft_id == row.order_draft_id,
        SalesSerialReservation.serial_no == row.serial_no,
        SalesSerialReservation.status == "ACTIVE",
        SalesSerialReservation.version == row.version,
    )
    if expire:
        claim = claim.where(
            SalesSerialReservation.expires_at == row.expires_at,
            SalesSerialReservation.expires_at <= now,
        )
    updated = db.scalar(
        claim.values(
            status="EXPIRED" if expire else "RELEASED",
            released_at=now,
            release_reason=reason,
            released_by_user_id=user_id,
            released_by_display_name=display_name,
            version=SalesSerialReservation.version + 1,
            updated_at=now,
        )
        .returning(SalesSerialReservation)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if updated is None:
        # Invalidate only this snapshot. Rolling back here would undo batch winners.
        db.expire(row)
    return updated


def expire_stale_serial_reservations(
    db: Session,
    *,
    commit: bool = True,
    serial_no: str | None = None,
    conversation_ids: list[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Transition expired ACTIVE serial reservations to EXPIRED cleanly."""
    ensure_desk_sync_tables(db)
    now_utc = _as_utc(now) or utcnow()
    q = db.query(SalesSerialReservation).filter(SalesSerialReservation.status == "ACTIVE")
    if serial_no:
        q = q.filter(SalesSerialReservation.serial_no == serial_no)
    if conversation_ids is not None:
        q = q.filter(SalesSerialReservation.conversation_id.in_(conversation_ids))
    rows = (
        q.filter(SalesSerialReservation.expires_at <= now_utc)
        .order_by(SalesSerialReservation.id)
        .with_for_update()
        .populate_existing()
        .all()
    )
    expired_count = 0
    for row in rows:
        row = _finish_active_serial(db, row, now=now_utc, reason="TTL_EXPIRED", expire=True)
        if row is not None:
            _audit_sales_action(
                db,
                actor="system",
                action="SERIAL_RESERVATION_EXPIRED",
                account_id=row.account_id,
                entity_type="serial_reservation",
                entity_id=row.id,
                detail={
                    "conversation_id": row.conversation_id,
                    "serial_no": row.serial_no,
                    "sku": row.sku,
                    "order_draft_id": row.order_draft_id,
                    "version": row.version,
                },
            )
            record_desk_sync_event(
                db,
                event_type="serial_reservation_updated",
                conversation_id=row.conversation_id,
                account_id=row.account_id,
                payload={
                    "reservation_id": row.id,
                    "serial_no": row.serial_no,
                    "status": row.status,
                    "version": row.version,
                },
            )
            expired_count += 1
    if rows and commit:
        # Even an UPDATE matching zero rows acquires SQLite's writer lock.
        db.commit()
    elif expired_count:
        db.flush()
    return expired_count


def _release_active_reservations_for_draft(
    db: Session,
    *,
    draft_id: str,
    conversation_id: str,
    account_id: str,
    actor_user_id: str,
    actor_display_name: str,
    actor_username: str,
    reason: str,
) -> list[str]:
    """Release any active serial reservations linked to a cancelled draft (caller commits)."""
    now_utc = utcnow()
    rows = (
        db.query(SalesSerialReservation)
        .filter(
            SalesSerialReservation.order_draft_id == draft_id,
            SalesSerialReservation.conversation_id == conversation_id,
            SalesSerialReservation.account_id == account_id,
            SalesSerialReservation.status == "ACTIVE",
        )
        .order_by(SalesSerialReservation.id)
        .with_for_update()
        .populate_existing()
        .all()
    )
    released_ids: list[str] = []
    for row in rows:
        row = _finish_active_serial(
            db, row, now=now_utc, reason=(reason or "ORDER_DRAFT_CANCELLED")[:240],
            user_id=actor_user_id, display_name=actor_display_name,
        )
        if row is None:
            continue
        _audit_sales_action(
            db,
            actor=actor_username,
            action="SERIAL_RELEASED",
            account_id=account_id,
            entity_type="serial_reservation",
            entity_id=row.id,
            detail={
                "conversation_id": conversation_id,
                "serial_no": row.serial_no,
                "order_draft_id": draft_id,
                "reason": row.release_reason,
                "version": row.version,
                "actor_user_id": actor_user_id,
            },
        )
        record_desk_sync_event(
            db,
            event_type="serial_reservation_updated",
            conversation_id=conversation_id,
            account_id=account_id,
            payload={
                "reservation_id": row.id,
                "serial_no": row.serial_no,
                "status": row.status,
                "version": row.version,
            },
        )
        released_ids.append(row.id)
    return released_ids


def reserve_serial_for_conversation(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    catalog_adapter: CatalogAdapter,
    serial_no: str,
    sku: str,
    order_draft_id: str | None = None,
    ttl_minutes: int = 30,
    note: str = "",
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> dict[str, Any]:
    """Soft-reserve a specific laptop serial for a conversation/draft with TTL exclusivity."""
    ensure_desk_sync_tables(db)
    if principal.account_scope_restricted and not principal.can_access_account(conv.account_id):
        raise SalesToolError(
            status_code=403,
            code="ACCOUNT_FORBIDDEN",
            detail="Không có quyền giữ Serial trên tài khoản nguồn này.",
        )
    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=True,
    )
    clean_serial = normalize_serial_no(serial_no)
    clean_ttl = int(ttl_minutes)
    if clean_ttl < 5 or clean_ttl > 1440:
        raise SalesToolError(
            status_code=422,
            code="INVALID_TTL_MINUTES",
            detail="Thời gian giữ máy (TTL) phải từ 5 đến 1440 phút.",
        )

    clean_draft_id = (order_draft_id or "").strip() or None
    draft = None
    if clean_draft_id:
        draft = _lock_order_draft(db, clean_draft_id)
        if draft is None:
            raise SalesToolError(
                status_code=404,
                code="DRAFT_NOT_FOUND",
                detail="Không tìm thấy đơn nháp để gắn giữ Serial.",
            )
        if draft.conversation_id != conv.id or draft.account_id != conv.account_id:
            raise SalesToolError(
                status_code=409,
                code="WRONG_SOURCE_THREAD",
                detail="Đơn nháp không thuộc hội thoại hoặc tài khoản nguồn này.",
            )
        if draft.status == "CANCELLED":
            raise SalesToolError(
                status_code=409,
                code="DRAFT_CANCELLED",
                detail="Không thể giữ Serial cho đơn nháp đã hủy.",
            )
        if draft.sku.strip().upper() != sku.strip().upper():
            raise SalesToolError(
                status_code=409,
                code="DRAFT_SKU_MISMATCH",
                detail="SKU đơn nháp không khớp SKU giữ máy.",
            )

    # FOR UPDATE cannot lock a missing row. Serialize first insertion and TTL
    # replacement in the same transaction, including on pre-existing databases.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"citilap:desk:serial:{clean_serial}"},
        )
    elif draft is None and db.get_bind().dialect.name == "sqlite":
        db.execute(update(SalesSerialReservation).where(False).values(status=SalesSerialReservation.status))
    item, _snap = revalidate_catalog_item(
        catalog_adapter, sku=sku, expected_price_vnd=draft.quoted_price_vnd if draft else None,
    )
    expire_stale_serial_reservations(db, serial_no=clean_serial, commit=False)

    existing = (
        db.query(SalesSerialReservation)
        .filter(
            SalesSerialReservation.serial_no == clean_serial,
            SalesSerialReservation.status == "ACTIVE",
        )
        .with_for_update()
        .first()
    )
    if existing is not None:
        raise SalesToolError(
            status_code=409,
            code="SERIAL_ALREADY_RESERVED",
            detail="Serial đang được giữ bởi giao dịch khác.",
        )

    now_utc = utcnow()
    expires_at = now_utc + timedelta(minutes=clean_ttl)
    row = SalesSerialReservation(
        id=f"sres_{uuid.uuid4().hex[:16]}",
        serial_no=clean_serial,
        sku=item.sku,
        conversation_id=conv.id,
        account_id=conv.account_id,
        order_draft_id=clean_draft_id,
        status="ACTIVE",
        ttl_minutes=clean_ttl,
        expires_at=expires_at,
        note=(note or "").strip()[:500],
        version=1,
        reserved_by_user_id=principal.user_id,
        reserved_by_display_name=principal.display_name,
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(row)
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SERIAL_RESERVED",
        account_id=conv.account_id,
        entity_type="serial_reservation",
        entity_id=row.id,
        detail={
            "conversation_id": conv.id,
            "serial_no": row.serial_no,
            "sku": row.sku,
            "order_draft_id": row.order_draft_id,
            "ttl_minutes": clean_ttl,
            "expires_at": format_utc_iso_timestamp(expires_at),
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="serial_reservation_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={
            "reservation_id": row.id,
            "serial_no": row.serial_no,
            "status": row.status,
            "version": row.version,
        },
    )
    db.commit()
    return serialize_serial_reservation(row)


def release_serial_reservation(
    db: Session,
    *,
    conv: Conversation,
    reservation_id: str,
    principal: DeskPrincipal,
    reason: str = "MANUAL_RELEASE",
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> dict[str, Any]:
    """Explicitly release an active serial soft reservation (idempotent if already released/expired)."""
    ensure_desk_sync_tables(db)
    if principal.account_scope_restricted and not principal.can_access_account(conv.account_id):
        raise SalesToolError(
            status_code=403,
            code="ACCOUNT_FORBIDDEN",
            detail="Không có quyền nhả Serial trên tài khoản nguồn này.",
        )
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=False,
    )
    row = db.get(SalesSerialReservation, reservation_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise SalesToolError(
            status_code=404,
            code="RESERVATION_NOT_FOUND",
            detail="Không tìm thấy phiếu giữ Serial.",
        )
    if row.conversation_id != conv.id or row.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Phiếu giữ Serial không thuộc hội thoại hoặc tài khoản nguồn này.",
        )
    if row.status != "ACTIVE":
        return serialize_serial_reservation(row)

    now_utc = utcnow()
    source = (
        SalesSerialReservation.id == reservation_id,
        SalesSerialReservation.conversation_id == conv.id,
        SalesSerialReservation.account_id == conv.account_id,
    )
    updated = _finish_active_serial(
        db, row, now=now_utc, reason=((reason or "").strip() or "MANUAL_RELEASE")[:240],
        user_id=principal.user_id, display_name=principal.display_name,
    )
    if updated is None:
        db.rollback()
        # A concurrent release/expiry is an idempotent success, but never
        # release a newer active reservation or expose a different source.
        current = db.scalar(select(SalesSerialReservation).where(*source))
        if current is not None and current.status != "ACTIVE":
            return serialize_serial_reservation(current)
        raise SalesToolError(
            status_code=409, code="RESERVATION_VERSION_CONFLICT",
            detail="Phiếu giữ Serial đã thay đổi. Vui lòng tải lại.",
        )
    row = updated
    _audit_sales_action(
        db,
        actor=principal.username,
        action="SERIAL_RELEASED",
        account_id=conv.account_id,
        entity_type="serial_reservation",
        entity_id=row.id,
        detail={
            "conversation_id": conv.id,
            "serial_no": row.serial_no,
            "reason": row.release_reason,
            "version": int(row.version),
            "actor_user_id": principal.user_id,
        },
    )
    record_desk_sync_event(
        db,
        event_type="serial_reservation_updated",
        conversation_id=conv.id,
        account_id=conv.account_id,
        payload={
            "reservation_id": row.id,
            "serial_no": row.serial_no,
            "status": row.status,
            "version": row.version,
        },
    )
    response = serialize_serial_reservation(row)
    db.commit()
    return response


# ==================== P1.2: VietQR Bank Deposit Reconciliation ====================


def parse_deposit_memo_sku(memo: str) -> str | None:
    """Extract normalized SKU from bank transfer memo pattern `COC <SKU>`."""
    match = _DEPOSIT_MEMO_SKU_RE.search(str(memo or ""))
    if not match:
        return None
    return match.group(1).strip().upper()


def serialize_deposit_reconciliation(
    row: DepositReconciliation,
    *,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    try:
        candidates = json.loads(row.candidate_draft_ids_json or "[]")
        if not isinstance(candidates, list):
            candidates = []
    except (TypeError, ValueError):
        candidates = []

    memo_display = row.memo_raw or ""
    note_display = row.review_note or ""
    if not can_view_phone:
        memo_display = mask_phone_numbers(memo_display)
        note_display = mask_phone_numbers(note_display)

    return {
        "id": row.id,
        "external_tx_id": row.external_tx_id,
        "bank_code": row.bank_code or "",
        "bank_account_no": row.bank_account_no or "",
        "amount_vnd": int(row.amount_vnd or 0),
        "expected_amount_vnd": int(row.expected_amount_vnd) if row.expected_amount_vnd is not None else None,
        "memo_raw": memo_display,
        "parsed_sku": row.parsed_sku,
        "matched_order_draft_id": row.matched_order_draft_id,
        "matched_reservation_id": row.matched_reservation_id,
        "conversation_id": row.conversation_id,
        "account_id": row.account_id,
        "status": row.status,
        "queue_reason": row.queue_reason or "",
        "candidate_draft_ids": candidates,
        "auto_notified_customer": bool(row.auto_notified_customer),
        "reviewed_by": row.reviewed_by,
        "reviewed_at": format_utc_iso_timestamp(_as_utc(row.reviewed_at)) if row.reviewed_at else None,
        "review_note": note_display,
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
        "updated_at": format_utc_iso_timestamp(_as_utc(row.updated_at)),
    }


def ingest_bank_deposit_event(
    db: Session,
    *,
    external_tx_id: str,
    amount_vnd: int,
    memo: str,
    bank_code: str = "",
    bank_account_no: str = "",
    raw_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest a signed VietQR bank deposit event for reconciliation.

    Hard safety invariants:
    - NEVER creates outbound messages or Tasks.
    - NEVER auto-confirms deposit to customer (`auto_notified_customer` is ALWAYS False).
    - Duplicate tx, missing `COC <SKU>` memo, no match, wrong amount, or multiple candidates
      are strictly routed to `ACCOUNTING_QUEUE`.
    """
    ensure_desk_sync_tables(db)
    clean_tx_id = str(external_tx_id or "").strip()[:128]
    if not clean_tx_id:
        raise SalesToolError(
            status_code=422,
            code="MISSING_EXTERNAL_TX_ID",
            detail="Thiếu mã giao dịch ngân hàng (external_tx_id).",
        )
    try:
        clean_amount = int(amount_vnd)
    except (TypeError, ValueError) as exc:
        raise SalesToolError(
            status_code=422,
            code="INVALID_AMOUNT_VND",
            detail="Số tiền giao dịch (amount_vnd) không hợp lệ.",
        ) from exc
    if clean_amount <= 0:
        raise SalesToolError(
            status_code=422,
            code="INVALID_AMOUNT_VND",
            detail="Số tiền giao dịch (amount_vnd) phải > 0.",
        )

    clean_memo = str(memo or "").strip()[:1000]
    clean_bank_code = str(bank_code or "").strip().upper()[:32]
    clean_bank_acc = str(bank_account_no or "").strip()[:64]
    parsed_sku = parse_deposit_memo_sku(clean_memo)
    raw_json = json.dumps(raw_payload or {}, ensure_ascii=False)[:4000]
    now_utc = utcnow()

    # 1. Duplicate external_tx_id check -> always route to ACCOUNTING_QUEUE
    existing_tx = (
        db.query(DepositReconciliation)
        .filter(DepositReconciliation.external_tx_id == clean_tx_id)
        .order_by(DepositReconciliation.created_at.asc())
        .first()
    )
    if existing_tx is not None:
        dup_row = DepositReconciliation(
            id=f"dep_{uuid.uuid4().hex[:16]}",
            external_tx_id=clean_tx_id,
            bank_code=clean_bank_code,
            bank_account_no=clean_bank_acc,
            amount_vnd=clean_amount,
            memo_raw=clean_memo,
            parsed_sku=parsed_sku,
            conversation_id=existing_tx.conversation_id,
            account_id=existing_tx.account_id,
            status="ACCOUNTING_QUEUE",
            queue_reason="DUPLICATE_TX",
            auto_notified_customer=False,
            review_note=f"Trùng mã giao dịch với {existing_tx.id}",
            raw_payload_json=raw_json,
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(dup_row)
        _audit_sales_action(
            db,
            actor="vietqr_webhook",
            action="DEPOSIT_DUPLICATE_QUEUED",
            account_id=existing_tx.account_id or "system",
            entity_type="deposit_reconciliation",
            entity_id=dup_row.id,
            detail={
                "external_tx_id": clean_tx_id,
                "duplicate_of": existing_tx.id,
                "amount_vnd": clean_amount,
                "auto_notified_customer": False,
            },
        )
        if dup_row.conversation_id and dup_row.account_id:
            record_desk_sync_event(
                db,
                event_type="deposit_reconciliation_updated",
                conversation_id=dup_row.conversation_id,
                account_id=dup_row.account_id,
                payload={"reconciliation_id": dup_row.id, "status": dup_row.status, "queue_reason": dup_row.queue_reason},
            )
        db.commit()
        return serialize_deposit_reconciliation(dup_row, can_view_phone=True)

    # 2. Match against active SalesOrderDraft rows by `COC <SKU>`
    status = "ACCOUNTING_QUEUE"
    queue_reason = ""
    matched_draft_id: str | None = None
    matched_reservation_id: str | None = None
    conv_id: str | None = None
    account_id: str | None = None
    expected_amount: int | None = None
    candidate_ids: list[str] = []

    if not parsed_sku:
        queue_reason = "MISSING_MEMO_CODE"
    else:
        candidates = (
            db.query(SalesOrderDraft)
            .filter(
                SalesOrderDraft.sku == parsed_sku,
                SalesOrderDraft.status.in_(("DRAFT", "CONFIRMED_LOCAL")),
                SalesOrderDraft.deposit_vnd > 0,
            )
            .order_by(SalesOrderDraft.updated_at.desc())
            .all()
        )
        if not candidates:
            queue_reason = "NO_MATCHING_DRAFT"
        elif len(candidates) > 1:
            queue_reason = "MULTIPLE_CANDIDATES"
            candidate_ids = [c.id for c in candidates]
        else:
            cand = candidates[0]
            matched_draft_id = cand.id
            conv_id = cand.conversation_id
            account_id = cand.account_id
            expected_amount = int(cand.deposit_vnd or 0)
            if clean_amount != expected_amount:
                queue_reason = "WRONG_AMOUNT"
            else:
                status = "MATCHED_PENDING_REVIEW"
                active_res = (
                    db.query(SalesSerialReservation)
                    .filter(
                        SalesSerialReservation.order_draft_id == cand.id,
                        SalesSerialReservation.status == "ACTIVE",
                    )
                    .order_by(SalesSerialReservation.created_at.desc())
                    .first()
                )
                if active_res is not None:
                    matched_reservation_id = active_res.id

    row = DepositReconciliation(
        id=f"dep_{uuid.uuid4().hex[:16]}",
        external_tx_id=clean_tx_id,
        bank_code=clean_bank_code,
        bank_account_no=clean_bank_acc,
        amount_vnd=clean_amount,
        memo_raw=clean_memo,
        parsed_sku=parsed_sku,
        matched_order_draft_id=matched_draft_id,
        matched_reservation_id=matched_reservation_id,
        conversation_id=conv_id,
        account_id=account_id,
        status=status,
        queue_reason=queue_reason,
        expected_amount_vnd=expected_amount,
        candidate_draft_ids_json=json.dumps(candidate_ids, ensure_ascii=False),
        auto_notified_customer=False,
        raw_payload_json=raw_json,
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(row)
    _audit_sales_action(
        db,
        actor="vietqr_webhook",
        action="DEPOSIT_WEBHOOK_INGESTED",
        account_id=account_id or "system",
        entity_type="deposit_reconciliation",
        entity_id=row.id,
        detail={
            "external_tx_id": clean_tx_id,
            "amount_vnd": clean_amount,
            "expected_amount_vnd": expected_amount,
            "parsed_sku": parsed_sku,
            "status": status,
            "queue_reason": queue_reason,
            "matched_order_draft_id": matched_draft_id,
            "auto_notified_customer": False,
        },
    )
    if conv_id and account_id:
        record_desk_sync_event(
            db,
            event_type="deposit_reconciliation_updated",
            conversation_id=conv_id,
            account_id=account_id,
            payload={
                "reconciliation_id": row.id,
                "status": row.status,
                "queue_reason": row.queue_reason,
            },
        )
    db.commit()
    return serialize_deposit_reconciliation(row, can_view_phone=True)


def list_deposit_reconciliations(
    db: Session,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    ensure_desk_sync_tables(db)
    q = db.query(DepositReconciliation)
    clean_status = str(status or "").strip().upper()
    if clean_status:
        if clean_status not in VALID_DEPOSIT_STATUSES:
            raise SalesToolError(
                status_code=422,
                code="INVALID_DEPOSIT_STATUS",
                detail=f"Trạng thái đối soát cọc không hợp lệ: {clean_status}.",
            )
        q = q.filter(DepositReconciliation.status == clean_status)
    rows = q.order_by(DepositReconciliation.created_at.desc()).limit(max(1, min(int(limit), 500))).all()
    return [serialize_deposit_reconciliation(r, can_view_phone=True) for r in rows]


def review_deposit_reconciliation(
    db: Session,
    *,
    reconciliation_id: str,
    decision: str,
    actor: str,
    note: str = "",
) -> dict[str, Any]:
    """Explicit Owner/Accounting decision (`CONFIRMED` or `REJECTED`). Never auto-messages customer."""
    ensure_desk_sync_tables(db)
    clean_decision = str(decision or "").strip().upper()
    if clean_decision not in {"CONFIRMED", "REJECTED"}:
        raise SalesToolError(
            status_code=422,
            code="INVALID_REVIEW_DECISION",
            detail="Quyết định đối soát chỉ chấp nhận CONFIRMED hoặc REJECTED.",
        )
    row = db.get(DepositReconciliation, reconciliation_id, with_for_update=True)
    if row is None:
        raise SalesToolError(
            status_code=404,
            code="DEPOSIT_RECORD_NOT_FOUND",
            detail="Không tìm thấy bản ghi đối soát cọc.",
        )
    if row.status not in {"MATCHED_PENDING_REVIEW", "ACCOUNTING_QUEUE"}:
        raise SalesToolError(
            status_code=409,
            code="DEPOSIT_ALREADY_REVIEWED",
            detail=f"Bản ghi đối soát đã ở trạng thái cuối ({row.status}).",
        )
    now_utc = utcnow()
    # SQLite ignores FOR UPDATE. Only the transaction that consumed the
    # pending state may write the decision, audit and optional sync event.
    updated = db.scalar(
        update(DepositReconciliation)
        .where(
            DepositReconciliation.id == reconciliation_id,
            DepositReconciliation.account_id == row.account_id,
            DepositReconciliation.conversation_id == row.conversation_id,
            DepositReconciliation.status == row.status,
        )
        .values(
            status=clean_decision,
            reviewed_by=(actor or "owner")[:64],
            reviewed_at=now_utc,
            review_note=(note or "").strip()[:1000],
            updated_at=now_utc,
        )
        .returning(DepositReconciliation)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if updated is None:
        db.rollback()
        raise SalesToolError(
            status_code=409, code="DEPOSIT_ALREADY_REVIEWED",
            detail="Bản ghi đối soát đã thay đổi. Vui lòng tải lại.",
        )
    row = updated
    _audit_sales_action(
        db,
        actor=row.reviewed_by,
        action="DEPOSIT_REVIEWED",
        account_id=row.account_id or "system",
        entity_type="deposit_reconciliation",
        entity_id=row.id,
        detail={
            "external_tx_id": row.external_tx_id,
            "decision": clean_decision,
            "review_note": row.review_note,
            "auto_notified_customer": False,
        },
    )
    if row.conversation_id and row.account_id:
        record_desk_sync_event(
            db,
            event_type="deposit_reconciliation_updated",
            conversation_id=row.conversation_id,
            account_id=row.account_id,
            payload={"reconciliation_id": row.id, "status": row.status},
        )
    db.commit()
    return serialize_deposit_reconciliation(row, can_view_phone=True)


# ==================== P1.3: Shipments & COD Reconciliation ====================


def serialize_shipment(
    row: SalesShipment,
    *,
    can_view_phone: bool = True,
) -> dict[str, Any]:
    phone_val = row.recipient_phone
    addr_val = row.delivery_address or ""
    note_val = row.note or ""
    event_val = row.last_carrier_event or ""
    if not can_view_phone:
        phone_val = mask_phone_numbers(phone_val) if phone_val else None
        addr_val = mask_phone_numbers(addr_val)
        note_val = mask_phone_numbers(note_val)
        event_val = mask_phone_numbers(event_val)
    return {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "account_id": row.account_id,
        "order_draft_id": row.order_draft_id,
        "serial_reservation_id": row.serial_reservation_id,
        "sku": row.sku,
        "carrier": row.carrier,
        "tracking_code": row.tracking_code or "",
        "recipient_name": row.recipient_name or "",
        "recipient_phone": phone_val,
        "delivery_address": addr_val,
        "declared_value_vnd": int(row.declared_value_vnd or 0),
        "confirmed_deposit_vnd": int(row.confirmed_deposit_vnd or 0),
        "cod_amount_vnd": int(row.cod_amount_vnd or 0),
        "shipping_fee_vnd": int(row.shipping_fee_vnd or 0),
        "status": row.status,
        "cod_status": row.cod_status,
        "remote_sync_status": row.remote_sync_status or LOCAL_ONLY_REMOTE_STATUS,
        "auto_notified_customer": bool(row.auto_notified_customer),
        "delivery_attempts": int(row.delivery_attempts or 0),
        "last_carrier_event": event_val,
        "note": note_val,
        "version": int(row.version or 1),
        "created_by_user_id": row.created_by_user_id,
        "created_by_display_name": row.created_by_display_name,
        "cod_reconciled_by": row.cod_reconciled_by,
        "cod_reconciled_at": format_utc_iso_timestamp(_as_utc(row.cod_reconciled_at)) if row.cod_reconciled_at else None,
        "created_at": format_utc_iso_timestamp(_as_utc(row.created_at)),
        "updated_at": format_utc_iso_timestamp(_as_utc(row.updated_at)),
    }


def create_sales_shipment(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    order_draft_id: str,
    carrier: str,
    tracking_code: str = "",
    shipping_fee_vnd: int = 0,
    note: str = "",
    idempotency_key: str = "",
    expected_account_id: str | None = None,
    expected_assignment_version: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a local shipment with deterministic COD = declared - CONFIRMED deposits."""
    ensure_desk_sync_tables(db)
    if principal.account_scope_restricted and not principal.can_access_account(conv.account_id):
        raise SalesToolError(
            status_code=403,
            code="ACCOUNT_FORBIDDEN",
            detail="Không có quyền tạo vận đơn trên tài khoản nguồn này.",
        )
    _require_customer_thread(db, conv)
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=True,
    )

    clean_carrier = str(carrier or "").strip().upper()
    if clean_carrier not in VALID_SHIPMENT_CARRIERS:
        raise SalesToolError(
            status_code=422,
            code="INVALID_CARRIER",
            detail=f"Đơn vị vận chuyển không hợp lệ: {clean_carrier}.",
        )
    clean_draft_id = str(order_draft_id or "").strip()
    if not clean_draft_id:
        raise SalesToolError(
            status_code=422,
            code="MISSING_ORDER_DRAFT_ID",
            detail="Thiếu mã đơn nháp (order_draft_id).",
        )
    try:
        clean_fee = int(shipping_fee_vnd or 0)
    except (TypeError, ValueError) as exc:
        raise SalesToolError(
            status_code=422,
            code="INVALID_SHIPPING_FEE",
            detail="Phí vận chuyển không hợp lệ.",
        ) from exc
    if clean_fee < 0:
        raise SalesToolError(
            status_code=422,
            code="INVALID_SHIPPING_FEE",
            detail="Phí vận chuyển phải >= 0.",
        )

    clean_idem = (idempotency_key or "").strip() or None
    if clean_idem:
        if not _SAFE_IDEM_KEY_RE.fullmatch(clean_idem):
            raise SalesToolError(
                status_code=422,
                code="INVALID_IDEMPOTENCY_KEY",
                detail="Sai định dạng mã chống trùng (idempotency_key).",
            )
        existing = db.scalar(select(SalesShipment).where(SalesShipment.idempotency_key == clean_idem))
        if existing is not None:
            if existing.conversation_id == conv.id and existing.order_draft_id == clean_draft_id:
                return serialize_shipment(existing, can_view_phone=principal.has_permission("view_phone")), True
            raise SalesToolError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                detail="Mã chống trùng vận đơn đã dùng cho hội thoại hoặc đơn nháp khác.",
            )

    draft = db.get(SalesOrderDraft, clean_draft_id)
    if draft is None:
        raise SalesToolError(status_code=404, code="DRAFT_NOT_FOUND", detail="Không tìm thấy đơn nháp.")
    if draft.conversation_id != conv.id or draft.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Đơn nháp không thuộc hội thoại hoặc tài khoản nguồn này.",
        )
    if draft.status == "CANCELLED":
        raise SalesToolError(
            status_code=409,
            code="DRAFT_CANCELLED",
            detail="Không thể tạo vận đơn cho đơn nháp đã hủy.",
        )

    addr = (draft.delivery_address or "").strip()
    if clean_carrier != "SHOWROOM_PICKUP" and not addr:
        raise SalesToolError(
            status_code=422,
            code="DELIVERY_ADDRESS_REQUIRED",
            detail="Cần địa chỉ nhận hàng trong đơn nháp trước khi tạo vận đơn giao hàng.",
        )

    confirmed_rows = (
        db.query(DepositReconciliation)
        .filter(
            DepositReconciliation.matched_order_draft_id == draft.id,
            DepositReconciliation.status == "CONFIRMED",
        )
        .all()
    )
    confirmed_deposit_vnd = sum(int(d.amount_vnd or 0) for d in confirmed_rows)
    declared_value_vnd = int(draft.quoted_price_vnd or 0) * int(draft.quantity or 1)
    cod_amount_vnd = max(0, declared_value_vnd - confirmed_deposit_vnd)
    cod_status = "WAIVED" if cod_amount_vnd == 0 else "UNCOLLECTED"

    active_res = (
        db.query(SalesSerialReservation)
        .filter(
            SalesSerialReservation.order_draft_id == draft.id,
            SalesSerialReservation.status == "ACTIVE",
        )
        .order_by(SalesSerialReservation.created_at.desc())
        .first()
    )

    now_utc = utcnow()
    row = SalesShipment(
        id=f"shp_{uuid.uuid4().hex[:16]}",
        conversation_id=conv.id,
        account_id=conv.account_id,
        order_draft_id=draft.id,
        serial_reservation_id=active_res.id if active_res else None,
        sku=draft.sku,
        carrier=clean_carrier,
        tracking_code=(tracking_code or "").strip()[:96],
        recipient_name=draft.customer_name or conv.customer_name or "",
        recipient_phone=draft.customer_phone,
        delivery_address=addr,
        declared_value_vnd=declared_value_vnd,
        confirmed_deposit_vnd=confirmed_deposit_vnd,
        cod_amount_vnd=cod_amount_vnd,
        shipping_fee_vnd=clean_fee,
        status="CREATED_LOCAL",
        cod_status=cod_status,
        remote_sync_status=LOCAL_ONLY_REMOTE_STATUS,
        idempotency_key=clean_idem,
        auto_notified_customer=False,
        delivery_attempts=0,
        last_carrier_event="",
        note=(note or "").strip()[:1000],
        version=1,
        created_by_user_id=principal.user_id,
        created_by_display_name=principal.display_name,
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(row)
    try:
        db.flush()
        _audit_sales_action(
            db,
            actor=principal.username,
            action="SHIPMENT_CREATED_LOCAL",
            account_id=conv.account_id,
            entity_type="sales_shipment",
            entity_id=row.id,
            detail={
                "conversation_id": conv.id,
                "order_draft_id": draft.id,
                "carrier": clean_carrier,
                "declared_value_vnd": declared_value_vnd,
                "confirmed_deposit_vnd": confirmed_deposit_vnd,
                "cod_amount_vnd": cod_amount_vnd,
                "serial_reservation_id": row.serial_reservation_id,
                "auto_notified_customer": False,
                "actor_user_id": principal.user_id,
            },
        )
        record_desk_sync_event(
            db,
            event_type="shipment_updated",
            conversation_id=conv.id,
            account_id=conv.account_id,
            payload={"shipment_id": row.id, "status": row.status, "cod_status": row.cod_status},
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        if clean_idem:
            reloaded = db.scalar(select(SalesShipment).where(SalesShipment.idempotency_key == clean_idem))
            if reloaded is not None and reloaded.conversation_id == conv.id and reloaded.order_draft_id == clean_draft_id:
                return serialize_shipment(reloaded, can_view_phone=principal.has_permission("view_phone")), True
        raise SalesToolError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            detail="Xung đột mã chống trùng khi tạo vận đơn.",
        )

    return serialize_shipment(row, can_view_phone=principal.has_permission("view_phone")), False


def ingest_carrier_shipment_event(
    db: Session,
    *,
    tracking_code: str,
    status: str,
    carrier_event: str = "",
    cod_collected: bool = False,
) -> dict[str, Any]:
    """Ingest a signed carrier webhook event.

    Hard docs/68 invariants:
    - NEVER labels/tags/blacklists customers on FAILED_DELIVERY or RETURNED.
    - NEVER auto-notifies customers (`auto_notified_customer` remains False).
    - COD collection transitions to `COLLECTED_PENDING_RECONCILE`, requiring Owner reconciliation.
    """
    ensure_desk_sync_tables(db)
    clean_tracking = str(tracking_code or "").strip()[:96]
    if not clean_tracking:
        raise SalesToolError(
            status_code=422,
            code="MISSING_TRACKING_CODE",
            detail="Thiếu mã vận đơn (tracking_code).",
        )
    clean_status = str(status or "").strip().upper()
    if clean_status not in VALID_SHIPMENT_STATUSES:
        raise SalesToolError(
            status_code=422,
            code="INVALID_SHIPMENT_STATUS",
            detail=f"Trạng thái vận đơn không hợp lệ: {clean_status}.",
        )
    row = (
        db.query(SalesShipment)
        .filter(SalesShipment.tracking_code == clean_tracking)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if row is None:
        raise SalesToolError(
            status_code=404,
            code="SHIPMENT_NOT_FOUND",
            detail=f"Không tìm thấy vận đơn với mã tracking {clean_tracking}.",
        )
    # Carrier events update the current row, never a previously read COD
    # snapshot. Concurrent deliveries must not undo a manual reconciliation.
    changes: dict[str, Any] = {
        "status": clean_status,
        "last_carrier_event": (carrier_event or clean_status).strip()[:240],
        "version": SalesShipment.version + 1,
        "updated_at": utcnow(),
    }
    if clean_status == "FAILED_DELIVERY":
        changes["delivery_attempts"] = SalesShipment.delivery_attempts + 1
    if clean_status == "DELIVERED" and cod_collected:
        changes["cod_status"] = case(
            (
                (SalesShipment.cod_status == "UNCOLLECTED") & (SalesShipment.cod_amount_vnd > 0),
                "COLLECTED_PENDING_RECONCILE",
            ),
            else_=SalesShipment.cod_status,
        )
    row = db.scalar(
        update(SalesShipment)
        .where(
            SalesShipment.id == row.id,
            SalesShipment.tracking_code == clean_tracking,
            SalesShipment.account_id == row.account_id,
            SalesShipment.conversation_id == row.conversation_id,
        )
        .values(**changes)
        .returning(SalesShipment)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if row is None:
        db.rollback()
        raise SalesToolError(
            status_code=409, code="SHIPMENT_VERSION_CONFLICT",
            detail="Nguồn vận đơn đã thay đổi. Vui lòng kiểm tra lại.",
        )

    _audit_sales_action(
        db,
        actor="carrier_webhook",
        action="CARRIER_SHIPMENT_EVENT_INGESTED",
        account_id=row.account_id,
        entity_type="sales_shipment",
        entity_id=row.id,
        detail={
            "tracking_code": clean_tracking,
            "status": row.status,
            "version": row.version,
            "cod_status": row.cod_status,
            "delivery_attempts": int(row.delivery_attempts or 0),
            "auto_notified_customer": False,
        },
    )
    record_desk_sync_event(
        db,
        event_type="shipment_updated",
        conversation_id=row.conversation_id,
        account_id=row.account_id,
        payload={"shipment_id": row.id, "status": row.status, "cod_status": row.cod_status, "version": row.version},
    )
    response = serialize_shipment(row, can_view_phone=True)
    db.commit()
    return response


def list_sales_shipments(
    db: Session,
    *,
    status: str | None = None,
    cod_status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    ensure_desk_sync_tables(db)
    q = db.query(SalesShipment)
    clean_st = str(status or "").strip().upper()
    if clean_st:
        if clean_st not in VALID_SHIPMENT_STATUSES:
            raise SalesToolError(
                status_code=422,
                code="INVALID_SHIPMENT_STATUS",
                detail=f"Trạng thái vận đơn không hợp lệ: {clean_st}.",
            )
        q = q.filter(SalesShipment.status == clean_st)
    clean_cod = str(cod_status or "").strip().upper()
    if clean_cod:
        if clean_cod not in VALID_COD_STATUSES:
            raise SalesToolError(
                status_code=422,
                code="INVALID_COD_STATUS",
                detail=f"Trạng thái COD không hợp lệ: {clean_cod}.",
            )
        q = q.filter(SalesShipment.cod_status == clean_cod)
    rows = q.order_by(SalesShipment.updated_at.desc()).limit(max(1, min(int(limit), 500))).all()
    return [serialize_shipment(r, can_view_phone=True) for r in rows]


def reconcile_shipment_cod(
    db: Session,
    *,
    shipment_id: str,
    actor: str,
    note: str = "",
) -> dict[str, Any]:
    """Master/Owner explicitly reconciles collected COD into shop ledger."""
    ensure_desk_sync_tables(db)
    row = db.get(SalesShipment, shipment_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise SalesToolError(
            status_code=404,
            code="SHIPMENT_NOT_FOUND",
            detail="Không tìm thấy vận đơn.",
        )
    if row.cod_status != "COLLECTED_PENDING_RECONCILE":
        raise SalesToolError(
            status_code=409,
            code="COD_NOT_PENDING_RECONCILE",
            detail=f"COD của vận đơn đang ở trạng thái {row.cod_status}, không thể đối soát.",
        )
    now_utc = utcnow()
    next_note = row.note
    if (note or "").strip():
        next_note = (f"{row.note} | Đối soát COD: {note.strip()}" if row.note else f"Đối soát COD: {note.strip()}")[:1000]
    updated = db.scalar(
        update(SalesShipment)
        .where(
            SalesShipment.id == shipment_id,
            SalesShipment.account_id == row.account_id,
            SalesShipment.conversation_id == row.conversation_id,
            SalesShipment.cod_status == "COLLECTED_PENDING_RECONCILE",
            SalesShipment.version == row.version,
        )
        .values(
            cod_status="RECONCILED",
            cod_reconciled_by=(actor or "owner")[:64],
            cod_reconciled_at=now_utc,
            note=next_note,
            version=SalesShipment.version + 1,
            updated_at=now_utc,
        )
        .returning(SalesShipment)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if updated is None:
        current_cod = db.scalar(
            select(SalesShipment.cod_status).where(
                SalesShipment.id == shipment_id,
                SalesShipment.account_id == row.account_id,
                SalesShipment.conversation_id == row.conversation_id,
            )
        )
        db.rollback()
        raise SalesToolError(
            status_code=409,
            code="COD_NOT_PENDING_RECONCILE" if current_cod == "RECONCILED" else "SHIPMENT_VERSION_CONFLICT",
            detail="Vận đơn đã thay đổi. Vui lòng tải lại trước khi đối soát COD.",
        )
    row = updated

    _audit_sales_action(
        db,
        actor=row.cod_reconciled_by,
        action="SHIPMENT_COD_RECONCILED",
        account_id=row.account_id,
        entity_type="sales_shipment",
        entity_id=row.id,
        detail={
            "tracking_code": row.tracking_code,
            "status": row.status,
            "version": row.version,
            "cod_amount_vnd": int(row.cod_amount_vnd or 0),
            "cod_status": row.cod_status,
            "auto_notified_customer": False,
        },
    )
    record_desk_sync_event(
        db,
        event_type="shipment_updated",
        conversation_id=row.conversation_id,
        account_id=row.account_id,
        payload={"shipment_id": row.id, "status": row.status, "cod_status": row.cod_status, "version": row.version},
    )
    response = serialize_shipment(row, can_view_phone=True)
    db.commit()
    return response


# ==================== P2.1: Channel Reply Policy Window & Capabilities ====================


def compute_channel_reply_policy(
    db: Session,
    conv: Conversation,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute honest outbound reply window & verified capabilities for a conversation's channel."""
    now_utc = _as_utc(now) or utcnow()
    channel = str(conv.channel_type or "").strip().upper()
    last_inbound = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc())
        .first()
    )
    last_inbound_utc = _as_utc(last_inbound.created_at) if last_inbound is not None else None

    if channel == "TIKTOK":
        return {
            "channel_type": channel,
            "can_send_outbound": False,
            "reply_window_status": "READ_ONLY_UNTIL_APPROVED",
            "window_expires_at": None,
            "remaining_seconds": None,
            "policy_label": "TikTok: chỉ nhận (chưa mở quyền gửi)",
            "capabilities": {
                "send_text": False,
                "send_image": False,
                "send_video": False,
                "max_video_mb": 0,
                "quote_reply": False,
                "reaction": False,
                "recall": False,
            },
        }

    if channel == "FANPAGE":
        caps = {
            "send_text": True,
            "send_image": True,
            "send_video": True,
            "max_video_mb": 25,
            "quote_reply": False,
            "reaction": False,
            "recall": False,
        }
        if last_inbound_utc is None:
            return {
                "channel_type": channel,
                "can_send_outbound": False,
                "reply_window_status": "NO_INBOUND_YET",
                "window_expires_at": None,
                "remaining_seconds": 0,
                "policy_label": "Fanpage: chưa có tin nhắn khách (ngoài cửa sổ 24h)",
                "capabilities": caps,
            }
        expires_at = last_inbound_utc + timedelta(hours=24)
        remaining = int((expires_at - now_utc).total_seconds())
        if remaining <= 0:
            return {
                "channel_type": channel,
                "can_send_outbound": False,
                "reply_window_status": "EXPIRED_24H_WINDOW",
                "window_expires_at": format_utc_iso_timestamp(expires_at),
                "remaining_seconds": 0,
                "policy_label": "Fanpage: đã hết cửa sổ phản hồi 24h",
                "capabilities": caps,
            }
        if remaining <= 7200:
            return {
                "channel_type": channel,
                "can_send_outbound": True,
                "reply_window_status": "CLOSING_SOON",
                "window_expires_at": format_utc_iso_timestamp(expires_at),
                "remaining_seconds": remaining,
                "policy_label": f"Fanpage: sắp hết hạn 24h (còn {max(1, remaining // 60)} phút)",
                "capabilities": caps,
            }
        return {
            "channel_type": channel,
            "can_send_outbound": True,
            "reply_window_status": "OPEN_24H",
            "window_expires_at": format_utc_iso_timestamp(expires_at),
            "remaining_seconds": remaining,
            "policy_label": f"Fanpage: trong cửa sổ 24h (còn {max(1, remaining // 3600)} giờ)",
            "capabilities": caps,
        }

    return {
        "channel_type": channel or "UNKNOWN",
        "can_send_outbound": True,
        "reply_window_status": "OPEN_SESSION",
        "window_expires_at": None,
        "remaining_seconds": None,
        "policy_label": f"{channel or 'Kênh'}: mở phản hồi phiên hiện tại",
        "capabilities": {
            "send_text": True,
            "send_image": True,
            "send_video": False,
            "max_video_mb": 0,
            "quote_reply": False,
            "reaction": False,
            "recall": False,
        },
    }
