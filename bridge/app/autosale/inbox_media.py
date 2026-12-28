"""Common attachment allowlist and access projection for Web and Desk."""
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from app.core.message_semantics import sanitize_message_media_url
from app.core.models import MessageContent

_SAFE_MEDIA_FILE_PATH_RE = re.compile(
    r"\A(?:/api/media/files/[A-Za-z0-9_-]{1,64}|/api/desk/v1/media/[A-Za-z0-9_-]{1,64}/bytes(?:\?variant=(?:thumb|original))?|/api/desk/v1/media/inbound/inb_[0-9a-f]{16}\.(?:jpg|png|gif|webp))\Z"
)


def private_media_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None:
            return True
        return any(
            re.search(r"token|session|signature|cookie|credential|auth|secret|^(sig|key|sid|zpw_sek|zpw_enk)$", key, re.I)
            for part in (parsed.query, parsed.fragment.split("?")[-1])
            for key, _ in parse_qsl(part, keep_blank_values=True, max_num_fields=100)
        )
    except ValueError:
        return True


def public_media_fields(value: Any) -> Any:
    if isinstance(value, list):
        return [public_media_fields(v) for v in value]
    if isinstance(value, dict):
        return {k: public_media_fields(v) for k, v in value.items() if k != "mirrored_cdn_map"}
    if isinstance(value, str) and "://" in value:
        return re.sub(r"https?://[^\s<>\]\)]+", lambda m: "" if private_media_url(m[0]) else m[0], value, flags=re.I)
    return value


def _sanitize_desk_media_url(raw_url: Any) -> str | None:
    """Allow exact same-origin media library files, cached inbound images, or safe public HTTPS URLs."""
    if not isinstance(raw_url, str):
        return None
    if _SAFE_MEDIA_FILE_PATH_RE.fullmatch(raw_url):
        return raw_url
    return None if private_media_url(raw_url) else sanitize_message_media_url(raw_url)


def _format_desk_attachments(
    meta: MessageContent | None,
    urls: list[str],
    info: dict[str, Any],
) -> list[dict[str, Any]]:
    stored_atts = info.get("attachments")
    if isinstance(stored_atts, list) and stored_atts:
        out: list[dict[str, Any]] = []
        for raw_att in stored_atts:
            if not isinstance(raw_att, dict):
                continue
            item: dict[str, Any] = {}
            safe_u = _sanitize_desk_media_url(raw_att.get("url"))
            safe_du = _sanitize_desk_media_url(raw_att.get("desk_url"))
            safe_tu = _sanitize_desk_media_url(raw_att.get("thumb_url"))
            if safe_u:
                item["url"] = safe_u
            if safe_du:
                item["desk_url"] = safe_du
            if safe_tu:
                item["thumb_url"] = safe_tu
            if not item and (raw_att.get("url") or raw_att.get("desk_url")):
                continue
            for k in ("asset_id", "id", "remote_id", "kind", "mime_type", "file_name", "name", "title", "sha256"):
                val = raw_att.get(k)
                if isinstance(val, str) and val.strip():
                    item[k] = val.strip()[:256]
            if "file_name" in item and "name" not in item:
                item["name"] = item["file_name"]
            elif "name" in item and "file_name" not in item:
                item["file_name"] = item["name"]
            for k in ("size_bytes", "width", "height", "album_index"):
                val = raw_att.get(k)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    item[k] = val
            if item:
                out.append(item)
        if out:
            return out
    return [{"url": u, "kind": meta.content_kind if meta else "IMAGE"} for u in urls]


def restricted_text(text: str, permitted: bool) -> str:
    text = public_media_fields(text)
    if permitted:
        return text
    redacted = re.sub(
        r"\[(?:Ảnh|Tệp|Video|Âm thanh|Sticker|Tin nhắn thoại)(?:\s+đính kèm|\s+từ\s+Zalo)?(?::[^\]]*)?\]\([^)]*\)",
        "[Tệp đính kèm bị giới hạn quyền]",
        text or "",
    )
    redacted = re.sub(
        r"\[[^\]]*\]\((?:/api/(?:media|desk/v1/media)/[^)]+)\)",
        "[Tệp đính kèm bị giới hạn quyền]",
        redacted,
    )
    return redacted


def message_media(
    meta: MessageContent | None, permitted: bool,
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    def parse(raw: str | None) -> Any:
        try:
            return json.loads(raw or "null")
        except (TypeError, ValueError):
            return None

    raw_urls = parse(meta.media_urls_json) if meta else None
    info = parse(meta.metadata_json) if meta else None
    if not isinstance(info, dict):
        info = {}
    urls = [url for value in (raw_urls if isinstance(raw_urls, list) else [])
            if (url := _sanitize_desk_media_url(value)) is not None]
    attachments = _format_desk_attachments(meta, urls, info)
    if permitted:
        status = info.get("mirror_status")
        if status in ("expired", "unavailable") or (
            not urls and isinstance(raw_urls, list)
            and any(isinstance(u, str) and private_media_url(u) for u in raw_urls)
        ):
            reason = {
                "expired": "Liên kết ảnh đã hết hạn. Cần ảnh mới từ máy chủ.",
                "unavailable": "Máy chủ chưa tải được ảnh.",
            }.get(str(status), "Đang chờ máy chủ lưu ảnh.")
            attachments.append({"kind": "MEDIA_STATUS", "title": reason})
        return urls, public_media_fields(attachments), public_media_fields(info)
    if not attachments and meta and meta.content_kind in ("IMAGE", "IMAGE_LIST", "VIDEO", "AUDIO", "VOICE", "FILE", "STICKER"):
        attachments = [{"kind": meta.content_kind}]
    return [], [
        {"kind": att.get("kind", "FILE"), "access_denied": True, "title": "Tệp đính kèm bị giới hạn quyền"}
        for att in attachments
    ], {k: info[k] for k in ("is_historical", "source_provider") if k in info}
