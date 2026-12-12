"""Zalo message-content helpers ported from Javis OS (MIT) 0.689 → 0.712.

* `is_e2ee_ciphertext` / `E2EE_PLACEHOLDER` — `server/zalo_e2ee.py` (owner report 28/11/2026): a chat with Zalo
  end-to-end encryption hands Zalo-Web style clients only the Signal-protocol ciphertext. It can never be
  decrypted here, so show a sentence instead of base64 garbage and NEVER hand it to the AI as a customer question.
* `location_of` / `location_text` — `zalo_personal_channel.location_of` (issue #2216): a shared location
  (`chat.location.new`) used to be dropped as "other", so a customer pinning their address for a delivery quote got
  no answer. It now becomes a readable line with coordinates + a Google Maps link.
* `raw_zalo_kind` — a bare `[chat.sticker: {...}]` / `[chat.xxx]` data line javis-zalo flattens for message kinds it
  does not render (sticker, location, contact card...). These must not reach the AI as if the customer typed them.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

# ---------------------------------------------------------------- E2EE (Signal protocol ciphertext)
E2EE_PLACEHOLDER = "[Tin nhắn Zalo mã hoá đầu cuối: chỉ xem được trong app Zalo trên điện thoại]"
_E2EE_MIN_LEN = 60
_B64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_PROTO_KEYS = {0x08, 0x0A, 0x12, 0x1A, 0x22, 0x28, 0x30}
_VERSIONS = {0x33, 0x44}


def is_e2ee_ciphertext(text: Any) -> bool:
    """True when `text` is exactly one Signal-protocol ciphertext in base64 (PreKeySignalMessage / SignalMessage)."""
    s = str(text or "").strip()
    if len(s) < _E2EE_MIN_LEN or not _B64.match(s):
        return False
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(raw) < 40:
        return False
    if raw[0] in (1, 2, 3) and raw[1] in _VERSIONS:
        return raw[2] in _PROTO_KEYS
    return raw[0] in _VERSIONS and raw[1] in _PROTO_KEYS


# ---------------------------------------------------------------- Shared location
# A number must end where the value ends ((?![\d.])): a scaled 10776900 is refused, not cut to 10. A bare pair needs
# 4+ decimals so a price in a place title ("Kho 12.500, 30.000d") is not read as coordinates; a map link may use fewer.
_LAT_KEY = re.compile(r'\blat(?:itude)?\\*"?\s*[:=]\s*\\*"?(-?\d{1,2}(?:\.\d+)?)(?![\d.])', re.I)
_LNG_KEY = re.compile(r'\b(?:lng|lon|long|longitude)\\*"?\s*[:=]\s*\\*"?(-?\d{1,3}(?:\.\d+)?)(?![\d.])', re.I)
_COORD_PAIR = re.compile(
    r"(?:(?:[?&](?:q|query|ll|daddr|center)=|@)(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)"
    r"|(?:^|[\s(\[:])(-?\d{1,2}\.\d{4,})\s*,\s*(-?\d{1,3}\.\d{4,}))(?![\d.])"
)
_HTTP_RE = re.compile(r"^https?://", re.I)


def coordinates(values: list[str]) -> tuple[float, float] | None:
    for v in values:
        lat, lng = _LAT_KEY.search(v), _LNG_KEY.search(v)
        pair = (lat.group(1), lng.group(1)) if lat and lng else None
        m = None if pair else _COORD_PAIR.search(v)
        pair = pair or ((m.group(1) or m.group(3), m.group(2) or m.group(4)) if m else None)
        if pair:
            la, ln = float(pair[0]), float(pair[1])
            if abs(la) <= 90 and abs(ln) <= 180 and (la, ln) != (0, 0):
                return la, ln
    return None


def _msg_kind(item: dict[str, Any]) -> str:
    for k in ("msgType", "type", "message_type"):
        v = item.get(k)
        if v:
            return str(v).lower()
    return ""


def location_of(item: dict[str, Any]) -> dict[str, Any] | None:
    """`{"lat", "lng", "address"}` of a shared-location message (lat/lng None when unknown), else None."""
    if not isinstance(item, dict):
        return None
    raw_att = item.get("attachment")
    att: dict[str, Any] = raw_att if isinstance(raw_att, dict) else {}
    kind = _msg_kind(item)
    plain = item.get("text") if isinstance(item.get("text"), str) else ""
    raw_kind = raw_zalo_kind(plain) or raw_zalo_kind(item.get("content") if isinstance(item.get("content"), str) else "")
    if "location" not in kind and "location" not in str(att.get("type") or "").lower() and "location" not in raw_kind:
        return None
    content = next((c for c in (item.get("content"), item.get("text")) if isinstance(c, dict)), {})
    params = content.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            pass
    str_content = item.get("content") if isinstance(item.get("content"), str) else ""
    values = [
        json.dumps(params, ensure_ascii=False) if isinstance(params, dict) else str(params or ""),
        json.dumps({k: v for k, v in content.items() if k != "params"}, ensure_ascii=False) if content else "",
        plain,
        str_content,
        str(att.get("url") or ""),
        str(att.get("description") or ""),
    ]
    coords = coordinates([v for v in values if v])
    address = next(
        (
            s
            for s in (
                str(x or "").strip()
                for x in (content.get("title"), content.get("description"), att.get("description"), plain, str_content)
            )
            if s and not s.startswith("[") and not _HTTP_RE.match(s) and not coordinates([s])
        ),
        "",
    )
    return {"lat": coords[0] if coords else None, "lng": coords[1] if coords else None, "address": address[:200]}


def location_text(loc: dict[str, Any]) -> str:
    """Readable inbox/AI line: `[Vị trí khách gửi: <lat>, <lng> - <address>](maps link)`."""
    has_coords = loc.get("lat") is not None and loc.get("lng") is not None
    parts = [f"{loc['lat']}, {loc['lng']}" if has_coords else "", str(loc.get("address") or "")]
    body = " - ".join(p for p in parts if p)
    label = f"[Vị trí khách gửi: {body}]" if body else "[Vị trí khách gửi]"
    if has_coords:
        return f"{label}(https://www.google.com/maps?q={loc['lat']},{loc['lng']})"
    return label


# ---------------------------------------------------------------- Raw `[chat.xxx: {...}]` data lines
_RAW_KIND_RE = re.compile(r"^\[(chat\.[a-z0-9_.]+|share\.[a-z0-9_.]+|webchat)(?::.*)?\]$", re.I | re.S)


def raw_zalo_kind(text: Any) -> str:
    """Return the Zalo kind (e.g. `chat.sticker`) when `text` is only a flattened data line, else ""."""
    s = str(text or "").strip()
    if not s.startswith("[") or not s.endswith("]"):
        return ""
    m = _RAW_KIND_RE.match(s)
    return m.group(1).lower() if m else ""


def describe_raw_kind(kind: str) -> str:
    k = (kind or "").lower()
    if "sticker" in k:
        return "[Sticker từ Zalo]"
    if "voice" in k or "audio" in k:
        return "[Tin nhắn thoại từ Zalo]"
    if "video" in k:
        return "[Video từ Zalo]"
    if "photo" in k or "image" in k:
        return "[Ảnh đính kèm từ Zalo]"
    if "contact" in k or "recommend" in k:
        return "[Danh thiếp liên hệ từ Zalo]"
    if "link" in k:
        return "[Liên kết từ Zalo]"
    if "file" in k or "doc" in k:
        return "[Tệp đính kèm từ Zalo]"
    return "[Tin Zalo đặc biệt]"
