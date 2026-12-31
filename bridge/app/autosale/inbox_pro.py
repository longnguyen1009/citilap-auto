"""Pancake-Pro Inbox Features:
1. Slash '/' Quick-Reply Shortcuts (`QuickReplyShortcut`) seeded from canonical `brand_policy.py` (zero invented prices).
2. Folder-organized Image Library (`MediaFolder` + `MediaAsset`) with Pillow verification & traversal-safe storage.
3. Colored Conversation Tags (`ConversationTagAssignment`) & Sticky Internal Notes (`ConversationInternalNote`).
4. Structured Buyer Signal Extractor for `/leads` (use-case, budget chip, urgency, disguised-seller detection).
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from sqlalchemy import and_, case, exists, func, inspect, literal, not_, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.autosale.brand_policy import CITILAP_BRAND, get_spec_card_showroom_line, get_spec_card_warranty_line
from app.catalog.adapter import CatalogAdapter
from app.config import REPO_ROOT, settings
from app.content.guardrail import extract_verified_customer_budget_vnd, validate_manual_comment_edit
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ConversationSlaState,
    ConversationInternalNote,
    ConversationTagAssignment,
    CustomerProfile,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    MediaFolder,
    Message,
    QuickReplyShortcut,
    SenderOrigin,
    SyncState,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)

MEDIA_LIBRARY_DIR = (REPO_ROOT / "data" / "media_library").resolve()


def get_media_library_dir() -> Path:
    """Resolve the active durable media directory (configurable via `MEDIA_LIBRARY_DIR`)."""
    raw = str(settings.media_library_dir or "").strip()
    if raw:
        return Path(raw).resolve()
    return Path(MEDIA_LIBRARY_DIR).resolve()


def get_inbound_media_cache_dir() -> Path:
    """Resolve the active inbound media cache directory."""
    raw = str(settings.media_library_dir or "").strip()
    if raw:
        return (Path(raw).resolve() / "inbound_cache").resolve()
    return Path(INBOUND_MEDIA_CACHE_DIR).resolve()
VN_DISPLAY_TZ = timezone(timedelta(hours=7))


def normalize_utc_datetime(dt: datetime | None) -> datetime | None:
    """Treat naive datetimes from SQLite as UTC per models contract; convert aware datetimes to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_inbox_vn_timestamp(value: datetime | str | None) -> str:
    """Format a datetime or ISO timestamp string for Inbox UI in fixed Vietnam time (UTC+7) as `HH:MM DD/MM`."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt: datetime | None = value
    elif isinstance(value, str):
        clean = value.strip()
        if not clean:
            return ""
        try:
            dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        except ValueError:
            return ""
    else:
        return ""
    dt_utc = normalize_utc_datetime(dt)
    if dt_utc is None:
        return ""
    return dt_utc.astimezone(VN_DISPLAY_TZ).strftime("%H:%M %d/%m")


def format_utc_iso_timestamp(dt: datetime | None) -> str | None:
    """Serialize a stored datetime as explicit UTC ISO-8601 (never naive) for JS clients."""
    dt_utc = normalize_utc_datetime(dt)
    return dt_utc.isoformat() if dt_utc is not None else None
MAX_MEDIA_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB raw input before automatic Pillow compression
MAX_MEDIA_IMAGE_DIMENSION = 1600  # Max width/height in px after optimization
PNG_TO_JPEG_THRESHOLD_BYTES = 250 * 1024  # Convert large opaque PNG photos (>250KB) to optimized JPEG
ALLOWED_IMAGE_FORMATS: dict[str, tuple[str, str]] = {
    "PNG": (".png", "image/png"),
    "JPEG": (".jpg", "image/jpeg"),
    "WEBP": (".webp", "image/webp"),
}

_SHORTCUT_SLUG_RE = re.compile(r"^[a-z0-9_-]{2,40}$")
_SAFE_ASSET_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,120}$")
_HARDCODED_PRICE_RE = re.compile(
    r"(?:\b[1-9]\d{0,2}(?:[.,]\d{3}){2,}\s*(?:đ|d|vnđ|vnd)?\b|\b\d{1,2}(?:[.,]\d{1,2})?\s*(?:triệu|trieu|tr|củ)(?:\d{1,2})?\b)",
    re.IGNORECASE,
)

# Canonical Pancake-style colored conversation tags (Phase 12: hot, showroom, deposit, trade-in, warranty + legacy presets)
PRESET_CONVERSATION_TAGS: tuple[dict[str, str], ...] = (
    {"key": "khach-nong", "label": "Khách nóng", "color": "#ef4444"},
    {"key": "hen-qua-shop", "label": "Hẹn showroom", "color": "#22c55e"},
    {"key": "dat-coc", "label": "Cọc", "color": "#eab308"},
    {"key": "thu-cu-doi-moi", "label": "Thu cũ lên đời", "color": "#fb7185"},
    {"key": "bao-hanh", "label": "Bảo hành", "color": "#6366f1"},
    {"key": "can-tra-gop", "label": "Cần trả góp", "color": "#38bdf8"},
    {"key": "ship-cod-tinh", "label": "Ship COD tỉnh", "color": "#f59e0b"},
    {"key": "cho-video-test", "label": "Chờ video test", "color": "#a78bfa"},
    {"key": "co-sdt", "label": "Có SĐT khách", "color": "#10b981"},
    {"key": "da-gui-qr-coc", "label": "Đã tạo QR cọc", "color": "#ca8a04"},
    {"key": "da-bao-gia", "label": "Đã báo giá", "color": "#94a3b8"},
)

DEFAULT_MEDIA_FOLDERS: tuple[tuple[str, str, str, str, int], ...] = (
    ("fld_thinkpad", "ThinkPad & Lenovo", "thinkpad-lenovo", "#f59e0b", 1),
    ("fld_dell", "Dell Latitude & XPS", "dell-xps", "#38bdf8", 2),
    ("fld_gaming", "Gaming (Legion · ROG · Nitro)", "gaming-laptop", "#fb7185", 3),
    ("fld_mac_hp", "MacBook · HP · Asus", "macbook-hp-asus", "#34d399", 4),
    ("fld_showroom", "Showroom · Bảo hành · Feedback", "showroom-feedback", "#a78bfa", 5),
)


def _slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")[:60]
    return slug or f"folder-{uuid.uuid4().hex[:6]}"


def normalize_shortcut_key(raw: str) -> str:
    cleaned = unicodedata.normalize("NFKD", (raw or "").strip().lstrip("/")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", cleaned).strip("-").lower()[:40]
    if not _SHORTCUT_SLUG_RE.fullmatch(cleaned):
        raise ValueError("Phím tắt phải từ 2–40 ký tự chữ/số (ví dụ: diachi, baohanh, shipcod).")
    return cleaned


def get_default_quick_reply_definitions() -> list[tuple[str, str, str, str]]:
    """Canonical CitiLap '/' quick-reply templates (zero invented prices)."""
    showroom_line = get_spec_card_showroom_line()
    warranty_line = get_spec_card_warranty_line()
    hotline = CITILAP_BRAND.get("hotline", "")
    return [
        (
            "diachi",
            "Địa chỉ Showroom & Giờ mở cửa",
            "CHINH_SACH",
            f"Dạ mời {{ten_khach}} ghé trực tiếp hệ thống CitiLap xem và test máy thoải mái ạ:\n📍 {showroom_line}\n☎️ Hotline hỗ trợ: {hotline}",
        ),
        (
            "baohanh",
            "Chính sách Bảo hành & Bao test",
            "CHINH_SACH",
            f"Dạ tại CitiLap mọi máy bán ra đều cam kết chuẩn chỉnh: {warranty_line}. Bên em hỗ trợ cài đặt phần mềm & vệ sinh máy miễn phí trọn đời ạ!",
        ),
        (
            "shipcod",
            "Ship COD toàn quốc được kiểm hàng",
            "THANH_TOAN",
            "Dạ ở tỉnh bên em có Ship COD toàn quốc — {ten_khach} nhận hàng được mở hộp kiểm tra ngoại hình, bật máy check đúng cấu hình & test pin ưng ý rồi mới thanh toán ạ!",
        ),
        (
            "tragop",
            "Hướng dẫn Trả góp CCCD / Thẻ tín dụng",
            "THANH_TOAN",
            "Dạ CitiLap hỗ trợ trả góp linh hoạt qua Thẻ tín dụng (kỳ hạn 3–6–9–12 tháng) hoặc duyệt nhanh qua CCCD gắn chip. {ten_khach} đang nhắm mẫu nào để em tính bảng góp chi tiết gửi mình xem luôn ạ?",
        ),
        (
            "testmay",
            "Hẹn quay Video test thực tế & Pin",
            "CHOT_DON",
            "Dạ máy hiện đang sẵn tại quầy, để em lấy máy chụp ảnh chi tiết 4 góc kèm thông số Health Pin thực tế gửi {ten_khach} xem ngay trong 3 phút nhé ạ!",
        ),
        (
            "thucu",
            "Tiếp nhận Thu cũ đổi mới (Định giá chuẩn)",
            "CHOT_DON",
            "Dạ bên em có hỗ trợ Thu cũ lên đời trợ giá tốt! {ten_khach} nhắn giúp em: (1) Tên model máy cũ, (2) Cấu hình CPU/RAM/SSD, và (3) Tình trạng ngoại hình/pin để kỹ thuật bên em báo khung thu nhé ạ.",
        ),
        (
            "giu-may",
            "Xác nhận giữ máy qua Showroom",
            "CHAM_SOC",
            "Dạ vâng ạ, em đã ghi chú giữ riêng mẫu này cho {ten_khach} để lát mình qua test trực tiếp. Khi nào gần tới cửa hàng mình nhắn em đón nhé ạ!",
        ),
    ]


def default_quick_replies_readonly() -> list[dict[str, Any]]:
    """Return canonical default quick replies in memory without writing to the DB."""
    return [
        {
            "id": f"qr_{sc}",
            "shortcut": sc,
            "title": title,
            "category": cat,
            "body_text": body,
            "usage_count": 0,
        }
        for sc, title, cat, body in get_default_quick_reply_definitions()
    ]


def default_media_folders_readonly() -> list[dict[str, Any]]:
    """Return canonical default media folders in memory without writing to the DB."""
    return [
        {"id": fid, "name": name, "slug": slug, "color": color}
        for fid, name, slug, color, _order in DEFAULT_MEDIA_FOLDERS
    ]


def ensure_inbox_pro_defaults(db: Session) -> None:
    """Idempotently and conflict-safely seed default MediaFolders and canonical CitiLap '/' QuickReplyShortcuts."""
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""

    if db.query(MediaFolder.id).limit(1).first() is None:
        now = utcnow()
        folder_rows = [
            {
                "id": fid,
                "name": name,
                "slug": slug,
                "color": color,
                "sort_order": order,
                "created_at": now,
            }
            for fid, name, slug, color, order in DEFAULT_MEDIA_FOLDERS
        ]
        if dialect_name == "postgresql":
            db.execute(pg_insert(MediaFolder).values(folder_rows).on_conflict_do_nothing())
        elif dialect_name == "sqlite":
            db.execute(sqlite_insert(MediaFolder).values(folder_rows).on_conflict_do_nothing())
        else:
            db.add_all([MediaFolder(**row) for row in folder_rows])
        try:
            db.commit()
        except IntegrityError:
            db.rollback()

    if db.query(QuickReplyShortcut.id).limit(1).first() is None:
        now = utcnow()
        qr_rows = [
            {
                "id": f"qr_{sc}",
                "shortcut": sc,
                "title": title,
                "category": cat,
                "body_text": body,
                "media_asset_ids_json": "[]",
                "usage_count": 0,
                "created_at": now,
                "updated_at": now,
            }
            for sc, title, cat, body in get_default_quick_reply_definitions()
        ]
        if dialect_name == "postgresql":
            db.execute(pg_insert(QuickReplyShortcut).values(qr_rows).on_conflict_do_nothing())
        elif dialect_name == "sqlite":
            db.execute(sqlite_insert(QuickReplyShortcut).values(qr_rows).on_conflict_do_nothing())
        else:
            db.add_all([QuickReplyShortcut(**row) for row in qr_rows])
        try:
            db.commit()
        except IntegrityError:
            db.rollback()


def list_quick_replies_and_catalog_slash(
    db: Session,
    *,
    q: str = "",
    catalog_adapter: CatalogAdapter | None = None,
) -> dict[str, Any]:
    """
    Return matching '/' canned shortcuts AND (when `q` matches laptop keywords or starts with `kho `)
    live Truth-Guardrail-verified `CON_HANG` catalog snippets so Sales never type wrong prices!
    """
    ensure_inbox_pro_defaults(db)
    clean_q = (q or "").strip().lstrip("/").lower()

    rows = db.query(QuickReplyShortcut).order_by(QuickReplyShortcut.usage_count.desc(), QuickReplyShortcut.shortcut.asc()).all()
    shortcuts_out: list[dict[str, Any]] = []
    for r in rows:
        hay = f"{r.shortcut} {r.title} {r.category} {r.body_text}".lower()
        if clean_q and not clean_q.startswith("kho ") and clean_q not in hay:
            continue
        try:
            media_ids = json.loads(r.media_asset_ids_json or "[]")
        except Exception:
            media_ids = []
        shortcuts_out.append(
            {
                "id": r.id,
                "shortcut": r.shortcut,
                "trigger": f"/{r.shortcut}",
                "title": r.title,
                "category": r.category,
                "body_text": r.body_text,
                "media_asset_ids": media_ids if isinstance(media_ids, list) else [],
                "usage_count": r.usage_count or 0,
            }
        )

    catalog_slash: list[dict[str, Any]] = []
    photo_packs: list[dict[str, Any]] = []
    is_photo_cmd = clean_q == "anh" or clean_q.startswith("anh ")
    if catalog_adapter is not None and not catalog_adapter.is_stale():
        if is_photo_cmd:
            cat_query = clean_q[4:].strip() if clean_q.startswith("anh ") else ""
        else:
            cat_query = clean_q[4:].strip() if clean_q.startswith("kho ") else (clean_q if clean_q != "kho" else "")
        sellable = catalog_adapter.get_sellable_items(limit=200)
        tokens = [t for t in cat_query.split() if t]
        matched_items = []
        for it in sellable:
            if tokens:
                hay_it = f"{it.model_name} {it.sku} {it.specs_summary} {it.battery_test or ''}".lower()
                if not all(tok in hay_it for tok in tokens):
                    continue
            matched_items.append(it)
            if len(matched_items) >= 6:
                break

        # Index real uploaded MediaAssets by uppercase SKU for A3 (/anh <SKU>)
        assets_by_sku: dict[str, list[MediaAsset]] = {}
        for a_row in db.query(MediaAsset).filter(MediaAsset.sku.isnot(None)).order_by(MediaAsset.created_at.desc()).all():
            s_key = (a_row.sku or "").strip().upper()
            if s_key:
                assets_by_sku.setdefault(s_key, []).append(a_row)

        for it in matched_items:
            price_fmt = f"{int(it.price_vnd):,}".replace(",", ".") + "đ"
            bat_part = f" · Pin: {it.battery_test}" if it.battery_test else ""
            warr_part = f" · {it.warranty_note}" if it.warranty_note else ""
            sku_photos = assets_by_sku.get(it.sku.upper(), [])[:4]
            if is_photo_cmd or sku_photos:
                photo_packs.append(
                    {
                        "sku": it.sku,
                        "trigger": f"/anh {it.sku.lower()}",
                        "title": (
                            f"[Bộ {len(sku_photos)} ảnh thật] {it.model_name} — {price_fmt}"
                            if sku_photos
                            else f"[Gửi kèm thông số] {it.model_name} — {price_fmt}"
                        ),
                        "body_text": (
                            f"📸 Dạ em gửi {{ten_khach}} bộ ảnh thực tế tại quầy của mẫu {it.model_name} ({it.sku})\n"
                            f"• Cấu hình: {it.specs_summary}{bat_part}\n"
                            f"• Giá chuẩn kho CitiLap: {price_fmt}"
                        ),
                        "media_assets": [
                            {
                                "id": pa.id,
                                "title": pa.title,
                                "sku": it.sku,
                                "url": f"/api/media/files/{pa.id}",
                            }
                            for pa in sku_photos
                        ],
                    }
                )
            if not is_photo_cmd:
                snippet = (
                    f"💻 {it.model_name} ({it.sku})\n"
                    f"• Cấu hình: {it.specs_summary}{bat_part}\n"
                    f"• Giá chuẩn kho CitiLap: {price_fmt} (Sẵn hàng CON_HANG){warr_part}"
                )
                catalog_slash.append(
                    {
                        "sku": it.sku,
                        "trigger": f"/kho {it.sku.lower()}",
                        "title": f"[Kho sẵn] {it.model_name} — {price_fmt}",
                        "body_text": snippet,
                        "spec_card_url": f"/api/autosale/spec-card/{it.sku}?persona_id=sale_1",
                    }
                )

    return {
        "ok": True,
        "shortcuts": [] if is_photo_cmd else shortcuts_out,
        "catalog_items": catalog_slash,
        "photo_packs": photo_packs[:6],
    }


def upsert_quick_reply_shortcut(
    db: Session,
    *,
    shortcut: str,
    title: str,
    body_text: str,
    category: str = "CHINH_SACH",
    media_asset_ids: list[str] | None = None,
) -> QuickReplyShortcut:
    """Create or update a '/' shortcut while blocking hardcoded unverified prices via Truth Guardrail."""
    ensure_inbox_pro_defaults(db)
    key = normalize_shortcut_key(shortcut)
    clean_title = (title or "").strip()[:160]
    if not clean_title:
        raise ValueError("Tiêu đề gợi ý nhanh không được để trống.")
    ok_guard, cleaned_body = validate_manual_comment_edit(body_text or "")
    if not ok_guard:
        raise ValueError(
            f"Nội dung phím tắt '/{key}' vi phạm quy tắc an toàn nội dung ({cleaned_body})."
        )
    if _HARDCODED_PRICE_RE.search(cleaned_body):
        raise ValueError(
            f"Nội dung phím tắt '/{key}' chứa giá tiền lưu cứng. "
            "Để chèn giá máy chính xác từ kho CON_HANG, hãy gõ '/kho <tên máy>' trực tiếp trong khung chat!"
        )
    clean_cat = category if category in ("CHINH_SACH", "THANH_TOAN", "CHOT_DON", "CHAM_SOC") else "CHINH_SACH"
    clean_media = [str(mid).strip() for mid in (media_asset_ids or []) if str(mid).strip()][:4]

    existing = db.query(QuickReplyShortcut).filter(QuickReplyShortcut.shortcut == key).first()
    if existing is not None:
        existing.title = clean_title
        existing.category = clean_cat
        existing.body_text = cleaned_body
        existing.media_asset_ids_json = json.dumps(clean_media)
        existing.updated_at = utcnow()
        db.commit()
        db.refresh(existing)
        return existing

    row = QuickReplyShortcut(
        id=f"qr_{uuid.uuid4().hex[:8]}",
        shortcut=key,
        title=clean_title,
        category=clean_cat,
        body_text=cleaned_body,
        media_asset_ids_json=json.dumps(clean_media),
        usage_count=0,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def create_media_folder(db: Session, *, name: str, color: str = "#f59e0b") -> MediaFolder:
    ensure_inbox_pro_defaults(db)
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Tên thư mục ảnh không được để trống.")
    base_slug = _slugify(clean_name)
    slug = base_slug
    idx = 2
    while db.query(MediaFolder).filter(MediaFolder.slug == slug).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1
    clean_color = color if re.fullmatch(r"#[0-9a-fA-F]{6}", color or "") else "#f59e0b"
    folder = MediaFolder(
        id=f"fld_{uuid.uuid4().hex[:8]}",
        name=clean_name,
        slug=slug,
        color=clean_color,
        sort_order=db.query(MediaFolder).count() + 1,
        created_at=utcnow(),
    )
    db.add(folder)
    db.commit()
    db.refresh(folder)
    return folder


def save_uploaded_media_asset(
    db: Session,
    *,
    folder_id: str,
    raw_bytes: bytes,
    original_filename: str = "image.png",
    title: str = "",
    sku: str | None = None,
) -> MediaAsset:
    """Validate uploaded bytes with Pillow (`PNG`/`JPEG`/`WEBP`), store safely in `MEDIA_LIBRARY_DIR`, and index in DB."""
    ensure_inbox_pro_defaults(db)
    folder = db.get(MediaFolder, folder_id)
    if folder is None:
        folder = db.query(MediaFolder).order_by(MediaFolder.sort_order.asc()).first()
    if folder is None:
        raise ValueError("Không tìm thấy thư mục lưu ảnh.")

    if not raw_bytes:
        raise ValueError("File ảnh tải lên đang rỗng.")
    if len(raw_bytes) > MAX_MEDIA_UPLOAD_BYTES:
        raise ValueError("Ảnh vượt quá giới hạn 20MB.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img_verify:
            img_verify.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img_raw:
            orig_fmt = (img_raw.format or "").upper()
            img = ImageOps.exif_transpose(img_raw)
            width, height = img.size
            resized = False
            if max(width, height) > MAX_MEDIA_IMAGE_DIMENSION:
                img.thumbnail((MAX_MEDIA_IMAGE_DIMENSION, MAX_MEDIA_IMAGE_DIMENSION), Image.Resampling.LANCZOS)
                width, height = img.size
                resized = True

            has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
            target_fmt = orig_fmt if orig_fmt in ALLOWED_IMAGE_FORMATS else "PNG"
            if target_fmt == "PNG" and not has_alpha and len(raw_bytes) > PNG_TO_JPEG_THRESHOLD_BYTES:
                target_fmt = "JPEG"

            buf = io.BytesIO()
            if target_fmt == "JPEG":
                img.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True, progressive=True)
            elif target_fmt == "WEBP":
                save_img = img.convert("RGBA") if has_alpha else img.convert("RGB")
                save_img.save(buf, format="WEBP", quality=82, method=4)
            else:
                save_img = img.convert("RGBA") if has_alpha else img.convert("RGB")
                save_img.save(buf, format="PNG", optimize=True, compress_level=9)
                target_fmt = "PNG"

            compressed_bytes = buf.getvalue()
            if resized or target_fmt != orig_fmt or len(compressed_bytes) < len(raw_bytes):
                raw_bytes = compressed_bytes
                fmt = target_fmt
            else:
                fmt = orig_fmt if orig_fmt in ALLOWED_IMAGE_FORMATS else target_fmt
    except Exception as exc:
        raise ValueError(f"File tải lên không phải là ảnh hợp lệ ({type(exc).__name__}).") from exc

    ext, mime = ALLOWED_IMAGE_FORMATS[fmt]
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    asset_id = f"med_{uuid.uuid4().hex[:10]}"
    safe_fname = f"{asset_id}{ext}"

    media_dir = get_media_library_dir()
    media_dir.mkdir(parents=True, exist_ok=True)
    dest_path = (media_dir / safe_fname).resolve()
    if dest_path.parent != media_dir:
        raise ValueError("Invalid media storage path.")
    tmp_path = (media_dir / f".{safe_fname}.{uuid.uuid4().hex[:8]}.tmp").resolve()
    if tmp_path.parent != media_dir:
        raise ValueError("Invalid temporary media path.")
    try:
        from app.core.media_storage import publish_media

        publish_media(tmp_path, dest_path, raw_bytes)
    finally:
        tmp_path.unlink(missing_ok=True)

    # Optional Cloudflare R2 mirror for fast public CDN delivery to Facebook/Zalo (best-effort)
    if settings.ai_provider_mode != "heuristic_fallback":
        from app.catalog.r2_storage import build_r2_object_key, is_r2_configured, upload_bytes_to_r2

        if is_r2_configured():
            try:
                upload_bytes_to_r2(
                    object_key=build_r2_object_key(safe_fname),
                    raw_bytes=raw_bytes,
                    content_type=mime,
                )
            except Exception:
                pass

    stem = Path(original_filename or "anh-laptop").stem[:120]
    clean_title = (title or "").strip()[:200] or stem or asset_id
    clean_sku = (sku or "").strip()[:64] or None

    asset = MediaAsset(
        id=asset_id,
        folder_id=folder.id,
        sku=clean_sku,
        title=clean_title,
        file_name=safe_fname,
        mime_type=mime,
        width=int(width),
        height=int(height),
        size_bytes=len(raw_bytes),
        sha256_hex=sha256_hex,
        created_at=utcnow(),
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


def resolve_media_asset_path(db: Session, asset_id: str) -> tuple[MediaAsset, Path]:
    asset = db.get(MediaAsset, asset_id)
    if asset is None or not _SAFE_ASSET_FILENAME_RE.fullmatch(asset.file_name or ""):
        raise FileNotFoundError("Media asset not found")
    media_dir = get_media_library_dir()
    full_path = (media_dir / asset.file_name).resolve()
    if full_path.parent != media_dir or not full_path.is_file():
        raise FileNotFoundError("Media file missing on disk")
    return asset, full_path


def list_media_library(
    db: Session,
    *,
    folder_id: str = "",
    q: str = "",
) -> dict[str, Any]:
    ensure_inbox_pro_defaults(db)
    folders = db.query(MediaFolder).order_by(MediaFolder.sort_order.asc(), MediaFolder.created_at.asc()).all()
    all_assets = db.query(MediaAsset).order_by(MediaAsset.created_at.desc()).all()

    counts_by_folder: dict[str, int] = {}
    for a in all_assets:
        counts_by_folder[a.folder_id] = counts_by_folder.get(a.folder_id, 0) + 1

    clean_q = (q or "").strip().lower()
    filtered_assets: list[dict[str, Any]] = []
    for a in all_assets:
        if folder_id and folder_id != "ALL" and a.folder_id != folder_id:
            continue
        if clean_q:
            hay = f"{a.title} {a.sku or ''} {a.file_name}".lower()
            if clean_q not in hay:
                continue
        filtered_assets.append(
            {
                "id": a.id,
                "folder_id": a.folder_id,
                "sku": a.sku or "",
                "title": a.title,
                "url": f"/api/media/files/{a.id}",
                "width": a.width,
                "height": a.height,
                "size_kb": max(1, round((a.size_bytes or 0) / 1024)),
            }
        )

    return {
        "ok": True,
        "total_assets": len(all_assets),
        "folders": [
            {
                "id": f.id,
                "name": f.name,
                "slug": f.slug,
                "color": f.color,
                "count": counts_by_folder.get(f.id, 0),
            }
            for f in folders
        ],
        "assets": filtered_assets[:80],
    }


_bare_media_path_re = re.compile(r"/api/(?:media|desk/v1/media)/[^\s)\"']+")


def visible_crm_text(val: str, can_view_phone: bool, can_read_attachments: bool) -> str:
    from app.autosale.inbox_media import restricted_text
    from app.core.desk_collab import mask_phone_numbers

    safe = val if can_view_phone else mask_phone_numbers(val)
    if not can_read_attachments:
        safe = restricted_text(safe, False)
        safe = _bare_media_path_re.sub("[Tệp đính kèm bị giới hạn quyền]", safe)
    return safe


def get_conversation_crm_extras(
    db: Session,
    conversation_id: str,
    *,
    viewer_tab_id: str = "",
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
) -> dict[str, Any]:
    from app.autosale.closing_suite import get_active_sale_viewers, get_customer_360_by_conversation
    from app.autosale.retention_and_qa import (
        evaluate_conversation_qa,
        list_post_purchase_care_schedules,
    )
    from app.core.engine import is_stop_all_enabled

    tags = (
        db.query(ConversationTagAssignment)
        .filter(ConversationTagAssignment.conversation_id == conversation_id)
        .order_by(ConversationTagAssignment.created_at.asc())
        .all()
    )
    notes = (
        db.query(ConversationInternalNote)
        .filter(ConversationInternalNote.conversation_id == conversation_id,
                ~ConversationInternalNote.id.startswith("pref_"))
        .order_by(ConversationInternalNote.created_at.desc())
        .limit(20)
        .all()
    )
    conv = db.get(Conversation, conversation_id)
    is_fanpage_comment = bool(conv and (conv.external_thread_id or "").startswith("meta_cmt:"))
    ist = get_inbox_states_map(db, [conversation_id]).get(conversation_id) or {}
    acc = db.get(Account, conv.account_id) if conv is not None else None
    yield_min = get_account_yield_minutes(db, conv.account_id) if conv is not None else -1
    yield_until_dt = get_conversation_yield_until(db, conversation_id) if conv is not None else None
    who_info = (
        compute_conversation_who_state(
            conv,
            account=acc,
            is_unread=bool(ist.get("is_unread")),
            ai_draft_text=str(ist.get("ai_draft_text") or ""),
            stop_all=is_stop_all_enabled(db),
            yield_until=yield_until_dt,
        )
        if conv is not None
        else {"who": "log", "who_code": "no_conv", "who_label": "Chưa chọn", "who_sentence": ""}
    )
    _crm_preserved_keys = frozenset({
        "id",
        "key",
        "color",
        "sku",
        "status",
        "milestone_type",
        "due_at",
        "created_at",
        "updated_at",
        "channel_type",
        "lead_outcome",
        "handoff_state",
        "who",
        "who_code",
        "yield_until",
        "mime_type",
        "kind",
        "sha256",
    })
    _crm_attachment_url_keys = frozenset({
        "url",
        "media_url",
        "attachment_url",
        "thumb_url",
        "desk_url",
        "image_url",
        "thumbnail_url",
        "spec_card_url",
    })
    def _sanitize_crm_text(val: str) -> str:
        return visible_crm_text(val, can_view_phone, can_read_attachments)

    def _sanitize_crm_nested(obj: Any) -> Any:
        if can_view_phone and can_read_attachments:
            return obj
        if isinstance(obj, str):
            return _sanitize_crm_text(obj)
        if isinstance(obj, list):
            return [_sanitize_crm_nested(item) for item in obj]
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                key_low = str(k).lower()
                if key_low in _crm_preserved_keys or key_low.endswith(("_id", "_ids")):
                    out[k] = v
                elif not can_read_attachments and key_low in _crm_attachment_url_keys:
                    out[k] = "" if isinstance(v, str) else v
                elif not can_read_attachments and key_low in ("media_urls", "attachments"):
                    out[k] = [] if isinstance(v, list) else v
                else:
                    out[k] = _sanitize_crm_nested(v)
            return out
        return obj

    raw_prof = get_customer_profile_for_inbox(db, conversation_id)
    if (not can_view_phone or not can_read_attachments) and isinstance(raw_prof, dict):
        raw_prof = _sanitize_crm_nested(raw_prof)
    qa_summary = evaluate_conversation_qa(db, conversation_id=conversation_id)
    if (not can_view_phone or not can_read_attachments) and isinstance(qa_summary, dict):
        qa_summary = _sanitize_crm_nested(qa_summary)
    retention_care = list_post_purchase_care_schedules(db, conversation_id=conversation_id)
    if not can_view_phone or not can_read_attachments:
        retention_care = _sanitize_crm_nested(retention_care)
    other_viewers = get_active_sale_viewers(conversation_id, exclude_tab_id=viewer_tab_id)
    if not can_view_phone or not can_read_attachments:
        other_viewers = _sanitize_crm_nested(other_viewers)
    return {
        "preset_tags": list(PRESET_CONVERSATION_TAGS),
        "tags": [
            {"key": t.tag_key, "label": _sanitize_crm_text(t.tag_label), "color": t.tag_color}
            for t in tags
        ],
        "notes": [
            {
                "id": n.id,
                "author": _sanitize_crm_text(n.author),
                "note_text": _sanitize_crm_text(n.note_text),
                "created_at": format_inbox_vn_timestamp(n.created_at),
            }
            for n in notes
        ],
        "customer_profile": raw_prof,
        "ai_chat_settings": {
            "handoff_state": conv.handoff_state if conv is not None else HandoffState.HUMAN_ACTIVE.value,
            "yield_minutes": yield_min,
            "yield_until": format_inbox_vn_timestamp(yield_until_dt) if yield_until_dt else "",
            "is_yielding": is_conversation_human_yielding(db, conversation_id),
            **who_info,
        },
        "customer_360": get_customer_360_by_conversation(
            db,
            conversation_id,
            allowed_account_ids=allowed_account_ids,
            can_view_phone=can_view_phone,
            can_read_attachments=can_read_attachments,
        ),
        "other_viewers": other_viewers,
        "is_fanpage_comment": is_fanpage_comment,
        "retention_care": retention_care,
        "qa_summary": qa_summary,
    }


_SAFE_TAG_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def toggle_conversation_tag(
    db: Session,
    *,
    conversation_id: str,
    tag_key: str,
    tag_label: str = "",
    tag_color: str = "",
    action: str = "toggle",
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
) -> list[dict[str, str]]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise ValueError("Conversation not found")
    raw_label = (tag_label or "").strip()[:80]
    clean_key = _slugify(tag_key or raw_label)[:48]
    if not clean_key:
        raise ValueError("Mã nhãn không hợp lệ.")
    preset = next((p for p in PRESET_CONVERSATION_TAGS if p["key"] == clean_key), None)
    label = raw_label or (preset["label"] if preset else tag_key.strip()[:80] or clean_key)
    raw_color = (tag_color or "").strip()
    color = raw_color if _SAFE_TAG_COLOR_RE.fullmatch(raw_color) else (preset["color"] if preset else "#f59e0b")

    existing = (
        db.query(ConversationTagAssignment)
        .filter(
            ConversationTagAssignment.conversation_id == conversation_id,
            ConversationTagAssignment.tag_key == clean_key,
        )
        .first()
    )
    clean_action = (action or "toggle").strip().lower()
    if clean_action == "remove":
        if existing is not None:
            db.delete(existing)
    elif clean_action == "add":
        if existing is not None:
            existing.tag_label = label
            existing.tag_color = color
        else:
            db.add(
                ConversationTagAssignment(
                    id=f"ctag_{uuid.uuid4().hex[:8]}",
                    conversation_id=conversation_id,
                    tag_key=clean_key,
                    tag_label=label,
                    tag_color=color,
                    created_at=utcnow(),
                )
            )
    else:
        if existing is not None:
            db.delete(existing)
        else:
            db.add(
                ConversationTagAssignment(
                    id=f"ctag_{uuid.uuid4().hex[:8]}",
                    conversation_id=conversation_id,
                    tag_key=clean_key,
                    tag_label=label,
                    tag_color=color,
                    created_at=utcnow(),
                )
            )
    db.commit()
    return get_conversation_crm_extras(
        db,
        conversation_id,
        can_view_phone=can_view_phone,
        can_read_attachments=can_read_attachments,
    )["tags"]


def add_conversation_internal_note(
    db: Session,
    *,
    conversation_id: str,
    note_text: str,
    author: str = "Sale",
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise ValueError("Conversation not found")
    clean_note = (note_text or "").strip()[:1000]
    if not clean_note:
        raise ValueError("Nội dung ghi chú nội bộ không được để trống.")
    note = ConversationInternalNote(
        id=f"cnote_{uuid.uuid4().hex[:8]}",
        conversation_id=conversation_id,
        author=(author or "Sale").strip()[:64],
        note_text=clean_note,
        created_at=utcnow(),
    )
    db.add(note)
    db.commit()
    return get_conversation_crm_extras(
        db,
        conversation_id,
        allowed_account_ids=allowed_account_ids,
        can_view_phone=can_view_phone,
        can_read_attachments=can_read_attachments,
    )


_USE_CASE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Gaming", ("gaming", "game", "valorant", "lol", "cs2", "pubg", "fifa", "fc online", "rtx", "legion", "nitro", "victus", "tuf", "loq")),
    ("Đồ họa / Kỹ thuật", ("đồ họa", "do hoa", "autocad", "cad", "revit", "render", "premiere", "pts", "photoshop", "3ds", "kiến trúc", "precision", "zbook", "p15", "p16")),
    ("Kế toán / Văn phòng", ("kế toán", "ke toan", "excel", "misa", "phím số", "văn phòng", "van phong", "word", "mỏng nhẹ", "pin trâu", "thinkpad", "latitude", "xps", "zenbook")),
    ("Lập trình / IT", ("code", "lập trình", "lap trinh", "it", "cntt", "docker", "linux", "16gb", "32gb")),
    ("Sinh viên", ("sinh viên", "sinh vien", "tân sv", "đi học", "học tập", "kinh tế")),
)


def extract_lead_structured_signals(
    content_text: str,
    *,
    stored_budget_vnd: int | None = None,
    recommended_skus_json: str | None = None,
    items_by_sku: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract clean visual chips (Budget, Use-Case, Matched SKU + Price, Urgency) for `/leads` table."""
    low = (content_text or "").lower()
    budget = stored_budget_vnd or extract_verified_customer_budget_vnd(content_text or "")
    budget_label = ""
    if budget and budget > 0:
        if budget >= 1_000_000:
            tr = budget / 1_000_000
            budget_label = f"~{int(tr)}tr" if tr.is_integer() else f"~{tr:.1f}tr"

    use_cases: list[str] = []
    for label, kws in _USE_CASE_RULES:
        if any(kw in low for kw in kws):
            use_cases.append(label)
        if len(use_cases) >= 2:
            break

    is_urgent = any(
        u in low for u in ("cần gấp", "mua ngay", "lấy ngay", "lấy luôn", "trong hôm nay", "chiều nay", "tối nay", "sẵn tiền")
    )

    matched_skus_info: list[dict[str, Any]] = []
    if recommended_skus_json and items_by_sku:
        try:
            skus = json.loads(recommended_skus_json)
        except Exception:
            skus = []
        if isinstance(skus, list):
            for s in skus[:2]:
                it = items_by_sku.get(str(s))
                if it is not None:
                    matched_skus_info.append(
                        {
                            "sku": it.sku,
                            "model_name": it.model_name,
                            "price_vnd": it.price_vnd,
                            "spec_card_url": f"/api/autosale/spec-card/{it.sku}?persona_id=sale_1",
                        }
                    )

    return {
        "budget_vnd": budget,
        "budget_label": budget_label,
        "use_cases": use_cases,
        "is_urgent": is_urgent,
        "matched_skus": matched_skus_info,
    }


