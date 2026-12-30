"""Single-host process ownership and bounded, process-local Host ACK measurements."""
import logging
import os
import shutil
import stat
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import MediaAsset, utcnow


@contextmanager
def worker_owner() -> Iterator[None]:
    """All local launchers sharing a profile root must acquire the same OS lock."""
    from app.connectors.ctdozlite_supervisor import _acquire_launch_file_lock, _release_launch_file_lock

    home = Path(settings.profiles_base_dir) / "citilap_worker"
    handle = _acquire_launch_file_lock(home)
    if handle is None:
        raise RuntimeError("WORKER_OWNERSHIP_UNAVAILABLE")
    try:
        yield
    finally:
        _release_launch_file_lock(handle)


def maintenance_tick(factory: Callable[[], Session], job: str) -> dict[str, Any]:
    from app.core.desk_collab import escalate_overdue_waiting_conversations
    from app.core.desk_media import mirror_inbound_cdn_images

    if settings.bridge_process_role == "api_only":
        return {}
    try:
        with factory() as db:
            if job == "sla":
                return {"sla_rotated": len(escalate_overdue_waiting_conversations(db))}
            if job == "media":
                return {"media_mirrored": mirror_inbound_cdn_images(db, limit=15)["mirrored"]}
            raise ValueError("unknown maintenance job")
    except Exception as exc:
        logging.getLogger(__name__).warning("Maintenance %s failed (%s)", job, type(exc).__name__)
        return {"aux_error": type(exc).__name__}


@contextmanager
def periodic_maintenance(factory: Callable[[], Session], *, interval: float = 15) -> Iterator[None]:
    """Only the combined API owner schedules these jobs. Slow media must not delay SLA."""
    if settings.bridge_process_role != "all" or settings.offline_test_mode:
        yield
        return
    stop = Event()
    threads: list[Thread] = []

    def loop(job: str) -> None:
        while not stop.wait(interval):
            maintenance_tick(factory, job)

    try:
        for job in ("sla", "media"):
            thread = Thread(target=loop, args=(job,), name=f"citilap-{job}", daemon=True)
            thread.start()
            threads.append(thread)
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join()


_lock = Lock()
_push: OrderedDict[str, dict[str, Any]] = OrderedDict()


def record_push(connection_id: str, received: datetime, timing: dict[str, Any], acked: bool) -> None:
    """Keep only timestamps and numeric stages, never payloads or identifiers of messages."""
    stages = {k: timing.get(k) for k in ("lock_wait_ms", "tx_hold_ms", "commit_ms", "total_ms")}
    received_iso = received.isoformat()
    ack_iso = utcnow().isoformat() if acked else None
    with _lock:
        previous = _push.pop(connection_id, {})
        acked_samples = list(previous.get("acked_samples") or ())
        pending_samples = list(previous.get("pending_samples") or ())
        if acked:
            acked_samples.append({
                "received_at": received_iso,
                "ack_ready_at": ack_iso,
                "stages": dict(stages),
            })
            if len(acked_samples) > 16:
                acked_samples = acked_samples[-16:]
        else:
            pending_samples.append({"received_at": received_iso})
            if len(pending_samples) > 16:
                pending_samples = pending_samples[-16:]
        _push[connection_id] = {
            "received_at": max(received_iso, previous.get("received_at", "")),
            "ack_ready_at": ack_iso if acked else previous.get("ack_ready_at"),
            "stages": stages,
            "acked_samples": acked_samples,
            "pending_samples": pending_samples,
        }
        if len(_push) > 256:
            _push.popitem(last=False)


def get_host_push_snapshot() -> dict[str, dict[str, Any]]:
    """Return a thread-safe shallow copy of bounded in-memory Desk host push samples."""
    with _lock:
        return {
            cid: {
                "received_at": entry.get("received_at"),
                "ack_ready_at": entry.get("ack_ready_at"),
                "stages": dict(entry.get("stages") or {}),
                "acked_samples": [
                    {
                        "received_at": s.get("received_at"),
                        "ack_ready_at": s.get("ack_ready_at"),
                        "stages": dict(s.get("stages") or {}),
                    }
                    for s in (entry.get("acked_samples") or ())
                    if isinstance(s, dict)
                ],
                "pending_samples": [
                    {"received_at": s.get("received_at")}
                    for s in (entry.get("pending_samples") or ())
                    if isinstance(s, dict)
                ],
            }
            for cid, entry in _push.items()
        }


_scan_lock = Lock()
_last_scan: tuple[Path, float, int | None] | None = None


def _folder_bytes(root: Path) -> int | None:
    """Count regular files including unindexed media, without following links or junctions."""
    global _last_scan
    with _scan_lock:
        now = monotonic()
        if _last_scan and root == _last_scan[0] and now - _last_scan[1] < 60:
            return _last_scan[2]
        pending = [root]
        total = 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if monotonic() - now > 0.25:
                        _last_scan = (root, now, None)
                        return None
                    info = entry.stat(follow_symlinks=False)
                    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        total += info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
        _last_scan = (root, now, total)
        return total


def _media_storage() -> dict[str, int | None]:
    from app.autosale.inbox_pro import get_media_library_dir

    result: dict[str, int | None] = dict(media_folder_bytes=None, volume_total_bytes=None,
                                         volume_used_bytes=None, volume_free_bytes=None)
    try:
        root = get_media_library_dir()
        volume = shutil.disk_usage(root)
        result.update(volume_total_bytes=volume.total, volume_used_bytes=volume.used, volume_free_bytes=volume.free)
        result["media_folder_bytes"] = _folder_bytes(root)
    except (OSError, RuntimeError, ValueError):
        pass  # Missing/unreadable vault: never report zero or expose the path.
    return result


def enrich_admin_snapshot(db: Session, snapshot: dict[str, Any]) -> None:
    dialect = db.get_bind().dialect.name
    size = None
    if dialect == "sqlite":
        size = int(db.scalar(text("PRAGMA page_count")) or 0) * int(db.scalar(text("PRAGMA page_size")) or 0)
    elif dialect == "postgresql":
        size = db.scalar(text("SELECT pg_database_size(current_database())"))
    snapshot["storage"] = {
        **_media_storage(),
        "media_min_free_bytes": settings.media_min_free_bytes,
        "media_thumb_budget_bytes": settings.media_thumb_budget_bytes,
        "database_bytes": size,
        "media_asset_bytes": db.scalar(select(func.sum(MediaAsset.size_bytes))) or 0,
    }
    snapshot["process_role"] = settings.bridge_process_role
    with _lock:
        for conn in snapshot["connections"]:
            raw_push = _push.get(conn["id"])
            conn["host_push"] = (
                {
                    "received_at": raw_push.get("received_at"),
                    "ack_ready_at": raw_push.get("ack_ready_at"),
                    "stages": dict(raw_push.get("stages") or {}),
                }
                if isinstance(raw_push, dict)
                else None
            )
            conn["queue_alert"] = (conn["oldest_queue_age_seconds"] or 0) >= settings.sale_handoff_sla_seconds
    snapshot["queue"]["age_alert"] = (
        snapshot["queue"]["oldest_queue_age_seconds"] or 0
    ) >= settings.sale_handoff_sla_seconds
