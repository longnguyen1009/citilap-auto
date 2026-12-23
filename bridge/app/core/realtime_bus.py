"""Thread-safe Realtime Event Bus for SSE (In-Process + Optional Zero-Dependency Redis 7 Pub/Sub).

Supports topic-scoped events (`inbox`, `leads`, `publish`, `sync`, `worker`, `accounts`)
so all UI screens update in <300ms via SSE, with backwards-compatible `publish_inbox_event`
and graceful fallback when `settings.redis_url` is unset or `settings.offline_test_mode` is True.
"""
from __future__ import annotations

import asyncio
import json
import queue
import socket
import ssl
import threading
import time
import uuid
from typing import Any
from urllib.parse import unquote, urlparse

from app.config import settings

_INSTANCE_ID = uuid.uuid4().hex[:12]
_REDIS_CHANNEL = "citilap:realtime"

_BUS_LOCK = threading.Lock()
_SUBSCRIBERS: dict[int, _Subscriber] = {}
_REALTIME_SUBSCRIBERS: dict[int, _Subscriber] = {}
_NEXT_SUB_ID = 1
_EVENT_SEQ = 0
_SSE_RECONNECT_COUNT = 0
_SSE_RESYNC_COUNT = 0
_SSE_OVERFLOW_COUNT = 0
_WAKE_EVENT = threading.Event()
_OUTBOUND_WAKE_EVENT = threading.Event()
_AI_ACTIVITY_LOCK = threading.Lock()
_AI_ACTIVITY_BY_CONV: dict[str, dict[str, Any]] = {}


def _encode_resp_command(*parts: str | bytes) -> bytes:
    out = [f"*{len(parts)}\r\n".encode("ascii")]
    for part in parts:
        raw = part.encode("utf-8") if isinstance(part, str) else part
        out.append(f"${len(raw)}\r\n".encode("ascii"))
        out.append(raw + b"\r\n")
    return b"".join(out)


def _read_resp_line(sock_file: Any) -> bytes:
    line = sock_file.readline()
    if not line:
        raise EOFError("Redis connection closed")
    return line.rstrip(b"\r\n")


def _read_resp_value(sock_file: Any) -> Any:
    line = _read_resp_line(sock_file)
    if not line:
        return None
    prefix = line[:1]
    body = line[1:]
    if prefix == b"+":
        return body.decode("utf-8", errors="replace")
    if prefix == b"-":
        raise RuntimeError(body.decode("utf-8", errors="replace"))
    if prefix == b":":
        return int(body)
    if prefix == b"$":
        length = int(body)
        if length == -1:
            return None
        data = sock_file.read(length)
        sock_file.read(2)  # CRLF
        return data.decode("utf-8", errors="replace")
    if prefix == b"*":
        count = int(body)
        if count == -1:
            return None
        return [_read_resp_value(sock_file) for _ in range(count)]
    return line.decode("utf-8", errors="replace")


def _parse_redis_url(redis_url: str) -> tuple[str, int, str | None, str | None, int]:
    parsed = urlparse(redis_url.strip())
    if parsed.scheme not in ("redis", "rediss"):
        raise ValueError("Unsupported Redis URL scheme")
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 6379)
    username = unquote(parsed.username) if parsed.username else None
    password = unquote(parsed.password) if parsed.password else None
    db_num = 0
    if parsed.path and parsed.path.strip("/"):
        db_num = int(parsed.path.strip("/").split("/")[0])
    return host, port, username, password, db_num


