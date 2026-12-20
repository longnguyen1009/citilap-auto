"""Deterministic conversation and message classification.

Provider payloads stay in connector code. This module only normalizes explicit
provider evidence so a group is never inferred from a display name.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import ConversationContext, HandoffState, MessengerMode, MessageContent


URL_RE = re.compile(r"https?://\S+", re.I)
GROUP_VALUES = {"1", "group", "groups", "groupchat", "supergroup"}
PERSON_VALUES = {"0", "dm", "private", "user", "friend", "person"}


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
    for attachment in attachments:
        if not isinstance(attachment, Mapping):
            continue
        attachment_probe = " ".join(
            str(attachment.get(k) or "")
            for k in ("type", "kind", "mime_type", "mimeType", "name", "url", "href")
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
    if attachment_kinds:
        unique_attachment_kinds = set(attachment_kinds)
        if len(attachments) > 1 and unique_attachment_kinds == {"IMAGE"}:
            kinds = ["IMAGE_LIST"]
        elif len(unique_attachment_kinds) > 1:
            kinds = ["MIXED"]
        else:
            kinds = [attachment_kinds[0]]
    clean_text = str(text or "").strip()
    if clean_text and URL_RE.search(clean_text) and not kinds:
        kinds.append("LINK")
    if clean_text and not kinds:
        kinds.append("TEXT")
    if not kinds:
        kinds.append("UNKNOWN")
    # Multiple provider attachments are one user turn. Preserve that fact.
    if len(attachments) > 1 and all(k == "IMAGE" for k in kinds):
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
        value = str(value or "").strip()
        if value.startswith(("https://", "http://")) and value not in urls:
            urls.append(value[:1024])
    return {
        "content_kind": kind,
        "media_urls": urls[:20],
        "caption_text": clean_text,
        "raw_type": raw_type[:80],
        "attachment_count": len(attachments),
    }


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
    row.peer_kind = peer_kind if peer_kind in {"PERSON", "GROUP", "COMMENT"} else "PERSON"
    row.thread_type = str(thread_type or "")[:32] or None
    row.native_thread_id = str(native_thread_id or "")[:256]
    row.display_name = str(display_name or "")[:256]
    row.provider = str(provider or "")[:32]
    row.evidence_json = json.dumps(dict(evidence or {}), ensure_ascii=False)[:4000]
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
    if row is None:
        row = MessageContent(message_id=message_id)
        db.add(row)
    row.content_kind = str(classification.get("content_kind") or "UNKNOWN")[:32]
    row.media_urls_json = json.dumps(classification.get("media_urls") or [], ensure_ascii=False)
    row.caption_text = str(classification.get("caption_text") or "")[:8000]
    row.sender_id = str(sender_id or "")[:128] or None
    row.sender_name = str(sender_name or "")[:256] or None
    row.metadata_json = json.dumps(
        {k: v for k, v in classification.items() if k not in {"media_urls", "caption_text"}},
        ensure_ascii=False,
    )[:4000]
    return row


def message_content_map(db: Session, message_ids: list[str]) -> dict[str, MessageContent]:
    if not message_ids:
        return {}
    return {row.message_id: row for row in db.scalars(select(MessageContent).where(MessageContent.message_id.in_(message_ids))).all()}


def conversation_context_map(db: Session, conversation_ids: list[str]) -> dict[str, ConversationContext]:
    if not conversation_ids:
        return {}
    return {row.conversation_id: row for row in db.scalars(select(ConversationContext).where(ConversationContext.conversation_id.in_(conversation_ids))).all()}