# ==================== Pancake-Style Unread State, Outbound Dedup & Auto AI_AUTO / AI_DRAFT ====================

_MEDIA_MD_TAG_RE = re.compile(r"\[Ảnh đính kèm:[^\]]*\]\(/api/media/(?:files|inbound)/[A-Za-z0-9_.-]+\)")


def normalize_message_text_for_dedup(text: str | None) -> str:
    """Normalize outbound text for echo/duplicate detection (strips media markdown links & collapses whitespace)."""
    stripped = _MEDIA_MD_TAG_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def find_matching_recent_outbound_message(
    db: Session,
    *,
    conversation_id: str,
    content_text: str,
    remote_msg_id: str | None = None,
    window_seconds: int = 180,
) -> Message | None:
    """
    Detect if an incoming Meta/Pancake echo (`is_echo=True` / `is_self=True`) corresponds to an
    outbound `Message` already recorded by CitiLap UI (`m_hum_ui_*`) or AI (`m_ai_*`) within the
    last `window_seconds`. Prevents duplicate bubbles when sending once from Inbox!
    """
    from datetime import timedelta

    clean_mid = (remote_msg_id or "").strip()
    if clean_mid:
        from app.core.models import OutboundDispatch

        disp = (
            db.query(OutboundDispatch)
            .filter(
                OutboundDispatch.external_msg_id.in_(
                    [clean_mid, f"meta_out_{clean_mid}", f"pk_out_{clean_mid}"]
                )
            )
            .first()
        )
        if disp is not None:
            # Find the corresponding local outbound Message (if any)
            recent_out = (
                db.query(Message)
                .filter(
                    Message.conversation_id == conversation_id,
                    Message.sender_origin != SenderOrigin.CUSTOMER.value,
                )
                .order_by(Message.created_at.desc())
                .limit(10)
                .all()
            )
            norm_in = normalize_message_text_for_dedup(content_text)
            for m in recent_out:
                if normalize_message_text_for_dedup(m.content_text) == norm_in:
                    return m
            if recent_out:
                return recent_out[0]

        from app.core.models import Task

        recent_tasks = (
            db.query(Task)
            .filter(Task.conversation_id == conversation_id)
            .order_by(Task.created_at.desc())
            .limit(12)
            .all()
        )
        for t in recent_tasks:
            try:
                tp = json.loads(t.payload_json or "{}")
            except Exception:
                tp = {}
            sent_ids = tp.get("sent_meta_message_ids") if isinstance(tp, dict) else None
            if isinstance(sent_ids, list) and clean_mid in sent_ids:
                local_mid = str(tp.get("local_message_id") or "").strip()
                if local_mid:
                    local_msg = db.get(Message, local_mid)
                    if local_msg is not None:
                        return local_msg
                fallback_out = (
                    db.query(Message)
                    .filter(
                        Message.conversation_id == conversation_id,
                        Message.sender_origin != SenderOrigin.CUSTOMER.value,
                    )
                    .order_by(Message.created_at.desc())
                    .first()
                )
                if fallback_out is not None:
                    return fallback_out

    norm_in = normalize_message_text_for_dedup(content_text)
    if not norm_in:
        return None
    cutoff = utcnow() - timedelta(seconds=max(30, int(window_seconds)))
    recent_out = (
        db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.sender_origin != SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc())
        .limit(12)
        .all()
    )
    for m in recent_out:
        m_dt = m.created_at
        if m_dt is not None:
            if m_dt.tzinfo is None:
                from datetime import UTC

                m_dt = m_dt.replace(tzinfo=UTC)
            if m_dt < cutoff:
                continue
        if normalize_message_text_for_dedup(m.content_text) == norm_in:
            return m
    return None


