"""Phase 9.2b per-nick process supervisor for explicitly enrolled local ctdozlite instances.

Hard invariants:
- Manages ONLY explicitly enrolled local shop connections with exact
  (connection_id, account_id, uin, port) binding and a locally built Desk fork binary.
- Never auto-enrolls from auto-bind, port metadata, enabled flag, health errors, or sockets.
- Never downloads binaries, never passes Bridge admin/DB secrets to child env, and never
  places credentials or customer data in argv, health_json, or logs.
- Never infers process exit from HTTP errors, PID/port observation, stale samples, or
  expired login; ownership is tracked via actual child handles.
- Never kills a foreign process; fails closed on unknown ownership, lock contention, or
  port/home conflict.
- Bounds restarts to at most 3 attempts in 5 minutes (including failed launches) with
  backoff, never auto-recovers WRONG_UIN or NEEDS_QR, and emits warning-only for HUNG.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import math
import os
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors import ctdozlite
from app.connectors.secrets_store import decrypt_secret, encrypt_secret
from app.connectors.zalo_ownership import (
    ZaloSessionOwnerKind,
    classify_all_enabled_zalo_sessions,
    classify_zalo_session_owner,
    extract_strict_managed_binding,
)
from app.core.engine import is_stop_all_enabled
from app.core.models import Account, AuditLog, ExternalConnection, SystemFlag, utcnow

MANAGED_META_KEY = "managed_supervisor"
REBOOT_META_KEY = "reboot_recovery"
HEALTH_SUPERVISOR_KEY = "supervisor"
POST_RESTORE_QUARANTINE_FLAG = "POST_RESTORE_QUARANTINE_AT"
MAX_ATTEMPTS_PER_WINDOW = 3
ATTEMPT_WINDOW_SECONDS = 300.0
BACKOFF_SCHEDULE_SECONDS: tuple[float, ...] = (0.0, 10.0, 30.0)
STARTUP_GRACE_SECONDS = 15.0
HEARTBEAT_PERSIST_SECONDS = 10.0
REBOOT_VALIDATION_MAX_AGE_SECONDS = 86400
BOOT_LAUNCH_STAGGER_SECONDS = 5.0
VALID_MANAGED_STATES = frozenset({"STARTING", "CONNECTED", "NEEDS_QR", "WRONG_UIN", "ERROR"})
_CLEAR_REBOOT_PRIOR_STATES = frozenset({"CONNECTED"})
_UNKNOWN_SAME_BOOT_STATES = frozenset({"HUNG"})
_UNKNOWN_SAME_BOOT_REASONS = frozenset({"OWNERSHIP_CHECK_FAILED", "PROCESS_UNRESPONSIVE"})
_SAFE_CHILD_ENV_KEYS = frozenset({
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "PATH",
    "USERPROFILE",
    "USERNAME",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "COMSPEC",
    "HOMEDRIVE",
    "HOMEPATH",
})

logger = logging.getLogger(__name__)


class PortProbeError(ctdozlite.NativeError):
    """Raised when loopback port availability cannot be proven free."""


def _canonical_home_str(home: Path) -> str:
    return os.path.normcase(str(home.resolve(strict=False)))


def get_host_identity() -> str | None:
    """Return a stable, opaque host fingerprint (no raw MachineGuid or personal secrets)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
            ) as key:
                raw_guid, _ = winreg.QueryValueEx(key, "MachineGuid")
            guid = str(raw_guid or "").strip()
            if not guid:
                return None
            return "winhost:" + hashlib.sha256(f"citilap-host:{guid}".encode("utf-8")).hexdigest()[:24]
        except OSError:
            return None
    for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            if candidate.is_file():
                raw = candidate.read_text("utf-8").strip()
                if raw:
                    return "host:" + hashlib.sha256(f"citilap-host:{raw}".encode("utf-8")).hexdigest()[:24]
        except OSError:
            continue
    return None


def get_windows_boot_marker() -> str | None:
    """Return a trusted OS boot marker that stays constant across worker restarts and changes on reboot."""
    if sys.platform == "win32":
        try:
            ntdll = getattr(ctypes, "windll", None)
            if ntdll is None:
                return None
            buf = ctypes.create_string_buffer(48)
            rc = ntdll.ntdll.NtQuerySystemInformation(3, buf, 48, None)
            if rc != 0:
                return None
            boot_time, _cur, _bias, _tzid, _res, boot_time_bias, _sleep_bias = struct.unpack_from(
                "<qqqIIQQ", buf.raw, 0
            )
            if boot_time <= 0:
                return None
            canonical_boot = int(boot_time) - int(boot_time_bias)
            digest = hashlib.sha256(f"citilap-winboot:{canonical_boot}".encode("utf-8")).hexdigest()[:24]
            return f"winboot:{digest}"
        except Exception:
            return None
    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    try:
        if boot_id_path.is_file():
            raw = boot_id_path.read_text("utf-8").strip()
            if raw:
                return "boot:" + hashlib.sha256(f"citilap-boot:{raw}".encode("utf-8")).hexdigest()[:24]
    except OSError:
        pass
    return None


def validate_existing_managed_api_token(home: Path) -> str:
    """Require an existing, regular, non-symlink api.key that decrypts to a non-empty token."""
    if home.exists() and _is_link_or_junction(home):
        raise ctdozlite.NativeError("Thư mục dữ liệu cục bộ không an toàn.")
    key_path = home / "api.key"
    if not key_path.exists() or _is_link_or_junction(key_path):
        raise ctdozlite.NativeError("Thiếu tệp khóa API cục bộ (api.key).")
    try:
        st = key_path.lstat()
    except OSError as exc:
        raise ctdozlite.NativeError("Không đọc được tệp khóa API cục bộ.") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ctdozlite.NativeError("Tệp khóa API cục bộ không hợp lệ.")
    try:
        token = decrypt_secret(key_path.read_text("ascii"))
    except (OSError, ValueError) as exc:
        raise ctdozlite.NativeError("Không giải mã được khóa API cục bộ.") from exc
    if not token:
        raise ctdozlite.NativeError("Khóa API cục bộ rỗng hoặc không hợp lệ.")
    return token


def _parse_attempt_epochs(raw: Any, now_wall: int) -> list[int]:
    if not isinstance(raw, list):
        return []
    cutoff = now_wall - int(ATTEMPT_WINDOW_SECONDS)
    out: list[int] = []
    for item in raw:
        if type(item) is int and cutoff < item <= now_wall + 5:
            out.append(item)
    out.sort()
    return out[-MAX_ATTEMPTS_PER_WINDOW:]


def get_restore_quarantine_epoch(db: Session) -> int | None:
    """Return latest restore quarantine timestamp (even when zero tasks were quarantined)."""
    latest: int | None = None
    flag = db.get(SystemFlag, POST_RESTORE_QUARANTINE_FLAG)
    if flag is not None and flag.value:
        try:
            latest = int(str(flag.value).strip())
        except (TypeError, ValueError):
            if flag.updated_at is not None:
                latest = int(flag.updated_at.timestamp())
    audit = (
        db.query(AuditLog.created_at)
        .filter(AuditLog.action == "POST_RESTORE_QUARANTINE")
        .order_by(AuditLog.created_at.desc())
        .first()
    )
    if audit is not None and audit[0] is not None:
        audit_ts = int(audit[0].timestamp())
        if latest is None or audit_ts > latest:
            latest = audit_ts
    return latest


def is_restore_quarantine_blocking(db: Session, *, authorized_at: int | None) -> bool:
    """Return True when restore quarantine occurred at or after `authorized_at` (or timestamp is unknown)."""
    q_ts = get_restore_quarantine_epoch(db)
    if q_ts is None:
        return False
    if type(authorized_at) is not int or authorized_at <= 0:
        return True
    return q_ts >= authorized_at


def invalidate_zalo_recovery_on_restore(
    db: Session,
    *,
    now_epoch: int | None = None,
) -> int:
    """Invalidate managed/reboot-recovery opt-in on all Zalo ctdozlite bindings after DB restore.

    Does NOT re-enable disabled connections, release AccountLocks, generate QR, or touch tasks.
    """
    ts = int(time.time()) if now_epoch is None else int(now_epoch)
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "zalo_ctdozlite")
        .all()
    )
    invalidated = 0
    for conn in rows:
        meta = ctdozlite._safe_meta_dict(conn.meta_json)
        had_managed = isinstance(meta.get(MANAGED_META_KEY), dict)
        had_reboot = isinstance(meta.get(REBOOT_META_KEY), dict)
        if not had_managed and not had_reboot:
            continue
        meta.pop(MANAGED_META_KEY, None)
        meta.pop(REBOOT_META_KEY, None)
        conn.meta_json = json.dumps(meta)
        port_val = meta.get("api_port")
        health = ctdozlite._safe_meta_dict(conn.health_json)
        health[HEALTH_SUPERVISOR_KEY] = {
            "managed": False,
            "state": "STOPPED",
            "reason": "RESTORE_QUARANTINE_INVALIDATED",
            "port": port_val if isinstance(port_val, int) and not isinstance(port_val, bool) else None,
            "attempts_5m": 0,
            "max_attempts_5m": MAX_ATTEMPTS_PER_WINDOW,
            "attempt_epochs": [],
            "next_launch_epoch": 0,
            "cooldown_seconds": 0,
            "checked_at": ts,
        }
        conn.health_json = json.dumps(health)
        conn.updated_at = utcnow()
        invalidated += 1
    return invalidated


