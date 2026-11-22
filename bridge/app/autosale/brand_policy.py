"""
CitiLap Official Brand Profile, Store Locations, Warranty, Shipping & Installment Policies.
Synced from canonical `citilap-web2-production/src/config/business-profile.ts` & `public/llms.txt` (citilap.vn).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import REPO_ROOT

CITILAP_LOGO_PNG_PATH: Path = REPO_ROOT / "assets" / "citilap-mark.png"
CITILAP_LOGO_SVG_PATH: Path = REPO_ROOT / "assets" / "citilap-logo.svg"

CITILAP_BRAND: dict[str, Any] = {
    "brand_name": "CitiLap",
    "website": "https://citilap.vn",
    "legal_entity": "HỘ KINH DOANH CITI LAP (MSĐK: 01D8053589)",
    "tagline": "CitiLap - Laptop - Công Nghệ - Cho cuộc sống tốt hơn",
    "motto": "Một chữ tín - Vạn niềm tin",
    "hotline_hn": "0899.188.186",
    "hotline_bn": "0842.044.999",
    "zalo_url": "https://zalo.me/0899188186",
    "email": "contact@citilap.vn",
    "support_hours": "09:00 – 20:00 (Thứ Hai – Thứ Bảy); Chủ nhật theo lịch hẹn trước",
    "locations": [
        {
            "id": "hanoi",
            "name": "CitiLap Hà Nội (Trụ sở chính)",
            "address": "Số 23/40 Tạ Quang Bửu, Phường Bạch Mai, Hà Nội",
            "phone": "0899.188.186",
            "freeship_note": "Miễn phí giao hàng bán kính 10km quanh showroom Hà Nội",
        },
        {
            "id": "bac-ninh",
            "name": "CitiLap Bắc Ninh",
            "address": "Số 40 Trần Hưng Đạo, Phường Võ Cường, TP. Bắc Ninh",
            "phone": "0842.044.999",
            "freeship_note": "Xem máy và mua trực tiếp tại showroom Bắc Ninh",
        },
    ],
    "warranty": {
        "new_laptop": "Bảo hành 6 tháng tiêu chuẩn CitiLap (tùy chọn mở rộng lên 12 tháng)",
        "used_laptop": "Bảo hành 3 tháng tiêu chuẩn CitiLap (tùy chọn mở rộng lên 12 tháng), kiểm định kỹ thuật 12 bước",
        "components": "Bảo hành 6 tháng tiêu chuẩn CitiLap",
        "return_days": 7,
        "return_note": "Lỗi 1 đổi 1 trong 7 ngày đầu tiên nếu phát sinh lỗi kỹ thuật phần cứng do nhà sản xuất",
    },
    "shipping": {
        "cod_inspection": "Ship COD toàn quốc được mở hộp đồng kiểm ngoại hình, đúng mã máy, cấu hình và bật nguồn trước khi thanh toán",
        "hanoi_freeship": "Miễn phí giao hàng bán kính 10km quanh showroom Hà Nội (23/40 Tạ Quang Bửu)",
        "estimated_fee": "100.000 – 300.000đ (nhân viên xác nhận cụ thể khi gọi điện)",
        "showroom_perks": "Miễn phí công lắp nâng cấp RAM/SSD, vệ sinh & cài đặt phần mềm tại showroom",
    },
    "installment": {
        "prepay_options_pct": (0, 20, 30, 50),
        "term_months": (3, 6, 9, 12),
        "disclaimer": "Dự toán chia đều tiền gốc theo kỳ hạn (chưa gồm lãi và phí). Chuyên viên CitiLap sẽ xác nhận điều kiện, lãi và phí cụ thể trước khi đăng ký.",
    },
}


def get_spec_card_warranty_line() -> str:
    """ASCII-safe concise warranty & contact footer for Pillow Spec-Cards."""
    return (
        "1 doi 1 trong 7 ngay · BH 3-6T (mo rong 12T) · Ship COD dong kiem · "
        f"citilap.vn · {CITILAP_BRAND['hotline_hn']}"
    )


def get_spec_card_showroom_line() -> str:
    """ASCII-safe showroom line for Pillow Spec-Cards."""
    return "Showroom HN: 23/40 Ta Quang Buu (0899.188.186) · BN: 40 Tran Hung Dao (0842.044.999)"