def _has_inbox_state_table(db: Session) -> bool:
    try:
        if not db.info.get("has_inbox_state_table"):
            db.info["has_inbox_state_table"] = inspect(db.connection()).has_table(ConversationInboxState.__tablename__)
        return bool(db.info["has_inbox_state_table"])
    except Exception:
        return False


def conversation_unread_version(row: ConversationInboxState | None) -> str | None:
    """A row created only to store a draft has no read/unread watermark yet."""
    if row is None or not (row.is_unread or row.marked_unread_manually or row.unread_count
                           or row.last_read_at or row.last_customer_message_at):
        return None
    return format_utc_iso_timestamp(row.updated_at)


def mark_conversation_unread(
    db: Session,
    conversation_id: str,
    *,
    increment: bool = True,
    manual: bool = False,
    commit: bool = False,
) -> dict[str, Any]:
    """Mark a conversation as unread (either on new customer message or manual Pancake-style button)."""
    if not conversation_id or not _has_inbox_state_table(db):
        return {"is_unread": True, "unread_count": 1, "marked_unread_manually": manual}
    now = utcnow()
    row = db.get(ConversationInboxState, conversation_id)
    if row is None:
        row = ConversationInboxState(
            conversation_id=conversation_id,
            is_unread=True,
            unread_count=1,
            marked_unread_manually=bool(manual),
            last_customer_message_at=None if manual else now,
            updated_at=now,
        )
        db.add(row)
    else:
        row.is_unread = True
        if manual:
            row.marked_unread_manually = True
            row.unread_count = max(1, int(row.unread_count or 0))
        else:
            row.last_customer_message_at = now
            row.unread_count = int(row.unread_count or 0) + (1 if increment else 0)
            if row.unread_count <= 0:
                row.unread_count = 1
        row.updated_at = now
    if commit:
        db.commit()
    else:
        db.flush()
    return {
        "is_unread": bool(row.is_unread),
        "unread_count": int(row.unread_count or 0),
        "marked_unread_manually": bool(row.marked_unread_manually),
        "unread_version": format_utc_iso_timestamp(row.updated_at),
    }