_SHARED_LAUNCH_MUTEX_GUARD = threading.Lock()
_SHARED_LAUNCH_MUTEXES: dict[str, threading.Lock] = {}


def get_shared_launch_mutex(home: Path, port: int) -> threading.Lock:
    """Return process-wide mutex shared by managed workers and GUI `ctdozlite.start()`."""
    key = f"{os.path.normcase(str(home.resolve(strict=False)))}:{port}"
    with _SHARED_LAUNCH_MUTEX_GUARD:
        mtx = _SHARED_LAUNCH_MUTEXES.get(key)
        if mtx is None:
            mtx = threading.Lock()
            _SHARED_LAUNCH_MUTEXES[key] = mtx
        return mtx


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return True
    return False


def validate_safe_home(port: int) -> Path:
    """Validate isolated per-port home directory and reject symlink/junction traversal."""
    home = ctdozlite._home(port)
    root = home.parent
    base = root.parent
    for cand in (base, root, home):
        if cand.exists() and _is_link_or_junction(cand):
            raise ctdozlite.NativeError("Thư mục dữ liệu cục bộ không an toàn.")
    key_path = home / "api.key"
    if key_path.exists():
        if _is_link_or_junction(key_path):
            raise ctdozlite.NativeError("Tệp khóa API cục bộ không hợp lệ.")
        try:
            st = key_path.lstat()
        except OSError as exc:
            raise ctdozlite.NativeError("Không đọc được tệp khóa API cục bộ.") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ctdozlite.NativeError("Tệp khóa API cục bộ không hợp lệ.")
    return home


def validate_managed_binary(home: Path) -> Path:
    """Require locally built CitiLap Desk fork binary; never download upstream releases."""
    binary, is_local_desk_fork = ctdozlite.resolve_desk_binary(home)
    if not is_local_desk_fork or not binary.is_file() or _is_link_or_junction(binary):
        raise ctdozlite.NativeError(
            "Cần bản dựng CitiLap Desk cục bộ hỗ trợ chế độ nền quản lý (không tự tải về)."
        )
    return binary


def ensure_managed_api_token(home: Path) -> str:
    """Read or atomically create per-port api.key without following symlinks."""
    if home.exists() and _is_link_or_junction(home):
        raise ctdozlite.NativeError("Thư mục dữ liệu cục bộ không an toàn.")
    home.mkdir(parents=True, exist_ok=True)
    key_path = home / "api.key"
    if _is_link_or_junction(key_path):
        raise ctdozlite.NativeError("Tệp khóa API cục bộ không hợp lệ.")
    if not key_path.exists():
        raw_token = secrets.token_urlsafe(32)
        encrypted = encrypt_secret(raw_token)
        try:
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(encrypted)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ctdozlite.NativeError("Không tạo được khóa API cục bộ.") from exc
    if _is_link_or_junction(key_path) or not key_path.is_file():
        raise ctdozlite.NativeError("Tệp khóa API cục bộ không hợp lệ.")
    try:
        token = decrypt_secret(key_path.read_text("ascii"))
    except (OSError, ValueError) as exc:
        raise ctdozlite.NativeError("Không giải mã được khóa API cục bộ.") from exc
    if not token:
        raise ctdozlite.NativeError("Khóa API cục bộ rỗng hoặc không hợp lệ.")
    return token


