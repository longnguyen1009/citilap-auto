"""Feature #5: Sale Copilot Tools (/compare, /installment, /tradein) — Deterministic Catalog Math & Consultation."""
from __future__ import annotations

from typing import Any

from app.autosale.brand_policy import CITILAP_BRAND
from app.catalog.adapter import CatalogAdapter
from app.config import settings


def _fmt_vnd(amount: int) -> str:
    return f"{int(amount):,}đ".replace(",", ".")


def compare_skus(
    catalog_adapter: CatalogAdapter,
    *,
    sku_a: str,
    sku_b: str,
) -> dict[str, Any]:
    """Compare two `CON_HANG` laptops side-by-side using verified Catalog specs & price."""
    snap = catalog_adapter.get_snapshot()
    item_a = snap.items_by_sku.get(sku_a.strip())
    item_b = snap.items_by_sku.get(sku_b.strip())
    if item_a is None or item_b is None:
        missing = [s for s, it in ((sku_a, item_a), (sku_b, item_b)) if it is None]
        return {"ok": False, "error": f"Không tìm thấy SKU trong kho: {', '.join(missing)}"}

    price_diff = item_a.price_vnd - item_b.price_vnd
    cheaper = item_a if price_diff <= 0 else item_b
    abs_diff = abs(price_diff)

    summary_text = (
        f"So sánh nhanh 2 mẫu sẵn hàng tại CitiLap:\n"
        f"1️⃣ {item_a.model_name} ({item_a.sku}): {_fmt_vnd(item_a.price_vnd)}\n"
        f"   • Cấu hình: {item_a.specs_summary}\n"
        f"   • Pin: {item_a.battery_test or 'Đã test kỹ tại shop'}\n"
        f"2️⃣ {item_b.model_name} ({item_b.sku}): {_fmt_vnd(item_b.price_vnd)}\n"
        f"   • Cấu hình: {item_b.specs_summary}\n"
        f"   • Pin: {item_b.battery_test or 'Đã test kỹ tại shop'}\n"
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
    snap = catalog_adapter.get_snapshot()
    item = snap.items_by_sku.get(sku.strip())
    if item is None:
        return {"ok": False, "error": f"Không tìm thấy SKU '{sku}' trong kho."}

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
    """Structured trade-in estimator returning valuation band + cash top-up if upgrading to target_sku."""
    base_map = {
        "i3": 2_500_000,
        "i5_gen8": 3_500_000,
        "i5_gen10": 5_000_000,
        "i5_gen12": 7_500_000,
        "i7_gen10": 6_500_000,
        "i7_gen12": 9_500_000,
        "mac_m1": 10_500_000,
        "gaming_rtx": 9_000_000,
    }
    cond_mult = {
        "LIKE_NEW": 1.12,
        "GOOD": 1.00,
        "FAIR": 0.85,
        "NEEDS_REPAIR": 0.65,
    }
    base = base_map.get(cpu_tier, 4_500_000)
    if ram_gb >= 16:
        base += 500_000
    if ssd_gb >= 512:
        base += 500_000

    est_mid = int(round(base * cond_mult.get(condition.upper(), 1.0) / 100_000) * 100_000)
    est_min = max(1_000_000, est_mid - 500_000)
    est_max = est_mid + 500_000

    topup_min: int | None = None
    topup_max: int | None = None
    target_model: str | None = None
    target_price: int | None = None

    if target_sku and catalog_adapter is not None:
        item = catalog_adapter.get_snapshot().items_by_sku.get(target_sku.strip())
        if item is not None:
            target_model = item.model_name
            target_price = item.price_vnd
            topup_min = max(0, item.price_vnd - est_max)
            topup_max = max(0, item.price_vnd - est_min)

    lines = [
        f"Ước tính thu cũ máy {model_name} (RAM {ram_gb}GB / SSD {ssd_gb}GB, ngoại hình {condition}):",
        f"• Khung giá thu dự kiến: {_fmt_vnd(est_min)} – {_fmt_vnd(est_max)} (kiểm tra thực tế tại shop để chốt giá tốt nhất).",
    ]
    if target_model and target_price is not None and topup_min is not None and topup_max is not None:
        lines.append(
            f"• Lên đời {target_model} ({_fmt_vnd(target_price)}): anh/chị dự kiến chỉ cần bù khoảng "
            f"{_fmt_vnd(topup_min)} – {_fmt_vnd(topup_max)} ạ!"
        )
    lines.append("Anh/chị chụp giúp em 2 tấm ảnh máy (mặt ngoài + màn hình) để em báo giá thu chuẩn nhất nhé!")

    return {
        "ok": True,
        "model_name": model_name,
        "estimated_min_vnd": est_min,
        "estimated_max_vnd": est_max,
        "target_sku": target_sku,
        "target_model": target_model,
        "target_price_vnd": target_price,
        "topup_min_vnd": topup_min,
        "topup_max_vnd": topup_max,
        "copy_text": "\n".join(lines),
    }