def mark_conversation_read(
    db: Session,
    conversation_id: str,
    *,
    expected_context_version: int | None = None,
    last_seen_message_id: str | None = None,
    expected_unread_version: str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """
    Mark a conversation as read when a Sale opens & renders it or replies.
    If `expected_context_version` or `last_seen_message_id` is provided and newer messages
    have already arrived, preserve unread state and report `stale=True`.
    """
    if not conversation_id or not _has_inbox_state_table(db):
        return {
            "is_unread": False,
            "unread_count": 0,
            "marked_unread_manually": False,
            "marked_read": True,
            "stale": False,
            "unread_version": None,
        }
    clean_last_seen = (last_seen_message_id or "").strip()
    has_watermark = expected_context_version is not None or bool(clean_last_seen) or expected_unread_version is not None
    if has_watermark:
        from sqlalchemy import select

        conv_stmt = (
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .execution_options(populate_existing=True)
        )
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            conv_stmt = conv_stmt.with_for_update()
        conv = db.execute(conv_stmt).scalar_one_or_none()
    else:
        conv = db.get(Conversation, conversation_id)

    cur_cv = int(conv.context_version or 0) if conv is not None else 0
    is_stale = False
    if expected_context_version is not None and (conv is None or cur_cv != int(expected_context_version)):
        is_stale = True
    if not is_stale and clean_last_seen:
        latest_msg = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .first()
        )
        if latest_msg is None or latest_msg.id != clean_last_seen:
            is_stale = True

    if has_watermark:
        from sqlalchemy import select as _select_state

        row = db.execute(
            _select_state(ConversationInboxState)
            .where(ConversationInboxState.conversation_id == conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    else:
        row = db.get(ConversationInboxState, conversation_id)
    if expected_unread_version is not None or (has_watermark and row and row.marked_unread_manually):
        is_stale |= expected_unread_version != conversation_unread_version(row)
    if is_stale:
        return {
            "is_unread": bool(row.is_unread) if row is not None else True,
            "unread_count": int(row.unread_count or 0) if row is not None else 1,
            "marked_unread_manually": bool(row.marked_unread_manually) if row is not None else False,
            "marked_read": False,
            "stale": True,
            "context_version": cur_cv,
            "unread_version": conversation_unread_version(row),
        }

    now = utcnow()
    if row is None:
        row = ConversationInboxState(
            conversation_id=conversation_id,
            is_unread=False,
            unread_count=0,
            marked_unread_manually=False,
            last_read_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        row.is_unread = False
        row.unread_count = 0
        row.marked_unread_manually = False
        row.last_read_at = now
        row.updated_at = now
    unread_version = format_utc_iso_timestamp(row.updated_at)
    if commit:
        db.commit()
    else:
        db.flush()
    return {
        "is_unread": False,
        "unread_count": 0,
        "marked_unread_manually": False,
        "marked_read": True,
        "stale": False,
        "context_version": cur_cv,
        "unread_version": unread_version,
    }


def save_conversation_ai_draft(
    db: Session,
    conversation_id: str,
    *,
    draft_text: str,
    context_version: int | None = None,
    commit: bool = False,
) -> None:
    if not conversation_id or not _has_inbox_state_table(db):
        return
    now = utcnow()
    row = db.get(ConversationInboxState, conversation_id)
    if row is None:
        row = ConversationInboxState(
            conversation_id=conversation_id,
            ai_draft_text=(draft_text or "").strip()[:3000],
            ai_draft_context_version=context_version,
            ai_draft_updated_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        # updated_at is the unread watermark. Only draft fields change here.
        row.ai_draft_text = (draft_text or "").strip()[:3000]
        row.ai_draft_context_version = context_version
        row.ai_draft_updated_at = now
    if commit:
        db.commit()
    else:
        db.flush()


def clear_conversation_ai_draft(
    db: Session,
    conversation_id: str,
    *,
    commit: bool = False,
) -> None:
    if not conversation_id or not _has_inbox_state_table(db):
        return
    row = db.get(ConversationInboxState, conversation_id)
    if row is not None and row.ai_draft_text:
        row.ai_draft_text = None
        row.ai_draft_updated_at = utcnow()
        if commit:
            db.commit()
        else:
            db.flush()


def get_inbox_states_map(db: Session, conversation_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not conversation_ids or not _has_inbox_state_table(db):
        return {}
    rows = (
        db.query(ConversationInboxState)
        .filter(ConversationInboxState.conversation_id.in_(conversation_ids))
        .all()
    )
    return {r.conversation_id: _inbox_state(r) for r in rows}


def _inbox_state(r: ConversationInboxState) -> dict[str, Any]:
    return {
        "is_unread": bool(r.is_unread),
        "unread_count": int(r.unread_count or 0),
        "marked_unread_manually": bool(r.marked_unread_manually),
        "unread_version": conversation_unread_version(r),
        "ai_draft_text": (r.ai_draft_text or "").strip(),
        "ai_draft_context_version": r.ai_draft_context_version,
        "ai_draft_updated_at": format_inbox_vn_timestamp(r.ai_draft_updated_at),
    }


def inbox_window_metadata(db: Session, ids: list[str]) -> tuple[
    dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]
]:
    """Join tags only after paging so multiple tags never displace a conversation."""
    from app.autosale.response_sla import evaluate_conversation_sla

    states: dict[str, dict[str, Any]] = {}
    slas: dict[str, dict[str, Any]] = {}
    tags: dict[str, list[dict[str, str]]] = {}
    if not ids:
        return states, slas, tags
    models: list[type[ConversationInboxState] | type[ConversationSlaState]] = []
    if _has_inbox_state_table(db):
        models.append(ConversationInboxState)
    if inspect(db.connection()).has_table(ConversationSlaState.__tablename__):
        models.append(ConversationSlaState)
    rows = db.query(Conversation.id, ConversationTagAssignment, *models).outerjoin(
        ConversationTagAssignment, ConversationTagAssignment.conversation_id == Conversation.id
    ).filter(Conversation.id.in_(ids))
    for model in models:
        rows = rows.outerjoin(model, model.conversation_id == Conversation.id)
    now = utcnow()
    for row in rows:
        cid, tag = row[0], row[1]
        state = row._mapping.get(ConversationInboxState)
        sla = row._mapping.get(ConversationSlaState)
        if state and cid not in states:
            states[cid] = _inbox_state(state)
        if sla and cid not in slas:
            slas[cid] = evaluate_conversation_sla(sla, now_utc=now)
        if tag:
            tags.setdefault(cid, []).append({"key": tag.tag_key, "label": tag.tag_label, "color": tag.tag_color})
    return states, slas, tags


def fold_vietnamese_search_text(text: str | None) -> str:
    """Normalize text for Vietnamese diacritic-insensitive, case-insensitive Inbox search."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    raw = raw.replace("đ", "d").replace("Đ", "d")
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _collect_folded_search_matched_conv_ids(
    db: Session,
    candidate_convs: list[tuple[str, str | None, str | None, str | None, str | None]],
    folded_q: str,
    full_search: bool = False,
) -> set[str]:
    """Scan bounded candidates for accent-insensitive matches across conversations, messages, notes & profiles."""
    if not folded_q or not candidate_convs:
        return set()
    matched_ids: set[str] = set()
    candidate_ids: list[str] = []
    for cid, cname, ext_tid, order_code, src_tag in candidate_convs:
        candidate_ids.append(cid)
        if any(folded_q in fold_vietnamese_search_text(val) for val in (cname, ext_tid, order_code, src_tag)):
            matched_ids.add(cid)

    remaining = [cid for cid in candidate_ids if cid not in matched_ids]
    if remaining:
        from app.core.models import MessageContent

        for cid, msg_txt, msg_sender_name in (
            db.query(Message.conversation_id, Message.content_text, MessageContent.sender_name)
            .outerjoin(MessageContent, MessageContent.message_id == Message.id)
            .filter(Message.conversation_id.in_(remaining))
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(None if full_search else 2000)
            .yield_per(500)
        ):
            if cid not in matched_ids and (
                folded_q in fold_vietnamese_search_text(msg_txt)
                or folded_q in fold_vietnamese_search_text(msg_sender_name)
            ):
                matched_ids.add(cid)

    remaining = [cid for cid in candidate_ids if cid not in matched_ids]
    if remaining:
        for cid, note_txt in (
            db.query(ConversationInternalNote.conversation_id, ConversationInternalNote.note_text)
            .filter(ConversationInternalNote.conversation_id.in_(remaining),
                    ~ConversationInternalNote.id.startswith("pref_"))
            .limit(None if full_search else 1000)
            .yield_per(500)
        ):
            if cid not in matched_ids and folded_q in fold_vietnamese_search_text(note_txt):
                matched_ids.add(cid)

    remaining = [cid for cid in candidate_ids if cid not in matched_ids]
    if remaining:
        for cid, prof_txt in (
            db.query(CustomerProfile.conversation_id, CustomerProfile.profile_text)
            .filter(CustomerProfile.conversation_id.in_(remaining))
            .all()
        ):
            if cid not in matched_ids and folded_q in fold_vietnamese_search_text(prof_txt):
                matched_ids.add(cid)

    return matched_ids


def find_matched_message_snippets_by_conv(
    db: Session,
    conv_ids: list[str],
    search_q: str,
    *,
    max_chars: int = 80,
) -> dict[str, str]:
    """Return the newest matching message excerpt per conversation when searching by query."""
    clean_q = (search_q or "").strip()
    if not clean_q or not conv_ids:
        return {}
    folded_q = fold_vietnamese_search_text(clean_q)
    lower_q = clean_q.lower()
    from app.core.models import MessageContent

    out: dict[str, str] = {}
    for cid, raw_txt, raw_sender_name in (
        db.query(Message.conversation_id, Message.content_text, MessageContent.sender_name)
        .outerjoin(MessageContent, MessageContent.message_id == Message.id)
        .filter(Message.conversation_id.in_(conv_ids))
        .order_by(Message.created_at.desc(), Message.id.desc())
        .all()
    ):
        if cid in out:
            continue
        cleaned = _MEDIA_MD_TAG_RE.sub("", str(raw_txt or ""))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        sender_clean = str(raw_sender_name or "").strip()
        if not cleaned and not sender_clean:
            continue
        text_match = bool(cleaned) and (
            (lower_q in cleaned.lower())
            or (bool(folded_q) and folded_q in fold_vietnamese_search_text(cleaned))
        )
        sender_match = bool(sender_clean) and (
            (lower_q in sender_clean.lower())
            or (bool(folded_q) and folded_q in fold_vietnamese_search_text(sender_clean))
        )
        if not text_match and not sender_match:
            continue
        if sender_match and not text_match:
            preview_body = f"{sender_clean}: {cleaned}" if cleaned else sender_clean
            out[cid] = preview_body[:max_chars]
            continue
        if len(cleaned) <= max_chars:
            excerpt = cleaned
        else:
            pos = cleaned.lower().find(lower_q)
            if pos < 0:
                pos = 0
            start = max(0, pos - 20)
            end = start + max_chars
            if end > len(cleaned):
                end = len(cleaned)
                start = max(0, end - max_chars)
            excerpt = ("..." if start > 0 else "") + cleaned[start:end].strip() + ("..." if end < len(cleaned) else "")
        out[cid] = f"🔍 {excerpt}"
        if len(out) >= len(conv_ids):
            break
    return out


def fetch_latest_messages_and_counts(
    db: Session,
    conv_ids: list[str],
) -> tuple[dict[str, Message], dict[str, int]]:
    """
    Fetch ONLY the message count and latest `Message` row per conversation via SQL aggregation + join,
    avoiding loading full message histories of all conversations into Python RAM on every poll.
    """
    if not conv_ids:
        return {}, {}

    latest_subq = (
        db.query(
            Message.conversation_id.label("cid"),
            func.count().label("total"),
            func.max(Message.created_at).label("max_dt"),
        )
        .filter(Message.conversation_id.in_(conv_ids))
        .group_by(Message.conversation_id)
        .subquery()
    )
    last_msg_by_conv: dict[str, Message] = {}
    msg_count_by_conv: dict[str, int] = {}
    for m_row, total in (
        db.query(Message, latest_subq.c.total)
        .join(
            latest_subq,
            and_(
                Message.conversation_id == latest_subq.c.cid,
                Message.created_at.is_not_distinct_from(latest_subq.c.max_dt),
            ),
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .all()
    ):
        if m_row.conversation_id not in last_msg_by_conv:
            last_msg_by_conv[m_row.conversation_id] = m_row
            msg_count_by_conv[m_row.conversation_id] = int(total)

    return last_msg_by_conv, msg_count_by_conv


_CONNECTOR_ACCOUNT_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("acc_meta_", ("meta_page",)),
    ("acc_pancake_", ("pancake_chat", "pancake")),
    ("acc_zalo_", ("zalo_personal", "zalo_ctdozlite")),
    ("acc_zalooa_", ("zalo_oa",)),
    ("acc_tiktok_", ("tiktok_business", "tiktok_shop")),
)


def _derive_connector_account_id(connector_type: str, external_id: str) -> str:
    ext = (external_id or "").strip()
    if not ext:
        return ""
    if connector_type == "meta_page":
        return f"acc_meta_{ext[:24]}"
    if connector_type in ("pancake_chat", "pancake"):
        return f"acc_pancake_{ext}"
    if connector_type in ("zalo_personal", "zalo_ctdozlite"):
        return f"acc_zalo_{ext[:24]}"
    if connector_type == "zalo_oa":
        return f"acc_zalooa_{ext[:20]}"
    if connector_type in ("tiktok_business", "tiktok_shop"):
        return f"acc_tiktok_{ext[:20]}"
    return ""


def _disabled_thread_prefixes_for_connection(connector_type: str, external_id: str) -> tuple[str, ...]:
    ext = (external_id or "").strip()
    if not ext:
        return ()
    if connector_type == "meta_page":
        return (f"meta_msg:{ext}:", f"meta_cmt:{ext}:")
    if connector_type in ("pancake_chat", "pancake"):
        return (f"pancake:{ext}:",)
    if connector_type in ("zalo_personal", "zalo_ctdozlite"):
        return (f"zalo:{ext}:",)
    if connector_type == "zalo_oa":
        return (f"zalo_oa:{ext}:",)
    if connector_type in ("tiktok_business", "tiktok_shop"):
        return (f"tiktok:{ext}:",)
    return ()


def _get_connection_filter_state(db: Session) -> dict[str, Any]:
    conn_rows = db.query(
        ExternalConnection.id,
        ExternalConnection.connector_type,
        ExternalConnection.external_id,
        ExternalConnection.account_id,
        ExternalConnection.enabled,
    ).all()
    types_with_conns: set[str] = set()
    enabled_account_ids: set[str] = set()
    enabled_account_ids_by_type: dict[str, set[str]] = {}
    disabled_account_ids: set[str] = set()
    disabled_source_tags: set[str] = set()
    disabled_thread_prefixes: list[str] = []

    for cid, ctype, ext_id, acc_id, enabled in conn_rows:
        ctype_s = str(ctype or "").strip()
        ext_s = str(ext_id or "").strip()
        acc_s = str(acc_id or "").strip()
        derived_acc = _derive_connector_account_id(ctype_s, ext_s)
        if ctype_s:
            types_with_conns.add(ctype_s)
        if enabled:
            for cand in (acc_s, derived_acc):
                if cand:
                    enabled_account_ids.add(cand)
                    enabled_account_ids_by_type.setdefault(ctype_s, set()).add(cand)
        else:
            for cand in (acc_s, derived_acc):
                if cand:
                    disabled_account_ids.add(cand)
            if cid and ctype_s:
                disabled_source_tags.add(f"src:{ctype_s}:{cid}")
            disabled_thread_prefixes.extend(_disabled_thread_prefixes_for_connection(ctype_s, ext_s))

    disabled_account_ids -= enabled_account_ids
    return {
        "types_with_conns": types_with_conns,
        "enabled_account_ids": enabled_account_ids,
        "enabled_account_ids_by_type": enabled_account_ids_by_type,
        "disabled_account_ids": disabled_account_ids,
        "disabled_source_tags": disabled_source_tags,
        "disabled_thread_prefixes": list(dict.fromkeys(disabled_thread_prefixes)),
    }


def _apply_active_connection_filter(db: Session, query: Any) -> Any:
    state = _get_connection_filter_state(db)
    paused = select(Account.id).where(
        Account.status == AccountStatus.PAUSED.value,
        or_(*[Account.id.like(f"{pfx}%") for pfx, _ in _CONNECTOR_ACCOUNT_PREFIXES]),
    )
    query = query.filter(~Conversation.account_id.in_(paused))
    excluded_acc_ids = state["disabled_account_ids"]
    if excluded_acc_ids:
        query = query.filter(not_(Conversation.account_id.in_(excluded_acc_ids)))

    disabled_tags: set[str] = state["disabled_source_tags"]
    if disabled_tags:
        query = query.filter(
            or_(
                Conversation.source_tag.is_(None),
                not_(Conversation.source_tag.in_(disabled_tags)),
            )
        )

    for th_pfx in state["disabled_thread_prefixes"]:
        query = query.filter(
            or_(
                Conversation.external_thread_id.is_(None),
                not_(Conversation.external_thread_id.like(f"{th_pfx}%")),
            )
        )

    types_with_conns: set[str] = state["types_with_conns"]
    enabled_by_type: dict[str, set[str]] = state["enabled_account_ids_by_type"]
    for pfx, ctypes in _CONNECTOR_ACCOUNT_PREFIXES:
        if any(ct in types_with_conns for ct in ctypes):
            allowed_accs: set[str] = set()
            for ct in ctypes:
                allowed_accs.update(enabled_by_type.get(ct, set()))
            if allowed_accs:
                query = query.filter(
                    or_(
                        not_(Conversation.account_id.like(f"{pfx}%")),
                        Conversation.account_id.in_(allowed_accs),
                    )
                )
            else:
                query = query.filter(not_(Conversation.account_id.like(f"{pfx}%")))
    return query


def list_active_inbox_accounts(db: Session) -> list[dict[str, str]]:
    """Return active Page / Channel accounts eligible for the Inbox Page/Account filter dropdown."""
    state = _get_connection_filter_state(db)
    excluded_acc_ids = state["disabled_account_ids"]
    types_with_conns: set[str] = state["types_with_conns"]
    enabled_by_type: dict[str, set[str]] = state["enabled_account_ids_by_type"]
    enabled_acc_ids: set[str] = state["enabled_account_ids"]

    conv_acc_ids = {
        str(row[0])
        for row in db.query(Conversation.account_id).distinct().all()
        if row[0]
    }
    accounts = (
        db.query(Account)
        .filter(Account.status != AccountStatus.PAUSED.value)
        .order_by(Account.name.asc(), Account.id.asc())
        .all()
    )
    items: list[dict[str, str]] = []
    for acc in accounts:
        if acc.id in excluded_acc_ids:
            continue
        orphaned = False
        for pfx, ctypes in _CONNECTOR_ACCOUNT_PREFIXES:
            if acc.id.startswith(pfx) and any(ct in types_with_conns for ct in ctypes):
                allowed: set[str] = set()
                for ct in ctypes:
                    allowed.update(enabled_by_type.get(ct, set()))
                if acc.id not in allowed:
                    orphaned = True
                break
        if orphaned:
            continue
        if acc.id not in enabled_acc_ids and acc.id not in conv_acc_ids:
            continue
        if acc.id.startswith("acc_pancake_"):
            eff_channel = "PANCAKE"
            ch_label = "Pancake"
        elif acc.channel_type == ChannelType.FANPAGE.value:
            eff_channel = "FANPAGE"
            ch_label = "Fanpage"
        elif acc.channel_type == ChannelType.ZALO.value:
            eff_channel = "ZALO"
            ch_label = "Zalo"
        elif acc.channel_type == ChannelType.PERSONAL.value:
            eff_channel = "PERSONAL"
            ch_label = "FB cá nhân"
        elif acc.channel_type == ChannelType.TIKTOK.value:
            eff_channel = "TIKTOK"
            ch_label = "TikTok"
        else:
            eff_channel = acc.channel_type or ""
            ch_label = eff_channel or "Khác"
        items.append(
            {
                "id": acc.id,
                "name": (acc.name or acc.id).strip(),
                "channel_type": eff_channel,
                "channel_label": ch_label,
            }
        )
    return items


def _inbox_query(
    db: Session,
    *,
    channel: str | None = "",
    peer: str = "",
    account_id: str = "",
    q: str = "",
    handoff: str = "",
    outcome: str = "",
    include_disconnected: bool = False,
    full_search: bool = False,
    allowed_account_ids: tuple[str, ...] | None = None,
) -> tuple[Any, Any]:
    valid_channels = (
        ChannelType.PERSONAL.value,
        ChannelType.FANPAGE.value,
        ChannelType.ZALO.value,
        ChannelType.TIKTOK.value,
        ChannelType.WEBSITE.value,
    )
    clean_ch = (channel or "").strip()
    query = db.query(Conversation)
    if not include_disconnected:
        query = _apply_active_connection_filter(db, query)

    if allowed_account_ids is not None:
        if len(allowed_account_ids) == 0:
            query = query.filter(literal(False))
        else:
            query = query.filter(Conversation.account_id.in_(list(allowed_account_ids)))

    clean_acc_id = (account_id or "").strip()
    if clean_acc_id:
        query = query.filter(Conversation.account_id == clean_acc_id)

    if peer in ("PERSON", "GROUP", "COMMENT"):
        from app.core.models import ConversationContext

        query = query.outerjoin(ConversationContext, ConversationContext.conversation_id == Conversation.id).filter(
            func.coalesce(ConversationContext.peer_kind, "PERSON") == peer
        )
    if clean_ch == "PANCAKE":
        query = query.filter(
            or_(
                Conversation.account_id.like("acc_pancake_%"),
                Conversation.external_thread_id.like("pancake:%"),
            )
        )
    elif clean_ch == ChannelType.FANPAGE.value:
        query = query.filter(
            and_(
                Conversation.channel_type == ChannelType.FANPAGE.value,
                not_(Conversation.account_id.like("acc_pancake_%")),
                not_(Conversation.external_thread_id.like("pancake:%")),
            )
        )
    elif clean_ch in valid_channels:
        query = query.filter(Conversation.channel_type == clean_ch)

    clean_handoff = (handoff or "").strip()
    if clean_handoff in {h.value for h in HandoffState}:
        query = query.filter(Conversation.handoff_state == clean_handoff)

    clean_outcome = (outcome or "").strip()
    if clean_outcome in ("QUALIFIED", "WON", "LOST"):
        query = query.filter(Conversation.lead_outcome == clean_outcome)

    latest_at = (
        db.query(Message.created_at)
        .filter(Message.conversation_id == Conversation.id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
        .correlate(Conversation)
        .scalar_subquery()
    )
    activity_at = func.coalesce(latest_at, Conversation.created_at)

    search_q = (q or "").strip()
    if search_q:
        from app.core.models import MessageContent

        like_pat = f"%{search_q}%"
        search_predicates: list[Any] = [
            Conversation.customer_name.ilike(like_pat),
            Conversation.external_thread_id.ilike(like_pat),
            Conversation.order_code.ilike(like_pat),
            Conversation.source_tag.ilike(like_pat),
            exists().where(and_(Message.conversation_id == Conversation.id, Message.content_text.ilike(like_pat))),
            exists().where(
                and_(
                    Message.conversation_id == Conversation.id,
                    MessageContent.message_id == Message.id,
                    MessageContent.sender_name.ilike(like_pat),
                )
            ),
            exists().where(
                and_(
                    ConversationInternalNote.conversation_id == Conversation.id,
                    ~ConversationInternalNote.id.startswith("pref_"),
                    ConversationInternalNote.note_text.ilike(like_pat),
                )
            ),
            exists().where(
                and_(
                    CustomerProfile.conversation_id == Conversation.id,
                    CustomerProfile.profile_text.ilike(like_pat),
                )
            ),
        ]
        if inspect(db.connection()).has_table("desk_sales_order_drafts"):
            from app.autosale.sales_tools import SalesOrderDraft

            search_predicates.append(
                exists().where(
                    and_(
                        SalesOrderDraft.conversation_id == Conversation.id,
                        or_(
                            SalesOrderDraft.id.ilike(like_pat),
                            SalesOrderDraft.sku.ilike(like_pat),
                        ),
                    )
                )
            )
        sql_search_clause = or_(*search_predicates)
        folded_q = fold_vietnamese_search_text(search_q)
        extra_ids: set[str] = set()
        if folded_q:
            from itertools import batched

            candidates = (
                query.with_entities(
                    Conversation.id, Conversation.customer_name, Conversation.external_thread_id,
                    Conversation.order_code, Conversation.source_tag,
                )
                .order_by(activity_at.desc().nullslast(), Conversation.created_at.desc().nullslast(), Conversation.id.desc())
                .limit(None if full_search else 500)
                .yield_per(500)
            )
            for batch in batched(candidates, 500):
                extra_ids.update(_collect_folded_search_matched_conv_ids(
                    db, [(r[0], r[1], r[2], r[3], r[4]) for r in batch], folded_q, full_search,
                ))
        if extra_ids:
            query = query.filter(or_(sql_search_clause, Conversation.id.in_(extra_ids)))
        else:
            query = query.filter(sql_search_clause)

    return query, activity_at


def query_inbox_conversations_window(db: Session, *, limit: int = 60, **filters: Any) -> list[Conversation]:
    query, activity_at = _inbox_query(db, **filters)
    order_clauses: list[Any] = []
    if _has_inbox_state_table(db):
        query = query.outerjoin(
            ConversationInboxState,
            ConversationInboxState.conversation_id == Conversation.id,
        )
        unread_rank = case((ConversationInboxState.is_unread.is_(True), 1), else_=0)
        order_clauses.append(unread_rank.desc())
    order_clauses.extend(
        [
            activity_at.desc().nullslast(),
            Conversation.created_at.desc().nullslast(),
            Conversation.id.desc(),
        ]
    )

    safe_limit = max(1, int(limit))
    return query.order_by(*order_clauses).limit(safe_limit).all()


VALID_INBOX_BUCKETS: tuple[str, ...] = (
    "all",
    "mine",
    "unassigned",
    "unread",
    "waiting_sale",
    "overdue",
    "ai",
    "failed",
    "needs_reconciliation",
)


def _bucket_predicates(
    *,
    viewer_user_id: str | None,
    now_utc: datetime,
) -> dict[str, Any]:
    from app.core.desk_collab import ConversationAssignment
    from app.core.models import OutboundDispatch

    unread_pred = ConversationInboxState.is_unread.is_(True)
    clean_uid = (viewer_user_id or "").strip()
    mine_pred = (
        exists().where(
            ConversationAssignment.conversation_id == Conversation.id,
            ConversationAssignment.assigned_user_id == clean_uid,
        )
        if clean_uid
        else literal(False)
    )
    unassigned_pred = not_(
        exists().where(
            ConversationAssignment.conversation_id == Conversation.id,
            ConversationAssignment.assigned_user_id.is_not(None),
            func.trim(ConversationAssignment.assigned_user_id) != "",
        )
    )
    waiting_sale_pred = Conversation.handoff_state == HandoffState.WAITING_HUMAN.value
    overdue_pred = or_(
        exists().where(
            ConversationSlaState.conversation_id == Conversation.id,
            ConversationSlaState.awaiting_human_since.is_not(None),
            ConversationSlaState.response_due_at.is_not(None),
            ConversationSlaState.response_due_at <= now_utc,
        ),
        and_(
            Conversation.handoff_state == HandoffState.WAITING_HUMAN.value,
            exists().where(
                ConversationAssignment.conversation_id == Conversation.id,
                ConversationAssignment.first_human_response_at.is_(None),
                ConversationAssignment.sla_deadline_at.is_not(None),
                ConversationAssignment.sla_deadline_at <= now_utc,
            ),
        ),
    )
    ai_pred = Conversation.handoff_state.in_(
        [HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value]
    )
    failed_pred = exists().where(
        Task.conversation_id == Conversation.id,
        Task.status == TaskStatus.FAILED.value,
    )
    needs_reconciliation_pred = or_(
        exists().where(
            Task.conversation_id == Conversation.id,
            Task.status.in_(
                [TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value]
            ),
        ),
        exists().where(
            OutboundDispatch.task_id == Task.id,
            Task.conversation_id == Conversation.id,
            OutboundDispatch.delivery_status == "uncertain",
        ),
    )
    return {
        "mine": mine_pred,
        "unassigned": unassigned_pred,
        "unread": unread_pred,
        "waiting_sale": waiting_sale_pred,
        "overdue": overdue_pred,
        "ai": ai_pred,
        "failed": failed_pred,
        "needs_reconciliation": needs_reconciliation_pred,
    }


def compute_inbox_filter_and_channel_counts(
    db: Session,
    *,
    allowed_account_ids: tuple[str, ...] | None = None,
    viewer_user_id: str | None = None,
    channel: str = "",
    account_id: str = "",
    peer: str = "",
    q: str = "",
    handoff: str = "",
    outcome: str = "",
    tag: str = "",
    now: datetime | None = None,
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Compute ACL-scoped queue bucket counts, channel counts, and account/nick counts."""
    from app.core.desk_sync import ensure_desk_sync_tables

    ensure_desk_sync_tables(db)
    now_utc = normalize_utc_datetime(now) or utcnow()

    # Channel & account counts ignore channel/account_id filters so the rail stays informative,
    # while strictly honoring `allowed_account_ids` and active connections.
    rail_query, _ = _inbox_query(
        db,
        channel="",
        account_id="",
        peer=peer,
        q=q,
        handoff=handoff,
        outcome=outcome,
        allowed_account_ids=allowed_account_ids,
        full_search=True,
    )
    if tag.strip():
        rail_query = rail_query.filter(
            exists().where(
                ConversationTagAssignment.conversation_id == Conversation.id,
                func.lower(ConversationTagAssignment.tag_key) == tag.strip().lower(),
            )
        )
    channel_counts: dict[str, int] = {
        "ALL": 0,
        "ZALO": 0,
        "FANPAGE": 0,
        "PANCAKE": 0,
        "PERSONAL": 0,
        "TIKTOK": 0,
        "WEBSITE": 0,
    }
    account_counts: dict[str, int] = {}
    for cid, ch_type, acc_id, ext_tid in rail_query.with_entities(
        Conversation.id,
        Conversation.channel_type,
        Conversation.account_id,
        Conversation.external_thread_id,
    ).all():
        _ = cid
        channel_counts["ALL"] += 1
        acc_key = str(acc_id or "")
        if acc_key:
            account_counts[acc_key] = account_counts.get(acc_key, 0) + 1
        is_pk = acc_key.startswith("acc_pancake_") or str(ext_tid or "").startswith("pancake:")
        if is_pk:
            channel_counts["PANCAKE"] = channel_counts.get("PANCAKE", 0) + 1
        elif ch_type in channel_counts:
            channel_counts[ch_type] = channel_counts.get(ch_type, 0) + 1

    # Queue bucket counts respect active channel/account_id scope as well as ACL.
    scoped_query, _ = _inbox_query(
        db,
        channel=channel,
        account_id=account_id,
        peer=peer,
        q=q,
        handoff=handoff,
        outcome=outcome,
        allowed_account_ids=allowed_account_ids,
        full_search=True,
    )
    scoped_query = scoped_query.outerjoin(
        ConversationInboxState,
        ConversationInboxState.conversation_id == Conversation.id,
    )
    if tag.strip():
        scoped_query = scoped_query.filter(
            exists().where(
                ConversationTagAssignment.conversation_id == Conversation.id,
                func.lower(ConversationTagAssignment.tag_key) == tag.strip().lower(),
            )
        )
    from app.core.desk_reads import join_staff_reads

    scoped_query, unread, _ = join_staff_reads(scoped_query, viewer_user_id)
    preds = _bucket_predicates(viewer_user_id=viewer_user_id, now_utc=now_utc)
    preds["unread"] = unread
    row = scoped_query.with_entities(
        func.count(Conversation.id),
        func.sum(case((preds["mine"], 1), else_=0)),
        func.sum(case((preds["unassigned"], 1), else_=0)),
        func.sum(case((preds["unread"], 1), else_=0)),
        func.sum(case((preds["waiting_sale"], 1), else_=0)),
        func.sum(case((preds["overdue"], 1), else_=0)),
        func.sum(case((preds["ai"], 1), else_=0)),
        func.sum(case((preds["failed"], 1), else_=0)),
        func.sum(case((preds["needs_reconciliation"], 1), else_=0)),
    ).first()
    filter_counts = {
        "all": int((row[0] if row else 0) or 0),
        "mine": int((row[1] if row else 0) or 0),
        "unassigned": int((row[2] if row else 0) or 0),
        "unread": int((row[3] if row else 0) or 0),
        "waiting_sale": int((row[4] if row else 0) or 0),
        "overdue": int((row[5] if row else 0) or 0),
        "ai": int((row[6] if row else 0) or 0),
        "failed": int((row[7] if row else 0) or 0),
        "needs_reconciliation": int((row[8] if row else 0) or 0),
    }
    return filter_counts, channel_counts, account_counts


def inbox_conversation_page(
    db: Session, *, stop_all: bool, cursor: str, limit: int, offset: int, who: str,
    tag: str, unread_only: bool, unread_first: bool = False,
    bucket: str = "", viewer_user_id: str | None = None, now: datetime | None = None,
    **filters: Any,
) -> tuple[list[Conversation], dict[str, int], int, str | None]:
    """Count filtered roles before seeking through the Inbox or Desk conversation list."""
    from app.core.desk_sync import ensure_desk_sync_tables
    from app.core.models import SystemFlag

    clean_bucket = (bucket or "").strip().lower()
    if clean_bucket and clean_bucket != "all":
        ensure_desk_sync_tables(db)

    query, activity = _inbox_query(db, full_search=True, **filters)
    state = ConversationInboxState
    query = query.join(Account, Account.id == Conversation.account_id).outerjoin(
        state, state.conversation_id == Conversation.id,
    )
    from app.core.desk_reads import join_staff_reads

    query, unread, personal_count = join_staff_reads(query, viewer_user_id)
    unread_rank = case((unread, 1), else_=0)
    if unread_only:
        query = query.filter(unread)
    if tag.strip():
        query = query.filter(exists().where(
            ConversationTagAssignment.conversation_id == Conversation.id,
            func.lower(ConversationTagAssignment.tag_key) == tag.strip().lower(),
        ))
    if clean_bucket and clean_bucket != "all":
        preds = _bucket_predicates(
            viewer_user_id=viewer_user_id,
            now_utc=normalize_utc_datetime(now) or utcnow(),
        )
        preds["unread"] = unread
        if clean_bucket in preds:
            query = query.filter(preds[clean_bucket])
        else:
            raise ValueError(f"Invalid inbox bucket: {clean_bucket}")
    human = Conversation.handoff_state == HandoffState.HUMAN_ACTIVE.value
    paused = or_(literal(stop_all), Account.stop_flag.is_(True), Account.status != AccountStatus.ACTIVE.value)
    yielding = exists().where(
        SystemFlag.key == "yield_until:" + Conversation.id,
        SystemFlag.value > utcnow().isoformat(),
    )
    # Same priority as compute_conversation_who_state.
    role = case(
        (Conversation.handoff_state == HandoffState.WAITING_HUMAN.value, "you"),
        (func.trim(state.ai_draft_text) != "", "you"),
        (and_(unread, or_(human, paused)), "you"),
        (human, "owner"),
        (paused, "log"),
        (and_(Conversation.handoff_state == HandoffState.AI_AUTO.value, yielding), "owner"),
        else_="ai",
    ).label("role")
    counts = {**summarize_who_counts([]), "unread": 0}
    grouped = query.with_entities(role, personal_count.label("unread_count"), unread.label("unread")).subquery()
    for key, count, n in db.query(grouped.c.role, func.count(), func.sum(
        case((grouped.c.unread, grouped.c.unread_count), else_=0)
    )).group_by(grouped.c.role):
        counts[key] = count
        counts["all"] += count
        counts["unread"] += int(n or 0)
    role_filter = who.strip().lower()
    if role_filter in {"you", "ai", "log", "owner"}:
        query = query.filter(role == role_filter)
    else:
        role_filter = "all"
    if unread_first:
        if cursor:
            parts = cursor.split("|")
            if len(parts) != 3:
                raise ValueError("Invalid conversation cursor")
            unread_flag, stamp, cid = parts
            if unread_flag not in ("0", "1") or not cid or len(cid) > 64 or offset:
                raise ValueError("Invalid conversation cursor")
            ts = normalize_utc_datetime(datetime.fromisoformat(stamp))
            if ts is None:
                raise ValueError("Invalid conversation cursor")
            cursor_unread = int(unread_flag)
            cursor_created = db.scalar(
                select(Conversation.created_at).where(Conversation.id == cid)
            )
            cursor_created_utc = normalize_utc_datetime(cursor_created)
            if cursor_created_utc is not None:
                query = query.filter(
                    tuple_(unread_rank, activity, Conversation.created_at, Conversation.id)
                    < (cursor_unread, ts, cursor_created_utc, cid)
                )
            else:
                query = query.filter(
                    tuple_(unread_rank, activity, Conversation.id) < (cursor_unread, ts, cid)
                )
        page_unread = (
            query.add_columns(unread_rank, activity)
            .order_by(unread_rank.desc(), activity.desc(), Conversation.created_at.desc(), Conversation.id.desc())
            .offset(offset)
            .limit(limit + 1)
            .all()
        )
        next_cursor = None
        if len(page_unread) > limit:
            tail, last_unread, last_activity = page_unread[limit - 1]
            next_cursor = f"{1 if last_unread else 0}|{format_utc_iso_timestamp(last_activity)}|{tail.id}"
        return [c for c, _, _ in page_unread[:limit]], counts, counts[role_filter], next_cursor
    if cursor:
        stamp, _, cid = cursor.partition("|")
        ts = normalize_utc_datetime(datetime.fromisoformat(stamp))
        if not cid or len(cid) > 64 or offset or ts is None:
            raise ValueError("Invalid conversation cursor")
        query = query.filter(tuple_(activity, Conversation.id) < (ts, cid))
    page = (query.add_columns(activity).order_by(activity.desc(), Conversation.id.desc())
            .offset(offset).limit(limit + 1).all())
    next_cursor = None
    if len(page) > limit:
        tail, last_activity = page[limit - 1]
        next_cursor = f"{format_utc_iso_timestamp(last_activity)}|{tail.id}"
    return [c for c, _ in page[:limit]], counts, counts[role_filter], next_cursor


def humanize_ai_failure_reason(raw_error: str) -> str:
    """Translate internal AI failure/handoff codes into clear operator-facing Vietnamese status."""
    raw = (raw_error or "").strip()
    upper = raw.upper()
    if "INBOX_V5_" in upper:
        return "Đã chặn tự gửi. Sale kiểm tra lại chế độ gửi, tin mới và thông tin kho."
    if "BLOCKED_SALES_REVIEW:" in upper:
        return "Cần Sale xử lý · " + raw.split("BLOCKED_SALES_REVIEW:", 1)[-1][:160]
    if "BRAIN_DRAFT_REVIEW" in upper:
        return "AI đã lưu nháp. Sale cần kiểm tra trước khi gửi."
    if "BLOCKED_EVIDENCE" in upper or "BLOCKED_CATALOG_CHANGED" in upper:
        return "Chưa gửi · AI chưa đối chiếu được dữ kiện với phiên bản kho hiện tại."
    if "BLOCKED_HALLUCINATED_PRICE" in upper:
        return "Chưa gửi · Không xác minh được giá AI nêu. Sale cần đối chiếu giá kho."
    if "BLOCKED_MODEL_MISMATCH" in upper:
        return "Chưa gửi · Mã máy hoặc năm sản xuất không khớp yêu cầu. Sale cần kiểm tra."
    if "BLOCKED_UNKNOWN_SKU" in upper or "BLOCKED_SKU" in upper:
        return "Chưa gửi · Chưa xác minh được mã hàng. Hãy kiểm tra lại kho."
    if "CATALOG_STALE" in upper:
        return "Dữ liệu kho đã cũ. Hãy đồng bộ lại trước khi báo giá."
    if "NO_SELLABLE_CATALOG_ITEMS" in upper:
        return "Chưa tìm thấy máy ở trạng thái CON_HANG. Kiểm tra bộ lọc và đồng bộ kho."
    if "STOP_ALL" in upper:
        return "AI đang tạm dừng do công tắc STOP_ALL đang bật."
    if "CIRCUIT_BREAKER" in upper:
        return "AI đang tạm nghỉ chống spam cho hội thoại này."
    if "HUMAN_YIELD" in upper:
        return "AI đang tạm nhường vì Sale vừa nhắn tay."
    if "NINEROUTER_TIMEOUT" in upper:
        return f"9Router chưa trả lời trong {settings.ai_chat_timeout_seconds:g} giây mỗi model. Chưa gửi tin."
    if "NINEROUTER_HTTP_ERROR:" in upper:
        return "9Router trả về HTTP " + upper.split("NINEROUTER_HTTP_ERROR:", 1)[1][:3] + ". Chưa gửi tin."
    if any(tok in upper for tok in ("TIMEOUT", "502", "503", "429", "CONNECTION", "PROVIDER_EXCEPTION")):
        return "AI gặp lỗi kết nối/quá tải nhà cung cấp LLM. Bấm 'AI soạn' hoặc thử lại sau vài giây."
    if "GUARDRAIL" in upper:
        return f"Chốt kiểm giá kho chặn câu trả lời AI ({raw[:120]})."
    return f"AI chưa gửi được tin: {raw[:180]}" if raw else "AI chưa thể trả lời hội thoại này."


def _compute_ai_activity_from_task(
    task: Task | None,
    *,
    latest_msg_origin: str = "",
    latest_msg_created_at: datetime | None = None,
    latest_non_customer_at: datetime | None = None,
) -> dict[str, Any] | None:
    if task is None:
        return None
    st = str(task.status or "").strip().upper()
    if st == TaskStatus.PENDING.value:
        return {
            "phase": "queued",
            "level": "working",
            "label": "AI đang xếp hàng chờ xử lý...",
            "detail": "",
        }
    if st == TaskStatus.LEASED.value:
        return {
            "phase": "thinking",
            "level": "working",
            "label": "AI đang suy nghĩ & kiểm tra kho giá chuẩn...",
            "detail": "",
        }
    if st == TaskStatus.SENDING.value:
        return {
            "phase": "sending",
            "level": "working",
            "label": "AI đang gửi tin nhắn tới khách...",
            "detail": "",
        }
    if st in (TaskStatus.CANCELLED_STALE.value, TaskStatus.FAILED.value, TaskStatus.UNCERTAIN.value,
              TaskStatus.BLOCKED_CATALOG_CHANGED.value):
        err_msg = str(task.error_message or "").strip()
        if not err_msg:
            return None
        upper_err = err_msg.upper()
        # Draft and handoff decisions already have dedicated Inbox states, not delivery errors.
        if upper_err.startswith(("AI_EXPLICIT_HANDOFF:", "BRAIN_DRAFT_REVIEW", "AI_WAIT")):
            return None
        # Ignore intentional cancellation caused by human takeover or obsolete context
        if any(
            skip in upper_err
            for skip in ("HANDOFF_NO_LONGER_AI_AUTO", "HUMAN_ACTIVE", "CONVERSATION_ARCHIVED", "CANCELLED AFTER AI FAILURE")
        ):
            return None
        task_ts = normalize_utc_datetime(task.created_at)
        reply_ts = normalize_utc_datetime(latest_non_customer_at)
        if reply_ts is not None and task_ts is not None and reply_ts > task_ts:
            return None
        cust_ts = normalize_utc_datetime(latest_msg_created_at)
        if latest_msg_origin == SenderOrigin.CUSTOMER.value and cust_ts is not None and task_ts is not None:
            if abs((task_ts - cust_ts).total_seconds()) > 900 and task_ts < cust_ts:
                return None
        return {
            "phase": "blocked",
            "level": "error",
            "label": humanize_ai_failure_reason(err_msg),
            "detail": err_msg[:240],
        }
    return None


def get_effective_conversation_ai_activity(
    db: Session,
    conv_id: str,
    *,
    latest_msg_origin: str = "",
    latest_msg_created_at: datetime | None = None,
) -> dict[str, Any] | None:
    """Resolve real-time AI activity from live in-memory state + latest AI Task in DB."""
    from app.core.realtime_bus import get_conversation_ai_activity

    mem_act = get_conversation_ai_activity(conv_id)
    if mem_act is not None and mem_act.get("level") == "working":
        return mem_act

    latest_task = (
        db.query(Task)
        .filter(
            Task.conversation_id == conv_id,
            Task.origin == TaskOrigin.AI.value,
            Task.type == TaskType.MESSENGER_SEND.value,
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
        .first()
    )
    latest_reply = (
        db.query(Message.created_at)
        .filter(
            Message.conversation_id == conv_id,
            Message.sender_origin != SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    task_act = _compute_ai_activity_from_task(
        latest_task,
        latest_msg_origin=latest_msg_origin,
        latest_msg_created_at=latest_msg_created_at,
        latest_non_customer_at=latest_reply[0] if latest_reply else None,
    )
    if task_act is not None:
        return task_act
    if mem_act is not None:
        return mem_act
    return None


def get_effective_ai_activities_map(
    db: Session,
    conv_ids: list[str],
    last_msg_by_conv: dict[str, Message],
) -> dict[str, dict[str, Any]]:
    """Batch-resolve effective AI activity across a conversation window in O(1) SQL queries."""
    from app.core.realtime_bus import get_conversation_ai_activity

    result: dict[str, dict[str, Any]] = {}
    if not conv_ids:
        return result

    need_db: list[str] = []
    mem_fallback: dict[str, dict[str, Any]] = {}
    for cid in conv_ids:
        mem_act = get_conversation_ai_activity(cid)
        if mem_act is not None and mem_act.get("level") == "working":
            result[cid] = mem_act
        else:
            if mem_act is not None:
                mem_fallback[cid] = mem_act
            need_db.append(cid)

    if need_db:
        latest_task_by_conv: dict[str, Task] = {}
        for t in (
            db.query(Task)
            .filter(
                Task.conversation_id.in_(need_db),
                Task.origin == TaskOrigin.AI.value,
                Task.type == TaskType.MESSENGER_SEND.value,
            )
            .order_by(Task.created_at.desc(), Task.id.desc())
            .limit(len(need_db) * 3)
            .all()
        ):
            if t.conversation_id and t.conversation_id not in latest_task_by_conv:
                latest_task_by_conv[t.conversation_id] = t

        for cid in need_db:
            lm = last_msg_by_conv.get(cid)
            lm_origin = str(lm.sender_origin or "") if lm else ""
            lm_created = lm.created_at if lm else None
            non_cust_at = lm.created_at if (lm and lm_origin != SenderOrigin.CUSTOMER.value) else None
            task_act = _compute_ai_activity_from_task(
                latest_task_by_conv.get(cid),
                latest_msg_origin=lm_origin,
                latest_msg_created_at=lm_created,
                latest_non_customer_at=non_cust_at,
            )
            if task_act is not None:
                result[cid] = task_act
            elif cid in mem_fallback:
                result[cid] = mem_fallback[cid]
    return result


def record_customer_opt_out(db: Session, conversation_id: str) -> None:
    """Persist the model's decision and stop scheduled contact in the current transaction."""
    from app.autosale.followups import cancel_followups_for_conversation

    cancel_followups_for_conversation(db, conversation_id=conversation_id, reason="CUSTOMER_OPT_OUT", commit=False)
    clear_conversation_ai_draft(db, conversation_id)
    if not customer_opted_out(db, conversation_id):
        db.add(ConversationTagAssignment(
            id=f"tag_{uuid.uuid4().hex}", conversation_id=conversation_id, tag_key="opt-out",
            tag_label="Dừng liên hệ", tag_color="#dc2626",
        ))
        db.flush()


def customer_opted_out(db: Session, conversation_id: str) -> bool:
    return db.query(ConversationTagAssignment.id).filter_by(
        conversation_id=conversation_id, tag_key="opt-out",
    ).first() is not None


_bg_draft_lock = threading.Lock()
_bg_draft_pool: ThreadPoolExecutor | None = None
_in_flight_draft_keys: set[str] = set()
_draft_locks: dict[str, threading.Lock] = {}


def _get_bg_draft_pool() -> ThreadPoolExecutor:
    global _bg_draft_pool
    with _bg_draft_lock:
        if _bg_draft_pool is None:
            _bg_draft_pool = ThreadPoolExecutor(
                max_workers=max(1, min(32, int(settings.ai_parallel_conversations_max))),
                thread_name_prefix="citilap-ai-draft",
            )
        return _bg_draft_pool


def can_reply_to_import(db: Session, conversation_id: str, sent_at: datetime | None) -> bool:
    """Only auto-reply to a recent, timestamped turn that has not been superseded."""
    if sent_at is None or not -60 <= (utcnow() - sent_at).total_seconds() <= 3600:
        return False
    return db.scalar(select(Message.id).where(
        Message.conversation_id == conversation_id, Message.created_at > sent_at
    ).limit(1)) is None


def trigger_ai_for_inbound_conversation(
    db: Session,
    *,
    conversation_id: str,
    customer_text: str,
    catalog_adapter: CatalogAdapter | None = None,
    commit: bool = False,
    background_draft: bool | None = None,
    session_factory: Any | None = None,
    trial: bool = False,
    draft_versions: tuple[int, int] | None = None,
    event_id: str | None = None,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """
    Honor Conversation.handoff_state (`AI_AUTO` vs `AI_DRAFT`), per-connector AI policy,
    and verified-customer single-owner rules on inbound customer messages across ALL channels:
    - `AI_AUTO`: atomically queues a `MESSENGER_SEND` AI task (idempotent by source/customer/event
      identity, never text equality) ONLY when connector policy allows auto-send AND no other
      verified linked thread owns active answering. Otherwise downgrades to draft (or blocks
      entirely for `warranty` no-auto-send).
    - `AI_DRAFT`: generates a Truth-Guardrail AI draft reply and persists it to `ConversationInboxState`
      so Sales see it immediately in the Inbox with 1-click "Dùng nháp" (NEVER auto-sent!).
    - `HUMAN_ACTIVE` / `WAITING_HUMAN` / `STOP_ALL` / stopped account / typing: safely no-ops.
    """
    from app.autosale.inbox_control import (
        effective_ai_policy,
        evaluate_verified_customer_ai_ownership,
        is_anyone_typing_on_conversation,
        lock_verified_customer_cluster,
    )
    from app.core.desk_collab import get_ai_cancel_token
    from app.core.engine import is_stop_all_enabled

    if is_stop_all_enabled(db):
        return {"ok": False, "action": "SKIPPED_STOP_ALL"}

    conv = (
        db.execute(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if conv is None or conv.sync_state != SyncState.READY.value:
        return {"ok": False, "action": "SKIPPED_CONV_NOT_READY"}

    acc = (
        db.execute(
            select(Account)
            .where(Account.id == conv.account_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if acc is None or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value:
        return {"ok": False, "action": "SKIPPED_ACCOUNT_INACTIVE"}

    if draft_versions is not None and (
        conv.handoff_state not in (HandoffState.AI_DRAFT.value, HandoffState.AI_AUTO.value)
        or (conv.context_version, conv.handoff_version) != draft_versions
    ):
        return {"ok": False, "action": "AI_DRAFT_STALE_CONTEXT"}
    clean_text = (customer_text or "").strip()
    if not clean_text:
        return {"ok": False, "action": "SKIPPED_EMPTY_TEXT"}

    if is_anyone_typing_on_conversation(conv.id):
        return {"ok": False, "action": "SKIPPED_HUMAN_TYPING"}

    from app.brain.sales_brain import remembers_stop

    if customer_opted_out(db, conv.id) or (
        settings.ai_provider_mode not in ("direct_9router", "cloud_ai") and remembers_stop(clean_text)
    ):
        from app.autosale.followups import cancel_followups_for_conversation

        cancel_followups_for_conversation(db, conversation_id=conv.id, reason="CUSTOMER_OPT_OUT", commit=False)
        if conv.handoff_state in (HandoffState.AI_AUTO.value, HandoffState.AI_DRAFT.value):
            conv.handoff_state = HandoffState.WAITING_HUMAN.value
            conv.handoff_version = (conv.handoff_version or 0) + 1
            clear_conversation_ai_draft(db, conv.id, commit=False)
        if commit:
            db.commit()
        else:
            db.flush()
        return {"ok": False, "action": "SKIPPED_CUSTOMER_OPT_OUT"}

    policy = effective_ai_policy(db, acc.id)
    force_draft_reason: str | None = None
    peer_owner_conv_id: str | None = None
    clean_event_id = (event_id or "").strip()

    if conv.handoff_state == HandoffState.AI_AUTO.value:
        if is_conversation_human_yielding(db, conv.id):
            return {"ok": False, "action": "SKIPPED_HUMAN_YIELD_COOLDOWN"}
        if not policy.allow_auto_send:
            if not policy.allow_draft:
                return {
                    "ok": False,
                    "action": f"SKIPPED_POLICY:{policy.block_reason or 'NO_AUTO_SEND'}",
                    "policy_profile": policy.profile,
                }
            force_draft_reason = policy.block_reason or "POLICY_DRAFT_ONLY"
        else:
            from app.core.models import MessengerMode

            if acc.messenger_mode != MessengerMode.AI_AUTO.value:
                return {
                    "ok": False,
                    "action": f"SKIPPED_ACCOUNT_MODE:{acc.messenger_mode}",
                    "error": f"Tài khoản đang ở chế độ {acc.messenger_mode} (chưa bật AI_AUTO ở cấp tài khoản).",
                }

            # Serialize across VERIFIED linked conversations so simultaneous inbound on separate
            # accounts produces at most ONE active AI auto-send owner while peers stay draft.
            lock_verified_customer_cluster(db, conv.id)
            fresh_conv = db.get(Conversation, conv.id, populate_existing=True)
            if fresh_conv is None or fresh_conv.handoff_state != HandoffState.AI_AUTO.value:
                return {"ok": False, "action": "SKIPPED_HANDOFF_CHANGED"}
            conv = fresh_conv
            if is_stop_all_enabled(db):
                return {"ok": False, "action": "SKIPPED_STOP_ALL"}

            peer_block, peer_cid = evaluate_verified_customer_ai_ownership(db, conv)
            if peer_block is not None:
                force_draft_reason = f"PEER_OWNER:{peer_block}"
                peer_owner_conv_id = peer_cid

        if force_draft_reason is None:
            latest = (
                db.query(Message.id, Message.external_msg_id, Message.sender_origin, Message.content_text)
                .filter_by(conversation_id=conv.id, account_id=conv.account_id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .first()
            )
            if latest and (latest.sender_origin != SenderOrigin.CUSTOMER.value or (latest.content_text or "").strip() != clean_text):
                return {"ok": False, "action": "SKIPPED_STALE_INBOUND"}
            effective_event_id = clean_event_id
            if not effective_event_id and latest is not None:
                effective_event_id = str(latest.external_msg_id or latest.id or "").strip()
            idem_key = (
                f"msg_ev:{conv.account_id}:{conv.id}:{effective_event_id}"
                if effective_event_id
                else f"msg:{conv.id}:{conv.context_version}"
            )
            existing_task = db.query(Task).filter(Task.idempotency_key == idem_key).first()
            if existing_task is not None:
                return {
                    "ok": True,
                    "action": "AI_AUTO_DUPLICATE_EVENT" if effective_event_id else "AI_AUTO_ALREADY_QUEUED",
                    "task_id": existing_task.id,
                }

            from app.autosale.smart_delay import (
                coalesce_pending_ai_conversation_tasks,
                enqueue_inbound_message_batch,
                try_acquire_contact_circuit,
            )

            effective_text = clean_text
            if not trial and settings.smart_delay_seconds > 0:
                msg_ref = latest.id if latest else f"inb_{conv.id}_{conv.context_version}"
                batch_res = enqueue_inbound_message_batch(
                    db,
                    conversation_id=conv.id,
                    account_id=conv.account_id,
                    message_id=msg_ref,
                    content_text=clean_text,
                    delay_seconds=settings.smart_delay_seconds,
                    now_utc=utcnow(),
                    commit=False,
                )
                if batch_res.action == "IMMEDIATE":
                    effective_text = batch_res.combined_text
                elif batch_res.action == "BUFFERED":
                    if commit:
                        db.commit()
                    else:
                        db.flush()
                    from app.core.realtime_bus import set_conversation_ai_activity, wake_connector_outbound

                    set_conversation_ai_activity(
                        conv.id,
                        phase="queued",
                        label="AI đang gom cụm tin nhắn liên tiếp của khách...",
                    )
                    wake_connector_outbound()
                    return {
                        "ok": True,
                        "action": "AI_AUTO_BATCH_BUFFERED",
                        "task_id": None,
                        "message_count": batch_res.message_count,
                    }

            cb = try_acquire_contact_circuit(
                db,
                rule_key="ai_messenger_reply",
                contact_key=conv.id,
                limit=20,
                window_seconds=60,
                now_utc=utcnow(),
                commit=False,
            )
            if not cb.allowed:
                return {"ok": False, "action": "SKIPPED_CIRCUIT_BREAKER"}

            if not trial:
                effective_text = coalesce_pending_ai_conversation_tasks(db, conversation_id=conv.id, latest_text=effective_text)
            payload: dict[str, Any] = {"customer_text": effective_text}
            if latest:
                payload["last_customer_message_id"] = latest.id
            if effective_event_id:
                payload["event_id"] = effective_event_id
            task_id = f"tsk_ai_{uuid.uuid4().hex[:10]}"
            ai_task = Task(
                id=task_id,
                account_id=conv.account_id,
                conversation_id=conv.id,
                origin=TaskOrigin.AI.value,
                type=TaskType.MESSENGER_SEND.value,
                priority=5,
                idempotency_key=idem_key,
                status=TaskStatus.PENDING.value,
                expected_handoff_v=conv.handoff_version,
                expected_context_v=conv.context_version,
                expected_policy_v=settings.current_policy_version,
                payload_json=json.dumps(payload, ensure_ascii=False),
                created_at=utcnow(),
            )
            db.add(ai_task)
            if commit:
                db.commit()
            else:
                db.flush()
            from app.core.realtime_bus import set_conversation_ai_activity, wake_connector_outbound

            set_conversation_ai_activity(
                conv.id,
                phase="queued",
                label="AI đã nhận tin, đang xếp hàng xử lý...",
            )
            wake_connector_outbound()
            return {"ok": True, "action": "AI_AUTO_TASK_QUEUED", "task_id": task_id}

    if conv.handoff_state == HandoffState.AI_DRAFT.value or force_draft_reason is not None:
        if is_conversation_human_yielding(db, conv.id):
            return {"ok": False, "action": "SKIPPED_HUMAN_YIELD_COOLDOWN"}
        from app.core.realtime_bus import (
            clear_conversation_ai_activity,
            publish_inbox_event,
            set_conversation_ai_activity,
        )

        run_async_draft = (not settings.offline_test_mode) if background_draft is None else bool(background_draft)
        if run_async_draft and commit and force_draft_reason is None:
            target_cid = conv.id
            versions = (conv.context_version, conv.handoff_version)
            draft_key = f"{target_cid}:{versions}"
            db.commit()
            with _bg_draft_lock:
                already_running = draft_key in _in_flight_draft_keys
                if not already_running:
                    _in_flight_draft_keys.add(draft_key)
                draft_lock = _draft_locks.setdefault(target_cid, threading.Lock())
            if already_running:
                return {"ok": True, "action": "AI_DRAFT_ALREADY_RUNNING"}

            set_conversation_ai_activity(
                target_cid,
                phase="drafting",
                label="AI đang đọc hội thoại & soạn nháp song song...",
            )
            import app.db as _db_mod

            eff_factory = session_factory or _db_mod.SessionLocal

            def _bg_draft_job() -> dict[str, Any]:
                try:
                    with draft_lock, eff_factory() as bg_s:
                        bg_s.info["ai_read_only"] = True
                        out_bg = trigger_ai_for_inbound_conversation(
                            bg_s,
                            conversation_id=target_cid,
                            customer_text=clean_text,
                            catalog_adapter=catalog_adapter,
                            commit=True,
                            background_draft=False,
                            draft_versions=versions,
                            event_id=clean_event_id or None,
                            allowed_account_ids=allowed_account_ids,
                        )
                    publish_inbox_event(conv_id=target_cid, source="ai_draft_ready", imported=0)
                    return out_bg
                finally:
                    with _bg_draft_lock:
                        _in_flight_draft_keys.discard(draft_key)
                        if not any(k.startswith(target_cid + ":") for k in _in_flight_draft_keys):
                            _draft_locks.pop(target_cid, None)

            fut = _get_bg_draft_pool().submit(_bg_draft_job)
            return {"ok": True, "action": "AI_DRAFT_QUEUED_ASYNC", "future": fut}

        expected_hv = conv.handoff_version
        expected_cv = conv.context_version
        expected_handoff_state = conv.handoff_state
        start_cancel_token = get_ai_cancel_token(conv.id)
        start_policy_version = policy.version

        def _is_draft_conv_still_current() -> bool:
            fresh_c = db.get(Conversation, conv.id, populate_existing=True)
            if fresh_c is None:
                return False
            db.refresh(fresh_c, with_for_update=True)
            fresh_acc = db.get(Account, fresh_c.account_id, populate_existing=True)
            if fresh_acc is None or fresh_acc.stop_flag or fresh_acc.status != AccountStatus.ACTIVE.value:
                return False
            if get_ai_cancel_token(conv.id) != start_cancel_token:
                return False
            if is_anyone_typing_on_conversation(conv.id) or is_conversation_human_yielding(db, conv.id):
                return False
            if effective_ai_policy(db, fresh_acc.id).version != start_policy_version:
                return False
            return (
                not is_stop_all_enabled(db)
                and fresh_c.handoff_state == expected_handoff_state
                and fresh_c.handoff_state != HandoffState.HUMAN_ACTIVE.value
                and fresh_c.handoff_version == expected_hv
                and fresh_c.context_version == expected_cv
            )

        def _draft_success_payload(action_name: str, draft_text: str) -> dict[str, Any]:
            res: dict[str, Any] = {"ok": True, "action": action_name, "draft_text": draft_text}
            if force_draft_reason is not None:
                res["downgraded_from_auto"] = True
                res["downgrade_reason"] = force_draft_reason
                if peer_owner_conv_id:
                    res["peer_owner_conversation_id"] = peer_owner_conv_id
            return res

        def _fail_ai_draft(action_str: str, err_str: str) -> dict[str, Any]:
            if _is_draft_conv_still_current():
                clear_conversation_ai_draft(db, conv.id, commit=commit)
            set_conversation_ai_activity(
                conv.id,
                phase="blocked",
                level="error",
                label=humanize_ai_failure_reason(action_str),
                detail=err_str,
            )
            return {"ok": False, "action": action_str, "error": err_str}

        set_conversation_ai_activity(
            conv.id,
            phase="drafting",
            label="AI đang đọc hội thoại & soạn nháp...",
        )

        if catalog_adapter is None:
            from app.api.state import catalog_adapter as shared_catalog_adapter

            catalog_adapter = shared_catalog_adapter
        if settings.ai_provider_mode not in ("direct_9router", "cloud_ai") and catalog_adapter.is_stale():
            return _fail_ai_draft("SKIPPED_CATALOG_STALE", "Kho dữ liệu đang cũ (CATALOG_STALE), AI chưa thể soạn nháp.")

        from app.ai.client import StatelessAIOrchestrator
        from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

        persona_id = (acc.persona_id or "sale_1")
        recent_msgs = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id, Message.account_id == conv.account_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(settings.ai_recent_messages_limit)
            .all()
        )
        history_turns = build_conversation_history_with_profile(
            db, conv.id, recent_msgs, include_profile=False
        )
        ai = StatelessAIOrchestrator()
        if settings.ai_provider_mode in ("direct_9router", "cloud_ai"):
            try:
                aid, cid = conv.account_id, conv.id
                memory = build_living_customer_memory(db, conv, allowed_account_ids=allowed_account_ids)
                if draft_versions is not None:
                    db.rollback()
                ok_auto, auto_out, auto_info = ai.execute_autonomous_chat_reply(
                    db,
                    account_id=aid,
                    entity_id=cid,
                    persona_id=persona_id,
                    customer_text=clean_text,
                    catalog_adapter=catalog_adapter,
                    conversation_history=history_turns,
                    customer_memory=memory,
                )
            except Exception as exc:
                from app.brain.customer_profiles import record_ai_consultation_thought

                err_msg = f"Lỗi AI provider ({type(exc).__name__})."
                try:
                    record_ai_consultation_thought(
                        db,
                        conversation_id=conv.id,
                        paused_reason=err_msg,
                        commit=commit,
                    )
                except Exception:
                    pass
                return _fail_ai_draft(
                    f"AI_DRAFT_FAILED:PROVIDER_EXCEPTION:{type(exc).__name__}",
                    err_msg,
                )
            if not _is_draft_conv_still_current():
                return {"ok": False, "action": "AI_DRAFT_STALE_CONTEXT"}
            if not ok_auto or not auto_out:
                return _fail_ai_draft(f"AI_DRAFT_FAILED:{auto_info}", humanize_ai_failure_reason(auto_info))
            outcome = apply_chat_decision(db, conv, auto_out)
            if outcome:
                if commit:
                    db.commit()
                clear_conversation_ai_activity(conv.id, emit_event=True)
                return {"ok": True, "action": outcome.split(":")[0], "reason": auto_out.get("reason")}
            auto_draft = str(auto_out["reply_text"])
            save_conversation_ai_draft(
                db,
                conv.id,
                draft_text=auto_draft,
                context_version=expected_cv,
                commit=False,
            )
            try:
                from app.brain.customer_profiles import record_ai_consultation_thought

                all_ref = list(
                    dict.fromkeys(
                        [*(auto_out.get("referenced_skus") or []), *(auto_out.get("sap_ve_skus") or [])]
                    )
                )
                record_ai_consultation_thought(
                    db,
                    conversation_id=conv.id,
                    thought_summary=str(auto_out.get("deep_thinking") or auto_out.get("ai_thought_summary") or "").strip(),
                    updated_context=str(auto_out.get("updated_customer_context") or "").strip(),
                    referenced_skus=all_ref,
                    reply_preview=auto_draft[:160],
                    preview_only=True,
                    commit=False,
                )
            except Exception:
                pass
            if commit:
                db.commit()
            clear_conversation_ai_activity(conv.id, emit_event=True)
            return _draft_success_payload("AI_DRAFT_GENERATED", auto_draft)

        allowed_tpls = get_allowed_template_ids(db, persona_id=persona_id, task_type="chat")
        eff_type = "chat"
        if not allowed_tpls:
            allowed_tpls = get_allowed_template_ids(db, persona_id="sale_1", task_type="chat")
        if not allowed_tpls:
            eff_type = "comment"
            allowed_tpls = (
                get_allowed_template_ids(db, persona_id=persona_id, task_type="comment")
                or get_allowed_template_ids(db, persona_id="sale_1", task_type="comment")
            )

        try:
            ok_ai, ai_out, ai_info = ai.execute_stateless_workflow(
                db,
                account_id=conv.account_id,
                entity_id=conv.id,
                task_type=eff_type,
                persona_id=persona_id,
                customer_text=clean_text,
                catalog_adapter=catalog_adapter,
                conversation_history=history_turns,
            )
        except Exception as exc:
            return _fail_ai_draft(f"AI_DRAFT_FAILED:PROVIDER_EXCEPTION:{type(exc).__name__}", f"Lỗi AI provider ({type(exc).__name__}).")

        if (not ok_ai or not ai_out) and ai_info == "NO_SELLABLE_CATALOG_ITEMS":
            from app.content.guardrail import generate_conversational_out_of_stock_reply

            oos_draft = generate_conversational_out_of_stock_reply(
                customer_text=clean_text,
                conversation_history=history_turns,
            )
            if not _is_draft_conv_still_current():
                return {"ok": False, "action": "AI_DRAFT_STALE_CONTEXT"}
            save_conversation_ai_draft(
                db,
                conv.id,
                draft_text=oos_draft,
                context_version=expected_cv,
                commit=commit,
            )
            clear_conversation_ai_activity(conv.id, emit_event=True)
            return _draft_success_payload("AI_DRAFT_GENERATED_OUT_OF_STOCK", oos_draft)

        if not ok_ai or not ai_out or ai_out.get("need_handoff") is True:
            return _fail_ai_draft(f"AI_DRAFT_FAILED:{ai_info}", f"AI chưa thể soạn nháp ({ai_info}).")
        render_res = render_and_validate_ai_output(
            ai_output=ai_out,
            allowed_templates=allowed_tpls,
            catalog_adapter=catalog_adapter,
            customer_source_text=clean_text,
            max_length=1200,
        )
        if not render_res.passed or not render_res.rendered_text:
            return _fail_ai_draft(
                f"AI_DRAFT_GUARDRAIL_BLOCKED:{render_res.failure_reason}",
                f"Chốt kiểm giá chặn nháp AI ({render_res.failure_reason}).",
            )
        if not _is_draft_conv_still_current():
            return {"ok": False, "action": "AI_DRAFT_STALE_CONTEXT"}
        save_conversation_ai_draft(
            db,
            conv.id,
            draft_text=render_res.rendered_text,
            context_version=expected_cv,
            commit=commit,
        )
        clear_conversation_ai_activity(conv.id, emit_event=True)
        return _draft_success_payload("AI_DRAFT_GENERATED", render_res.rendered_text)

    return {"ok": False, "action": f"SKIPPED_HANDOFF:{conv.handoff_state}"}


# ==================== Javis OS Chatbot v5 Integration: Who State, Yield Cooldown, Profile & Media Cache ====================

INBOUND_MEDIA_CACHE_DIR = (MEDIA_LIBRARY_DIR / "inbound_cache").resolve()
_SAFE_INBOUND_CACHE_FILENAME_RE = re.compile(r"^inb_[0-9a-f]{16}\.(?:jpg|png|gif|webp)$")
ALLOWED_YIELD_MINUTES: tuple[int, ...] = (-1, 0, 5, 10, 30, 60)
STAFF_AUTO_REPLY_SECONDS = 10
MAX_INBOUND_IMAGE_CACHE_BYTES = 15 * 1024 * 1024
MAX_INBOUND_IMAGE_REDIRECTS = 3

_GENERIC_BINARY_CONTENT_TYPES = frozenset(
    {
        "",
        "application/octet-stream",
        "binary/octet-stream",
        "application/binary",
        "application/x-binary",
        "application/unknown",
        "application/download",
        "application/force-download",
    }
)


def _flag_key(prefix: str, raw_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.:-]+", "_", (raw_id or "").strip())
    candidate = f"{prefix}:{clean}"
    if len(candidate) <= 64:
        return candidate
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{clean[:30]}:{digest}"[:64]


def get_account_yield_minutes(db: Session, account_id: str) -> int:
    """
    Return Javis-style 'Bạn nhắn tay thì A.I. nhường' setting for an Account:
    - `-1`: Nhường hẳn (chuyển sang Sale trực `HUMAN_ACTIVE` — default, preserves all existing safety contracts)
    - `0`: Không nhường (AI vẫn trực các tin tiếp theo)
    - `5 | 10 | 30 | 60`: AI tạm nhường N phút kể từ lúc Sale nhắn tay, sau đó tự đỡ lại
    """
    from app.core.models import SystemFlag

    if not account_id:
        return -1
    row = db.get(SystemFlag, _flag_key("yield_cfg", account_id))
    if row is None:
        return -1
    try:
        val = int(str(row.value or "-1").strip())
    except ValueError:
        return -1
    return val if val in ALLOWED_YIELD_MINUTES else -1


def set_account_yield_minutes(db: Session, account_id: str, yield_minutes: int, *, commit: bool = True) -> int:
    from app.core.models import SystemFlag

    if yield_minutes not in ALLOWED_YIELD_MINUTES:
        raise ValueError(f"Mức nhường không hợp lệ ({yield_minutes}). Chọn -1, 0, 5, 10, 30 hoặc 60.")
    key = _flag_key("yield_cfg", account_id)
    now = utcnow()
    row = db.get(SystemFlag, key)
    if row is None:
        row = SystemFlag(key=key, value=str(yield_minutes), updated_at=now)
        db.add(row)
    else:
        row.value = str(yield_minutes)
        row.updated_at = now
    if commit:
        db.commit()
    else:
        db.flush()
    return yield_minutes


def get_conversation_yield_map(db: Session, conversation_ids: list[str]) -> dict[str, datetime | None]:
    from app.core.models import SystemFlag

    keys = {cid: _flag_key("yield_until", cid) for cid in conversation_ids if cid}
    if not keys:
        return {}
    values = dict(db.query(SystemFlag.key, SystemFlag.value).filter(SystemFlag.key.in_(keys.values())).all())
    return {cid: _parse_yield_until(values.get(key)) for cid, key in keys.items()}


def get_conversation_yield_until(db: Session, conversation_id: str) -> datetime | None:
    from app.core.models import SystemFlag

    if not conversation_id:
        return None
    row = db.get(SystemFlag, _flag_key("yield_until", conversation_id))
    return _parse_yield_until(row.value if row else None)


def _parse_yield_until(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return normalize_utc_datetime(parsed)


def clear_conversation_yield_window(db: Session, conversation_id: str, *, commit: bool = False) -> None:
    from app.core.models import SystemFlag

    if not conversation_id:
        return
    row = db.get(SystemFlag, _flag_key("yield_until", conversation_id))
    if row is not None:
        db.delete(row)
        if commit:
            db.commit()
        else:
            db.flush()


def record_human_yield_window(
    db: Session,
    conversation_id: str,
    *,
    minutes: int,
    now_utc: datetime | None = None,
    commit: bool = False,
) -> datetime | None:
    from app.core.models import SystemFlag

    if not conversation_id or minutes <= 0:
        clear_conversation_yield_window(db, conversation_id, commit=commit)
        return None
    now = normalize_utc_datetime(now_utc) or utcnow()
    until_dt = now + timedelta(minutes=min(240, max(1, int(minutes))))
    key = _flag_key("yield_until", conversation_id)
    row = db.get(SystemFlag, key)
    if row is None:
        row = SystemFlag(key=key, value=until_dt.isoformat(), updated_at=now)
        db.add(row)
    else:
        row.value = until_dt.isoformat()
        row.updated_at = now
    if commit:
        db.commit()
    else:
        db.flush()
    return until_dt


def is_conversation_human_yielding(
    db: Session,
    conversation_id: str,
    *,
    now_utc: datetime | None = None,
    cleanup_expired: bool = True,
) -> bool:
    until_dt = get_conversation_yield_until(db, conversation_id)
    if until_dt is None:
        return False
    now = normalize_utc_datetime(now_utc) or utcnow()
    if now >= until_dt:
        if cleanup_expired:
            clear_conversation_yield_window(db, conversation_id, commit=False)
        return False
    return True


def is_likely_channel_auto_greeting(
    db: Session,
    conversation_id: str,
    *,
    echo_timestamp: datetime | None = None,
) -> bool:
    """
    Ported from Javis OS `chatbot_runtime.note_staff_message` (`STAFF_AUTO_REPLY_S = 10`):
    When a channel sends a welcome message before any customer message or an instant auto-reply
    within 10s of the customer's message, detect it so timed-yield bots don't mistake it for a human Sale.
    """
    last_cust = (
        db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.sender_origin == SenderOrigin.CUSTOMER.value,
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .first()
    )
    if last_cust is None or last_cust.created_at is None:
        return True
    cust_dt = normalize_utc_datetime(last_cust.created_at)
    echo_dt = normalize_utc_datetime(echo_timestamp) or utcnow()
    if cust_dt is None:
        return False
    return abs((echo_dt - cust_dt).total_seconds()) < STAFF_AUTO_REPLY_SECONDS


def compute_conversation_who_state(
    conv: Conversation,
    *,
    account: Account | None = None,
    is_unread: bool = False,
    ai_draft_text: str = "",
    stop_all: bool = False,
    yield_until: datetime | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """
    Ported from Javis OS `server/inbox_state.py`:
    Single server-computed state (`who` in `you | ai | owner | log`) + human-readable Vietnamese
    explanation (`who_sentence`) so list rows, thread bars, and filter counts never disagree.
    """
    now = normalize_utc_datetime(now_utc) or utcnow()
    ho = conv.handoff_state or HandoffState.HUMAN_ACTIVE.value
    has_draft = bool((ai_draft_text or "").strip())
    acc_stopped = bool(
        stop_all
        or (account is not None and (account.stop_flag or account.status != AccountStatus.ACTIVE.value))
    )
    yielding = yield_until is not None and yield_until > now

    if ho == HandoffState.WAITING_HUMAN.value:
        return {
            "who": "you",
            "who_code": "waiting_human",
            "who_label": "Cần bạn",
            "who_sentence": "A.I. đã chuyển hội thoại này để Sale trực tiếp xử lý.",
        }
    if has_draft:
        return {
            "who": "you",
            "who_code": "draft_ready",
            "who_label": "Cần bạn",
            "who_sentence": "AI đã soạn nháp, chờ bạn duyệt gửi.",
        }
    if ho == HandoffState.HUMAN_ACTIVE.value:
        if is_unread:
            return {
                "who": "you",
                "who_code": "waiting_you",
                "who_label": "Cần bạn",
                "who_sentence": "Khách đang chờ bạn trả lời (chế độ Tôi trả lời).",
            }
        return {
            "who": "owner",
            "who_code": "you",
            "who_label": "Bạn đang trực",
            "who_sentence": "Bạn đang trực tiếp trả lời cuộc chat này (A.I. tạm nghỉ).",
        }
    if acc_stopped:
        if is_unread:
            return {
                "who": "you",
                "who_code": "bot_off_waiting",
                "who_label": "Cần bạn",
                "who_sentence": "Tài khoản/STOP_ALL đang tạm dừng gửi tự động — khách đang chờ.",
            }
        return {
            "who": "log",
            "who_code": "bot_off",
            "who_label": "Chỉ ghi nhận",
            "who_sentence": "Đang tạm dừng gửi tự động trên kênh này.",
        }
    if ho == HandoffState.AI_AUTO.value and yielding and yield_until is not None:
        rem_min = max(1, round((yield_until - now).total_seconds() / 60))
        return {
            "who": "owner",
            "who_code": "yielding",
            "who_label": "A.I. đang nhường",
            "who_sentence": f"Bạn vừa nhắn tay — A.I. tạm nhường thêm ~{rem_min} phút rồi tự trực lại.",
        }
    if ho == HandoffState.AI_DRAFT.value:
        return {
            "who": "ai",
            "who_code": "draft_mode",
            "who_label": "A.I. soạn nháp",
            "who_sentence": "AI tự soạn nháp khi có tin mới. Bạn duyệt trước khi gửi.",
        }
    return {
        "who": "ai",
        "who_code": "ai",
        "who_label": "A.I. tự trả lời",
        "who_sentence": "AI tự đọc hội thoại, đối chiếu kho và trả lời khách.",
    }


def summarize_who_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"you": 0, "ai": 0, "owner": 0, "log": 0, "all": 0}
    for it in items:
        w = str(it.get("who") or "log")
        if w in ("you", "ai", "owner", "log"):
            counts[w] += 1
        counts["all"] += 1
    return counts


def get_customer_profile_for_inbox(db: Session, conversation_id: str) -> dict[str, Any]:
    """Return Javis-style distilled CustomerProfile + AI thought/pause reason for the right-hand Info panel."""
    from app.brain.customer_profiles import extract_paused_reason_from_profile
    from app.core.models import CustomerProfile

    if not conversation_id:
        return {"profile_text": "", "paused_reason": "", "version": 0, "updated_by": "", "updated_at": ""}
    try:
        if not inspect(db.connection()).has_table(CustomerProfile.__tablename__):
            return {"profile_text": "", "paused_reason": "", "version": 0, "updated_by": "", "updated_at": ""}
    except Exception:
        return {"profile_text": "", "paused_reason": "", "version": 0, "updated_by": "", "updated_at": ""}
    from app.autosale.identity_links import is_group_conversation

    prof = db.get(CustomerProfile, conversation_id)
    if prof is None or is_group_conversation(db, conversation_id):
        return {
            "profile_text": "",
            "summary_text": "",
            "paused_reason": "",
            "has_profile": False,
            "version": 0,
            "updated_by": "",
            "updated_at": "",
        }
    clean_txt = (prof.profile_text or "").strip()
    paused_reason = extract_paused_reason_from_profile(clean_txt)
    return {
        "profile_text": clean_txt,
        "summary_text": clean_txt,
        "paused_reason": paused_reason,
        "has_profile": bool(clean_txt),
        "version": int(prof.version or 1),
        "updated_by": prof.updated_by or "auto",
        "updated_at": format_inbox_vn_timestamp(prof.updated_at),
    }


def customer_sales_facts(db: Session, conversation_id: str) -> dict[str, Any]:
    from app.autosale.advisor_memory import recall

    return recall(db, conversation_id)


def chat_task_context(result: dict[str, Any]) -> dict[str, Any]:
    """Carry evidence and proposed memory through to the delivery receipt."""
    return {
        "_ai_claims": result.get("claims", []),
        "_ai_requested_sale": bool(result.get("sale_request")),
        "_ai_incoming": result.get("incoming_versions", {}),
        "_ai_lesson": result.get("lesson"),
        "_ai_updated_context": result.get("updated_customer_context") or "",
        "_ai_thought_summary": result.get("ai_thought_summary") or "",
        "_ai_thought_skus": list(dict.fromkeys([*result.get("referenced_skus", []), *result.get("sap_ve_skus", [])])),
    }


def apply_chat_decision(db: Session, conv: Conversation, result: dict[str, Any]) -> str | None:
    """Called under the current turn lock. Return a terminal reason only when no send is requested."""
    from app.brain.customer_profiles import record_ai_consultation_thought

    decision = result.get("decision")
    reason = result.get("reason") or result.get("handoff_reason") or ""
    request = result.get("sale_request")
    if request:
        key = hashlib.sha256(f"{conv.id}:{conv.context_version}".encode()).hexdigest()[:48]
        db.merge(ConversationInternalNote(
            id="assist_" + key, conversation_id=conv.id, author="AI nhờ Sale", note_text=request,
        ))
        mark_conversation_unread(db, conv.id, increment=False, manual=True)
    if decision == "wait":
        clear_conversation_ai_draft(db, conv.id)
        record_ai_consultation_thought(
            db, conversation_id=conv.id, thought_summary="Chờ · " + (reason or "AI chọn chưa trả lời lượt này"),
            updated_context=result.get("updated_customer_context", ""), commit=False,
            lesson=result.get("lesson"), lesson_source=f"{conv.id}:{conv.context_version}",
        )
        return "AI_WAIT"
    if decision in ("handoff", "opt_out") or result.get("need_handoff"):
        if decision == "opt_out" or result.get("opt_out"):
            record_customer_opt_out(db, conv.id)
        conv.handoff_state = HandoffState.WAITING_HUMAN.value
        conv.handoff_version += 1
        clear_conversation_ai_draft(db, conv.id)
        mark_conversation_unread(db, conv.id, increment=False, manual=True)
        reason = reason or "AI đề xuất Sale trực tiếp hỗ trợ khách"
        record_ai_consultation_thought(
            db, conversation_id=conv.id, paused_reason=reason,
            thought_summary=result.get("ai_thought_summary", ""),
            updated_context=result.get("updated_customer_context", ""), commit=False,
        )
        return "AI_EXPLICIT_HANDOFF:" + reason
    if (decision == "draft" or result.get("draft_only")) and conv.handoff_state == HandoffState.AI_AUTO.value:
        save_conversation_ai_draft(db, conv.id, draft_text=result["reply_text"], context_version=conv.context_version)
        mark_conversation_unread(db, conv.id, increment=False, manual=True)
        record_ai_consultation_thought(
            db, conversation_id=conv.id, thought_summary=reason, reply_preview=result["reply_text"],
            preview_only=True, commit=False,
        )
        return "BRAIN_DRAFT_REVIEW"
    return None


def _sale_context(db: Session, conv: Conversation, since: datetime | None) -> dict[str, Any]:
    """Only include explicitly shared instructions, linked Group handoffs and dated CRM facts."""
    from app.ai.client import redact_pii
    from app.autosale.advisor_memory import after, instruction, timestamp
    from app.brain.learner import secret_hits
    from app.core.models import DealPipelineActivity, DealPipelineItem, DiscoveredPost, HuntReply

    events: dict[str, Any] = {}
    note = instruction(db, conv.id)
    if note and (not since or after(note.created_at, since)):
        events["owner_preferences"] = {"source": "Sale", "at": timestamp(note.created_at),
                                       "scope": "conversation", "instruction": redact_pii(note.note_text)}
    assist = (db.query(ConversationInternalNote).filter_by(conversation_id=conv.id, author="AI nhờ Sale")
              .filter(ConversationInternalNote.id.startswith("assist_"))
              .order_by(ConversationInternalNote.created_at.desc()).first())
    if assist and (not since or after(assist.created_at, since)):
        events["sale_request"] = {"at": timestamp(assist.created_at), "request": redact_pii(assist.note_text),
                                  "status": "requested"}
    if conv.takeover_acked_at and (not since or after(conv.takeover_acked_at, since)):
        events["sale_takeover_at"] = timestamp(conv.takeover_acked_at)
    deal = (db.query(DealPipelineItem).filter_by(account_id=conv.account_id, conversation_id=conv.id)
            .order_by(DealPipelineItem.updated_at.desc(), DealPipelineItem.id.desc()).first())
    if not deal:
        return events
    if not since or after(deal.stage_entered_at, since):
        events["crm_stage"] = {"stage": deal.stage_key, "at": timestamp(deal.stage_entered_at)}
    activity = db.query(DealPipelineActivity).filter_by(deal_id=deal.id)
    if since:
        activity = activity.filter(DealPipelineActivity.created_at > since)
    activity = activity.order_by(DealPipelineActivity.created_at.desc(), DealPipelineActivity.id.desc())

    def details(row: DealPipelineActivity) -> dict[str, Any]:
        try:
            data = json.loads(row.detail_json or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    quote = activity.filter(or_(
        and_(DealPipelineActivity.action == "VALUE_UPDATED", DealPipelineActivity.actor == "hunting"),
        and_(DealPipelineActivity.action == "CREATED", DealPipelineActivity.to_stage == "QUOTED_SPECCARD"),
    )).first()
    if quote:
        data = details(quote)
        if (isinstance(data.get("sku"), str) and type(data.get("deal_value_vnd")) is int
                and data["deal_value_vnd"] > 0 and not secret_hits(data["sku"])):
            events["historical_quote"] = {"source": "CRM", "at": timestamp(quote.created_at),
                                          "sku": redact_pii(data["sku"])[:80], "price_vnd": data["deal_value_vnd"]}
    if not deal.discovered_post_id:
        return events
    link = activity.filter_by(action="INBOX_LINKED", actor="hunting").first()
    if not link or details(link).get("conversation_id") != conv.id:
        return events
    post = db.get(DiscoveredPost, deal.discovered_post_id)
    if not post or post.assigned_account_id != conv.account_id:
        return events
    note_id = details(link).get("handoff_note_id")
    if isinstance(note_id, str) and note_id.startswith("hunt_"):
        ids = [note_id]
    else:
        # Older links recorded only the conversation. Reconstruct the exact journey IDs.
        replies = db.query(HuntReply.id).filter_by(post_id=post.id, account_id=conv.account_id, author_key=post.author_id)
        ids = ["hunt_" + hashlib.sha256(f"{post.id}:{conv.id}:{rid}".encode()).hexdigest()[:48] for rid, in replies]
    brief = (db.query(ConversationInternalNote).filter_by(conversation_id=conv.id, author="Săn khách")
             .filter(ConversationInternalNote.id.in_(ids)).order_by(ConversationInternalNote.created_at.desc()).first())
    if brief and (not since or after(brief.created_at, since)) and not secret_hits(brief.note_text):
        events["group_handoff"] = {"source": "Group", "at": timestamp(brief.created_at),
                                   "text": redact_pii(brief.note_text)[:1000]}
    turn = activity.filter_by(action="SALE_TURN", actor="hunting").first()
    if turn:
        body = details(turn).get("text")
        if isinstance(body, str) and not secret_hits(body):
            events["group_sale_reply"] = {"source": "Sale", "at": timestamp(turn.created_at),
                                          "text": redact_pii(body)[:800], "status": "sale_reported"}
    return events


def _permitted_verified_linked_context(
    db: Session,
    conv: Conversation,
    *,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return PII-redacted summaries ONLY from VERIFIED linked peers on permitted accounts.

    Defaults to `{conv.account_id}` when `allowed_account_ids` is omitted so cross-source
    data never leaks without explicit account permission.
    """
    from app.ai.client import redact_pii
    from app.autosale.identity_links import collect_verified_linked_conversations

    effective_allowed: set[str] = (
        {str(a).strip() for a in allowed_account_ids if str(a).strip()}
        if allowed_account_ids is not None
        else {conv.account_id}
    )
    if conv.account_id not in effective_allowed:
        return []
    peers, _, _ = collect_verified_linked_conversations(
        db, conv.id, allowed_account_ids=effective_allowed
    )
    out: list[dict[str, Any]] = []
    for peer in peers[:5]:
        latest_msg = (
            db.query(Message.content_text)
            .filter_by(
                conversation_id=peer.id,
                account_id=peer.account_id,
                sender_origin=SenderOrigin.CUSTOMER.value,
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .first()
        )
        snippet = redact_pii(str(latest_msg[0] or ""))[:220] if latest_msg else ""
        out.append(
            {
                "conversation_id": peer.id,
                "account_id": peer.account_id,
                "channel_type": peer.channel_type,
                "handoff_state": peer.handoff_state,
                "lead_outcome": peer.lead_outcome or "OPEN",
                "latest_customer_snippet": snippet,
            }
        )
    return out


def build_living_customer_memory(
    db: Session,
    conv: Conversation,
    *,
    allowed_account_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    from app.autosale.advisor_memory import boundary, format_turn
    from app.autosale.inbox_control import effective_ai_policy
    from app.brain.customer_profiles import get_customer_profile_context

    marker = boundary(db, conv.id)
    customer = db.query(Message).filter_by(
        conversation_id=conv.id, account_id=conv.account_id, sender_origin=SenderOrigin.CUSTOMER.value,
    )
    if marker:
        customer = customer.filter(Message.created_at > marker.created_at)
    turns = customer.order_by(Message.created_at.desc(), Message.id.desc()).limit(8).all()
    pol = effective_ai_policy(db, conv.account_id)
    return {
        "conversation_id": conv.id,
        "channel_type": conv.channel_type,
        "customer_name": conv.customer_name or "",
        "source_tag": conv.source_tag or "",
        "lead_outcome": conv.lead_outcome or "OPEN",
        "order_code": conv.order_code or "",
        "handoff_state": conv.handoff_state,
        "owner_preferences": marker.note_text if marker else "", "awaiting_new_turn": bool(marker and not turns),
        **_sale_context(db, conv, marker.created_at if marker else None),
        "v5_mode": pol.mode,
        "ai_policy_profile": pol.profile,
        "verified_linked_context": _permitted_verified_linked_context(
            db, conv, allowed_account_ids=allowed_account_ids
        ),
        "customer_turns": [format_turn(m, "received")[:400] for m in reversed(turns)],
        "living_conversation_context": get_customer_profile_context(
            db, conv.id, since=marker.created_at if marker else None, include_activity=False,
        )[:4200],
    }


def build_conversation_history_with_profile(
    db: Session,
    conversation_id: str,
    recent_msgs: list[Message],
    *,
    include_profile: bool = True,
) -> list[str]:
    """
    Build chronological recent turns for AI consultation.
    When `include_profile=False` (autonomous chat where `customer_memory.living_conversation_context`
    already carries the AI-managed profile), skips prepending the profile into the transcript
    to avoid duplicate token charges.
    """
    turns: list[str] = []
    from app.autosale.advisor_memory import format_turn, history_entries

    if include_profile:
        from app.ai.client import redact_pii
        from app.brain.customer_profiles import get_customer_profile_context

        prof_text = redact_pii(get_customer_profile_context(db, conversation_id, include_activity=False))
        if prof_text:
            turns.append(f"[NGỮ CẢNH HỘI THOẠI & HỒ SƠ KHÁCH HÀNG A.I. ĐÃ GHI NHỚ]:\n{prof_text[:3600]}")
    turns.extend(format_turn(m, status) for m, status in history_entries(db, conversation_id, reversed(recent_msgs)))
    return turns


def learn_confirmed_reply_from_inbox(
    db: Session,
    *,
    conversation_id: str,
    customer_message_id: str,
    sent_text: str,
    instruction: str = "",
    original_draft: str = "",
    owner_edited: bool = False,
    edit_reason: str = "",
) -> dict[str, Any]:
    """
    Ported from Javis OS `chatbot_runtime.learn_from_owner` (2026-11-19):
    When a Sale/Owner sends a reply guided by an instruction or edited from an AI draft (and leaves
    'AI học câu này' enabled), store the Q&A pair in CitiLap's PII-redacted, price-stripped Semantic KB
    (`ingest_pancake_conversations_to_kb`) so future AI turns reuse the confirmed phrasing without ever
    memorizing stale hardcoded prices!
    """
    clean_sent = _MEDIA_MD_TAG_RE.sub("", str(sent_text or "")).strip()
    clean_inst = " ".join(str(instruction or "").split())[:500]
    clean_draft = _MEDIA_MD_TAG_RE.sub("", str(original_draft or "")).strip()
    if len(clean_sent) < 12:
        return {"learned": False, "reason": "too_short"}
    has_owner_decision = bool(clean_inst) or (bool(clean_draft) and clean_sent != clean_draft)
    if not (owner_edited or has_owner_decision):
        return {"learned": False, "reason": "nothing_new"}

    from app.autosale.advisor_memory import after, boundary

    conv = db.get(Conversation, conversation_id)
    customer = db.get(Message, customer_message_id)
    marker = boundary(db, conversation_id)
    if (not conv or not customer or customer.account_id != conv.account_id or customer.conversation_id != conv.id
            or customer.sender_origin != SenderOrigin.CUSTOMER.value
            or (marker and not after(customer.created_at, marker.created_at))):
        return {"learned": False, "reason": "invalid_customer_turn"}
    prompt_key = _MEDIA_MD_TAG_RE.sub("", customer.content_text or "").strip()
    if len(prompt_key) < 4:
        return {"learned": False, "reason": "no_customer_question"}

    from app.autosale.semantic_memory import ingest_pancake_conversations_to_kb

    acc = db.get(Account, conv.account_id)
    persona = (acc.persona_id if acc and acc.persona_id else None) or "ALL"
    source = f"{conversation_id}|{customer_message_id}|{clean_sent}"
    kb_cid = "owner_learn_" + hashlib.sha256(source.encode()).hexdigest()
    try:
        res = ingest_pancake_conversations_to_kb(
            db,
            conversations=[
                {
                    "conversation_id": kb_cid[:120],
                    "messages": [
                        {"sender": "customer", "text": prompt_key[:2000]},
                        {"sender": "sale", "text": clean_sent[:2000]},
                    ],
                }
            ],
            persona_id=persona,
            approved_by="owner_inbox_confirmed", edit_reason=edit_reason,
            train_ratio=1.0,
        )
        added = int(res.get("kb_examples_added") or 0)
        return {"learned": added > 0, "kb_examples_added": added, "reason": "ok" if added > 0 else "duplicate_or_filtered"}
    except Exception as exc:
        return {"learned": False, "reason": f"error:{type(exc).__name__}"}


def sniff_image_mime(head: bytes) -> str:
    """
    Ported from Javis OS `server/image_vision.py`:
    Sniff real image MIME type from magic bytes so Zalo/CDN `application/octet-stream` photos are recognized,
    while HTML error pages masquerading as binary are rejected.
    """
    b = bytes(head or b"")
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return ""


def cache_inbound_remote_image(
    raw_url: str | None,
    *,
    client: Any | None = None,
    max_bytes: int = MAX_INBOUND_IMAGE_CACHE_BYTES,
) -> tuple[str | None, str]:
    """
    Ported from Javis OS `image_vision.fetch_image`:
    Safely download & cache an external HTTPS chat image into `INBOUND_MEDIA_CACHE_DIR` so short-lived
    Facebook/Zalo/Pancake CDN URLs do not break (`403`/`410`) when Sales reopen the chat later.
    - Enforces `sanitize_safe_https_attachment_url` on the initial URL AND every redirect hop (`follow_redirects=False`).
    - Sniffs magic bytes (`JPEG`/`PNG`/`GIF`/`WEBP`) + verifies via Pillow.
    - Returns `("/api/media/inbound/<file_name>", "")` on success, or `(None, reason)` on failure.
    - Automatically skipped in offline `heuristic_fallback` mode unless an explicit mock `client` is passed.
    """
    from urllib.parse import urlsplit as _urlsplit

    from app.catalog.media import is_safe_external_https_url, resolve_and_validate_host_ips
    from app.connectors.meta_graph import sanitize_safe_https_attachment_url

    safe_url = sanitize_safe_https_attachment_url(raw_url)
    if not safe_url:
        return None, "URL ảnh không phải HTTPS công khai an toàn."
    ok_https, _https_reason = is_safe_external_https_url(safe_url)
    if not ok_https:
        return None, "URL ảnh không phải HTTPS công khai an toàn."

    cache_dir = get_inbound_media_cache_dir()
    stem = f"inb_{hashlib.sha256(safe_url.encode('utf-8')).hexdigest()[:16]}"
    if cache_dir.is_dir():
        for existing in cache_dir.glob(f"{stem}.*"):
            if _SAFE_INBOUND_CACHE_FILENAME_RE.fullmatch(existing.name) and not existing.is_symlink() and existing.is_file():
                try:
                    if 0 < existing.stat().st_size <= max_bytes:
                        with Image.open(existing) as cached:
                            cached.verify()
                        return f"/api/media/inbound/{existing.name}", ""
                except (OSError, ValueError, Image.DecompressionBombError):
                    continue

    if client is None and settings.ai_provider_mode == "heuristic_fallback":
        return None, "offline_mode"

    import httpx

    own_client = client is None
    cli = client or httpx.Client(
        timeout=httpx.Timeout(20.0, connect=8.0),
        follow_redirects=False,
        trust_env=False,
    )
    buf = bytearray()
    ctype = ""
    cur_url = safe_url
    try:
        for _hop in range(MAX_INBOUND_IMAGE_REDIRECTS + 1):
            if client is None:
                parsed_cur = _urlsplit(cur_url)
                host_cur = (parsed_cur.hostname or "").strip()
                dns_ok, _ips, _dns_reason = resolve_and_validate_host_ips(host_cur, 443)
                if not dns_ok:
                    return None, "Máy chủ ảnh phân giải về địa chỉ không an toàn — đã chặn."
            with cli.stream("GET", cur_url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location") or ""
                    nxt_raw = str(resp.url.join(loc)) if loc else ""
                    nxt_safe = sanitize_safe_https_attachment_url(nxt_raw)
                    if not nxt_safe:
                        return None, "Chuyển hướng ảnh tới địa chỉ không an toàn — đã chặn."
                    ok_nxt, _ = is_safe_external_https_url(nxt_safe)
                    if not ok_nxt:
                        return None, "Chuyển hướng ảnh tới địa chỉ không an toàn — đã chặn."
                    cur_url = nxt_safe
                    continue
                if resp.status_code != 200:
                    return None, f"Máy chủ ảnh trả HTTP {resp.status_code}"
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if not (ctype.startswith("image/") or ctype in _GENERIC_BINARY_CONTENT_TYPES):
                    return None, f" Nội dung không phải ảnh ({ctype})"
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return None, "Ảnh vượt giới hạn dung lượng cache."
                break
        else:
            return None, "Ảnh chuyển hướng quá nhiều lần."
    except Exception as exc:
        return None, f"{type(exc).__name__}"
    finally:
        if own_client:
            cli.close()

    if not buf:
        return None, "Ảnh rỗng."
    sniffed = sniff_image_mime(bytes(buf[:16]))
    if not sniffed:
        return None, "Dữ liệu tải về không khớp định dạng ảnh chuẩn."
    try:
        with Image.open(io.BytesIO(bytes(buf))) as im_chk:
            im_chk.verify()
    except Exception:
        return None, "Ảnh bị hỏng hoặc không đọc được."

    ext_map = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }
    ext = ext_map.get(sniffed, ".jpg")
    fname = f"{stem}{ext}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = (cache_dir / fname).resolve()
    if dest.parent != cache_dir or (cache_dir / fname).is_symlink():
        return None, "Đường dẫn lưu cache không hợp lệ."
    tmp_dest = (cache_dir / f".{fname}.{uuid.uuid4().hex[:8]}.tmp").resolve()
    if tmp_dest.parent != cache_dir:
        return None, "Đường dẫn tạm cache không hợp lệ."
    try:
        from app.core.media_storage import publish_media

        publish_media(tmp_dest, dest, bytes(buf))
    except OSError:
        return None, "Không thể lưu ảnh trên máy chủ."
    finally:
        tmp_dest.unlink(missing_ok=True)
    return f"/api/media/inbound/{fname}", ""


def resolve_cached_inbound_image_path(file_name: str) -> tuple[Path, str]:
    clean = (file_name or "").strip()
    if not _SAFE_INBOUND_CACHE_FILENAME_RE.fullmatch(clean):
        raise FileNotFoundError("Invalid cached image filename")
    cache_dir = get_inbound_media_cache_dir()
    full = (cache_dir / clean).resolve()
    if full.parent != cache_dir or (cache_dir / clean).is_symlink() or not full.is_file():
        raise FileNotFoundError("Cached inbound image not found")
    mime_map = {
        ".jpg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }
    return full, mime_map.get(full.suffix.lower(), "image/jpeg")