def build_managed_child_env(
    home: Path,
    *,
    token: str,
    uin: str,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct minimal child environment with no Bridge admin or database secrets."""
    source = os.environ if base_env is None else base_env
    child_env = {k: v for k, v in source.items() if k.upper() in _SAFE_CHILD_ENV_KEYS}
    child_env["CTDOZLITE_API_TOKEN"] = token
    child_env["CTDOZLITE_MANAGED_UIN"] = uin
    home_resolved = home.resolve(strict=False)
    roots = [
        p
        for p in ctdozlite.allowed_file_roots()
        if not home_resolved.is_relative_to(p) and not p.is_relative_to(home_resolved)
    ]
    if roots:
        child_env["CTDOZLITE_MCP_FILE_ROOTS"] = os.pathsep.join(str(p) for p in roots)
    return child_env


def extract_valid_enrollment(conn: ExternalConnection | None) -> tuple[str, str, str, int, str] | None:
    """Return exact (conn_id, account_id, uin, port, generation) only when explicitly enrolled and intact."""
    return extract_strict_managed_binding(conn)


def extract_valid_reboot_recovery(
    conn: ExternalConnection | None,
    *,
    current_host_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (reboot_recovery_dict, None) when explicitly opted in and exact binding+host match.

    Otherwise returns (None, reason_code) where reason_code is None if simply not opted in.
    """
    base = extract_valid_enrollment(conn)
    if base is None or conn is None:
        return None, None
    conn_id, account_id, uin, port, _gen = base
    meta = ctdozlite._safe_meta_dict(conn.meta_json)
    enrolled = meta.get(MANAGED_META_KEY)
    if not isinstance(enrolled, dict):
        return None, None
    rr = enrolled.get(REBOOT_META_KEY)
    if not isinstance(rr, dict) or rr.get("enabled") is not True:
        return None, None
    try:
        expected_home = _canonical_home_str(validate_safe_home(port))
    except ctdozlite.NativeError:
        return None, "BINDING_INVALID"
    if (
        rr.get("connection_id") != conn_id
        or rr.get("account_id") != account_id
        or rr.get("uin") != uin
        or isinstance(rr.get("port"), bool)
        or rr.get("port") != port
        or rr.get("home_dir") != expected_home
    ):
        return None, "REBOOT_BINDING_MISMATCH"
    rr_host = str(rr.get("host_id") or "").strip()
    if not rr_host:
        return None, "MISSING_RECOVERY_EVIDENCE"
    if current_host_id is not None:
        if not current_host_id or rr_host != current_host_id:
            return None, "HOST_MISMATCH"
    if type(rr.get("authorized_at")) is not int or rr["authorized_at"] <= 0:
        return None, "MISSING_RECOVERY_EVIDENCE"
    return rr, None


def enroll_managed_connection(
    db: Session,
    conn_id: str,
    *,
    now_epoch: int | None = None,
    host_id_fn: Callable[[], str | None] | None = None,
    boot_marker_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Explicit admin opt-in for per-nick managed process supervision on one local shop connection."""
    ctdozlite.lock_zalo_registry(db)
    conn = db.get(ExternalConnection, conn_id, with_for_update=True)
    if conn is None or conn.connector_type != "zalo_ctdozlite":
        raise ctdozlite.NativeError("Không tìm thấy kết nối Zalo ctdozlite.")
    if not conn.enabled:
        raise ctdozlite.NativeError("Cần bật kết nối Zalo trước khi kích hoạt giám sát nền.")
    meta = ctdozlite._safe_meta_dict(conn.meta_json)
    if meta.get("relay_mode") is True:
        raise ctdozlite.NativeError("Kết nối Relay máy Sale không hỗ trợ giám sát tiến trình trên Mini PC.")
    uin = str(conn.external_id or "")
    if not ctdozlite._is_valid_uin(uin) or conn.account_id != f"acc_zalo_{uin}":
        raise ctdozlite.NativeError("Liên kết tài khoản/UIN không hợp lệ.")
    if db.get(Account, conn.account_id) is None:
        raise ctdozlite.NativeError("Không tìm thấy tài khoản Sale gắn với kết nối Zalo.")
    port = meta.get("api_port")
    if isinstance(port, bool) or not isinstance(port, int) or not (17890 <= port <= 17909):
        raise ctdozlite.NativeError("Cổng ctdozlite không hợp lệ.")
    ctdozlite.ensure_local_port_available(db, port, conn)
    ownership = classify_zalo_session_owner(db, conn)
    if ownership.owner_kind == ZaloSessionOwnerKind.BLOCKED:
        raise ctdozlite.NativeError("Xung đột chủ phiên hoặc cấu hình kết nối Zalo không hợp lệ.")

    home = validate_safe_home(port)
    validate_managed_binary(home)

    ts = int(time.time()) if now_epoch is None else int(now_epoch)
    host_id = (host_id_fn or get_host_identity)()
    boot_id = (boot_marker_fn or get_windows_boot_marker)()
    gen = uuid.uuid4().hex[:12]
    enrollment: dict[str, Any] = {
        "enrolled": True,
        "generation": gen,
        "connection_id": conn.id,
        "account_id": conn.account_id,
        "uin": uin,
        "port": port,
        "home_dir": _canonical_home_str(home),
        "host_id": host_id or "",
        "enrolled_boot_id": boot_id or "",
        "enrolled_at": ts,
    }
    meta[MANAGED_META_KEY] = enrollment
    conn.meta_json = json.dumps(meta)
    health = ctdozlite._safe_meta_dict(conn.health_json)
    prev_sup = health.get(HEALTH_SUPERVISOR_KEY)
    prev_attempts = _parse_attempt_epochs(
        prev_sup.get("attempt_epochs") if isinstance(prev_sup, dict) else None,
        ts,
    )
    prev_next_launch = (
        int(prev_sup["next_launch_epoch"])
        if isinstance(prev_sup, dict)
        and type(prev_sup.get("next_launch_epoch")) is int
        and prev_sup["next_launch_epoch"] > ts
        else 0
    )
    prev_validated = (
        int(prev_sup["last_validated_at"])
        if isinstance(prev_sup, dict)
        and prev_sup.get("port") == port
        and type(prev_sup.get("last_validated_at")) is int
        and prev_sup["last_validated_at"] > 0
        else None
    )
    cooldown = max(0, prev_next_launch - ts) if prev_next_launch > ts else 0
    health[HEALTH_SUPERVISOR_KEY] = {
        "managed": True,
        "state": "STARTING",
        "reason": "ENROLLED_PENDING_WORKER",
        "port": port,
        "binding_generation": gen,
        "host_id": host_id or "",
        "boot_id": boot_id or "",
        "attempts_5m": len(prev_attempts),
        "max_attempts_5m": MAX_ATTEMPTS_PER_WINDOW,
        "attempt_epochs": prev_attempts,
        "next_launch_epoch": prev_next_launch,
        "cooldown_seconds": cooldown,
        "last_validated_at": prev_validated,
        "checked_at": ts,
    }
    conn.health_json = json.dumps(health)
    conn.updated_at = utcnow()
    db.commit()
    return enrollment


def set_reboot_recovery_opt_in(
    db: Session,
    conn_id: str,
    *,
    enabled: bool,
    now_epoch: int | None = None,
    host_id_fn: Callable[[], str | None] | None = None,
    boot_marker_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Explicitly enable or disable safe automatic reboot recovery for an enrolled managed local binding."""
    ctdozlite.lock_zalo_registry(db)
    conn = db.get(ExternalConnection, conn_id, with_for_update=True)
    if conn is None or conn.connector_type != "zalo_ctdozlite":
        raise ctdozlite.NativeError("Không tìm thấy kết nối Zalo ctdozlite.")
    meta = ctdozlite._safe_meta_dict(conn.meta_json)
    enrolled = meta.get(MANAGED_META_KEY)
    if not enabled:
        if isinstance(enrolled, dict):
            enrolled.pop(REBOOT_META_KEY, None)
            meta[MANAGED_META_KEY] = enrolled
        meta.pop(REBOOT_META_KEY, None)
        conn.meta_json = json.dumps(meta)
        conn.updated_at = utcnow()
        db.commit()
        return {"enabled": False, "connection_id": conn.id}

    base = extract_valid_enrollment(conn)
    if base is None or not isinstance(enrolled, dict):
        raise ctdozlite.NativeError(
            "Cần bật Giám sát nền cho kết nối cục bộ hợp lệ trước khi bật Tự phục hồi sau khởi động lại."
        )
    _cid, account_id, uin, port, _gen = base
    if db.get(Account, account_id) is None:
        raise ctdozlite.NativeError("Không tìm thấy tài khoản Sale gắn với kết nối Zalo.")
    ctdozlite.ensure_local_port_available(db, port, conn)
    home = validate_safe_home(port)
    validate_managed_binary(home)
    validate_existing_managed_api_token(home)

    host_id = (host_id_fn or get_host_identity)()
    if not host_id:
        raise ctdozlite.NativeError("Không xác định được danh tính máy chủ cục bộ để gắn quyền tự phục hồi.")
    boot_id = (boot_marker_fn or get_windows_boot_marker)()
    if not boot_id:
        raise ctdozlite.NativeError("Không đọc được dấu mốc khởi động Windows đáng tin cậy.")

    ts = int(time.time()) if now_epoch is None else int(now_epoch)
    enrolled_at = enrolled.get("enrolled_at")
    if is_restore_quarantine_blocking(db, authorized_at=enrolled_at if type(enrolled_at) is int else None):
        raise ctdozlite.NativeError(
            "Hệ thống vừa phục hồi từ bản sao lưu (Restore Quarantine). Hãy tắt/bật lại giám sát nền sau khi xác minh UIN."
        )

    rr_cfg = {
        "enabled": True,
        "generation": uuid.uuid4().hex[:12],
        "connection_id": conn.id,
        "account_id": account_id,
        "uin": uin,
        "port": port,
        "home_dir": _canonical_home_str(home),
        "host_id": host_id,
        "authorized_at": ts,
        "authorized_boot_id": boot_id,
    }
    enrolled["home_dir"] = _canonical_home_str(home)
    enrolled["host_id"] = host_id
    if not enrolled.get("enrolled_boot_id"):
        enrolled["enrolled_boot_id"] = boot_id
    enrolled[REBOOT_META_KEY] = rr_cfg
    meta[MANAGED_META_KEY] = enrolled
    conn.meta_json = json.dumps(meta)
    conn.updated_at = utcnow()
    db.commit()
    return rr_cfg


def clear_managed_enrollment_in_row(
    conn: ExternalConnection,
    *,
    reason: str,
    now_epoch: int | None = None,
) -> bool:
    """Clear managed/reboot opt-in on one ExternalConnection row while preserving 5m cooldown/budget."""
    meta = ctdozlite._safe_meta_dict(conn.meta_json)
    was_enrolled = isinstance(meta.get(MANAGED_META_KEY), dict) or isinstance(meta.get(REBOOT_META_KEY), dict)
    meta.pop(MANAGED_META_KEY, None)
    meta.pop(REBOOT_META_KEY, None)
    conn.meta_json = json.dumps(meta)
    port = meta.get("api_port")
    ts = int(time.time()) if now_epoch is None else int(now_epoch)
    health = ctdozlite._safe_meta_dict(conn.health_json)
    prev_sup = health.get(HEALTH_SUPERVISOR_KEY)
    prev_attempts = _parse_attempt_epochs(
        prev_sup.get("attempt_epochs") if isinstance(prev_sup, dict) else None,
        ts,
    )
    prev_next_launch = (
        int(prev_sup["next_launch_epoch"])
        if isinstance(prev_sup, dict)
        and type(prev_sup.get("next_launch_epoch")) is int
        and prev_sup["next_launch_epoch"] > ts
        else 0
    )
    health[HEALTH_SUPERVISOR_KEY] = {
        "managed": False,
        "state": "STOPPED",
        "reason": reason,
        "port": port if isinstance(port, int) and not isinstance(port, bool) else None,
        "attempts_5m": len(prev_attempts),
        "max_attempts_5m": MAX_ATTEMPTS_PER_WINDOW,
        "attempt_epochs": prev_attempts,
        "next_launch_epoch": prev_next_launch,
        "cooldown_seconds": max(0, prev_next_launch - ts) if prev_next_launch > ts else 0,
        "checked_at": ts,
    }
    conn.health_json = json.dumps(health)
    return was_enrolled


def unenroll_managed_connection(
    db: Session,
    conn_id: str,
    *,
    reason: str = "OWNER_DISABLED",
    now_epoch: int | None = None,
) -> bool:
    """Explicitly revoke managed supervision enrollment (and any reboot-recovery opt-in) for one connection."""
    ctdozlite.lock_zalo_registry(db)
    conn = db.get(ExternalConnection, conn_id, with_for_update=True)
    if conn is None or conn.connector_type != "zalo_ctdozlite":
        raise ctdozlite.NativeError("Không tìm thấy kết nối Zalo ctdozlite.")
    was_enrolled = clear_managed_enrollment_in_row(conn, reason=reason, now_epoch=now_epoch)
    conn.updated_at = utcnow()
    db.commit()
    return was_enrolled


def _acquire_launch_file_lock(home: Path) -> Any | None:
    """Non-blocking cross-worker file lock per isolated port home guarding launch before port bind."""
    lock_dir = home.parent
    if _is_link_or_junction(lock_dir) or (home.exists() and _is_link_or_junction(home)):
        return None
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    lock_path = lock_dir / f".bridge_launch_{home.name}.lock"
    if _is_link_or_junction(lock_path):
        return None
    fh = None
    try:
        fh = open(lock_path, "a+b")
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        return None


def _release_launch_file_lock(handle: Any | None) -> None:
    if handle is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass


def _is_desk_instance_lock_held(home: Path) -> bool:
    """Return True when Desk's `ctdozlite.lock` is actively held by a GUI or another worker."""
    lock_path = home / "ctdozlite.lock"
    if not lock_path.exists():
        return False
    if _is_link_or_junction(lock_path):
        return True
    if sys.platform == "win32":
        try:
            fd = os.open(lock_path, os.O_RDWR)
            os.close(fd)
            return False
        except PermissionError:
            return True
        except OSError as exc:
            return getattr(exc, "winerror", None) == 32
    else:
        fh = None
        try:
            import fcntl

            fh = open(lock_path, "r+b")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
        except OSError:
            return True
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass


def _is_loopback_port_listening(port: int) -> bool:
    """Loopback TCP probe: only ConnectionRefusedError proves free; unknown errors fail closed."""
    # Windows loopback SYN retries take ~2s before returning WSAECONNREFUSED (10061).
    timeout = 3.0 if sys.platform == "win32" else 0.5
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return False
    except (TimeoutError, PermissionError, OSError) as exc:
        raise PortProbeError("Không thể xác minh trạng thái cổng cục bộ.") from exc


def _default_status_probe(port: int, token: str) -> tuple[int, dict[str, Any] | None, str | None]:
    """Query authenticated loopback GET /api/v1/status without logging credentials."""
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}/api/v1/",
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": f"Bearer {token}"},
            timeout=3.0,
        ) as client:
            resp = client.get("status")
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return 200, data, None
            return 200, None, "INVALID_JSON"
        return int(resp.status_code), None, f"HTTP_{resp.status_code}"
    except (httpx.TimeoutException, TimeoutError):
        return 0, None, "TIMEOUT"
    except (httpx.HTTPError, OSError, ValueError):
        return 0, None, "CONNECT_ERROR"


