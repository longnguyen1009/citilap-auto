"""Feature #5: Sale Copilot Tools (/compare, /installment, /tradein) — Deterministic Catalog Math & Consultation."""
from __future__ import annotations

from typing import Any

from app.autosale.brand_policy import CITILAP_BRAND
from app.catalog.adapter import CatalogAdapter, CatalogItem, CatalogStatus
from app.config import settings


def _fmt_vnd(amount: int) -> str:
    return f"{int(amount):,}đ".replace(",", ".")


def _get_verified_sellable_item(
    catalog_adapter: CatalogAdapter,
    sku: str,
) -> tuple[CatalogItem | None, str | None]:
    """Prepare catalog snapshot and require fresh, existing, CON_HANG item before quoting."""
    snap = catalog_adapter.prepare_snapshot()
    if snap is None or catalog_adapter.is_stale():
        detail = catalog_adapter.last_refresh_error
        err = f"CATALOG_STALE:{detail}" if detail else "CATALOG_STALE"
        return None, err
    clean_sku = (sku or "").strip()
    if not clean_sku:
        return None, "SKU_NOT_FOUND:"
    item = snap.items_by_sku.get(clean_sku)
    if item is None:
        return None, f"SKU_NOT_FOUND:{clean_sku}"
    if item.status != CatalogStatus.CON_HANG.value:
        return None, f"SKU_NOT_SELLABLE:{clean_sku}:{item.status}"
    return item, None


def compare_skus(
    catalog_adapter: CatalogAdapter,
    *,
    sku_a: str,
    sku_b: str,
) -> dict[str, Any]:
    """Compare two `CON_HANG` laptops side-by-side using verified Catalog specs & price."""
    item_a, err_a = _get_verified_sellable_item(catalog_adapter, sku_a)
    if item_a is None:
        return {"ok": False, "error": err_a}
    item_b, err_b = _get_verified_sellable_item(catalog_adapter, sku_b)
    if item_b is None:
        return {"ok": False, "error": err_b}

    price_diff = item_a.price_vnd - item_b.price_vnd
    cheaper = item_a if price_diff <= 0 else item_b
    abs_diff = abs(price_diff)

    batt_a = item_a.battery_test or "Chưa có dữ liệu test pin (Sale sẽ kiểm tra thực tế)"
    batt_b = item_b.battery_test or "Chưa có dữ liệu test pin (Sale sẽ kiểm tra thực tế)"

    summary_text = (
        f"So sánh nhanh 2 mẫu sẵn hàng tại CitiLap:\n"
        f"1️⃣ {item_a.model_name} ({item_a.sku}): {_fmt_vnd(item_a.price_vnd)}\n"
        f"   • Cấu hình: {item_a.specs_summary}\n"
        f"   • Pin: {batt_a}\n"
        f"2️⃣ {item_b.model_name} ({item_b.sku}): {_fmt_vnd(item_b.price_vnd)}\n"
        f"   • Cấu hình: {item_b.specs_summary}\n"
        f"   • Pin: {batt_b}\n"
        f"👉 Chênh lệch giá: {_fmt_vnd(abs_diff)} ({cheaper.model_name} tiết kiệm hơn). "
        f"Cả 2 đều áp dụng chính sách CitiLap: 1 đổi 1 trong 7 ngày, bảo hành tiêu chuẩn 3–6 tháng (tùy chọn mở rộng 12 tháng), "
        f"ship COD đồng kiểm toàn quốc (Showroom HN: 23/40 Tạ Quang Bửu · Hotline {CITILAP_BRAND['hotline_hn']}). "
        f"Anh/chị ưu tiên hiệu năng hay tiết kiệm để em chốt mẫu chuẩn nhất ạ?"
    )

    return {
        "ok": True,
        "item_a": {
            "sku": item_a.sku,
            "model_name": item_a.model_name,
            "price_vnd": item_a.price_vnd,
            "specs_summary": item_a.specs_summary,
            "battery_test": item_a.battery_test,
            "status": item_a.status,
        },
        "item_b": {
            "sku": item_b.sku,
            "model_name": item_b.model_name,
            "price_vnd": item_b.price_vnd,
            "specs_summary": item_b.specs_summary,
            "battery_test": item_b.battery_test,
            "status": item_b.status,
        },
        "price_diff_vnd": abs_diff,
        "cheaper_sku": cheaper.sku,
        "copy_text": summary_text,
    }


