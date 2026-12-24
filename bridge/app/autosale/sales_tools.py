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
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.autosale.brand_policy import CITILAP_BRAND
from app.autosale.copilot import calculate_installment, compare_skus
from app.autosale.identity_links import collect_verified_linked_conversations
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
    PostPurchaseCareSchedule,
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
LOCAL_ONLY_REMOTE_STATUS = "LOCAL_ONLY_NO_CONNECTOR"

_SAFE_IDEM_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")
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
        "location": appt.location,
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
        "created_by_display_name": appt.created_by_display_name,
        "updated_by_user_id": appt.updated_by_user_id,
        "updated_by_display_name": appt.updated_by_display_name,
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
    draft = SalesOrderDraft(
        id=f"orddraft_{uuid.uuid4().hex[:12]}",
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
    db.add(draft)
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
    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=False,
    )
    draft = db.get(SalesOrderDraft, draft_id, with_for_update=True)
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
    check_price = None if accept_updated_quote else (expected_price_vnd if expected_price_vnd is not None else int(draft.quoted_price_vnd) if target_sku == draft.sku else None)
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

    _ensure_source_and_lock(
        db,
        conv,
        principal,
        expected_account_id=expected_account_id,
        expected_assignment_version=expected_assignment_version,
        require_stop_all_clear=True,
    )

    # Lock target draft row first so concurrent PG16 transactions serialize cleanly.
    draft = db.get(SalesOrderDraft, draft_id, with_for_update=True)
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
    draft = db.get(SalesOrderDraft, draft_id, with_for_update=True)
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
    appt = db.get(SalesAppointment, appointment_id, with_for_update=True)
    if appt is None:
        raise SalesToolError(status_code=404, code="APPOINTMENT_NOT_FOUND", detail="Không tìm thấy lịch hẹn.")
    if appt.conversation_id != conv.id or appt.account_id != conv.account_id:
        raise SalesToolError(
            status_code=409,
            code="WRONG_SOURCE_THREAD",
            detail="Lịch hẹn không thuộc hội thoại hoặc tài khoản nguồn này.",
        )
    if int(appt.version) != int(expected_version):
        raise SalesToolError(
            status_code=409,
            code="APPOINTMENT_VERSION_CONFLICT",
            detail="Lịch hẹn đã thay đổi phiên bản. Vui lòng tải lại.",
            extra={"current_version": int(appt.version)},
        )
    if status is not None:
        clean_st = status.strip().upper()
        if clean_st not in VALID_APPOINTMENT_STATUSES:
            raise SalesToolError(
                status_code=422,
                code="INVALID_APPOINTMENT_STATUS",
                detail="Trạng thái lịch hẹn không hợp lệ (SCHEDULED | COMPLETED | CANCELLED).",
            )
        appt.status = clean_st
    if scheduled_at is not None:
        appt.scheduled_at = _parse_iso_datetime(scheduled_at)
    if location is not None:
        clean_loc = location.strip()[:160]
        if not clean_loc:
            raise SalesToolError(
                status_code=422, code="MISSING_LOCATION", detail="Địa điểm hẹn không được để trống."
            )
        appt.location = clean_loc
    if note is not None:
        appt.note = note.strip()[:1000]
    appt.version = int(appt.version) + 1
    appt.updated_by_user_id = principal.user_id
    appt.updated_by_display_name = principal.display_name
    appt.updated_at = utcnow()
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
        if allowed_accounts is None or d.account_id in allowed_accounts
    ]

    # 2. Internal appointments across authorized verified conversations
    appt_rows = (
        db.query(SalesAppointment)
        .filter(SalesAppointment.conversation_id.in_(authorized_conv_ids))
        .order_by(SalesAppointment.scheduled_at.asc())
        .limit(30)
        .all()
    )
    appointments = [
        serialize_appointment(a, can_view_phone=can_view_phone)
        for a in appt_rows
        if allowed_accounts is None or a.account_id in allowed_accounts
    ]

    # 3. Actual verified warranty records ONLY (never fabricate customer warranty when absent)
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
                "order_code": (c_row.order_code or "") if c_row else "",
                "sku": deal.sku or "",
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
                        "order_code": (c_row.order_code or "").strip(),
                        "sku": "",
                        "deal_value_vnd": 0,
                        "purchased_at": format_utc_iso_timestamp(c_row.created_at),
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
        care_schedules.append(
            {
                "id": care.id,
                "conversation_id": care.conversation_id,
                "account_id": care.account_id,
                "order_code": care.order_code or "",
                "sku": care.sku or "",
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
                    "order_code": aw.order_code or aw.order_key,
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

    return {
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "assignment_version": int(conv.handoff_version or 0),
        "assigned_user_id": assign.assigned_user_id if assign else None,
        "assigned_display_name": assign.assigned_display_name if assign else "",
        "stop_all": is_stop_all_enabled(db),
        "catalog_stale": catalog_stale,
        "catalog_snapshot_version": snap.snapshot_version if snap else "",
        "remote_order_connector": LOCAL_ONLY_REMOTE_STATUS,
        "order_drafts": drafts,
        "has_verified_warranty_records": bool(warranty_records or care_schedules),
        "warranty_records": warranty_records,
        "post_purchase_care": care_schedules,
        "shop_warranty_policy": CITILAP_BRAND["warranty"],
        "showrooms": CITILAP_BRAND.get("stores") or [],
        "appointments": appointments,
    }