@dataclass
class ManagedChild:
    conn_id: str
    account_id: str
    uin: str
    port: int
    home: Path
    process: Any
    pid: int
    started_mono: float
    started_epoch: int
    binding: tuple[str, str, str, int, str]
    launch_id: str
    lookup_token: str = field(default="", repr=False)
    lookup_verified_at: float | None = None
    reaction_token: str = field(default="", repr=False)
    reaction_verified_at: float | None = None


@dataclass
class _ConnSupervisorState:
    binding: tuple[str, str, str, int, str]
    child: ManagedChild | None = None
    attempts: deque[float] = field(default_factory=deque)
    attempt_epochs: deque[int] = field(default_factory=deque)
    next_launch_mono: float = 0.0
    next_launch_epoch: int = 0
    blocked_reason: str | None = None
    hydrated: bool = False
    last_validated_at: int | None = None
    last_clear_boot_id: str | None = None
    recovered_at: int | None = None
    recovered_boot_id: str | None = None
    recovery_mode: str | None = None
    last_persisted_sig: tuple[Any, ...] | None = None
    last_persisted_mono: float = 0.0
    last_snapshot: dict[str, Any] | None = None


class ZaloProcessSupervisor:
    """In-worker per-nick process supervisor for explicitly enrolled local ctdozlite profiles."""

    def __init__(
        self,
        *,
        popen_fn: Callable[..., Any] = subprocess.Popen,
        mono_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], int] | None = None,
        status_probe_fn: Callable[[int, str], tuple[int, dict[str, Any] | None, str | None]] | None = None,
        port_probe_fn: Callable[[int], bool] | None = None,
        instance_lock_probe_fn: Callable[[Path], bool] | None = None,
        launch_lock_acquire_fn: Callable[[Path], Any | None] | None = None,
        launch_lock_release_fn: Callable[[Any | None], None] | None = None,
        boot_marker_fn: Callable[[], str | None] | None = None,
        host_id_fn: Callable[[], str | None] | None = None,
        boot_stagger_seconds: float = BOOT_LAUNCH_STAGGER_SECONDS,
        validation_max_age_seconds: int = REBOOT_VALIDATION_MAX_AGE_SECONDS,
        worker_mode: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self._launch_locks: dict[str, threading.Lock] = {}
        self._states: dict[str, _ConnSupervisorState] = {}
        self._popen_fn = popen_fn
        self._mono_clock = mono_clock
        self._wall_clock: Callable[[], int] = wall_clock or (lambda: int(time.time()))
        self._status_probe_fn = status_probe_fn or _default_status_probe
        self._port_probe_fn = port_probe_fn or _is_loopback_port_listening
        self._instance_lock_probe_fn = instance_lock_probe_fn or _is_desk_instance_lock_held
        self._launch_lock_acquire_fn = launch_lock_acquire_fn or _acquire_launch_file_lock
        self._launch_lock_release_fn = launch_lock_release_fn or _release_launch_file_lock
        self._boot_marker_fn = boot_marker_fn or get_windows_boot_marker
        self._host_id_fn = host_id_fn or get_host_identity
        self._boot_stagger_seconds = max(0.0, float(boot_stagger_seconds))
        self._validation_max_age_seconds = max(60, int(validation_max_age_seconds))
        self._worker_mode = bool(worker_mode)
        self._last_reboot_launch_mono: float | None = None
        self._instance_id = f"sup_{uuid.uuid4().hex[:12]}"

    def _get_launch_mutex(self, home: Path, port: int) -> threading.Lock:
        return get_shared_launch_mutex(home, port)

    def _terminate_child(self, child: ManagedChild) -> None:
        """Terminate ONLY an actually owned child handle; never kill foreign PIDs."""
        try:
            rc = child.process.poll()
            if rc is None:
                child.process.terminate()
                wait_fn = getattr(child.process, "wait", None)
                if callable(wait_fn):
                    try:
                        wait_fn(timeout=2.0)
                    except Exception:
                        pass
        except Exception:
            logger.warning("Failed to cleanly stop owned ctdozlite child for %s", child.conn_id)

    def stop_owned(self, conn_id: str) -> bool:
        """Stop this supervisor's own child handle for `conn_id` if present."""
        with self._lock:
            st = self._states.pop(conn_id, None)
        if st is None or st.child is None:
            return False
        self._terminate_child(st.child)
        return True

    def stop_all_owned(self, session_factory: Any | None = None) -> None:
        """Stop all child processes owned by this supervisor instance."""
        with self._lock:
            states = list(self._states.values())
            self._states.clear()
        for st in states:
            if st.child is not None:
                self._terminate_child(st.child)
                if session_factory is not None:
                    self._record_confirmed_shutdown(session_factory, st.child)

    def _record_confirmed_shutdown(self, session_factory: Any, child: ManagedChild) -> None:
        """Retire only our own confirmed exit. Unknown children retain the same-boot fence."""
        try:
            if child.process.poll() is None:
                return
            with session_factory() as db:
                conn = db.get(ExternalConnection, child.conn_id, with_for_update=True)
                if conn is None or classify_zalo_session_owner(db, conn).binding != child.binding:
                    return
                health = ctdozlite._safe_meta_dict(conn.health_json)
                snap = health.get(HEALTH_SUPERVISOR_KEY)
                if (
                    not isinstance(snap, dict)
                    or snap.get("owner_instance_id") != self._instance_id
                    or snap.get("launch_id") != child.launch_id
                    or snap.get("binding_generation") != child.binding[4]
                    or snap.get("port") != child.port
                    or snap.get("state") not in ("CONNECTED", "STARTING")
                ):
                    return
                snap["shutdown_from_connected"] = snap["state"] == "CONNECTED"
                snap.update(state="STOPPED", reason="CHILD_EXITED", owner_instance_id="", launch_id="",
                            checked_at=self._wall_clock())
                conn.health_json = json.dumps(health)
                db.commit()
        except Exception:
            logger.warning("Could not confirm managed shutdown in Bridge")

    def get_owned_child(self, conn_id: str) -> ManagedChild | None:
        with self._lock:
            st = self._states.get(conn_id)
            return st.child if st is not None else None

    @staticmethod
    def _prune_attempts(
        attempts: deque[float],
        now_mono: float,
        attempt_epochs: deque[int] | None = None,
        now_wall: int | None = None,
    ) -> None:
        cutoff = now_mono - ATTEMPT_WINDOW_SECONDS
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
            if attempt_epochs:
                attempt_epochs.popleft()
        if attempt_epochs is not None and now_wall is not None:
            wall_cutoff = now_wall - int(ATTEMPT_WINDOW_SECONDS)
            while attempt_epochs and attempt_epochs[0] <= wall_cutoff:
                attempt_epochs.popleft()

    @staticmethod
    def _cap_cooldown(attempts: deque[float], now_mono: float) -> int:
        if not attempts:
            return 0
        rem = ATTEMPT_WINDOW_SECONDS - (now_mono - attempts[0])
        return max(1, int(math.ceil(rem)))

    @staticmethod
    def _persist_supervisor_health(
        session_factory: Any,
        binding: tuple[str, str, str, int, str],
        snapshot: dict[str, Any],
    ) -> None:
        conn_id, _account_id, _uin, _port, _gen = binding
        try:
            with session_factory() as db:
                conn = db.get(ExternalConnection, conn_id, with_for_update=True)
                ownership = classify_zalo_session_owner(db, conn)
                if not ownership.allows_managed_supervisor or ownership.binding != binding:
                    return
                assert conn is not None
                health = ctdozlite._safe_meta_dict(conn.health_json)
                health[HEALTH_SUPERVISOR_KEY] = snapshot
                conn.health_json = json.dumps(health)
                db.commit()
        except Exception:
            logger.warning("Cannot persist supervisor health for %s", conn_id)

    def _record_snapshot(
        self,
        session_factory: Any,
        st: _ConnSupervisorState,
        *,
        state: str,
        reason: str,
        now_mono: float,
        cooldown_seconds: int = 0,
        boot_id: str | None = None,
        host_id: str | None = None,
        persist: bool = True,
        owner_instance_id: str | None = None,
    ) -> dict[str, Any]:
        now_wall = self._wall_clock()
        self._prune_attempts(st.attempts, now_mono, st.attempt_epochs, now_wall)
        if persist and state != "CONNECTED" and reason != "REBOOT_STAGGER_WAIT":
            st.last_clear_boot_id = None
        next_epoch = st.next_launch_epoch if st.next_launch_epoch > now_wall else 0
        if cooldown_seconds > 0 and next_epoch == 0:
            next_epoch = now_wall + int(cooldown_seconds)
        eff_boot = boot_id if boot_id is not None else (self._boot_marker_fn() or "")
        eff_host = host_id if host_id is not None else (self._host_id_fn() or "")
        snapshot: dict[str, Any] = {
            "managed": True,
            "state": state,
            "reason": reason,
            "port": st.binding[3],
            "binding_generation": st.binding[4],
            "host_id": eff_host,
            "boot_id": eff_boot,
            "attempts_5m": len(st.attempts),
            "max_attempts_5m": MAX_ATTEMPTS_PER_WINDOW,
            "attempt_epochs": list(st.attempt_epochs),
            "next_launch_epoch": next_epoch,
            "cooldown_seconds": max(0, int(cooldown_seconds)),
            "last_validated_at": st.last_validated_at,
            "last_clear_boot_id": st.last_clear_boot_id,
            "recovered_at": st.recovered_at,
            "recovered_boot_id": st.recovered_boot_id,
            "recovery_mode": st.recovery_mode,
            "owner_instance_id": owner_instance_id if owner_instance_id is not None else "",
            "launch_id": st.child.launch_id if st.child and owner_instance_id else "",
            "checked_at": now_wall,
        }
        if not persist:
            return snapshot
        sig = (
            state,
            reason,
            st.binding[3],
            len(st.attempts),
            max(0, int(cooldown_seconds)),
            st.recovered_at,
            eff_boot,
            snapshot["owner_instance_id"],
            snapshot["launch_id"],
        )
        should_write = (
            sig != st.last_persisted_sig
            or (now_mono - st.last_persisted_mono) >= HEARTBEAT_PERSIST_SECONDS
        )
        st.last_snapshot = snapshot
        if should_write:
            self._persist_supervisor_health(session_factory, st.binding, snapshot)
            st.last_persisted_sig = sig
            st.last_persisted_mono = now_mono
        return snapshot

    @staticmethod
    def _revalidate_binding_in_db(
        session_factory: Any,
        binding: tuple[str, str, str, int, str],
        *,
        require_reboot_opt_in: bool = False,
        current_host_id: str | None = None,
    ) -> bool:
        conn_id, account_id, _uin, port, _gen = binding
        with session_factory() as db:
            if is_stop_all_enabled(db):
                return False
            conn = db.get(ExternalConnection, conn_id)
            ownership = classify_zalo_session_owner(db, conn)
            if not ownership.allows_managed_supervisor or ownership.binding != binding:
                return False
            assert conn is not None
            meta = ctdozlite._safe_meta_dict(conn.meta_json)
            enrolled = meta.get(MANAGED_META_KEY)
            enrolled_at = enrolled.get("enrolled_at") if isinstance(enrolled, dict) else None
            if is_restore_quarantine_blocking(db, authorized_at=enrolled_at if type(enrolled_at) is int else None):
                return False
            if require_reboot_opt_in:
                rr, err = extract_valid_reboot_recovery(conn, current_host_id=current_host_id)
                if rr is None or err is not None:
                    return False
                rr_auth = rr.get("authorized_at")
                if is_restore_quarantine_blocking(db, authorized_at=rr_auth if type(rr_auth) is int else None):
                    return False
            if db.get(Account, account_id) is None:
                return False
            try:
                ctdozlite.ensure_local_port_available(db, port, conn)
            except ctdozlite.PortConflict:
                return False
            return True

    def reconcile_tick(self, session_factory: Any) -> dict[str, dict[str, Any]]:
        """Run one bounded supervision pass across all explicitly enrolled local ctdozlite connections."""
        if not self._worker_mode or settings.bridge_process_role == "api_only":
            return {}
        with session_factory() as db:
            ownership_map = classify_all_enabled_zalo_sessions(db)
            enrolled_bindings: dict[str, tuple[str, str, str, int, str]] = {
                cid: ownership.binding
                for cid, ownership in ownership_map.items()
                if ownership.allows_managed_supervisor and ownership.binding is not None
            }

        # Invalidate and stop any owned children whose enrollment or binding was revoked/changed.
        to_stop: list[ManagedChild] = []
        with self._lock:
            for cid in list(self._states.keys()):
                st = self._states[cid]
                new_binding = enrolled_bindings.get(cid)
                if new_binding is None or new_binding != st.binding:
                    if st.child is not None:
                        to_stop.append(st.child)
                    del self._states[cid]
        for child in to_stop:
            self._terminate_child(child)

        results: dict[str, dict[str, Any]] = {}
        for cid, binding in enrolled_bindings.items():
            try:
                snap = self._reconcile_one(session_factory, binding)
            except Exception:
                logger.warning("Supervisor reconcile failed for %s", cid)
                now_mono = self._mono_clock()
                with self._lock:
                    err_st = self._states.get(cid)
                    if err_st is None or err_st.binding != binding:
                        err_st = _ConnSupervisorState(binding=binding)
                        self._states[cid] = err_st
                snap = self._record_snapshot(
                    session_factory,
                    err_st,
                    state="ERROR",
                    reason="SUPERVISOR_ERROR",
                    now_mono=now_mono,
                )
            if snap is not None:
                results[cid] = snap
        return results

    @staticmethod
    def _is_persisted_same_binding(
        persisted_sup: dict[str, Any] | None,
        *,
        port: int,
        generation: str,
    ) -> bool:
        return (
            persisted_sup is not None
            and persisted_sup.get("port") == port
            and (
                not persisted_sup.get("binding_generation")
                or persisted_sup.get("binding_generation") == generation
            )
        )

    @classmethod
    def _has_active_same_boot_child(
        cls,
        persisted_sup: dict[str, Any] | None,
        *,
        port: int,
        generation: str,
        current_boot_id: str,
    ) -> bool:
        if not cls._is_persisted_same_binding(persisted_sup, port=port, generation=generation):
            return False
        assert persisted_sup is not None
        if str(persisted_sup.get("boot_id") or "").strip() != current_boot_id:
            return False
        prev_state = str(persisted_sup.get("state") or "")
        prev_reason = str(persisted_sup.get("reason") or "")
        if prev_reason in ("SAME_BOOT_CHILD_RUNNING", "OWNERSHIP_CHECK_FAILED", "PROCESS_UNRESPONSIVE"):
            return True
        if prev_state in ("STARTING", "CONNECTED", "HUNG") and prev_reason not in (
            "ENROLLED_PENDING_WORKER",
            "REBOOT_STAGGER_WAIT",
        ):
            return True
        return False

    @staticmethod
    def _is_cold_boot_prior_clear(
        persisted_sup: dict[str, Any],
        *,
        last_clear_boot_id: str | None,
        last_boot_id: str,
    ) -> bool:
        prev_state = str(persisted_sup.get("state") or "")
        prev_reason = str(persisted_sup.get("reason") or "")
        if prev_state == "CONNECTED":
            return True
        if prev_state == "STOPPED" and prev_reason == "CHILD_EXITED":
            return (
                persisted_sup.get("shutdown_from_connected") is True
                and bool(last_boot_id)
                and last_clear_boot_id == last_boot_id
                and persisted_sup.get("boot_id") == last_boot_id
            )
        if (
            prev_state == "STARTING"
            and prev_reason == "REBOOT_STAGGER_WAIT"
            and last_clear_boot_id == last_boot_id
        ):
            return True
        return False

    def _sync_persisted_state(
        self,
        st: _ConnSupervisorState,
        persisted_sup: dict[str, Any] | None,
        local_poll: dict[str, Any] | None,
        *,
        port: int,
        generation: str,
        now_mono: float,
        now_wall: int,
    ) -> None:
        """Re-sync budget, backoff, and terminal blocks from DB on every tick while st.child is None."""
        st.hydrated = True
        if not isinstance(persisted_sup, dict):
            return
        local_pruned = _parse_attempt_epochs(list(st.attempt_epochs), now_wall)
        db_pruned = _parse_attempt_epochs(persisted_sup.get("attempt_epochs"), now_wall)
        merged_counts = Counter(local_pruned) | Counter(db_pruned)
        merged_epochs = sorted(merged_counts.elements())[-MAX_ATTEMPTS_PER_WINDOW:]
        st.attempt_epochs = deque(merged_epochs)
        st.attempts = deque(now_mono - float(max(0, now_wall - ep)) for ep in merged_epochs)

        nle = persisted_sup.get("next_launch_epoch")
        if type(nle) is int and nle > now_wall and nle > st.next_launch_epoch:
            st.next_launch_epoch = nle
            st.next_launch_mono = now_mono + float(nle - now_wall)

        if self._is_persisted_same_binding(persisted_sup, port=port, generation=generation):
            prev_state = str(persisted_sup.get("state") or "")
            if prev_state in ("NEEDS_QR", "WRONG_UIN"):
                st.blocked_reason = prev_state
            lv = persisted_sup.get("last_validated_at")
            if type(lv) is int and lv > 0:
                st.last_validated_at = lv
            lcb = persisted_sup.get("last_clear_boot_id")
            if isinstance(lcb, str) and lcb:
                st.last_clear_boot_id = lcb
            elif prev_state in _CLEAR_REBOOT_PRIOR_STATES:
                pb = str(persisted_sup.get("boot_id") or "").strip()
                if pb:
                    st.last_clear_boot_id = pb
            elif prev_state not in ("CONNECTED",) and str(persisted_sup.get("reason") or "") != "REBOOT_STAGGER_WAIT":
                st.last_clear_boot_id = None
            rec_at = persisted_sup.get("recovered_at")
            if type(rec_at) is int and rec_at > 0:
                st.recovered_at = rec_at
            rec_boot = persisted_sup.get("recovered_boot_id")
            if isinstance(rec_boot, str) and rec_boot:
                st.recovered_boot_id = rec_boot
            rec_mode = persisted_sup.get("recovery_mode")
            if isinstance(rec_mode, str) and rec_mode:
                st.recovery_mode = rec_mode
        if st.last_validated_at is None and isinstance(local_poll, dict):
            if (
                local_poll.get("port") == port
                and local_poll.get("state") == "OK"
                and type(local_poll.get("checked_at")) is int
                and local_poll["checked_at"] > 0
            ):
                st.last_validated_at = int(local_poll["checked_at"])

    def _reconcile_one(
        self,
        session_factory: Any,
        binding: tuple[str, str, str, int, str],
    ) -> dict[str, Any] | None:
        conn_id, _account_id, _uin, port, gen = binding
        now_mono = self._mono_clock()
        now_wall = self._wall_clock()
        with self._lock:
            st = self._states.get(conn_id)
            if st is None:
                st = _ConnSupervisorState(binding=binding)
                self._states[conn_id] = st
            child = st.child

        if child is not None:
            try:
                exit_code = child.process.poll()
            except Exception:
                # Fail closed on failed ownership inspection; never assume exit or restart.
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="OWNERSHIP_CHECK_FAILED",
                    now_mono=now_mono,
                )

            if exit_code is None:
                return self._inspect_running_child(session_factory, st, child, now_mono)

            # Confirmed exited owned child.
            with self._lock:
                if st.child is child:
                    st.child = None
            if st.blocked_reason in ("NEEDS_QR", "WRONG_UIN"):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state=st.blocked_reason,
                    reason=st.blocked_reason,
                    now_mono=now_mono,
                )
            self._prune_attempts(st.attempts, now_mono, st.attempt_epochs, now_wall)
            if len(st.attempts) >= MAX_ATTEMPTS_PER_WINDOW:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="RECOVERY_CAP_REACHED",
                    now_mono=now_mono,
                    cooldown_seconds=self._cap_cooldown(st.attempts, now_mono),
                )
            delay_idx = min(len(st.attempts), len(BACKOFF_SCHEDULE_SECONDS) - 1)
            delay = BACKOFF_SCHEDULE_SECONDS[delay_idx]
            st.next_launch_mono = now_mono + delay
            st.next_launch_epoch = now_wall + int(math.ceil(delay)) if delay > 0 else 0
            if delay > 0:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="BACKOFF",
                    reason="RESTART_BACKOFF",
                    now_mono=now_mono,
                    cooldown_seconds=int(math.ceil(delay)),
                    owner_instance_id="",
                )
            self._record_snapshot(
                session_factory,
                st,
                state="STOPPED",
                reason="CHILD_EXITED",
                now_mono=now_mono,
                owner_instance_id="",
            )

        # No live owned child: read DB state, hydrate persisted attempts/backoff, check boot & safety gates.
        with session_factory() as db:
            conn = db.get(ExternalConnection, conn_id)
            ownership = classify_zalo_session_owner(db, conn)
            if not ownership.allows_managed_supervisor or ownership.binding != binding:
                with self._lock:
                    self._states.pop(conn_id, None)
                return None
            assert conn is not None
            meta = ctdozlite._safe_meta_dict(conn.meta_json)
            raw_enrolled = meta.get(MANAGED_META_KEY)
            enrolled_meta: dict[str, Any] = raw_enrolled if isinstance(raw_enrolled, dict) else {}
            health = ctdozlite._safe_meta_dict(conn.health_json)
            raw_sup = health.get(HEALTH_SUPERVISOR_KEY)
            persisted_sup: dict[str, Any] | None = raw_sup if isinstance(raw_sup, dict) else None
            raw_poll = health.get("local_poll")
            local_poll: dict[str, Any] | None = raw_poll if isinstance(raw_poll, dict) else None
            stop_all_on = is_stop_all_enabled(db)
            enrolled_at = enrolled_meta.get("enrolled_at")
            quarantine_blocked = is_restore_quarantine_blocking(
                db,
                authorized_at=enrolled_at if type(enrolled_at) is int else None,
            )
            current_host_id = self._host_id_fn()
            current_boot_id = self._boot_marker_fn()
            rr_cfg, rr_err = extract_valid_reboot_recovery(conn, current_host_id=current_host_id)
            if rr_cfg is not None and not quarantine_blocked:
                rr_auth = rr_cfg.get("authorized_at")
                if is_restore_quarantine_blocking(db, authorized_at=rr_auth if type(rr_auth) is int else None):
                    quarantine_blocked = True

        self._sync_persisted_state(
            st,
            persisted_sup,
            local_poll,
            port=port,
            generation=gen,
            now_mono=now_mono,
            now_wall=now_wall,
        )

        # Resolve persisted boot marker before any early returns so blocked ticks never overwrite it.
        persisted_same_binding = self._is_persisted_same_binding(persisted_sup, port=port, generation=gen)
        persisted_boot = (
            str(persisted_sup.get("boot_id") or "").strip()
            if persisted_same_binding and persisted_sup is not None
            else ""
        )
        enrolled_boot = str(enrolled_meta.get("enrolled_boot_id") or "").strip()
        last_boot_id = persisted_boot or enrolled_boot

        # 1) Restore quarantine blocks all managed launches even when zero tasks exist.
        if quarantine_blocked:
            return self._record_snapshot(
                session_factory,
                st,
                state="STOPPED",
                reason="RESTORE_QUARANTINE_ACTIVE",
                now_mono=now_mono,
                boot_id=last_boot_id,
                host_id=current_host_id or "",
            )

        # 2) Global STOP_ALL blocks automatic process recovery/launch (legacy inbound unaffected).
        if stop_all_on:
            return self._record_snapshot(
                session_factory,
                st,
                state="STOPPED",
                reason="STOP_ALL_ACTIVE",
                now_mono=now_mono,
                boot_id=last_boot_id,
                host_id=current_host_id or "",
            )

        # 3) Require trusted host and boot markers.
        if not current_boot_id:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="BOOT_MARKER_UNKNOWN",
                now_mono=now_mono,
                boot_id=last_boot_id,
                host_id=current_host_id or "",
            )
        if not current_host_id:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="HOST_ID_UNKNOWN",
                now_mono=now_mono,
                boot_id=last_boot_id,
                host_id="",
            )

        # 4) Reject stale DB copied to another host.
        enrolled_host = str(enrolled_meta.get("host_id") or "").strip()
        if enrolled_host and enrolled_host != current_host_id:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="HOST_MISMATCH",
                now_mono=now_mono,
                boot_id=last_boot_id,
                host_id=current_host_id,
            )

        # 5) Terminal per-session blocks never auto-recover.
        if st.blocked_reason in ("NEEDS_QR", "WRONG_UIN"):
            return self._record_snapshot(
                session_factory,
                st,
                state=st.blocked_reason,
                reason=st.blocked_reason,
                now_mono=now_mono,
                boot_id=last_boot_id or current_boot_id,
                host_id=current_host_id,
            )

        # 6) Determine whether this is a genuine cold reboot vs same-boot worker restart.
        if not last_boot_id:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="MISSING_RECOVERY_EVIDENCE",
                now_mono=now_mono,
                boot_id="",
                host_id=current_host_id,
            )

        is_cold_boot = current_boot_id != last_boot_id
        same_boot_active = (
            not is_cold_boot
            and self._has_active_same_boot_child(
                persisted_sup,
                port=port,
                generation=gen,
                current_boot_id=current_boot_id,
            )
        )

        if is_cold_boot:
            if rr_err is not None:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason=rr_err,
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            if rr_cfg is None:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="STOPPED",
                    reason="REBOOT_RECOVERY_NOT_ENABLED",
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            # Require clear prior state from persisted supervisor snapshot.
            if not persisted_same_binding or persisted_sup is None:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="MISSING_RECOVERY_EVIDENCE",
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            prev_state = str(persisted_sup.get("state") or "")
            if prev_state in ("NEEDS_QR", "WRONG_UIN"):
                st.blocked_reason = prev_state
                return self._record_snapshot(
                    session_factory,
                    st,
                    state=prev_state,
                    reason=prev_state,
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            if not self._is_cold_boot_prior_clear(
                persisted_sup,
                last_clear_boot_id=st.last_clear_boot_id,
                last_boot_id=last_boot_id,
            ):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="UNCLEAR_PRIOR_STATE",
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            # Require recent validation evidence (not missing, not stale, not future).
            val_ts = st.last_validated_at
            if type(val_ts) is not int or val_ts <= 0:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="VALIDATION_STALE_OR_MISSING",
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
            val_age = now_wall - val_ts
            if not (0 <= val_age <= self._validation_max_age_seconds):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="VALIDATION_STALE_OR_MISSING",
                    now_mono=now_mono,
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )
        elif same_boot_active and persisted_sup is not None:
            # Same-boot lost handle or pre-listen reservation from another worker: fail closed without clobbering DB!
            prev_state = str(persisted_sup.get("state") or "")
            prev_reason = str(persisted_sup.get("reason") or "")
            if prev_state in _UNKNOWN_SAME_BOOT_STATES or prev_reason in _UNKNOWN_SAME_BOOT_REASONS:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="HUNG" if prev_state == "HUNG" else "ERROR",
                    reason=prev_reason or "OWNERSHIP_CHECK_FAILED",
                    now_mono=now_mono,
                    boot_id=current_boot_id,
                    host_id=current_host_id,
                    persist=False,
                )
            return self._record_snapshot(
                session_factory,
                st,
                state="CONFLICT",
                reason="SAME_BOOT_CHILD_RUNNING",
                now_mono=now_mono,
                boot_id=current_boot_id,
                host_id=current_host_id,
                persist=False,
            )

        # 7) Enforce persisted 5-minute budget and backoff cooldown.
        self._prune_attempts(st.attempts, now_mono, st.attempt_epochs, now_wall)
        if len(st.attempts) >= MAX_ATTEMPTS_PER_WINDOW:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="RECOVERY_CAP_REACHED",
                now_mono=now_mono,
                cooldown_seconds=self._cap_cooldown(st.attempts, now_mono),
                boot_id=last_boot_id if is_cold_boot else current_boot_id,
                host_id=current_host_id,
            )
        if now_mono < st.next_launch_mono:
            return self._record_snapshot(
                session_factory,
                st,
                state="BACKOFF",
                reason="RESTART_BACKOFF",
                now_mono=now_mono,
                cooldown_seconds=max(1, int(math.ceil(st.next_launch_mono - now_mono))),
                boot_id=last_boot_id if is_cold_boot else current_boot_id,
                host_id=current_host_id,
            )

        # 8) Stagger cold-boot launches across nicks to avoid reconnect bursts.
        if is_cold_boot and self._boot_stagger_seconds > 0 and self._last_reboot_launch_mono is not None:
            rem_stagger = self._boot_stagger_seconds - (now_mono - self._last_reboot_launch_mono)
            if rem_stagger > 0:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="STARTING",
                    reason="REBOOT_STAGGER_WAIT",
                    now_mono=now_mono,
                    cooldown_seconds=max(1, int(math.ceil(rem_stagger))),
                    boot_id=last_boot_id,
                    host_id=current_host_id,
                )

        return self._attempt_launch(
            session_factory,
            st,
            binding,
            now_mono,
            is_cold_boot=is_cold_boot,
            current_boot_id=current_boot_id,
            last_boot_id=last_boot_id,
            current_host_id=current_host_id,
        )

    def _inspect_running_child(
        self,
        session_factory: Any,
        st: _ConnSupervisorState,
        child: ManagedChild,
        now_mono: float,
    ) -> dict[str, Any]:
        uin = child.uin
        child.lookup_verified_at = None
        child.reaction_verified_at = None
        try:
            token = ensure_managed_api_token(child.home)
        except ctdozlite.NativeError:
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="API_AUTH_FAILED",
                now_mono=now_mono,
            )

        code, data, _err = self._status_probe_fn(child.port, token)
        if code in (401, 403):
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="API_AUTH_FAILED",
                now_mono=now_mono,
            )
        if code == 200 and isinstance(data, dict):
            if data.get("app") != "ctdozlite":
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="UNSUPPORTED_STATUS_CONTRACT",
                    now_mono=now_mono,
                )
            ms = data.get("managed_state")
            if not isinstance(ms, str) or ms not in VALID_MANAGED_STATES:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="UNSUPPORTED_STATUS_CONTRACT",
                    now_mono=now_mono,
                )
            if ms == "WRONG_UIN":
                st.blocked_reason = "WRONG_UIN"
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="WRONG_UIN",
                    reason="WRONG_UIN",
                    now_mono=now_mono,
                )
            if ms == "NEEDS_QR":
                st.blocked_reason = "NEEDS_QR"
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="NEEDS_QR",
                    reason="NEEDS_QR",
                    now_mono=now_mono,
                )
            if ms == "CONNECTED":
                resp_uin = data.get("uin")
                if resp_uin != uin:
                    st.blocked_reason = "WRONG_UIN"
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="WRONG_UIN",
                        reason="WRONG_UIN",
                        now_mono=now_mono,
                    )
                if data.get("logged_in") is True and data.get("listener_active") is True:
                    if data.get("phone_lookup_v1") is True:
                        child.lookup_verified_at = now_mono
                    if data.get("managed_reaction_v1") is True and child.reaction_token:
                        child.reaction_verified_at = now_mono
                    st.blocked_reason = None
                    st.last_validated_at = self._wall_clock()
                    cur_boot = self._boot_marker_fn()
                    if cur_boot:
                        st.last_clear_boot_id = cur_boot
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="CONNECTED",
                        reason="OK",
                        now_mono=now_mono,
                        owner_instance_id=self._instance_id,
                    )
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="STARTING",
                    reason="LISTENER_STARTING",
                    now_mono=now_mono,
                    owner_instance_id=self._instance_id,
                )
            if ms == "STARTING":
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="STARTING",
                    reason="LISTENER_STARTING",
                    now_mono=now_mono,
                    owner_instance_id=self._instance_id,
                )
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason="MANAGED_RUNTIME_ERROR",
                now_mono=now_mono,
            )

        # Alive child failed HTTP probe: never infer exit; distinguish startup grace vs HUNG warning.
        if (now_mono - child.started_mono) < STARTUP_GRACE_SECONDS:
            return self._record_snapshot(
                session_factory,
                st,
                state="STARTING",
                reason="STARTING_UP",
                now_mono=now_mono,
                owner_instance_id=self._instance_id,
            )
        return self._record_snapshot(
            session_factory,
            st,
            state="HUNG",
            reason="PROCESS_UNRESPONSIVE",
            now_mono=now_mono,
        )

    def _attempt_launch(
        self,
        session_factory: Any,
        st: _ConnSupervisorState,
        binding: tuple[str, str, str, int, str],
        now_mono: float,
        *,
        is_cold_boot: bool = False,
        current_boot_id: str | None = None,
        last_boot_id: str | None = None,
        current_host_id: str | None = None,
    ) -> dict[str, Any] | None:
        conn_id, account_id, uin, port, gen = binding
        now_wall = self._wall_clock()
        blocked_boot_id = last_boot_id if is_cold_boot else current_boot_id
        if not self._revalidate_binding_in_db(
            session_factory,
            binding,
            require_reboot_opt_in=is_cold_boot,
            current_host_id=current_host_id,
        ):
            with self._lock:
                self._states.pop(conn_id, None)
            return None

        try:
            home = validate_safe_home(port)
            binary = validate_managed_binary(home)
            token = (
                validate_existing_managed_api_token(home)
                if is_cold_boot
                else ensure_managed_api_token(home)
            )
        except ctdozlite.NativeError as exc:
            msg_low = str(exc).lower()
            if "bản dựng" in msg_low:
                reason = "UNSUPPORTED_BINARY"
            elif "khóa api" in msg_low or "api.key" in msg_low:
                reason = "API_KEY_MISSING_OR_INVALID"
            else:
                reason = "BINDING_INVALID"
            return self._record_snapshot(
                session_factory,
                st,
                state="ERROR",
                reason=reason,
                now_mono=now_mono,
                boot_id=blocked_boot_id,
                host_id=current_host_id,
            )

        launch_mtx = self._get_launch_mutex(home, port)
        if not launch_mtx.acquire(blocking=False):
            return self._record_snapshot(
                session_factory,
                st,
                state="CONFLICT",
                reason="LAUNCH_IN_FLIGHT",
                now_mono=now_mono,
                boot_id=blocked_boot_id,
                host_id=current_host_id,
                persist=False,
            )

        file_lock = None
        try:
            file_lock = self._launch_lock_acquire_fn(home)
            if file_lock is None:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="CONFLICT",
                    reason="LAUNCH_IN_FLIGHT",
                    now_mono=now_mono,
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                    persist=False,
                )

            # Under cross-worker serialization: re-read binding, boot, and persisted supervisor record.
            with session_factory() as db:
                if is_stop_all_enabled(db):
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="STOPPED",
                        reason="STOP_ALL_ACTIVE",
                        now_mono=now_mono,
                        boot_id=blocked_boot_id,
                        host_id=current_host_id,
                    )
                conn = db.get(ExternalConnection, conn_id)
                ownership = classify_zalo_session_owner(db, conn)
                if not ownership.allows_managed_supervisor or ownership.binding != binding:
                    with self._lock:
                        self._states.pop(conn_id, None)
                    return None
                assert conn is not None
                if db.get(Account, account_id) is None:
                    with self._lock:
                        self._states.pop(conn_id, None)
                    return None
                try:
                    ctdozlite.ensure_local_port_available(db, port, conn)
                except ctdozlite.PortConflict:
                    with self._lock:
                        self._states.pop(conn_id, None)
                    return None
                fresh_meta = ctdozlite._safe_meta_dict(conn.meta_json)
                fresh_enrolled_raw = fresh_meta.get(MANAGED_META_KEY)
                fresh_enrolled: dict[str, Any] = fresh_enrolled_raw if isinstance(fresh_enrolled_raw, dict) else {}
                enrolled_at = fresh_enrolled.get("enrolled_at")
                if is_restore_quarantine_blocking(db, authorized_at=enrolled_at if type(enrolled_at) is int else None):
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="STOPPED",
                        reason="RESTORE_QUARANTINE_ACTIVE",
                        now_mono=now_mono,
                        boot_id=blocked_boot_id,
                        host_id=current_host_id,
                    )
                fresh_health = ctdozlite._safe_meta_dict(conn.health_json)
                fresh_sup_raw = fresh_health.get(HEALTH_SUPERVISOR_KEY)
                fresh_sup: dict[str, Any] | None = fresh_sup_raw if isinstance(fresh_sup_raw, dict) else None
                fresh_poll_raw = fresh_health.get("local_poll")
                fresh_poll: dict[str, Any] | None = fresh_poll_raw if isinstance(fresh_poll_raw, dict) else None

                fresh_boot = self._boot_marker_fn()
                if not fresh_boot:
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="ERROR",
                        reason="BOOT_MARKER_UNKNOWN",
                        now_mono=now_mono,
                        boot_id=blocked_boot_id,
                        host_id=current_host_id,
                    )
                current_boot_id = fresh_boot
                fresh_same_binding = self._is_persisted_same_binding(fresh_sup, port=port, generation=gen)
                fresh_persisted_boot = (
                    str(fresh_sup.get("boot_id") or "").strip()
                    if fresh_same_binding and fresh_sup is not None
                    else ""
                )
                fresh_last_boot = fresh_persisted_boot or str(fresh_enrolled.get("enrolled_boot_id") or "").strip()
                is_cold_boot = bool(fresh_last_boot) and current_boot_id != fresh_last_boot
                blocked_boot_id = fresh_last_boot if is_cold_boot else current_boot_id

                if is_cold_boot:
                    rr_cfg, rr_err = extract_valid_reboot_recovery(conn, current_host_id=current_host_id)
                    if rr_cfg is None or rr_err is not None:
                        return self._record_snapshot(
                            session_factory,
                            st,
                            state="ERROR" if rr_err else "STOPPED",
                            reason=rr_err or "REBOOT_RECOVERY_NOT_ENABLED",
                            now_mono=now_mono,
                            boot_id=blocked_boot_id,
                            host_id=current_host_id,
                        )
                    rr_auth = rr_cfg.get("authorized_at")
                    if is_restore_quarantine_blocking(db, authorized_at=rr_auth if type(rr_auth) is int else None):
                        return self._record_snapshot(
                            session_factory,
                            st,
                            state="STOPPED",
                            reason="RESTORE_QUARANTINE_ACTIVE",
                            now_mono=now_mono,
                            boot_id=blocked_boot_id,
                            host_id=current_host_id,
                        )

            self._sync_persisted_state(
                st,
                fresh_sup,
                fresh_poll,
                port=port,
                generation=gen,
                now_mono=now_mono,
                now_wall=now_wall,
            )
            if st.blocked_reason in ("NEEDS_QR", "WRONG_UIN"):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state=st.blocked_reason,
                    reason=st.blocked_reason,
                    now_mono=now_mono,
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                    persist=False,
                )
            if not is_cold_boot and self._has_active_same_boot_child(
                fresh_sup,
                port=port,
                generation=gen,
                current_boot_id=current_boot_id,
            ):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="CONFLICT",
                    reason="SAME_BOOT_CHILD_RUNNING",
                    now_mono=now_mono,
                    boot_id=current_boot_id,
                    host_id=current_host_id,
                    persist=False,
                )
            if is_cold_boot:
                if not fresh_same_binding or fresh_sup is None or not self._is_cold_boot_prior_clear(
                    fresh_sup,
                    last_clear_boot_id=st.last_clear_boot_id,
                    last_boot_id=fresh_last_boot,
                ):
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="ERROR",
                        reason="UNCLEAR_PRIOR_STATE",
                        now_mono=now_mono,
                        boot_id=blocked_boot_id,
                        host_id=current_host_id,
                    )

            self._prune_attempts(st.attempts, now_mono, st.attempt_epochs, now_wall)
            if len(st.attempts) >= MAX_ATTEMPTS_PER_WINDOW:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="RECOVERY_CAP_REACHED",
                    now_mono=now_mono,
                    cooldown_seconds=self._cap_cooldown(st.attempts, now_mono),
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )
            if now_mono < st.next_launch_mono:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="BACKOFF",
                    reason="RESTART_BACKOFF",
                    now_mono=now_mono,
                    cooldown_seconds=max(1, int(math.ceil(st.next_launch_mono - now_mono))),
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )

            try:
                lock_held = self._instance_lock_probe_fn(home)
                port_busy = self._port_probe_fn(port)
            except Exception:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="PORT_PROBE_FAILED",
                    now_mono=now_mono,
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )
            if not isinstance(lock_held, bool) or not isinstance(port_busy, bool):
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="PORT_PROBE_FAILED",
                    now_mono=now_mono,
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )
            if lock_held or port_busy:
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="CONFLICT",
                    reason="PORT_OR_HOME_IN_USE",
                    now_mono=now_mono,
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )

            child_env = build_managed_child_env(home, token=token, uin=uin)
            lookup_token = secrets.token_urlsafe(32)
            child_env["CTDOZLITE_LOOKUP_TOKEN"] = lookup_token
            reaction_token = secrets.token_urlsafe(32)
            child_env["CTDOZLITE_REACTION_TOKEN"] = reaction_token
            argv = [str(binary), "--mode", "host", "--api-only", "--api-port", str(port), "--data-dir", str(home)]

            st.attempts.append(now_mono)
            st.attempt_epochs.append(now_wall)
            try:
                proc = self._popen_fn(
                    argv,
                    cwd=home,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                self._prune_attempts(st.attempts, now_mono, st.attempt_epochs, now_wall)
                if len(st.attempts) >= MAX_ATTEMPTS_PER_WINDOW:
                    return self._record_snapshot(
                        session_factory,
                        st,
                        state="ERROR",
                        reason="RECOVERY_CAP_REACHED",
                        now_mono=now_mono,
                        cooldown_seconds=self._cap_cooldown(st.attempts, now_mono),
                        boot_id=blocked_boot_id,
                        host_id=current_host_id,
                    )
                delay_idx = min(len(st.attempts), len(BACKOFF_SCHEDULE_SECONDS) - 1)
                delay = BACKOFF_SCHEDULE_SECONDS[delay_idx]
                st.next_launch_mono = now_mono + delay
                st.next_launch_epoch = now_wall + int(math.ceil(delay)) if delay > 0 else 0
                return self._record_snapshot(
                    session_factory,
                    st,
                    state="ERROR",
                    reason="LAUNCH_FAILED",
                    now_mono=now_mono,
                    cooldown_seconds=int(math.ceil(delay)),
                    boot_id=blocked_boot_id,
                    host_id=current_host_id,
                )

            child = ManagedChild(
                conn_id=conn_id,
                account_id=account_id,
                uin=uin,
                port=port,
                home=home,
                process=proc,
                pid=int(getattr(proc, "pid", 0) or 0),
                started_mono=now_mono,
                started_epoch=now_wall,
                binding=binding,
                launch_id=uuid.uuid4().hex[:12],
                lookup_token=lookup_token,
                reaction_token=reaction_token,
            )
            still_valid = self._revalidate_binding_in_db(
                session_factory,
                binding,
                require_reboot_opt_in=is_cold_boot,
                current_host_id=current_host_id,
            )
            attached = False
            with self._lock:
                if still_valid and self._states.get(conn_id) is st and st.binding == binding:
                    st.child = child
                    attached = True
                elif self._states.get(conn_id) is st:
                    del self._states[conn_id]
            if not attached:
                self._terminate_child(child)
                return None
            if is_cold_boot:
                self._last_reboot_launch_mono = now_mono
                st.recovered_at = now_wall
                st.recovered_boot_id = current_boot_id
                st.recovery_mode = "REBOOT_AUTO"
            else:
                st.recovery_mode = st.recovery_mode or "NORMAL"
            # Persist pre-listen reservation while STILL holding file_lock + launch_mtx!
            return self._record_snapshot(
                session_factory,
                st,
                state="STARTING",
                reason="REBOOT_AUTO_STARTING" if is_cold_boot else "STARTING_UP",
                now_mono=now_mono,
                boot_id=current_boot_id,
                host_id=current_host_id,
                owner_instance_id=self._instance_id,
            )
        finally:
            self._launch_lock_release_fn(file_lock)
            launch_mtx.release()
