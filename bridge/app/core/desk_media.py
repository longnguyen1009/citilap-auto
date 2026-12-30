"""Durable content-addressed local media/file storage for CitiLap Desk on a mini PC."""
from __future__ import annotations

import hashlib
import json
import io
import os
import re
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.autosale.inbox_pro import (
    ensure_inbox_pro_defaults,
    get_media_library_dir,
    resolve_media_asset_path,
)
from app.config import settings
from app.core.media_storage import publish_media
from app.core.models import MediaAsset, MediaFolder, Message, MessageContent, utcnow

MAX_DESK_FILE_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB max durable blob
THUMB_MAX_DIM = 360
THUMB_WEBP_QUALITY = 78
SAFE_ASSET_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")

_DANGEROUS_SUFFIXES = (
    ".html",
    ".htm",
    ".xhtml",
    ".svg",
    ".svgz",
    ".xml",
    ".js",
    ".mjs",
    ".cjs",
    ".exe",
    ".dll",
    ".bat",
    ".cmd",
    ".ps1",
    ".psm1",
    ".sh",
    ".msi",
    ".vbs",
    ".scr",
    ".com",
    ".jar",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".env",
    ".log",
)

_OFFICE_ZIP_EXTS = {
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

_TEXT_EXTS = {
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
}

_HTML_OR_SCRIPT_PREFIXES = (
    b"<html",
    b"<!doctype",
    b"<script",
    b"<svg",
    b"<?xml",
)


def _validate_filename_safety(original_filename: str) -> str:
    raw = (original_filename or "").strip()
    if not raw:
        return "attachment"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Tên tệp chứa ký tự điều khiển không hợp lệ.")
    if "/" in raw or "\\" in raw or ".." in raw or ":" in raw:
        raise ValueError("Tên tệp chứa ký tự đường dẫn không hợp lệ.")
    low = raw.lower()
    if (
        low.startswith("session.json")
        or low.startswith("app_settings")
        or low in {".env", ".secret_key"}
        or "cookie" in low
        or "session_vault" in low
        or any(low.endswith(sfx) for sfx in _DANGEROUS_SUFFIXES)
    ):
        raise ValueError("Định dạng hoặc tên tệp không được phép tải lên.")
    return raw[:200]


def media_kind_for_mime(mime_type: str) -> str:
    low = (mime_type or "").split(";", 1)[0].strip().lower()
    if low.startswith("image/"):
        return "IMAGE"
    if low.startswith("audio/"):
        return "AUDIO"
    if low.startswith("video/"):
        return "VIDEO"
    return "FILE"


def _detect_image_dimensions(raw_bytes: bytes) -> tuple[str, str, int, int] | None:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        expected_fmt, mime, ext = "PNG", "image/png", ".png"
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        expected_fmt, mime, ext = "JPEG", "image/jpeg", ".jpg"
    elif len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        expected_fmt, mime, ext = "WEBP", "image/webp", ".webp"
    elif raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        expected_fmt, mime, ext = "GIF", "image/gif", ".gif"
    else:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img_verify:
            img_verify.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img_open:
            fmt = (img_open.format or "").upper()
            if fmt != expected_fmt:
                raise ValueError("Image format mismatch")
            width, height = img_open.size
    except Exception as exc:
        raise ValueError("Dữ liệu ảnh không hợp lệ hoặc bị hỏng.") from exc
    return mime, ext, int(width), int(height)


def detect_safe_blob_type(
    raw_bytes: bytes,
    *,
    original_filename: str = "",
    declared_content_type: str = "",
) -> tuple[str, str, str, int, int]:
    """Validate uploaded blob using magic bytes + filename/content rules.

    Returns `(mime_type, ext, kind, width, height)` or raises `ValueError`.
    """
    _ = declared_content_type  # Never trust client-declared Content-Type over magic bytes.
    if not raw_bytes:
        raise ValueError("Tệp tải lên đang rỗng.")
    if len(raw_bytes) > MAX_DESK_FILE_UPLOAD_BYTES:
        raise ValueError("Tệp vượt quá giới hạn 25 MB.")

    safe_name = _validate_filename_safety(original_filename)
    ext_low = Path(safe_name).suffix.lower()

    img_info = _detect_image_dimensions(raw_bytes)
    if img_info is not None:
        mime, ext, w, h = img_info
        return mime, ext, "IMAGE", w, h

    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf", ".pdf", "FILE", 0, 0

    if raw_bytes[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        if ext_low in _OFFICE_ZIP_EXTS:
            return _OFFICE_ZIP_EXTS[ext_low], ext_low, "FILE", 0, 0
        if not ext_low:
            return "application/zip", ".zip", "FILE", 0, 0
        raise ValueError("Phần mở rộng không khớp định dạng lưu trữ ZIP/Office được phép.")

    if raw_bytes[:3] == b"ID3" or (len(raw_bytes) >= 2 and raw_bytes[0] == 0xFF and raw_bytes[1] in (0xFB, 0xF3, 0xF2)):
        return "audio/mpeg", ".mp3", "AUDIO", 0, 0
    if raw_bytes.startswith(b"OggS"):
        return "audio/ogg", ".ogg", "AUDIO", 0, 0
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        return "audio/wav", ".wav", "AUDIO", 0, 0

    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        if ext_low == ".m4a" or raw_bytes[8:12] in (b"M4A ", b"M4B "):
            return "audio/mp4", ".m4a", "AUDIO", 0, 0
        return "video/mp4", ".mp4", "VIDEO", 0, 0
    if raw_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm", ".webm", "VIDEO", 0, 0

    if ext_low in _TEXT_EXTS:
        if b"\x00" in raw_bytes:
            raise ValueError("Tệp văn bản chứa dữ liệu nhị phân không hợp lệ.")
        try:
            raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Tệp văn bản phải là UTF-8 hợp lệ.") from exc
        head = raw_bytes.lstrip()[:32].lower()
        if any(head.startswith(pfx) for pfx in _HTML_OR_SCRIPT_PREFIXES):
            raise ValueError("Nội dung HTML/SVG/XML không được phép tải lên.")
        return _TEXT_EXTS[ext_low], ext_low, "FILE", 0, 0

    raise ValueError("Định dạng tệp không được hỗ trợ hoặc không khớp chữ ký magic bytes.")


def _intact(path: Path, digest: str, size: int) -> bool:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


def save_durable_media_blob(
    db: Session,
    *,
    raw_bytes: bytes,
    original_filename: str = "",
    content_type: str = "",
    title: str = "",
    folder_id: str = "",
    sku: str | None = None,
    commit: bool = True,
    principal: Any = None,
) -> tuple[MediaAsset, str, bool]:
    """Store validated bytes atomically under `get_media_library_dir()` with SHA-256 dedup.

    Returns `(asset, kind, deduplicated)`.
    """
    if commit:
        ensure_inbox_pro_defaults(db)
    mime, ext, kind, width, height = detect_safe_blob_type(
        raw_bytes,
        original_filename=original_filename,
        declared_content_type=content_type,
    )
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    media_dir = get_media_library_dir()
    media_dir.mkdir(parents=True, exist_ok=True)
    safe_fname = f"sha256_{sha256_hex[:32]}{ext}"
    dest_path = media_dir / safe_fname
    if dest_path.is_symlink() or dest_path.resolve().parent != media_dir:
        raise ValueError("Invalid media storage path.")

    existing = db.execute(
        select(MediaAsset)
        .where(MediaAsset.sha256_hex == sha256_hex, MediaAsset.mime_type == mime)
        .order_by(MediaAsset.created_at.asc())
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        if principal is not None and not principal_can_access_media_asset(db, principal, existing.id):
            raise PermissionError("MEDIA_FORBIDDEN")
        try:
            _a, existing_path = resolve_media_asset_path(db, existing.id)
            if _intact(existing_path, sha256_hex, len(raw_bytes)):
                return existing, kind, True
        except FileNotFoundError:
            pass

    if not _intact(dest_path, sha256_hex, len(raw_bytes)):
        tmp_path = (media_dir / f".{safe_fname}.{uuid.uuid4().hex[:8]}.tmp").resolve()
        if tmp_path.parent != media_dir:
            raise ValueError("Invalid temporary media path.")
        try:
            publish_media(tmp_path, dest_path, raw_bytes)
        finally:
            tmp_path.unlink(missing_ok=True)

    if kind == "IMAGE":
        ensure_image_thumbnail(media_dir, sha256_hex, raw_bytes=raw_bytes)
    if existing is not None:
        existing.file_name = safe_fname
        existing.size_bytes = len(raw_bytes)
        db.flush()
        if commit:
            db.commit()
        return existing, kind, True

    folder = db.get(MediaFolder, folder_id) if folder_id else None
    if folder is None:
        folder = db.query(MediaFolder).order_by(MediaFolder.sort_order.asc()).first()
    if folder is None:
        raise ValueError("Không tìm thấy thư mục lưu tệp.")

    safe_orig = _validate_filename_safety(original_filename) if original_filename else safe_fname
    clean_title = (title or "").strip()[:200] or safe_orig[:200] or safe_fname
    clean_sku = (sku or "").strip()[:64] or None
    asset = MediaAsset(
        id=f"med_{uuid.uuid4().hex[:10]}",
        folder_id=folder.id,
        sku=clean_sku,
        title=clean_title,
        file_name=safe_fname,
        mime_type=mime,
        width=width,
        height=height,
        size_bytes=len(raw_bytes),
        sha256_hex=sha256_hex,
        created_at=utcnow(),
    )
    db.add(asset)
    db.flush()
    if commit:
        db.commit()
        db.refresh(asset)
    return asset, kind, False


def resolve_desk_media_asset(db: Session, asset_id: str) -> tuple[MediaAsset, Path]:
    """Validate `asset_id` and resolve its on-disk path safely inside `get_media_library_dir()`."""
    clean_id = (asset_id or "").strip()
    if not SAFE_ASSET_ID_RE.fullmatch(clean_id):
        raise ValueError("INVALID_ASSET_ID")
    asset, full_path = resolve_media_asset_path(db, clean_id)
    media_dir = get_media_library_dir()
    raw_candidate = media_dir / asset.file_name
    if raw_candidate.is_symlink():
        raise FileNotFoundError("Media asset symlink rejected")
    if full_path.parent != media_dir or not full_path.is_file():
        raise FileNotFoundError("Media file missing on disk")
    if asset.sha256_hex and not _intact(full_path, asset.sha256_hex, asset.size_bytes):
        raise FileNotFoundError("Media content mismatch")
    return asset, full_path


def _references(raw: str | None, paths: set[str], asset_id: str = "") -> bool:
    try:
        data = json.loads(raw or "null")
    except (ValueError, RecursionError):
        return False
    if isinstance(data, list):
        return any(isinstance(url, str) and url in paths for url in data)
    if not isinstance(data, dict):
        return False
    for key in ("desk_media_ids", "media_asset_ids", "mirrored_asset_ids"):
        ids = data.get(key)
        if asset_id and isinstance(ids, list) and asset_id in ids:
            return True
    attachments = data.get("attachments")
    if isinstance(attachments, list):
        for item in attachments:
            if not isinstance(item, dict):
                continue
            if asset_id and item.get("asset_id") == asset_id:
                return True
            if any(isinstance(item.get(k), str) and item[k] in paths for k in ("url", "desk_url", "thumb_url")):
                return True
    return False


def _media_candidates(db: Session, needle: str) -> Any:
    from app.core.models import Conversation

    return db.execute(
        select(Conversation.account_id, MessageContent.media_urls_json, MessageContent.metadata_json)
        .join_from(Conversation, Message, Message.conversation_id == Conversation.id)
        .join(MessageContent, MessageContent.message_id == Message.id)
        .where(or_(
            MessageContent.media_urls_json.contains(needle, autoescape=True),
            MessageContent.metadata_json.contains(needle, autoescape=True),
        ))
    )


def principal_can_access_media_asset(db: Session, principal: Any, asset_id: str) -> bool:
    """Enforce `read_attachments` permission and per-account scoping for conversation media assets."""
    from app.core.models import Task

    if not principal.has_permission("read_attachments"):
        return False
    if principal.is_master_token or not principal.account_scope_restricted:
        return True
    clean_id = (asset_id or "").strip()
    if not clean_id or not SAFE_ASSET_ID_RE.fullmatch(clean_id):
        return False
    allowed = set(principal.allowed_account_ids)
    if not allowed:
        return False

    base = f"/api/desk/v1/media/{clean_id}/bytes"
    paths = {f"/api/media/files/{clean_id}", base, base + "?variant=thumb", base + "?variant=original"}
    candidate = False
    for account, urls, metadata in _media_candidates(db, clean_id):
        candidate = True
        if account in allowed and (_references(urls, paths) or _references(metadata, paths, clean_id)):
            return True
    for account, payload in db.execute(
        select(Task.account_id, Task.payload_json).where(Task.payload_json.contains(clean_id, autoescape=True))
    ):
        candidate = True
        if account in allowed and _references(payload, paths, clean_id):
            return True
    # Only unreferenced showroom assets retain shared-library access.
    return not candidate


def principal_can_access_inbound_media(db: Session, principal: Any, file_name: str) -> bool:
    """Enforce `read_attachments` permission and strict account ownership for cached inbound customer images."""
    if not principal.has_permission("read_attachments"):
        return False
    if principal.is_master_token or not principal.account_scope_restricted:
        return True
    clean_name = (file_name or "").strip()
    if not clean_name or "/" in clean_name or "\\" in clean_name or ".." in clean_name:
        return False
    allowed = set(principal.allowed_account_ids)
    if not allowed:
        return False
    paths = {f"/api/media/inbound/{clean_name}", f"/api/desk/v1/media/inbound/{clean_name}"}
    return any(
        account in allowed and (_references(urls, paths) or _references(metadata, paths))
        for account, urls, metadata in _media_candidates(db, clean_name)
    )


def render_thumbnail(src_bytes: bytes, max_dim: int = THUMB_MAX_DIM) -> bytes | None:
    try:
        with Image.open(io.BytesIO(src_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            converted = img.convert("RGBA" if has_alpha else "RGB")
            converted.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            out_buf = io.BytesIO()
            converted.save(out_buf, format="WEBP", quality=THUMB_WEBP_QUALITY, method=4)
            return out_buf.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError, KeyError):
        return None


def ensure_image_thumbnail(
    media_dir: Path,
    sha256_hex: str,
    *,
    raw_bytes: bytes | None = None,
    source_path: Path | None = None,
    max_dim: int = THUMB_MAX_DIM,
) -> Path | None:
    """Create or return a cached WebP thumbnail (max 360px) under `<media_dir>/thumbs/`."""
    clean_sha = (sha256_hex or "").strip().lower()
    if len(clean_sha) < 16 or not re.fullmatch(r"[0-9a-f]+", clean_sha):
        return None
    thumbs_dir = media_dir.resolve() / "thumbs"
    if thumbs_dir.is_symlink() or thumbs_dir.is_junction() or thumbs_dir.resolve().parent != media_dir.resolve():
        return None
    try:
        thumbs_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    thumb_name = f"thumb{int(max_dim)}_{clean_sha[:32]}.webp"
    thumb_path = (thumbs_dir / thumb_name).resolve()
    if thumb_path.parent != thumbs_dir:
        return None
    raw_candidate = thumbs_dir / thumb_name
    if raw_candidate.is_symlink():
        return None
    if thumb_path.is_file():
        try:
            with Image.open(thumb_path) as cached:
                if cached.format == "WEBP" and max(cached.size) <= max_dim:
                    cached.load()
                    try:
                        os.utime(thumb_path, follow_symlinks=False)
                    except (OSError, NotImplementedError):
                        pass
                    return thumb_path
        except (OSError, ValueError, Image.DecompressionBombError):
            pass

    src_bytes = raw_bytes
    if src_bytes is None and source_path is not None:
        try:
            if source_path.is_symlink() or not source_path.is_file():
                return None
            src_bytes = source_path.read_bytes()
        except OSError:
            return None
    if not src_bytes:
        return None

    webp_bytes = render_thumbnail(src_bytes, max_dim)
    if not webp_bytes:
        return None
    tmp_path = (thumbs_dir / f".{thumb_name}.{uuid.uuid4().hex[:8]}.tmp").resolve()
    if tmp_path.parent != thumbs_dir:
        return None
    try:
        publish_media(tmp_path, thumb_path, webp_bytes, thumbnail=True)
    except OSError:
        return None
    finally:
        tmp_path.unlink(missing_ok=True)
    return thumb_path


def build_attachment_descriptor(asset: MediaAsset) -> dict[str, Any]:
    """Build a structured, JSON-serializable attachment descriptor for a stored MediaAsset."""
    kind = media_kind_for_mime(asset.mime_type)
    thumb_url = (
        f"/api/desk/v1/media/{asset.id}/bytes?variant=thumb"
        if kind == "IMAGE"
        else None
    )
    return {
        "asset_id": asset.id,
        "kind": kind,
        "mime_type": asset.mime_type,
        "title": asset.title,
        "file_name": asset.file_name,
        "size_bytes": int(asset.size_bytes or 0),
        "sha256": asset.sha256_hex,
        "width": int(asset.width or 0),
        "height": int(asset.height or 0),
        "url": f"/api/media/files/{asset.id}",
        "desk_url": f"/api/desk/v1/media/{asset.id}/bytes",
        "thumb_url": thumb_url,
    }


def mirror_inbound_cdn_images(
    db: Session,
    *,
    limit: int = 20,
    http_client: Any | None = None,
) -> dict[str, int]:
    """Mirror expiring external HTTPS inbound images into durable SHA-256 `MediaAsset` storage."""

    from app.autosale.inbox_pro import (
        cache_inbound_remote_image,
        resolve_cached_inbound_image_path,
    )
    from app.core.desk_sync import record_desk_sync_event

    if http_client is None and (
        settings.offline_test_mode or settings.ai_provider_mode == "heuristic_fallback"
    ):
        return {"scanned": 0, "mirrored": 0, "failed": 0}

    ensure_inbox_pro_defaults(db)
    rows = (
        db.execute(
            select(MessageContent, Message)
            .join(Message, Message.id == MessageContent.message_id)
            .where(
                MessageContent.media_urls_json.like("%https://%"),
            )
            .order_by(MessageContent.metadata_json.contains('"mirror_status"').asc().nulls_first(), Message.created_at.desc())
            .limit(max(1, min(200, int(limit))))
        )
        .all()
    )

    scanned = 0
    mirrored = 0
    failed = 0
    for mc, msg in rows:
        try:
            raw_urls = json.loads(mc.media_urls_json or "[]")
            if not isinstance(raw_urls, list):
                continue
        except Exception:
            continue

        https_urls = [u for u in raw_urls if isinstance(u, str) and u.strip().startswith("https://")]
        if not https_urls:
            continue

        try:
            meta = json.loads(mc.metadata_json or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}

        raw_map = meta.get("mirrored_cdn_map")
        mirrored_map: dict[str, str] = dict(raw_map) if isinstance(raw_map, dict) else {}
        raw_ids = meta.get("mirrored_asset_ids")
        mirrored_ids: list[str] = list(raw_ids) if isinstance(raw_ids, list) else []
        raw_atts = meta.get("attachments")
        attachments: list[dict[str, Any]] = list(raw_atts) if isinstance(raw_atts, list) else []

        updated_urls: list[Any] = []
        changed = False
        status = "ready"
        last_asset_info: dict[str, Any] | None = None
        for entry in raw_urls:
            if not (isinstance(entry, str) and entry.strip().startswith("https://")):
                updated_urls.append(entry)
                continue
            original_url = entry.strip()
            scanned += 1
            cached_rel, _reason = cache_inbound_remote_image(
                original_url,
                client=http_client,
            )
            if not cached_rel:
                failed += 1
                status = "expired" if _reason.endswith(("HTTP 403", "HTTP 410")) else "unavailable"
                updated_urls.append(entry)
                continue
            cached_name = cached_rel.rsplit("/", 1)[-1]
            try:
                cached_path, cached_mime = resolve_cached_inbound_image_path(cached_name)
                raw_bytes = cached_path.read_bytes()
            except Exception:
                failed += 1
                status = "unavailable"
                updated_urls.append(entry)
                continue

            try:
                with db.begin_nested():
                    asset, _kind, _dedup = save_durable_media_blob(
                        db, raw_bytes=raw_bytes, original_filename=cached_name,
                        content_type=cached_mime, title="Ảnh khách", commit=False,
                    )
            except Exception:
                failed += 1
                status = "unavailable"
                updated_urls.append(entry)
                continue

            desc = build_attachment_descriptor(asset)
            updated_urls.append(desc["url"])
            mirrored_map[hashlib.sha256(original_url.encode()).hexdigest()] = asset.id
            if asset.id not in mirrored_ids:
                mirrored_ids.append(asset.id)
            attachments = [
                a for a in attachments if isinstance(a, dict)
                and original_url not in (a.get("url"), a.get("desk_url"))
            ]
            if not any(a.get("asset_id") == asset.id for a in attachments):
                attachments.append(desc)
            last_asset_info = desc
            changed = True
            mirrored += 1

        if changed or meta.get("mirror_status") != status:
            meta["mirror_status"] = status
            mc.media_urls_json = json.dumps(updated_urls, ensure_ascii=False)
            meta["mirrored_cdn_map"] = mirrored_map
            meta["mirrored_asset_ids"] = mirrored_ids
            meta["attachments"] = attachments
            mc.metadata_json = json.dumps(meta, ensure_ascii=False)
            if last_asset_info is None:
                record_desk_sync_event(
                    db, event_type="message.updated", conversation_id=msg.conversation_id,
                    account_id=msg.account_id, entity_id=msg.id, source="cdn_media_mirror",
                    payload={"message_id": msg.id, "mirror_status": status, "refresh_required": True},
                )
            else:
                record_desk_sync_event(
                    db,
                    event_type="message.updated",
                    conversation_id=msg.conversation_id,
                    account_id=msg.account_id,
                    entity_id=msg.id,
                    source="cdn_media_mirror",
                    payload={
                        "message_id": msg.id,
                        "mirror_status": status,
                        "refresh_required": True,
                        "asset_id": last_asset_info["asset_id"],
                        "desk_url": last_asset_info["desk_url"],
                        "thumb_url": last_asset_info["thumb_url"],
                    },
                )
            db.commit()

    return {"scanned": scanned, "mirrored": mirrored, "failed": failed}
