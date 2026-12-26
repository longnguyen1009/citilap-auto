"""Shared P0/P1 message parity helpers for Desk REST, Web Chat, and Sync Events.

Provides:
- Native `cli_msg_id` alias extraction & merging (without losing existing aliases)
- Explicit-only P1 metadata extraction & merging (reactions, edit, recall, pin, media metadata)
- Cross-page, thread+account-scoped, ambiguity-safe `reply_to` quote resolution
- Canonical `message.created` / `message.updated` payload construction with ACL support
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.autosale.inbox_media import message_media, restricted_text
from app.core.message_semantics import sanitize_message_media_url
from app.core.models import ChannelType, Conversation, ConversationContext, Message, MessageContent, SenderOrigin


def _mask_phones(text: str) -> str:
    from app.core.desk_collab import mask_phone_numbers

    return mask_phone_numbers(text)


def _escape_like_literal(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

_CLI_MSG_ID_KEYS = (
    "cliMsgId",
    "cli_msg_id",
    "clientMsgId",
    "client_msg_id",
    "clientId",
    "client_id",
)
_REPLY_REF_KEYS = ("replyToId", "reply_to_id", "reply_to")
_RECALL_MSG_TYPES = frozenset({"chat.undo", "undo", "recall", "chat.recall"})
_MAX_CLI_ALIASES = 8
_MAX_REACTIONS = 32
_MAX_QUOTE_SNIPPET = 500
_MAX_QUOTE_PREVIEW_SENDER = 120
_RECALLED_PLACEHOLDER = "[Tin nhắn đã thu hồi]"
_PREVIEW_URL_RE = re.compile(
    r"(?:https?://|ftp://|www\.|data:|file:|blob:|javascript:)\S+|/api/(?:media|desk/v1/media)/\S+",
    re.IGNORECASE,
)
_PREVIEW_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _clean_id_scalar(val: Any) -> str | None:
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return None
    cleaned = str(val).strip()
    if not cleaned or cleaned == "0":
        return None
    return cleaned[:128]


def extract_cli_msg_id(
    item: Mapping[str, Any] | None,
    raw: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract native client message ID (`cliMsgId` / `cli_msg_id`) from wire payload or raw_json."""
    sources: list[Mapping[str, Any]] = []
    if isinstance(item, Mapping):
        sources.append(item)
    if isinstance(raw, Mapping) and raw:
        sources.append(raw)
    elif isinstance(item, Mapping):
        parsed_raw = _safe_json_dict(item.get("raw_json"))
        if parsed_raw:
            sources.append(parsed_raw)

    for src in sources:
        for key in _CLI_MSG_ID_KEYS:
            cleaned = _clean_id_scalar(src.get(key))
            if cleaned:
                return cleaned
    return None


