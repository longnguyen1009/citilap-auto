"""Zalo Sent Ledger — remember what CitiLap itself sent into a personal Zalo chat.

Ported & adapted from Javis OS `server/zalo_sent_ledger.py` (MIT, issue #1775, javis-os 0.689+).

Problem it solves
-----------------
`javis-zalo` sends AS the Zalo account itself, so the read loop / push webhook gets every message CitiLap
sent (AI auto-reply, AI Director tool, Closing-Suite greeting, follow-up drip) back as one of the account's
OWN messages (`isSelf=True`). Without a ledger such an echo is filed as "the Sale typed on the phone", which:

* flips the conversation into `HUMAN_ACTIVE` / yield window (the AI bot steps aside for no reason),
* cancels pending AI tasks and AI drafts,
* pollutes KPI (manual vs. AI reply counts) and the self-learning brain (AI text mistaken for human Sale text).

The echo can arrive BEFORE the worker reconciles its local `Message` row (push webhook is faster than
`_reconcile_connector_sent_message`), and Zalo may cut a long answer, prepend `@Tên` when tagging, or deliver
an image echo whose text is only an attachment tag — so plain DB text equality is not enough.

Design (same contract as Javis OS)
----------------------------------
* `note()` is called just BEFORE a send goes out, `forget()` when it failed, `confirm()` stores Zalo msg ids.
* `take()` is asked by the read loop before treating an own message as a human/phone reply. A match is used
  up (one echo = one entry part), so a later genuine phone reply with the same words is still a human reply.
* Matching: Zalo msg id, else text (equal / one starts with the other on the first 80 chars / sent text found
  inside a longer echo from `MIN_INSIDE` chars), else for media a send of that kind to the same chat.
* Bounded memory: `ECHO_TTL` seconds per entry, `PER_CHAT` entries per chat, `MAX_CHATS` chats. A restart
  forgets everything; the worst case is one echo filed as human, exactly the previous behaviour.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any

ECHO_TTL = 900  # seconds an entry waits for its echo
PER_CHAT = 20
MAX_CHATS = 500
MIN_INSIDE = 12  # a sent text found INSIDE a longer echo ("@Lan " added by a tag) counts from this length on
PREFIX_CHARS = 80  # Zalo cuts / splits long answers: compare the first N normalized chars

ORIGIN_AI = "AI"
ORIGIN_HUMAN = "HUMAN"

_MEDIA_MD_RE = re.compile(r"!?\[[^\]]*\]\((?:https?://)[^)]*\)")
_BRACKET_TAG_RE = re.compile(r"\[(?:Ảnh|Tệp|Video|Sticker|Tin nhắn thoại|Âm thanh)[^\]]*\]", re.IGNORECASE)

_lock = threading.Lock()
_sent: dict[str, list[dict[str, Any]]] = {}  # "<connection_id>|<thread_id>" -> entries (oldest first)


def _key(connection_id: str, thread_id: str) -> str:
    return f"{str(connection_id or '').strip()}|{str(thread_id or '').strip()}"


def normalize_echo_text(text: Any) -> str:
    """Compare text as Zalo shows it: drop media markdown/attachment tags, collapse spaces, lowercase."""
    s = _MEDIA_MD_RE.sub(" ", str(text or ""))
    s = _BRACKET_TAG_RE.sub(" ", s)
    s = s.replace("*", "").replace("_", " ")
    return " ".join(s.split()).strip().lower()


def _alive(entries: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    return [
        e
        for e in entries
        if now - float(e.get("at") or 0) < ECHO_TTL and (e.get("text") or e.get("media", 0) > 0 or e.get("msg_ids"))
    ]


def note(
    connection_id: str,
    thread_id: str,
    *,
    text: str = "",
    media: int = 0,
    origin: str = ORIGIN_AI,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Remember a send that is about to go out. Returns the entry (pass it to `confirm`/`forget`)."""
    chat = _key(connection_id, thread_id)
    if chat.startswith("|") or chat.endswith("|"):
        return None
    norm = normalize_echo_text(text)
    media_n = max(0, int(media or 0))
    if not norm and media_n <= 0:
        return None
    ts = time.time() if now is None else float(now)
    entry: dict[str, Any] = {
        "chat": chat,
        "at": ts,
        "text": norm,
        "media": media_n,
        "origin": ORIGIN_HUMAN if str(origin).upper() == ORIGIN_HUMAN else ORIGIN_AI,
        "msg_ids": [],
    }
    with _lock:
        entries = _alive(_sent.pop(chat, []), ts)  # re-inserted last: dict keeps the busiest chats
        entries.append(entry)
        _sent[chat] = entries[-PER_CHAT:]
        if len(_sent) > MAX_CHATS:
            for k in list(_sent)[: MAX_CHATS // 2]:
                _sent.pop(k, None)
    return entry


def forget(entry: dict[str, Any] | None) -> None:
    """The send did not go out: drop what `note` remembered."""
    if not entry:
        return
    with _lock:
        entries = _sent.get(entry["chat"]) or []
        kept = [e for e in entries if e is not entry]
        if kept:
            _sent[entry["chat"]] = kept
        else:
            _sent.pop(entry["chat"], None)


def confirm(entry: dict[str, Any] | None, message_id: str | None) -> None:
    """The send went out: keep the Zalo message id, the surest way to recognise its echo."""
    if not entry:
        return
    mid = str(message_id or "").strip()
    if mid:
        with _lock:
            if mid not in entry["msg_ids"]:
                entry["msg_ids"].append(mid)


def take(
    connection_id: str,
    thread_id: str,
    *,
    text: str = "",
    message_id: str = "",
    is_media: bool = False,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return (and use up) the ledger entry matching an own Zalo message, or None. Never raises."""
    try:
        chat = _key(connection_id, thread_id)
        ts = time.time() if now is None else float(now)
        mid = str(message_id or "").strip()
        norm = normalize_echo_text(text)
        with _lock:
            entries = _alive(_sent.get(chat) or [], ts)
            hit: dict[str, Any] | None = None
            for e in entries:
                if mid and mid in e["msg_ids"]:
                    hit = e
                elif is_media and not norm:
                    if e["media"] > 0:
                        hit = e
                else:
                    t = e["text"]
                    if t and norm and (
                        t == norm
                        or norm.startswith(t[:PREFIX_CHARS])
                        or t.startswith(norm[:PREFIX_CHARS])
                        or (len(t) >= MIN_INSIDE and t in norm)
                    ):
                        hit = e
                    elif is_media and e["media"] > 0:
                        hit = e
                if hit is not None:
                    break
            if hit is None:
                if entries:
                    _sent[chat] = entries
                else:
                    _sent.pop(chat, None)
                return None
            snapshot = {"origin": hit["origin"], "at": hit["at"]}
            if mid and mid in hit["msg_ids"]:
                hit["msg_ids"].remove(mid)
            if is_media and hit["media"] > 0 and (not norm or not hit["text"]):
                hit["media"] -= 1
            else:
                hit["text"] = ""
                if is_media and hit["media"] > 0:
                    hit["media"] -= 1
            entries = _alive(entries, ts)
            if entries:
                _sent[chat] = entries
            else:
                _sent.pop(chat, None)
            return snapshot
    except Exception:  # noqa: BLE001 - worst case the echo is filed as human, as before
        return None


def pending_count() -> int:
    with _lock:
        return sum(len(v) for v in _sent.values())


def clear() -> None:
    """Forget everything (tests)."""
    with _lock:
        _sent.clear()