class _RedisRespPubSubBridge:
    """Minimal zero-dependency Redis 7 RESP2 Pub/Sub bridge for multi-worker SSE."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sub_thread: threading.Thread | None = None
        self._pub_sock: socket.socket | None = None
        self._active_url: str = ""

    def _connect_and_auth(self, redis_url: str, *, timeout: float = 2.0) -> socket.socket:
        host, port, username, password, db_num = _parse_redis_url(redis_url)
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            if urlparse(redis_url.strip()).scheme == "rediss":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            with sock.makefile("rb") as sock_file:
                if password:
                    if username:
                        sock.sendall(_encode_resp_command("AUTH", username, password))
                    else:
                        sock.sendall(_encode_resp_command("AUTH", password))
                    _read_resp_value(sock_file)
                if db_num > 0:
                    sock.sendall(_encode_resp_command("SELECT", str(db_num)))
                    _read_resp_value(sock_file)
        except Exception:
            sock.close()
            raise
        return sock

    def publish(self, payload: dict[str, Any]) -> bool:
        redis_url = (settings.redis_url or "").strip()
        if not redis_url or settings.offline_test_mode:
            return False
        raw_msg = json.dumps(
            {"origin": _INSTANCE_ID, "payload": payload},
            ensure_ascii=False,
        )
        with self._lock:
            try:
                if self._pub_sock is None or self._active_url != redis_url:
                    self._close_pub_sock_locked()
                    self._pub_sock = self._connect_and_auth(redis_url, timeout=1.5)
                    self._active_url = redis_url
                self._pub_sock.sendall(_encode_resp_command("PUBLISH", _REDIS_CHANNEL, raw_msg))
                sf = self._pub_sock.makefile("rb")
                try:
                    _read_resp_value(sf)
                finally:
                    sf.close()
                return True
            except Exception:
                self._close_pub_sock_locked()
                return False

    def _close_pub_sock_locked(self) -> None:
        if self._pub_sock is not None:
            try:
                self._pub_sock.close()
            except Exception:
                pass
            self._pub_sock = None

    def ensure_subscriber_started(self) -> None:
        redis_url = (settings.redis_url or "").strip()
        if not redis_url or settings.offline_test_mode:
            return
        with self._lock:
            if self._sub_thread is not None and self._sub_thread.is_alive():
                return
            self._stop_event.clear()

            def _sub_loop() -> None:
                while not self._stop_event.is_set():
                    cur_url = (settings.redis_url or "").strip()
                    if not cur_url or settings.offline_test_mode:
                        break
                    sock: socket.socket | None = None
                    try:
                        sock = self._connect_and_auth(cur_url, timeout=5.0)
                        sock.settimeout(30.0)
                        sock.sendall(_encode_resp_command("SUBSCRIBE", _REDIS_CHANNEL))
                        sf = sock.makefile("rb")
                        while not self._stop_event.is_set():
                            try:
                                frame = _read_resp_value(sf)
                            except socket.timeout:
                                continue
                            if (
                                isinstance(frame, list)
                                and len(frame) >= 3
                                and frame[0] == "message"
                                and isinstance(frame[2], str)
                            ):
                                try:
                                    envelope = json.loads(frame[2])
                                except Exception:
                                    continue
                                if not isinstance(envelope, dict):
                                    continue
                                if envelope.get("origin") == _INSTANCE_ID:
                                    continue
                                inner = envelope.get("payload")
                                if isinstance(inner, dict):
                                    if inner.get("kind") == "control_wake":
                                        target = str(inner.get("target") or "")
                                        if target == "outbound":
                                            _OUTBOUND_WAKE_EVENT.set()
                                        elif target == "omnichannel":
                                            _WAKE_EVENT.set()
                                    else:
                                        _fanout_local(inner)
                    except Exception:
                        if self._stop_event.wait(2.0):
                            break
                    finally:
                        if sock is not None:
                            try:
                                sock.close()
                            except Exception:
                                pass

            t = threading.Thread(target=_sub_loop, name="citilap-redis-pubsub", daemon=True)
            self._sub_thread = t
            t.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._close_pub_sock_locked()


_redis_bridge = _RedisRespPubSubBridge()


class _Subscriber(queue.Queue[dict[str, Any]]):
    """One async reader, thread-safe writers. Schedule a wakeup only on empty-to-nonempty."""

    def __init__(self, limit: int):
        super().__init__(maxsize=limit)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ready = asyncio.Event()
        self.lock = threading.Lock()

    def notify(self, payload: dict[str, Any]) -> None:
        overflowed = False
        with self.lock:
            loop = self.loop if self.empty() else None
            if self.full():
                while True:
                    try:
                        self.get_nowait()
                    except queue.Empty:
                        break
                payload = {"type": "resync", "seq": payload.get("seq")}
                overflowed = True
            self.put_nowait(payload)
        if overflowed:
            _record_sse_overflow()
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self.ready.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    async def receive(self) -> dict[str, Any]:
        while True:
            with self.lock:
                if not self.empty():
                    return self.get_nowait()
                self.loop = asyncio.get_running_loop()
                self.ready.clear()
            await self.ready.wait()


def _fanout_local(payload: dict[str, Any]) -> None:
    topic = str(payload.get("topic") or "")
    with _BUS_LOCK:
        inbox_queues = list(_SUBSCRIBERS.values()) if topic in ("", "inbox") else []
        rt_queues = list(_REALTIME_SUBSCRIBERS.values())

    for q in inbox_queues + rt_queues:
        q.notify(payload)


def publish_realtime_event(
    *,
    topic: str,
    event_type: str,
    data: dict[str, Any] | None = None,
) -> int:
    """Publish a topic-scoped realtime event to local SSE clients and Redis Pub/Sub (if configured)."""
    global _EVENT_SEQ
    with _BUS_LOCK:
        _EVENT_SEQ += 1
        seq = _EVENT_SEQ
        payload: dict[str, Any] = {
            "topic": str(topic or "system"),
            "type": str(event_type or "update"),
            "seq": seq,
            "data": dict(data or {}),
            "ts": int(time.time() * 1000),
        }

    _fanout_local(payload)
    _redis_bridge.publish(payload)
    return seq


def publish_inbox_event(
    *,
    conv_id: str = "",
    source: str = "",
    event_type: str = "inbox_update",
    imported: int = 1,
    cursor: int | None = None,
    sync_event: dict[str, Any] | None = None,
) -> int:
    """Publish a lightweight inbox change notification to all active SSE subscribers."""
    global _EVENT_SEQ
    with _BUS_LOCK:
        _EVENT_SEQ += 1
        seq = _EVENT_SEQ
        data_dict: dict[str, Any] = {
            "conv_id": str(conv_id or ""),
            "source": str(source or ""),
            "imported": int(imported or 0),
        }
        payload: dict[str, Any] = {
            "topic": "inbox",
            "type": str(event_type or "inbox_update"),
            "seq": seq,
            "conv_id": str(conv_id or ""),
            "source": str(source or ""),
            "imported": int(imported or 0),
            "data": data_dict,
            "ts": int(time.time() * 1000),
        }
        if cursor is not None:
            payload["cursor"] = int(cursor)
            data_dict["cursor"] = int(cursor)
        if sync_event is not None:
            payload["event"] = sync_event

    _fanout_local(payload)
    _redis_bridge.publish(payload)
    return seq


def subscribe_inbox_events() -> tuple[int, _Subscriber]:
    """Register an SSE subscriber queue for `/api/inbox/stream` and return `(sub_id, queue)`."""
    global _NEXT_SUB_ID
    _redis_bridge.ensure_subscriber_started()
    q = _Subscriber(64)
    with _BUS_LOCK:
        sub_id = _NEXT_SUB_ID
        _NEXT_SUB_ID += 1
        _SUBSCRIBERS[sub_id] = q
    return sub_id, q


def unsubscribe_inbox_events(sub_id: int) -> None:
    """Unregister an `/api/inbox/stream` SSE subscriber queue cleanly."""
    with _BUS_LOCK:
        _SUBSCRIBERS.pop(sub_id, None)


def subscribe_realtime_events() -> tuple[int, _Subscriber]:
    """Register a unified SSE subscriber queue for `/api/realtime/stream`."""
    global _NEXT_SUB_ID
    _redis_bridge.ensure_subscriber_started()
    q = _Subscriber(128)
    with _BUS_LOCK:
        sub_id = _NEXT_SUB_ID
        _NEXT_SUB_ID += 1
        _REALTIME_SUBSCRIBERS[sub_id] = q
    return sub_id, q


def unsubscribe_realtime_events(sub_id: int) -> None:
    """Unregister a unified `/api/realtime/stream` SSE subscriber queue cleanly."""
    with _BUS_LOCK:
        _REALTIME_SUBSCRIBERS.pop(sub_id, None)


def stop_realtime_bridge() -> None:
    """Cleanly stop optional Redis Pub/Sub background socket thread."""
    _redis_bridge.stop()


def get_latest_inbox_seq() -> int:
    """Return the latest monotonic event sequence number."""
    with _BUS_LOCK:
        return _EVENT_SEQ


def _record_sse_overflow() -> None:
    global _SSE_OVERFLOW_COUNT
    with _BUS_LOCK:
        _SSE_OVERFLOW_COUNT += 1


def record_sse_reconnect(*, resynced: bool = False) -> None:
    """Record an SSE client reconnect (and optional missed-sequence resync)."""
    global _SSE_RECONNECT_COUNT, _SSE_RESYNC_COUNT
    with _BUS_LOCK:
        _SSE_RECONNECT_COUNT += 1
        if resynced:
            _SSE_RESYNC_COUNT += 1


def record_sse_resync() -> None:
    """Record an explicit SSE resync event sent to a client."""
    global _SSE_RESYNC_COUNT
    with _BUS_LOCK:
        _SSE_RESYNC_COUNT += 1


def get_sse_metrics() -> dict[str, int]:
    """Return read-only in-memory SSE subscriber and reconnect counters."""
    with _BUS_LOCK:
        return {
            "active_subscribers": len(_SUBSCRIBERS),
            "active_realtime_subscribers": len(_REALTIME_SUBSCRIBERS),
            "reconnect_count": _SSE_RECONNECT_COUNT,
            "resync_count": _SSE_RESYNC_COUNT,
            "overflow_count": _SSE_OVERFLOW_COUNT,
            "latest_seq": _EVENT_SEQ,
        }


def reset_sse_metrics() -> None:
    """Reset SSE reconnect/resync/overflow counters (offline tests)."""
    global _SSE_RECONNECT_COUNT, _SSE_RESYNC_COUNT, _SSE_OVERFLOW_COUNT
    with _BUS_LOCK:
        _SSE_RECONNECT_COUNT = 0
        _SSE_RESYNC_COUNT = 0
        _SSE_OVERFLOW_COUNT = 0


def reset_in_memory_bus_for_test() -> None:
    """Reset in-memory sequence, subscribers, and SSE metrics to simulate a Bridge restart in offline tests."""
    global _EVENT_SEQ, _SSE_RECONNECT_COUNT, _SSE_RESYNC_COUNT, _SSE_OVERFLOW_COUNT
    with _BUS_LOCK:
        _EVENT_SEQ = 0
        _SSE_RECONNECT_COUNT = 0
        _SSE_RESYNC_COUNT = 0
        _SSE_OVERFLOW_COUNT = 0
        _SUBSCRIBERS.clear()
        _REALTIME_SUBSCRIBERS.clear()


def publish_control_wake(target: str) -> bool:
    """Publish a cross-process wake envelope (`outbound` | `omnichannel`) over Redis Pub/Sub."""
    if target not in ("outbound", "omnichannel"):
        return False
    return _redis_bridge.publish({"kind": "control_wake", "target": target})


def handle_redis_envelope_for_test(envelope: dict[str, Any]) -> bool:
    """Apply an incoming Redis pub/sub envelope deterministically in offline tests."""
    if not isinstance(envelope, dict):
        return False
    if envelope.get("origin") == _INSTANCE_ID:
        return False
    inner = envelope.get("payload")
    if not isinstance(inner, dict):
        return False
    if inner.get("kind") == "control_wake":
        target = str(inner.get("target") or "")
        if target == "outbound":
            _OUTBOUND_WAKE_EVENT.set()
            return True
        if target == "omnichannel":
            _WAKE_EVENT.set()
            return True
        return False
    _fanout_local(inner)
    return True


def wake_omnichannel_sync() -> None:
    """Wake the background omnichannel sync loop immediately."""
    _WAKE_EVENT.set()
    publish_control_wake("omnichannel")


def wait_omnichannel_sync(timeout_seconds: float) -> bool:
    """Wait up to `timeout_seconds` for a wake signal, then clear it."""
    triggered = _WAKE_EVENT.wait(timeout=max(0.1, float(timeout_seconds)))
    if triggered:
        _WAKE_EVENT.clear()
    return triggered


def wake_connector_outbound() -> None:
    """Wake the dedicated outbound connector dispatch loop immediately (<50ms)."""
    _OUTBOUND_WAKE_EVENT.set()
    publish_control_wake("outbound")


def wait_connector_outbound(timeout_seconds: float) -> bool:
    """Wait up to `timeout_seconds` for a queued outbound task signal, then clear it."""
    triggered = _OUTBOUND_WAKE_EVENT.wait(timeout=max(0.05, float(timeout_seconds)))
    if triggered:
        _OUTBOUND_WAKE_EVENT.clear()
    return triggered


def set_conversation_ai_activity(
    conv_id: str,
    *,
    phase: str,
    label: str,
    detail: str = "",
    level: str = "working",
    emit_event: bool = True,
) -> dict[str, Any]:
    """Record live AI activity status (queued/thinking/drafting/sending/blocked) for a conversation."""
    clean_cid = (conv_id or "").strip()
    if not clean_cid:
        return {}
    clean_level = "error" if str(level or "").strip().lower() == "error" else "working"
    entry: dict[str, Any] = {
        "phase": (phase or "thinking").strip()[:40],
        "level": clean_level,
        "label": (label or "").strip()[:240],
        "detail": (detail or "").strip()[:240],
        "_mono": time.monotonic(),
        "updated_at_ms": int(time.time() * 1000),
    }
    with _AI_ACTIVITY_LOCK:
        _AI_ACTIVITY_BY_CONV[clean_cid] = entry
    out = {k: v for k, v in entry.items() if k != "_mono"}
    if emit_event:
        publish_inbox_event(conv_id=clean_cid, source=f"ai_activity:{entry['phase']}", imported=0)
    return out


def clear_conversation_ai_activity(conv_id: str, *, emit_event: bool = False) -> None:
    """Remove any cached live AI activity status for a conversation."""
    clean_cid = (conv_id or "").strip()
    if not clean_cid:
        return
    with _AI_ACTIVITY_LOCK:
        existed = _AI_ACTIVITY_BY_CONV.pop(clean_cid, None) is not None
    if emit_event and existed:
        publish_inbox_event(conv_id=clean_cid, source="ai_activity:done", imported=0)


def get_conversation_ai_activity(
    conv_id: str,
    *,
    working_ttl_seconds: float = 90.0,
    error_ttl_seconds: float = 300.0,
) -> dict[str, Any] | None:
    """Return non-expired live AI activity for `conv_id`, or `None` if idle/expired."""
    clean_cid = (conv_id or "").strip()
    if not clean_cid:
        return None
    now_mono = time.monotonic()
    with _AI_ACTIVITY_LOCK:
        entry = _AI_ACTIVITY_BY_CONV.get(clean_cid)
        if not entry:
            return None
        ttl = error_ttl_seconds if entry.get("level") == "error" else working_ttl_seconds
        age = now_mono - float(entry.get("_mono") or 0.0)
        if age > max(1.0, float(ttl)):
            _AI_ACTIVITY_BY_CONV.pop(clean_cid, None)
            return None
        return {k: v for k, v in entry.items() if k != "_mono"}

