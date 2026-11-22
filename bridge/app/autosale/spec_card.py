"""Feature #2: Auto Spec-Card Image Generator (Pillow) with per-Sale unique visual hash."""
from __future__ import annotations

import hashlib
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.autosale.brand_policy import (
    CITILAP_LOGO_PNG_PATH,
    get_spec_card_showroom_line,
    get_spec_card_warranty_line,
)
from app.catalog.adapter import CatalogItem
from app.config import settings

# Subtle per-persona accent palettes so 5 Sale accounts produce distinct, branded visuals & unique hashes
PERSONA_ACCENTS: dict[str, tuple[int, int, int]] = {
    "sale_1": (245, 158, 11),  # CitiLap Amber Gold
    "sale_2": (56, 189, 248),  # Tech Sky Blue
    "sale_3": (52, 211, 153),  # Executive Emerald
    "sale_4": (251, 113, 133),  # Gaming Coral Rose
    "sale_5": (167, 139, 250),  # Care Violet
}


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def generate_spec_card_png(
    item: CatalogItem,
    *,
    persona_id: str = "sale_1",
    promo_code: str | None = None,
    warranty_note: str | None = None,
    output_dir: str | Path | None = None,
) -> Path:
    """
    Generate a clean 1080x720 dark-studio CitiLap Spec-Card PNG for a `CON_HANG` laptop SKU,
    compositing the official CitiLap mark (`assets/citilap-mark.png`) and verified store/warranty policy.
    Each persona gets a subtle accent & deterministic pixel salt so the output hash is unique per Sale.
    """
    out_root = Path(output_dir or settings.spec_cards_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    effective_warranty = warranty_note or get_spec_card_warranty_line()

    accent = PERSONA_ACCENTS.get(persona_id, PERSONA_ACCENTS["sale_1"])
    bg = (12, 12, 16)
    surface = (22, 22, 29)
    border = (46, 46, 60)
    text_main = (244, 244, 248)
    text_muted = (168, 168, 182)
    ok_green = (74, 222, 128)

    width, height = 1080, 720
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Subtle top accent bar (height varies slightly by persona for visual uniqueness)
    bar_h = 10 + (hash(persona_id) % 5)
    draw.rectangle([0, 0, width, bar_h], fill=accent)

    # Main rounded card container
    draw.rounded_rectangle([36, 36, width - 36, height - 36], radius=24, fill=surface, outline=border, width=2)

    font_brand = _load_font(26, bold=True)
    font_sku = _load_font(20, bold=True)
    font_title = _load_font(42, bold=True)
    font_price = _load_font(54, bold=True)
    font_body = _load_font(26, bold=False)
    font_small = _load_font(22, bold=False)

    # Header row: Official CitiLap Mark PNG (if present) + Brand + SKU pill
    brand_x = 72
    if CITILAP_LOGO_PNG_PATH.exists():
        try:
            with Image.open(CITILAP_LOGO_PNG_PATH) as raw_logo:
                logo_rgba = raw_logo.convert("RGBA")
                logo_rgba.thumbnail((44, 44), Image.Resampling.LANCZOS)
                img.paste(logo_rgba, (72, 56), logo_rgba)
                brand_x = 128
        except Exception:
            brand_x = 72
    draw.text((brand_x, 64), "CITILAP.VN · MOT CHU TIN - VAN NIEM TIN", fill=accent, font=font_brand)
    sku_text = f"SKU: {item.sku}"
    draw.rounded_rectangle([width - 330, 58, width - 68, 104], radius=12, fill=(32, 32, 42), outline=accent, width=2)
    draw.text((width - 310, 68), sku_text[:22], fill=text_main, font=font_sku)

    # Model Title (wrapped cleanly)
    title_lines = textwrap.wrap(item.model_name or item.sku, width=34)[:2]
    y = 136
    for line in title_lines:
        draw.text((72, y), line, fill=text_main, font=font_title)
        y += 54

    # Price highlight box
    price_str = f"{int(item.price_vnd):,} VND".replace(",", ".")
    draw.rounded_rectangle([72, y + 12, width - 72, y + 108], radius=16, fill=(28, 25, 18), outline=accent, width=2)
    draw.text((98, y + 26), price_str, fill=accent, font=font_price)
    draw.text((width - 330, y + 44), "SAN HANG TAI SHOP", fill=ok_green, font=font_sku)

    # Specs section
    specs_y = y + 138
    draw.text((72, specs_y), "CAU HINH CHI TIET:", fill=text_muted, font=font_sku)
    specs_y += 34
    spec_lines = textwrap.wrap(item.specs_summary or "Lien he shop de xem cau hinh chi tiet", width=62)[:3]
    for sl in spec_lines:
        draw.text((72, specs_y), f"• {sl}", fill=text_main, font=font_body)
        specs_y += 36

    # Battery & notes
    batt_txt = f"• Tinh trang pin: {item.battery_test or 'Da kiem tra thuc te tai CitiLap'}"
    draw.text((72, specs_y + 6), batt_txt[:72], fill=ok_green, font=font_body)

    # Footer warranty + showroom + optional Attribution Promo Code
    footer_y = height - 150
    draw.line([(72, footer_y), (width - 72, footer_y)], fill=border, width=2)
    draw.text((72, footer_y + 14), effective_warranty[:88], fill=text_muted, font=font_small)
    draw.text((72, footer_y + 44), get_spec_card_showroom_line()[:88], fill=text_muted, font=font_small)

    if promo_code and promo_code.strip():
        promo_str = f"NHAP MA [{promo_code.strip().upper()}] TANG CHUOT KHONG DAY + TUI CHONG SOC"
        draw.text((72, footer_y + 78), promo_str[:80], fill=accent, font=font_sku)
    else:
        draw.text((72, footer_y + 78), f"Tu van nhanh · Ma nhan vien: {persona_id.upper()} · Zalo 0899.188.186", fill=accent, font=font_sku)

    # Deterministic subtle corner pixel for unique per-persona/price hash
    digest = hashlib.sha256(f"{item.sku}|{item.price_vnd}|{persona_id}|{promo_code or ''}".encode("utf-8")).hexdigest()
    img.putpixel((width - 2, height - 2), (int(digest[0:2], 16), int(digest[2:4], 16), int(digest[4:6], 16)))

    safe_sku = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in item.sku)[:40]
    out_path = out_root / f"spec_{safe_sku}_{persona_id}_{digest[:8]}.png"
    img.save(out_path, format="PNG", optimize=True)
    return out_path