def extract_reply_ref_from_payload(
    item: Mapping[str, Any] | None,
    raw: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract reply reference (server msg_id or native cli_msg_id) from wire payload or raw_json."""
    sources: list[Mapping[str, Any]] = []
    if isinstance(item, Mapping):
        sources.append(item)
    if isinstance(raw, Mapping) and raw:
        sources.append(raw)
    elif isinstance(item, Mapping):
        parsed_raw = _safe_json_dict(item.get("raw_json"))
        if parsed_raw:
            sources.append(parsed_raw)

    for src in sources:
        for key in _REPLY_REF_KEYS:
            cand = src.get(key)
            if isinstance(cand, Mapping):
                cand = (
                    cand.get("msgId")
                    or cand.get("msg_id")
                    or cand.get("cliMsgId")
                    or cand.get("cli_msg_id")
                    or cand.get("external_msg_id")
                    or cand.get("id")
                )
            cleaned = _clean_id_scalar(cand)
            if cleaned:
                return cleaned
        quote_obj = src.get("quote")
        if isinstance(quote_obj, Mapping):
            for qk in ("globalMsgId", "msgId", "msg_id", "cliMsgId", "cli_msg_id", "qmsgCliId", "id"):
                cleaned = _clean_id_scalar(quote_obj.get(qk))
                if cleaned:
                    return cleaned
    return None


def extract_reply_ref_from_info(info: Mapping[str, Any] | None) -> str | None:
    """Read reply reference from stored `MessageContent.metadata_json` (tolerates scalar or dict)."""
    if not isinstance(info, Mapping):
        return None
    for key in ("reply_to_id", "reply_to"):
        cand = info.get(key)
        if isinstance(cand, Mapping):
            cand = (
                cand.get("id")
                or cand.get("external_msg_id")
                or cand.get("msgId")
                or cand.get("msg_id")
                or cand.get("cli_msg_id")
            )
        cleaned = _clean_id_scalar(cand)
        if cleaned:
            return cleaned
    return None


def _sanitize_reply_preview_sender(raw_val: Any) -> str:
    """Return a bounded, non-numeric sender display name or empty string."""
    if isinstance(raw_val, (bool, int, float)) or not isinstance(raw_val, str):
        return ""
    cleaned = " ".join(raw_val.split()).strip()
    if not cleaned or cleaned.isdigit():
        return ""
    cleaned = _PREVIEW_MD_LINK_RE.sub("", cleaned)
    cleaned = _PREVIEW_URL_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or cleaned.isdigit():
        return ""
    return cleaned[:_MAX_QUOTE_PREVIEW_SENDER]


def _sanitize_reply_preview_text(raw_val: Any) -> str:
    """Return a bounded plain-text quote snippet with media URLs, markdown links, and wire JSON stripped."""
    if isinstance(raw_val, bool) or not isinstance(raw_val, str):
        return ""
    text = raw_val.strip()
    if not text:
        return ""
    if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, (dict, list)):
                return ""
        except ValueError:
            pass
    text = _PREVIEW_MD_LINK_RE.sub("", text)
    text = _PREVIEW_URL_RE.sub("", text)
    text = " ".join(text.split()).strip()
    if not text:
        return ""
    if len(text) > _MAX_QUOTE_SNIPPET:
        text = text[: _MAX_QUOTE_SNIPPET - 1].rstrip() + "…"
    return text


def extract_reply_preview_from_payload(
    item: Mapping[str, Any] | None,
    raw: Mapping[str, Any] | None = None,
) -> dict[str, str] | None:
    """Extract bounded, sanitized native Zalo quote preview `{sender_name, content_text}` when present."""
    if not extract_reply_ref_from_payload(item, raw):
        return None
    sources: list[Mapping[str, Any]] = []
    if isinstance(item, Mapping):
        sources.append(item)
    if isinstance(raw, Mapping) and raw:
        sources.append(raw)
    elif isinstance(item, Mapping):
        parsed_raw = _safe_json_dict(item.get("raw_json"))
        if parsed_raw:
            sources.append(parsed_raw)

    for src in sources:
        if (
            src.get("vanished") is True
            or src.get("is_recalled") is True
            or src.get("isRecalled") is True
            or src.get("recalled") is True
            or src.get("reply_to_vanished") is True
            or src.get("reply_to_recalled") is True
        ):
            return None
        mtype = str(src.get("msgType") or src.get("msg_type") or "").strip().lower()
        if mtype in _RECALL_MSG_TYPES:
            return None

    raw_sender: Any = None
    raw_text: Any = None
    for src in sources:
        if raw_sender is None:
            for sk in ("reply_to_sender", "replyToSender"):
                if src.get(sk) not in (None, ""):
                    raw_sender = src.get(sk)
                    break
        if raw_text is None:
            for tk in ("reply_to_text", "replyToText"):
                if src.get(tk) not in (None, ""):
                    raw_text = src.get(tk)
                    break
        prev = src.get("reply_to_preview") or src.get("replyToPreview")
        if isinstance(prev, Mapping):
            if raw_sender is None and prev.get("sender_name") not in (None, ""):
                raw_sender = prev.get("sender_name")
            if raw_text is None and prev.get("content_text") not in (None, ""):
                raw_text = prev.get("content_text")

    safe_text = _sanitize_reply_preview_text(raw_text)
    if not safe_text:
        return None
    safe_sender = _sanitize_reply_preview_sender(raw_sender)
    return {
        "sender_name": safe_sender,
        "content_text": safe_text,
    }


def extract_reply_preview_from_info(info: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Read bounded, sanitized native quote preview from stored `MessageContent.metadata_json`."""
    if not isinstance(info, Mapping) or info.get("is_recalled") is True:
        return None
    raw_prev = info.get("reply_to_preview")
    if not isinstance(raw_prev, Mapping):
        return None
    safe_text = _sanitize_reply_preview_text(raw_prev.get("content_text"))
    if not safe_text:
        return None
    safe_sender = _sanitize_reply_preview_sender(raw_prev.get("sender_name"))
    return {
        "sender_name": safe_sender,
        "content_text": safe_text,
    }


def _normalize_timestamp_scalar(val: Any) -> int | str | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        ival = int(val)
        return ival if ival > 0 else None
    if isinstance(val, str):
        clean = val.strip()
        if not clean:
            return None
        if clean.isdigit():
            ival = int(clean)
            return ival if ival > 0 else None
        return clean[:64]
    return None


def _normalize_reactions(raw_val: Any) -> list[dict[str, Any]] | None:
    """Normalize explicit provider reactions into a bounded safe list of dicts."""
    if raw_val is None:
        return None
    items: list[dict[str, Any]] = []
    if isinstance(raw_val, list):
        for entry in raw_val[:_MAX_REACTIONS]:
            if isinstance(entry, Mapping):
                icon = str(
                    entry.get("icon")
                    or entry.get("emoji")
                    or entry.get("reaction")
                    or entry.get("rIcon")
                    or entry.get("type")
                    or ""
                ).strip()[:32]
                if not icon:
                    continue
                norm: dict[str, Any] = {"icon": icon}
                cnt = entry.get("count")
                if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 0:
                    norm["count"] = cnt
                sid = _clean_id_scalar(entry.get("sender_id") or entry.get("senderId") or entry.get("uid"))
                if sid:
                    norm["sender_id"] = sid
                sname = str(entry.get("sender_name") or entry.get("senderName") or "").strip()[:120]
                if sname:
                    norm["sender_name"] = sname
                users = entry.get("sender_ids") or entry.get("users")
                if isinstance(users, list):
                    clean_users = [u for u in (_clean_id_scalar(x) for x in users[:50]) if u]
                    if clean_users:
                        norm["sender_ids"] = clean_users
                items.append(norm)
            elif isinstance(entry, str) and entry.strip():
                items.append({"icon": entry.strip()[:32], "count": 1})
        return items
    if isinstance(raw_val, Mapping):
        for k, v in list(raw_val.items())[:_MAX_REACTIONS]:
            icon = str(k or "").strip()[:32]
            if not icon:
                continue
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                items.append({"icon": icon, "count": v})
            elif isinstance(v, list):
                clean_users = [u for u in (_clean_id_scalar(x) for x in v[:50]) if u]
                items.append({"icon": icon, "count": len(clean_users), "sender_ids": clean_users})
        return items
    return None


def _normalize_media_metadata(
    item: Mapping[str, Any] | None,
    raw: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    sources: list[Mapping[str, Any]] = []
    for src in (item, raw):
        if not isinstance(src, Mapping):
            continue
        for key in ("mediaMetadata", "media_metadata"):
            sub = src.get(key)
            if isinstance(sub, Mapping):
                sources.append(sub)
        sources.append(src)

    for src in sources:
        if "thumbnail_url" not in out:
            for tk in ("thumbnail_url", "thumbnailUrl", "link_thumb", "thumb"):
                safe_t = sanitize_message_media_url(src.get(tk) if isinstance(src.get(tk), str) else None)
                if safe_t:
                    out["thumbnail_url"] = safe_t
                    break
        for num_key, aliases in (
            ("duration_seconds", ("duration_seconds", "durationSeconds", "duration")),
            ("width", ("width",)),
            ("height", ("height",)),
            ("size_bytes", ("size_bytes", "sizeBytes", "fileSize", "file_size")),
            ("album_count", ("album_count", "albumCount")),
        ):
            if num_key in out:
                continue
            for ak in aliases:
                val = src.get(ak)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                    out[num_key] = int(val)
                    break
        for str_key, aliases in (
            ("file_name", ("file_name", "fileName")),
            ("mime_type", ("mime_type", "mimeType")),
            ("sticker_id", ("sticker_id", "stickerId")),
        ):
            if str_key in out:
                continue
            for ak in aliases:
                val = src.get(ak)
                if isinstance(val, (str, int)) and not isinstance(val, bool):
                    cleaned = str(val).strip()[:160]
                    if cleaned:
                        out[str_key] = cleaned
                        break
    return out if out else None


def extract_p1_message_metadata(
    item: Mapping[str, Any] | None,
    raw: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract explicit P1 metadata (reactions/edit/recall/pin/media_metadata) without inventing state."""
    sources: list[Mapping[str, Any]] = []
    if isinstance(item, Mapping):
        sources.append(item)
    if isinstance(raw, Mapping) and raw:
        sources.append(raw)
    elif isinstance(item, Mapping):
        parsed_raw = _safe_json_dict(item.get("raw_json"))
        if parsed_raw:
            sources.append(parsed_raw)

    p1: dict[str, Any] = {}

    for src in sources:
        if "reactions" not in p1:
            for rk in ("reactions", "reaction"):
                if rk in src and src.get(rk) is not None:
                    norm_r = _normalize_reactions(src.get(rk))
                    if norm_r is not None:
                        p1["reactions"] = norm_r
                        break

        if "is_edited" not in p1:
            for ek in ("is_edited", "isEdited", "edited"):
                if src.get(ek) is True:
                    p1["is_edited"] = True
                    break
        if "edited_at" not in p1:
            for ek in ("edited_at", "editedAt"):
                ts = _normalize_timestamp_scalar(src.get(ek))
                if ts is not None:
                    p1["edited_at"] = ts
                    p1["is_edited"] = True
                    break

        if "is_recalled" not in p1:
            for uk in ("is_recalled", "isRecalled", "recalled", "vanished", "is_undo", "undone"):
                if src.get(uk) is True:
                    p1["is_recalled"] = True
                    break
            if "is_recalled" not in p1:
                mtype = str(src.get("msgType") or src.get("msg_type") or "").strip().lower()
                if mtype in _RECALL_MSG_TYPES:
                    p1["is_recalled"] = True
        if "recalled_at" not in p1:
            for uk in ("recalled_at", "recalledAt", "undone_at", "vanished_at"):
                ts = _normalize_timestamp_scalar(src.get(uk))
                if ts is not None:
                    p1["recalled_at"] = ts
                    p1["is_recalled"] = True
                    break

        if "is_pinned" not in p1:
            for pk in ("is_pinned", "isPinned", "pinned"):
                val = src.get(pk)
                if isinstance(val, bool):
                    p1["is_pinned"] = val
                    break
        if "pinned_at" not in p1:
            for pk in ("pinned_at", "pinnedAt"):
                ts = _normalize_timestamp_scalar(src.get(pk))
                if ts is not None:
                    p1["pinned_at"] = ts
                    if "is_pinned" not in p1:
                        p1["is_pinned"] = True
                    break

    media_meta = _normalize_media_metadata(item, raw)
    if media_meta:
        p1["media_metadata"] = media_meta

    return p1


def merge_cli_msg_ids(
    cur_meta: dict[str, Any],
    incoming_cli_msg_id: str | None,
    incoming_aliases: list[str] | None = None,
) -> bool:
    """Persist `cli_msg_id` and `cli_msg_ids` aliases in `cur_meta` without losing existing ones."""
    changed = False
    existing_primary = _clean_id_scalar(cur_meta.get("cli_msg_id"))
    existing_list_raw = cur_meta.get("cli_msg_ids")
    aliases: list[str] = []
    if existing_primary:
        aliases.append(existing_primary)
    if isinstance(existing_list_raw, list):
        for a in existing_list_raw:
            ca = _clean_id_scalar(a)
            if ca and ca not in aliases:
                aliases.append(ca)

    candidates: list[str] = []
    c_in = _clean_id_scalar(incoming_cli_msg_id)
    if c_in:
        candidates.append(c_in)
    for a in incoming_aliases or []:
        ca = _clean_id_scalar(a)
        if ca and ca not in candidates:
            candidates.append(ca)

    for cand in candidates:
        if cand not in aliases and len(aliases) < _MAX_CLI_ALIASES:
            aliases.append(cand)
            changed = True

    if aliases:
        if cur_meta.get("cli_msg_id") != aliases[0]:
            cur_meta["cli_msg_id"] = aliases[0]
            changed = True
        if cur_meta.get("cli_msg_ids") != aliases:
            cur_meta["cli_msg_ids"] = aliases
            changed = True
    return changed


def merge_p1_metadata(cur_meta: dict[str, Any], incoming_p1: Mapping[str, Any] | None) -> bool:
    """Merge explicit P1 metadata into `cur_meta` without inventing state or losing existing fields."""
    if not isinstance(incoming_p1, Mapping) or not incoming_p1:
        return False
    changed = False

    if "reactions" in incoming_p1 and isinstance(incoming_p1["reactions"], list):
        if cur_meta.get("reactions") != incoming_p1["reactions"]:
            cur_meta["reactions"] = incoming_p1["reactions"]
            changed = True

    if incoming_p1.get("is_edited") is True and cur_meta.get("is_edited") is not True:
        cur_meta["is_edited"] = True
        changed = True
    if "edited_at" in incoming_p1 and incoming_p1["edited_at"] is not None:
        new_ts = incoming_p1["edited_at"]
        cur_ts = cur_meta.get("edited_at")
        if cur_ts is None or (isinstance(new_ts, int) and isinstance(cur_ts, int) and new_ts > cur_ts):
            cur_meta["edited_at"] = new_ts
            changed = True

    if incoming_p1.get("is_recalled") is True and cur_meta.get("is_recalled") is not True:
        cur_meta["is_recalled"] = True
        changed = True
    if "recalled_at" in incoming_p1 and incoming_p1["recalled_at"] is not None and cur_meta.get("recalled_at") is None:
        cur_meta["recalled_at"] = incoming_p1["recalled_at"]
        changed = True

    if isinstance(incoming_p1.get("is_pinned"), bool):
        if cur_meta.get("is_pinned") is not incoming_p1["is_pinned"]:
            cur_meta["is_pinned"] = incoming_p1["is_pinned"]
            changed = True
    if "pinned_at" in incoming_p1 and incoming_p1["pinned_at"] is not None:
        if cur_meta.get("pinned_at") != incoming_p1["pinned_at"]:
            cur_meta["pinned_at"] = incoming_p1["pinned_at"]
            changed = True

    in_media_meta = incoming_p1.get("media_metadata")
    if isinstance(in_media_meta, Mapping) and in_media_meta:
        existing_mm = cur_meta.get("media_metadata")
        base_mm: dict[str, Any] = dict(existing_mm) if isinstance(existing_mm, dict) else {}
        mm_changed = False
        for k, v in in_media_meta.items():
            if v not in (None, "", 0) and base_mm.get(k) in (None, "", 0):
                base_mm[k] = v
                mm_changed = True
        if mm_changed:
            cur_meta["media_metadata"] = base_mm
            changed = True

    return changed


def _extract_cli_aliases_from_meta(meta: MessageContent | None) -> set[str]:
    if meta is None:
        return set()
    info = _safe_json_dict(meta.metadata_json)
    aliases: set[str] = set()
    primary = _clean_id_scalar(info.get("cli_msg_id"))
    if primary:
        aliases.add(primary)
    raw_list = info.get("cli_msg_ids")
    if isinstance(raw_list, list):
        for entry in raw_list:
            ca = _clean_id_scalar(entry)
            if ca:
                aliases.add(ca)
    return aliases


def resolve_reply_targets_for_messages(
    db: Session,
    *,
    conversation_id: str,
    account_id: str,
    msgs: list[Message],
    meta_by_msg: Mapping[str, MessageContent],
) -> dict[str, tuple[Message, MessageContent | None] | None]:
    """Resolve reply references across pages strictly within `(conversation_id, account_id)`.

    Resolution order per ref:
    1. Exact Bridge `Message.id` in `(conversation_id, account_id)`.
    2. Unique `Message.external_msg_id == ref` in `(conversation_id, account_id)`.
       If >1 matches exist -> AMBIGUOUS -> returns `None` (never picks latest).
    3. Unique `cli_msg_id` / `cli_msg_ids` alias in `MessageContent.metadata_json`
       for messages in `(conversation_id, account_id)`.
       If >1 matches exist -> AMBIGUOUS -> returns `None` (never picks latest).
    """
    refs: list[str] = []
    seen_refs: set[str] = set()
    for m in msgs:
        meta = meta_by_msg.get(m.id)
        if meta is None:
            continue
        info = _safe_json_dict(meta.metadata_json)
        ref = extract_reply_ref_from_info(info)
        if ref and ref not in seen_refs:
            seen_refs.add(ref)
            refs.append(ref)

    if not refs:
        return {}

    resolved: dict[str, tuple[Message, MessageContent | None] | None] = {}
    unresolved: list[str] = []

    # Tier 1: Bridge Message.id (PK-unique within same conversation_id + account_id)
    by_id_rows = list(
        db.scalars(
            select(Message).where(
                Message.conversation_id == conversation_id,
                Message.account_id == account_id,
                Message.id.in_(refs),
            )
        ).all()
    )
    by_id_map = {row.id: row for row in by_id_rows}

    need_ext_lookup: list[str] = []
    for ref in refs:
        if ref in by_id_map:
            resolved[ref] = (by_id_map[ref], meta_by_msg.get(by_id_map[ref].id))
        else:
            need_ext_lookup.append(ref)

    # Tier 2: external_msg_id (must be unique within same conversation_id + account_id)
    if need_ext_lookup:
        ext_rows = list(
            db.scalars(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.account_id == account_id,
                    Message.external_msg_id.in_(need_ext_lookup),
                )
            ).all()
        )
        ext_grouped: dict[str, list[Message]] = {}
        for row in ext_rows:
            ext_grouped.setdefault(row.external_msg_id, []).append(row)

        for ref in need_ext_lookup:
            matches = ext_grouped.get(ref, [])
            if len(matches) == 1:
                resolved[ref] = (matches[0], meta_by_msg.get(matches[0].id))
            elif len(matches) > 1:
                # Ambiguous server msg_id match -> do NOT pick latest, do NOT fall back.
                resolved[ref] = None
            else:
                unresolved.append(ref)

    # Tier 3: cli_msg_id alias in MessageContent.metadata_json (strictly same conversation_id + account_id)
    # Filter by bounded escaped reference patterns in SQL, loading only (message_id, metadata_json),
    # then fetch only uniquely identified Message + MessageContent rows.
    if unresolved:
        alias_match_ids: dict[str, set[str]] = {ref: set() for ref in unresolved}
        unresolved_set = set(unresolved)
        for i in range(0, len(unresolved), 25):
            chunk = unresolved[i : i + 25]
            like_clauses = [
                MessageContent.metadata_json.like(f'%"{_escape_like_literal(ref)}"%', escape="\\")
                for ref in chunk
            ]
            candidate_rows = db.execute(
                select(MessageContent.message_id, MessageContent.metadata_json)
                .join(Message, Message.id == MessageContent.message_id)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.account_id == account_id,
                    MessageContent.metadata_json.contains("cli_msg_id"),
                    or_(*like_clauses),
                )
            ).all()
            for mid_row, meta_json_str in candidate_rows:
                info = _safe_json_dict(meta_json_str)
                aliases: set[str] = set()
                primary = _clean_id_scalar(info.get("cli_msg_id"))
                if primary:
                    aliases.add(primary)
                raw_list = info.get("cli_msg_ids")
                if isinstance(raw_list, list):
                    for entry in raw_list:
                        ca = _clean_id_scalar(entry)
                        if ca:
                            aliases.add(ca)
                for alias in aliases:
                    if alias in unresolved_set:
                        alias_match_ids[alias].add(mid_row)

        unique_alias_msg_ids: dict[str, str] = {}
        for ref in unresolved:
            matched_ids = alias_match_ids.get(ref) or set()
            if len(matched_ids) == 1:
                unique_alias_msg_ids[ref] = next(iter(matched_ids))
            else:
                # 0 matches or >1 ambiguous matches -> leave unresolved (never pick latest).
                resolved[ref] = None

        if unique_alias_msg_ids:
            needed_ids = list(dict.fromkeys(unique_alias_msg_ids.values()))
            fetched_msgs = {
                row.id: row
                for row in db.scalars(
                    select(Message).where(
                        Message.conversation_id == conversation_id,
                        Message.account_id == account_id,
                        Message.id.in_(needed_ids),
                    )
                ).all()
            }
            for ref, target_mid in unique_alias_msg_ids.items():
                target_msg = fetched_msgs.get(target_mid)
                resolved[ref] = (target_msg, meta_by_msg.get(target_mid)) if target_msg is not None else None

    # Batch-load missing MessageContent for resolved parent messages (e.g., from older pages)
    missing_parent_ids = [
        pair[0].id
        for pair in resolved.values()
        if pair is not None and pair[1] is None
    ]
    if missing_parent_ids:
        parent_mc_map = {
            row.message_id: row
            for row in db.scalars(
                select(MessageContent).where(MessageContent.message_id.in_(missing_parent_ids))
            ).all()
        }
        for ref, pair in list(resolved.items()):
            if pair is not None and pair[1] is None:
                resolved[ref] = (pair[0], parent_mc_map.get(pair[0].id))

    return resolved


def resolve_single_reply_target(
    db: Session,
    *,
    conversation_id: str,
    account_id: str,
    reply_ref: str | None,
) -> tuple[Message, MessageContent | None] | None:
    """Resolve one reply reference within `(conversation_id, account_id)` safely."""
    clean_ref = _clean_id_scalar(reply_ref)
    if not clean_ref:
        return None
    dummy_msg = Message(
        id="__lookup__",
        conversation_id=conversation_id,
        account_id=account_id,
        channel_type="",
        external_msg_id="",
        sender_origin="",
        content_text="",
    )
    dummy_mc = MessageContent(
        message_id="__lookup__",
        metadata_json=json.dumps({"reply_to_id": clean_ref}, ensure_ascii=False),
    )
    res = resolve_reply_targets_for_messages(
        db,
        conversation_id=conversation_id,
        account_id=account_id,
        msgs=[dummy_msg],
        meta_by_msg={"__lookup__": dummy_mc},
    )
    return res.get(clean_ref)


def build_resolved_reply_to(
    reply_ref: str | None,
    resolved: tuple[Message, MessageContent | None] | None,
    *,
    sender_name_resolver: Callable[[Message, MessageContent | None], str],
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
    reply_preview: Mapping[str, Any] | None = None,
) -> dict[str, Any] | str | None:
    """Build contract `reply_to` object for resolved quotes, or native preview / scalar fallback if unresolved."""
    clean_ref = _clean_id_scalar(reply_ref)
    if not clean_ref:
        return None
    if resolved is None:
        if isinstance(reply_preview, Mapping):
            safe_text = _sanitize_reply_preview_text(reply_preview.get("content_text"))
            if safe_text:
                safe_sender = _sanitize_reply_preview_sender(reply_preview.get("sender_name"))
                if not can_view_phone:
                    safe_sender = _mask_phones(safe_sender)
                    safe_text = _mask_phones(safe_text)
                safe_text = restricted_text(safe_text, can_read_attachments).strip()
                if safe_text:
                    return {
                        "sender_name": safe_sender,
                        "content_text": safe_text,
                        "content_kind": "TEXT",
                        "preview_only": True,
                    }
        return clean_ref

    parent_msg, parent_meta = resolved
    parent_info = _safe_json_dict(parent_meta.metadata_json if parent_meta else None)
    is_recalled = parent_info.get("is_recalled") is True

    raw_sender = sender_name_resolver(parent_msg, parent_meta)
    safe_sender = raw_sender if can_view_phone else _mask_phones(raw_sender)

    if is_recalled:
        raw_text = _RECALLED_PLACEHOLDER
    else:
        raw_text = parent_msg.content_text or ""
    if not can_view_phone:
        raw_text = _mask_phones(raw_text)
    safe_text = restricted_text(raw_text, can_read_attachments)
    if len(safe_text) > _MAX_QUOTE_SNIPPET:
        safe_text = safe_text[: _MAX_QUOTE_SNIPPET - 1].rstrip() + "…"

    content_kind = parent_meta.content_kind if parent_meta else "TEXT"
    obj: dict[str, Any] = {
        "id": parent_msg.id,
        "external_msg_id": parent_msg.external_msg_id,
        "sender_name": safe_sender,
        "content_text": safe_text,
        "content_kind": content_kind,
    }
    if is_recalled:
        obj["is_recalled"] = True
    return obj


def extract_p1_public_fields(
    info: Mapping[str, Any] | None,
    *,
    can_view_phone: bool = True,
    can_read_attachments: bool = True,
) -> dict[str, Any]:
    """Return optional P1 fields present in `metadata_json`, respecting ACL."""
    if not isinstance(info, Mapping):
        return {}
    out: dict[str, Any] = {}
    if isinstance(info.get("reactions"), list):
        if can_view_phone:
            out["reactions"] = info["reactions"]
        else:
            sanitized_r: list[dict[str, Any]] = []
            for r in info["reactions"]:
                if isinstance(r, dict):
                    rc = dict(r)
                    if isinstance(rc.get("sender_name"), str):
                        rc["sender_name"] = _mask_phones(rc["sender_name"])
                    sanitized_r.append(rc)
            out["reactions"] = sanitized_r
    if info.get("is_edited") is True:
        out["is_edited"] = True
        if info.get("edited_at") is not None:
            out["edited_at"] = info["edited_at"]
    if info.get("is_recalled") is True:
        out["is_recalled"] = True
        if info.get("recalled_at") is not None:
            out["recalled_at"] = info["recalled_at"]
    if isinstance(info.get("is_pinned"), bool):
        out["is_pinned"] = info["is_pinned"]
        if info.get("pinned_at") is not None:
            out["pinned_at"] = info["pinned_at"]
    if isinstance(info.get("media_metadata"), dict) and info["media_metadata"]:
        if can_read_attachments:
            out["media_metadata"] = info["media_metadata"]
        else:
            safe_mm = {
                k: v
                for k, v in info["media_metadata"].items()
                if k in ("duration_seconds", "width", "height", "size_bytes", "album_count", "mime_type")
            }
            if safe_mm:
                out["media_metadata"] = safe_mm
    return out


def default_message_sender_name(
    msg: Message,
    meta: MessageContent | None,
    *,
    conv: Conversation | None = None,
    context: ConversationContext | None = None,
    account_name: str = "",
) -> str:
    """Resolve canonical display sender_name for a message."""
    is_group_ctx = context is not None and context.peer_kind in ("GROUP", "COMMENT")
    if meta is not None and meta.sender_name and meta.sender_name.strip():
        clean_sn = meta.sender_name.strip()
        if not (is_group_ctx and clean_sn.lower() in ("thanh vien nhom", "thành viên nhóm")):
            return clean_sn
    if msg.sender_origin == SenderOrigin.CUSTOMER.value:
        if is_group_ctx:
            return ""
        if conv is not None and conv.customer_name and conv.customer_name.strip():
            return conv.customer_name.strip()
        return "Khách"
    if msg.sender_origin == SenderOrigin.AI.value:
        return "Trợ lý AI"
    src = str(msg.source_id or "")
    for prefix in ("cw:human_ui:", "cw:desk:", "cw:desk_priv:"):
        if src.startswith(prefix):
            parts = src.split(":")
            if len(parts) >= 4 and parts[2].strip():
                return parts[2].strip()
    if account_name and account_name.strip():
        return account_name.strip()
    return "CitiLap"


def build_message_sync_payload(
    db: Session,
    *,
    msg: Message,
    meta: MessageContent | None,
    conv: Conversation | None = None,
    context: ConversationContext | None = None,
    account_name: str = "",
    is_historical: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build full-parity `message.created` / `message.updated` event payload (unredacted; ACL runs on delivery)."""
    urls_out, attachments_out, info = message_media(meta, True)
    call_meta = info.get("call") if isinstance(info.get("call"), dict) else None
    reply_ref = extract_reply_ref_from_info(info)
    resolved_pair = (
        resolve_single_reply_target(
            db,
            conversation_id=msg.conversation_id,
            account_id=msg.account_id,
            reply_ref=reply_ref,
        )
        if reply_ref
        else None
    )
    is_zalo = (
        msg.channel_type == ChannelType.ZALO.value
        or (conv is not None and conv.channel_type == ChannelType.ZALO.value)
    )
    reply_to_val = build_resolved_reply_to(
        reply_ref,
        resolved_pair,
        sender_name_resolver=lambda pm, pmc: default_message_sender_name(
            pm, pmc, conv=conv, context=context, account_name=account_name
        ),
        can_view_phone=True,
        can_read_attachments=True,
        reply_preview=extract_reply_preview_from_info(info) if is_zalo else None,
    )
    sender_name = default_message_sender_name(
        msg, meta, conv=conv, context=context, account_name=account_name
    )
    from datetime import UTC

    dt = msg.created_at
    if dt is not None:
        dt_utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        created_at_ms = int(dt_utc.timestamp() * 1000)
    else:
        created_at_ms = 0

    payload: dict[str, Any] = {
        "message_id": msg.id,
        "external_msg_id": msg.external_msg_id,
        "sender_origin": msg.sender_origin,
        "sender_id": meta.sender_id if meta else None,
        "sender_name": sender_name,
        "content_kind": meta.content_kind if meta else "TEXT",
        "content_text": msg.content_text or "",
        "caption_text": meta.caption_text if meta else "",
        "media_urls": urls_out,
        "attachments": attachments_out,
        "call_metadata": call_meta,
        "reply_to": reply_to_val,
        "created_at_ms": created_at_ms,
        "is_historical": bool(is_historical),
    }
    if reply_ref:
        payload["reply_to_id"] = reply_ref
    cli_mid = _clean_id_scalar(info.get("cli_msg_id"))
    if cli_mid:
        payload["cli_msg_id"] = cli_mid
    if conv is not None:
        payload["context_version"] = int(conv.context_version or 0)
    payload.update(extract_p1_public_fields(info, can_view_phone=True, can_read_attachments=True))
    if extra:
        for k, v in extra.items():
            if v is not None:
                payload[k] = v
    return payload