def calculate_installment(
    catalog_adapter: CatalogAdapter,
    *,
    sku: str,
    down_payment_pct: int = 20,
    monthly_fee_rate: float | None = None,
    terms: tuple[int, ...] = (3, 6, 9, 12),
) -> dict[str, Any]:
    """
    100% deterministic Python installment calculation (never delegated to LLM arithmetic).
    """
    item, err = _get_verified_sellable_item(catalog_adapter, sku)
    if item is None:
        return {"ok": False, "error": err}

    pct = max(0, min(80, int(down_payment_pct)))
    rate = float(settings.installment_monthly_fee_rate if monthly_fee_rate is None else monthly_fee_rate)
    price = int(item.price_vnd)
    down_payment = int(round(price * pct / 100.0))
    principal = max(0, price - down_payment)

    plans: list[dict[str, Any]] = []
    lines = [
        f"Bảng tính trả góp mẫu {item.model_name} (giá {_fmt_vnd(price)}):",
        f"• Trả trước {pct}%: {_fmt_vnd(down_payment)} (góp phần còn lại: {_fmt_vnd(principal)})",
    ]
    for m in terms:
        if m <= 0:
            continue
        total_payable = int(round(principal * (1.0 + rate * m)))
        per_month = int(round(total_payable / m))
        plans.append(
            {
                "months": m,
                "monthly_vnd": per_month,
                "total_payable_vnd": total_payable,
            }
        )
        lines.append(f"• Kỳ hạn {m} tháng: ~{_fmt_vnd(per_month)} / tháng")

    lines.append(
        f"Lưu ý: {CITILAP_BRAND['installment']['disclaimer']} "
        f"(Hotline/Zalo tư vấn nhanh: {CITILAP_BRAND['hotline_hn']} — citilap.vn)."
    )

    return {
        "ok": True,
        "sku": item.sku,
        "model_name": item.model_name,
        "price_vnd": price,
        "down_payment_pct": pct,
        "down_payment_vnd": down_payment,
        "principal_vnd": principal,
        "monthly_fee_rate": rate,
        "plans": plans,
        "copy_text": "\n".join(lines),
    }


def estimate_tradein(
    *,
    model_name: str,
    cpu_tier: str = "i5_gen10",  # i3 | i5_gen8 | i5_gen10 | i5_gen12 | i7_gen10 | i7_gen12 | mac_m1 | gaming_rtx
    ram_gb: int = 8,
    ssd_gb: int = 256,
    condition: str = "GOOD",  # LIKE_NEW | GOOD | FAIR | NEEDS_REPAIR
    target_sku: str | None = None,
    catalog_adapter: CatalogAdapter | None = None,
) -> dict[str, Any]:
    """
    Truth-grounded trade-in intake helper.
    Without an owner-approved trade-in pricing table, never fabricates a hardcoded buyback range
    or top-up amount; returns `manual_valuation_required=True` with null estimates and intake
    checklist, while still validating `target_sku` against CatalogAdapter when supplied.
    """
    target_model: str | None = None
    target_price: int | None = None
    clean_target = (target_sku or "").strip() or None

    if clean_target and catalog_adapter is not None:
        item, err = _get_verified_sellable_item(catalog_adapter, clean_target)
        if item is None:
            return {"ok": False, "error": err}
        target_model = item.model_name
        target_price = item.price_vnd

    lines = [
        f"Tiếp nhận yêu cầu thu cũ đổi mới cho máy {model_name} (CPU {cpu_tier} / RAM {ram_gb}GB / SSD {ssd_gb}GB, ngoại hình {condition}):",
        "• Giá thu cũ cần chuyên viên CitiLap định giá thủ công theo tình trạng thực tế (chưa có bảng giá thu tự động).",
    ]
    if target_model and target_price is not None:
        lines.append(
            f"• Máy mục tiêu lên đời: {target_model} ({clean_target}) — giá bán hiện tại {_fmt_vnd(target_price)} (sẵn hàng). "
            f"Số tiền bù sẽ được báo chính xác sau khi kỹ thuật viên định giá máy cũ."
        )
    lines.append(
        "• Anh/chị vui lòng gửi giúp em: (1) ảnh ngoại hình + màn hình, (2) cấu hình chi tiết & tình trạng pin/sạc, "
        "(3) thông tin sửa chữa/lỗi (nếu có) để Sale báo giá thu chuẩn nhất ạ!"
    )

    return {
        "ok": True,
        "manual_valuation_required": True,
        "model_name": model_name,
        "estimated_min_vnd": None,
        "estimated_max_vnd": None,
        "target_sku": clean_target,
        "target_model": target_model,
        "target_price_vnd": target_price,
        "topup_min_vnd": None,
        "topup_max_vnd": None,
        "copy_text": "\n".join(lines),
    }
