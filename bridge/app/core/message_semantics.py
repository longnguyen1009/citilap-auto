"""Deterministic conversation and message classification.

Provider payloads stay in connector code. This module only normalizes explicit
provider evidence so a group is never inferred from a display name.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.catalog.media import is_safe_external_https_url
from app.core.models import Conversation, ConversationContext, HandoffState, MessengerMode, MessageContent


URL_RE = re.compile(r"https?://\S+", re.I)
SAFE_INBOUND_MEDIA_PATH_RE = re.compile(r"\A/api/media/inbound/inb_[0-9a-f]{16}\.(?:jpg|png|gif|webp)\Z")
_UNSAFE_URL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s<>\"'`()\[\]\\]")
_LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_LOCAL_HOST_EXACT = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_IMAGE_EXT_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_AUDIO_EXT_SUFFIXES = (".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".amr")
_VIDEO_EXT_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".3gp")
_FILE_EXT_SUFFIXES = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip", ".rar", ".txt", ".ppt", ".pptx")
GROUP_VALUES = {"1", "group", "groups", "groupchat", "supergroup"}
PERSON_VALUES = {"0", "dm", "private", "user", "friend", "person"}


def is_safe_inbound_media_path(raw_url: str | None) -> bool:
    """Return True only for exact same-origin cached inbound image paths."""
    return isinstance(raw_url, str) and bool(SAFE_INBOUND_MEDIA_PATH_RE.fullmatch(raw_url))


def _has_unsafe_url_path(path: str) -> bool:
    cur = path
    for _ in range(4):
        if "\\" in cur or any(seg in (".", "..") for seg in cur.split("/")):
            return True
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return "\\" in cur or any(seg in (".", "..") for seg in cur.split("/"))


def sanitize_message_media_url(raw_url: str | None) -> str | None:
    """Allow exact cached `/api/media/inbound/...` paths or safe public HTTPS URLs without traversal."""
    if not isinstance(raw_url, str) or not raw_url:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        return None
    candidate = raw_url.strip()
    if not candidate or len(candidate) > 2048 or _UNSAFE_URL_CHARS_RE.search(candidate):
        return None
    if is_safe_inbound_media_path(candidate):
        return candidate
    ok_https, _ = is_safe_external_https_url(candidate)
    if not ok_https:
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in _LOCAL_HOST_EXACT or host.endswith(_LOCAL_HOST_SUFFIXES) or "." not in host:
        return None
    if _has_unsafe_url_path(parsed.path):
        return None
    return candidate


def _is_image_media_url(safe_url: str) -> bool:
    if is_safe_inbound_media_path(safe_url):
        return True
    try:
        path_lower = urlsplit(safe_url).path.lower()
    except ValueError:
        return False
    return path_lower.endswith(_IMAGE_EXT_SUFFIXES)


def _classify_safe_media_url_kind(safe_url: str) -> str:
    if _is_image_media_url(safe_url):
        return "IMAGE"
    try:
        path_lower = urlsplit(safe_url).path.lower()
    except ValueError:
        return "LINK"
    if path_lower.endswith(_AUDIO_EXT_SUFFIXES):
        return "AUDIO"
    if path_lower.endswith(_VIDEO_EXT_SUFFIXES):
        return "VIDEO"
    if path_lower.endswith(_FILE_EXT_SUFFIXES):
        return "FILE"
    return "LINK"


def initial_handoff_state(messenger_mode: str | None, *, is_echo: bool = False) -> str:
    if is_echo:
        return HandoffState.HUMAN_ACTIVE.value
    if messenger_mode == MessengerMode.AI_AUTO.value:
        return HandoffState.AI_AUTO.value
    if messenger_mode == MessengerMode.AI_DRAFT.value:
        return HandoffState.AI_DRAFT.value
    return HandoffState.HUMAN_ACTIVE.value


def normalize_thread_kind(raw: Any) -> str | None:
    """Return PERSON or GROUP only when provider gives an explicit value."""
    if isinstance(raw, bool):
        return "GROUP" if raw else "PERSON"
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if int(raw) == 1:
            return "GROUP"
        if int(raw) == 0:
            return "PERSON"
    value = str(raw or "").strip().lower()
    if value in GROUP_VALUES:
        return "GROUP"
    if value in PERSON_VALUES:
        return "PERSON"
    return None


def classify_message_content(raw: Mapping[str, Any] | None, text: str = "") -> dict[str, Any]:
    """Classify text, media, audio, links and mixed payloads without model calls."""
    obj = raw if isinstance(raw, Mapping) else {}
    kinds: list[str] = []
    raw_type = str(obj.get("msgType") or obj.get("message_type") or obj.get("type") or "").lower()
    content = obj.get("content")
    attachments: list[Any] = []
    for key in ("attachments", "media", "files", "images", "photos"):
        value = obj.get(key)
        if isinstance(value, list):
            attachments.extend(value)
    if isinstance(obj.get("attachment"), (dict, list)):
        attachments.extend(obj["attachment"] if isinstance(obj["attachment"], list) else [obj["attachment"]])
    if isinstance(content, Mapping) and any(content.get(k) for k in ("url", "href", "file_url", "image_url", "hd", "thumb")):
        attachments.append(content)
    if isinstance(content, list):
        attachments.extend(content)
    probe = " ".join(
        [raw_type, str(obj.get("mime_type") or ""), str(obj.get("mimeType") or ""), str(obj.get("url") or "")]
    ).lower()
    if any(x in probe for x in ("sticker", "emoji")):
        kinds.append("STICKER")
    elif any(x in probe for x in ("audio", "voice", "voice_message")):
        kinds.append("AUDIO")
    elif any(x in probe for x in ("video", "clip")):
        kinds.append("VIDEO")
    elif any(x in probe for x in ("location", "map", "coordinates")):
        kinds.append("LOCATION")
    elif any(x in probe for x in ("file", "document", "pdf", "spreadsheet")):
        kinds.append("FILE")
    elif any(x in probe for x in ("photo", "image", "picture", "jpg", "jpeg", "png", "webp", "gif")):
        kinds.append("IMAGE")
    elif any(x in probe for x in ("link", "url", "recommended", "share")):
        kinds.append("LINK")
    if attachments and not kinds:
        kinds.append("MIXED")
    attachment_kinds: list[str] = []
    valid_attachment_count = 0
    for attachment in attachments:
        if isinstance(attachment, str):
            safe_str_url = sanitize_message_media_url(attachment)
            if safe_str_url:
                valid_attachment_count += 1
                attachment_kinds.append(_classify_safe_media_url_kind(safe_str_url))
            continue
        if not isinstance(attachment, Mapping):
            continue
        valid_attachment_count += 1
        attachment_probe = " ".join(
            str(attachment.get(k) or "")
            for k in (
                "type", "kind", "mime_type", "mimeType", "name",
                "url", "href", "file_url", "image_url", "hd", "thumb",
            )
        ).lower()
        if any(x in attachment_probe for x in ("audio", "voice")):
            attachment_kinds.append("AUDIO")
        elif any(x in attachment_probe for x in ("video", "clip")):
            attachment_kinds.append("VIDEO")
        elif any(x in attachment_probe for x in ("sticker", "emoji")):
            attachment_kinds.append("STICKER")
        elif any(x in attachment_probe for x in ("file", "document", "pdf", "spreadsheet")):
            attachment_kinds.append("FILE")
        elif any(x in attachment_probe for x in ("image", "photo", "picture", "jpg", "jpeg", "png", "webp", "gif")):
            attachment_kinds.append("IMAGE")
        else:
            raw_att_url = (
                attachment.get("url")
                or attachment.get("href")
                or attachment.get("file_url")
                or attachment.get("image_url")
                or attachment.get("hd")
                or attachment.get("thumb")
            )
            safe_att_url = sanitize_message_media_url(raw_att_url if isinstance(raw_att_url, str) else None)
            if safe_att_url:
                attachment_kinds.append(_classify_safe_media_url_kind(safe_att_url))
    if attachment_kinds:
        unique_attachment_kinds = set(attachment_kinds)
        if len(unique_attachment_kinds) > 1 or len(attachment_kinds) < valid_attachment_count:
            kinds = ["MIXED"]
        elif unique_attachment_kinds == {"IMAGE"}:
            kinds = ["IMAGE_LIST"] if len(attachment_kinds) > 1 else ["IMAGE"]
        else:
            kinds = [attachment_kinds[0]]
    clean_text = str(text or "").strip()
    if clean_text and URL_RE.search(clean_text) and not kinds:
        kinds.append("LINK")
    if clean_text and not kinds:
        kinds.append("TEXT")
    if not kinds:
        kinds.append("UNKNOWN")
    # Multiple provider attachments are one user turn. Preserve that fact without masking mixed/invalid items.
    if not attachment_kinds and valid_attachment_count > 1 and all(k == "IMAGE" for k in kinds):
        kind = "IMAGE_LIST"
    elif len(kinds) > 1:
        kind = "MIXED"
    else:
        kind = kinds[0]
    urls: list[str] = []
    for value in attachments + [obj.get("url"), obj.get("imageUrl"), obj.get("image_url"), obj.get("file_url")]:
        if isinstance(value, Mapping):
            value = (
                value.get("url")
                or value.get("href")
                or value.get("file_url")
                or value.get("image_url")
                or value.get("hd")
                or value.get("thumb")
            )
        safe_url = sanitize_message_media_url(value if isinstance(value, str) else None)
        if safe_url and safe_url not in urls:
            urls.append(safe_url)
    if (
        not attachments
        and kind in {"TEXT", "UNKNOWN"}
        and urls
        and all(_is_image_media_url(u) for u in urls)
    ):
        kind = "IMAGE_LIST" if len(urls) > 1 else "IMAGE"
    return {
        "content_kind": kind,
        "media_urls": urls[:50],
        "caption_text": clean_text,
        "raw_type": raw_type[:80],
        "attachment_count": len(attachments),
    }


def safe_group_avatar(value: object, *, allow_reset: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 512 or ".." in value:
        return ""
    if not allow_reset and value.endswith("/default"):
        return ""
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]+)\.zadn\.vn/[a-zA-Z0-9._/-]+", value)
    if not match:
        return ""
    prefix, _, suffix = match[1].partition("-ava-")
    return value if prefix and suffix else ""


_GENERATED_ZALO_PLACEHOLDER_PREFIXES = (
    "Khach Zalo ",
    "Khách Zalo ",
    "Kh?ch Zalo ",
    "Nhom Zalo ",
    "Nhóm Zalo ",
    "Nh?m Zalo ",
)


def is_generated_zalo_placeholder_name(
    name: str | None,
    tid: str | None = None,
    *,
    is_group: bool = True,
) -> bool:
    """Return True only for exact system-generated Zalo placeholder shapes for `tid`.

    Never matches broad prefixes so legitimate operator/source names such as
    'Nhóm Zalo VIP CitiLap', 'Khách Zalo bảo hành', or names with an unrelated
    numeric suffix are never hidden or overwritten.
    """
    raw = (name or "").strip()
    if not raw:
        return True
    clean_tid = (tid or "").strip()
    if not clean_tid:
        return False
    if raw == clean_tid:
        return True
    if is_group and raw in (f"Nhóm {clean_tid}", f"Nhom {clean_tid}"):
        return True
    suffixes = {clean_tid}
    if len(clean_tid) >= 6:
        suffixes.add(clean_tid[-6:])
    for prefix in _GENERATED_ZALO_PLACEHOLDER_PREFIXES:
        for suf in suffixes:
            if raw == f"{prefix}{suf}":
                return True
    return False


def native_group_title(ctx: ConversationContext | None) -> str:
    """Use provider metadata only for display. Keep CRM aliases on the conversation."""
    if ctx is None or ctx.peer_kind != "GROUP" or ctx.provider != "ctdozlite":
        return ""
    name = (ctx.display_name or "").strip()
    if is_generated_zalo_placeholder_name(name, ctx.native_thread_id, is_group=True):
        return ""
    return name


def native_group_auto_copied_name(ctx: ConversationContext | None) -> str:
    if ctx is None or ctx.peer_kind != "GROUP":
        return ""
    try:
        data = json.loads(ctx.evidence_json or "{}")
    except ValueError:
        return ""
    val = data.get("autoCopiedCustomerName") if isinstance(data, dict) else None
    return val.strip() if isinstance(val, str) and val.strip() else ""


def native_group_crm_alias(conv: Conversation | None, ctx: ConversationContext | None) -> str:
    """Return custom CRM alias when distinct from provider source title, auto-copied title, and placeholders."""
    if conv is None or ctx is None or ctx.peer_kind != "GROUP":
        return ""
    raw = (conv.customer_name or "").strip()
    if is_generated_zalo_placeholder_name(raw, ctx.native_thread_id, is_group=True):
        return ""
    source_title = native_group_title(ctx)
    if source_title and raw.casefold() == source_title.casefold():
        return ""
    auto_copied = native_group_auto_copied_name(ctx)
    if auto_copied and raw.casefold() == auto_copied.casefold():
        return ""
    return raw


def native_group_count(ctx: ConversationContext | None) -> int | None:
    if ctx is None or ctx.peer_kind != "GROUP" or ctx.provider != "ctdozlite":
        return None
    try:
        data = json.loads(ctx.evidence_json or "{}")
    except ValueError:
        return None
    count = data.get("memberCount") if isinstance(data, dict) else None
    return count if type(count) is int and 0 < count <= 2**31 - 1 else None


def native_group_avatar(ctx: ConversationContext | None) -> str:
    if ctx is None or ctx.peer_kind != "GROUP" or ctx.provider != "ctdozlite":
        return ""
    try:
        data = json.loads(ctx.evidence_json or "{}")
    except ValueError:
        return ""
    return safe_group_avatar(data.get("groupAvatar")) if isinstance(data, dict) else ""


def upsert_conversation_context(
    db: Session,
    *,
    conversation_id: str,
    peer_kind: str,
    thread_type: str | None,
    native_thread_id: str,
    display_name: str,
    provider: str,
    evidence: Mapping[str, Any] | None = None,
) -> ConversationContext:
    row = db.get(ConversationContext, conversation_id)
    if row is None:
        row = ConversationContext(conversation_id=conversation_id)
        db.add(row)
    details = dict(evidence or {})
    if provider == "ctdozlite" and peer_kind == "GROUP" and row.native_thread_id == native_thread_id:
        previous_count = native_group_count(row)
        if previous_count:
            details.setdefault("memberCount", previous_count)
        previous = native_group_avatar(row)
        if previous:
            details.setdefault("groupAvatar", previous)
        previous_auto = native_group_auto_copied_name(row)
        if previous_auto:
            details.setdefault("autoCopiedCustomerName", previous_auto)
    row.peer_kind = peer_kind if peer_kind in {"PERSON", "GROUP", "COMMENT"} else "PERSON"
    row.thread_type = str(thread_type or "")[:32] or None
    row.native_thread_id = str(native_thread_id or "")[:256]
    row.display_name = str(display_name or "")[:256]
    row.provider = str(provider or "")[:32]
    row.evidence_json = json.dumps(details, ensure_ascii=False)[:4000]
    return row


def upsert_message_content(
    db: Session,
    *,
    message_id: str,
    classification: Mapping[str, Any],
    sender_id: str = "",
    sender_name: str = "",
) -> MessageContent:
    row = db.get(MessageContent, message_id)
    existing_meta: dict[str, Any] = {}
    existing_urls: list[str] = []
    if row is None:
        row = MessageContent(message_id=message_id)
        db.add(row)
    else:
        try:
            parsed_meta = json.loads(row.metadata_json or "{}")
            if isinstance(parsed_meta, dict):
                existing_meta = parsed_meta
        except (TypeError, ValueError):
            existing_meta = {}
        try:
            parsed_urls = json.loads(row.media_urls_json or "[]")
            if isinstance(parsed_urls, list):
                existing_urls = [u for u in parsed_urls if isinstance(u, str)]
        except (TypeError, ValueError):
            existing_urls = []
    row.content_kind = str(classification.get("content_kind") or row.content_kind or "UNKNOWN")[:32]
    merged_urls = list(existing_urls)
    for u in classification.get("media_urls") or []:
        if isinstance(u, str) and u not in merged_urls and len(merged_urls) < 50:
            merged_urls.append(u)
    row.media_urls_json = json.dumps(merged_urls, ensure_ascii=False)
    new_caption = str(classification.get("caption_text") or "")[:8000]
    if new_caption or not (row.caption_text or "").strip():
        row.caption_text = new_caption
    clean_sid = str(sender_id or "")[:128]
    if clean_sid or not (row.sender_id or "").strip():
        row.sender_id = clean_sid or None
    clean_sname = str(sender_name or "")[:256]
    if clean_sname or not (row.sender_name or "").strip():
        row.sender_name = clean_sname or None
    merged_meta = dict(existing_meta)
    for k, v in classification.items():
        if k in {"media_urls", "caption_text"}:
            continue
        if v not in (None, "", [], {}) or k not in merged_meta:
            merged_meta[k] = v
    row.metadata_json = json.dumps(merged_meta, ensure_ascii=False)
    return row


def message_content_map(db: Session, message_ids: list[str]) -> dict[str, MessageContent]:
    if not message_ids:
        return {}
    return {row.message_id: row for row in db.scalars(select(MessageContent).where(MessageContent.message_id.in_(message_ids))).all()}


def conversation_context_map(db: Session, conversation_ids: list[str]) -> dict[str, ConversationContext]:
    if not conversation_ids:
        return {}
    return {row.conversation_id: row for row in db.scalars(select(ConversationContext).where(ConversationContext.conversation_id.in_(conversation_ids))).all()}
