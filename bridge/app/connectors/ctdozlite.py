"""ctdozlite local REST connector (v0.1.8 text-only + version-gated v0.2.0+ file/read/unread APIs).

Only the fenced dispatch worker can send outbound messages or files.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import UTC
import hashlib
import json
import math
import os
import re
import secrets
import socket
import stat
import struct
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.config import REPO_ROOT, settings
from app.connectors.secrets_store import decrypt_secret, encrypt_secret
from app.core.engine import acquire_account_lock, is_stop_all_enabled, release_account_lock
from app.core.models import (
    Account,
    AccountLock,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    SyncState,
    utcnow,
)

SHA256 = "6bf13cab4b85e1be75e5966a5afa584b0c45d393fb9e740ae0c4f94d51c83fd6"
URL = "https://github.com/ctdoteam1110/ctdozlite/releases/download/v0.1.8/ctdozlite-0.1.8-portable-windows-x86_64.exe"
DESK_LOCAL_BINARIES = (
    REPO_ROOT / "desk" / "target" / "release" / "ctdozlite.exe",
    REPO_ROOT / "desk" / "target" / "release" / "citilap-desk.exe",
)
MAX_SEND_FILE_BYTES = 100 * 1024 * 1024
_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z._-]+)?$")
_THREAD_ID_RE = re.compile(r"(?:group_|g)?[1-9][0-9]{0,31}")
_MSG_ID_RE = re.compile(r"[1-9][0-9]{0,127}")
_UIN_RE = re.compile(r"[1-9][0-9]{0,23}")
_SENSITIVE_FILE_SUFFIXES = (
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
    ".log",
)
# Exact static pre-send validation error messages returned with HTTP 400 by
# desk/src/api_mcp.rs (lines 656-705 and 980-997) BEFORE chat::send_attachment runs.
# Line 1009 also returns HTTP 400 for post-upload/send chat::send_attachment errors,
# so HTTP 400 alone is NOT proof of pre-send rejection.
_PRE_SEND_FILE_400_ERRORS: frozenset[str] = frozenset({
    "Missing required argument: to_id",
    "Missing required argument: file_path",
    "Chức năng gửi tệp qua MCP đang tắt: đặt biến môi trường CTDOZLITE_MCP_FILE_ROOTS là thư mục được phép gửi",
    "Đường dẫn tệp phải là đường dẫn tuyệt đối",
    "Tên tệp không hợp lệ",
    "Không tìm thấy tệp cần gửi",
    "Không đọc được tệp cần gửi",
    "Đường dẫn không phải là tệp",
    "Không được phép gửi tệp nhạy cảm (phiên đăng nhập, cơ sở dữ liệu, cookie, khóa, nhật ký)",
    "Tệp rỗng (0 byte)",
    "Tệp vượt giới hạn 100 MB cho gửi qua MCP",
    "Tệp nằm ngoài thư mục được phép gửi (CTDOZLITE_MCP_FILE_ROOTS)",
    "Chưa đăng nhập phiên Zalo",
})


class NativeError(RuntimeError):
    pass


def parse_version_tuple(raw: Any) -> tuple[int, int, int] | None:
    """Parse a semantic version string such as '0.2.0-beta' into (major, minor, patch)."""
    if not isinstance(raw, str):
        return None
    match = _VERSION_RE.fullmatch(raw.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _status_version_meta(status: dict[str, Any]) -> dict[str, Any]:
    raw_ver = status.get("version")
    api_version = raw_ver.strip() if isinstance(raw_ver, str) else ""
    parsed = parse_version_tuple(api_version)
    return {
        "api_version": api_version,
        "supports_v2_api": bool(parsed is not None and parsed >= (0, 2, 0)),
    }


def _safe_meta_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def supports_v2_api(conn_or_meta: Any) -> bool:
    """Return True only when status reported version >= (0, 2, 0) (fail-closed otherwise)."""
    if conn_or_meta is None:
        return False
    if isinstance(conn_or_meta, (dict, str)):
        meta = _safe_meta_dict(conn_or_meta)
    elif hasattr(conn_or_meta, "meta_json"):
        if hasattr(conn_or_meta, "connector_type") and getattr(conn_or_meta, "connector_type") != "zalo_ctdozlite":
            return False
        meta = _safe_meta_dict(getattr(conn_or_meta, "meta_json", None))
    else:
        return False
    ver = parse_version_tuple(meta.get("api_version") or meta.get("version"))
    if ver is None or ver < (0, 2, 0):
        return False
    if "supports_v2_api" in meta and meta["supports_v2_api"] is not True:
        return False
    return True


def _is_confirmed_pre_send_file_400(err_msg: str) -> bool:
    return err_msg in _PRE_SEND_FILE_400_ERRORS or err_msg.startswith("wrong_thread:")


def _is_sensitive_filename(name: str) -> bool:
    lower = name.lower()
    return (
        lower.startswith("session.json")
        or lower.startswith("app_settings")
        or "cookie" in lower
        or "session_vault" in lower
        or any(lower.endswith(suffix) for suffix in _SENSITIVE_FILE_SUFFIXES)
    )


def allowed_file_roots() -> list[Path]:
    """Return resolved media/spec-card storage roots safe to expose to CTDOZLITE_MCP_FILE_ROOTS."""
    from app.autosale import inbox_pro

    candidates = (
        settings.media_cache_dir,
        settings.spec_cards_dir,
        inbox_pro.get_media_library_dir(),
    )
    repo_root = REPO_ROOT.resolve(strict=False)
    repo_data = (REPO_ROOT / "data").resolve(strict=False)
    forbidden: list[Path] = []
    for attr in ("connectors_state_dir", "profiles_base_dir", "brains_dir"):
        raw_secret = str(getattr(settings, attr, "") or "").strip()
        if raw_secret:
            forbidden.append(Path(raw_secret).resolve(strict=False))
    raw_connectors = str(settings.connectors_state_dir or "").strip()
    if raw_connectors:
        forbidden.append((Path(raw_connectors) / "ctdozlite").resolve(strict=False))

    roots: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        if not raw or not str(raw).strip():
            continue
        cand = Path(raw).resolve(strict=False)
        if cand == cand.parent:
            continue
        if cand == repo_root or repo_root.is_relative_to(cand) or cand == repo_data:
            continue
        if any(cand == f or cand.is_relative_to(f) or f.is_relative_to(cand) for f in forbidden):
            continue
        key = os.path.normcase(str(cand))
        if key not in seen:
            seen.add(key)
            roots.append(cand)
    return roots


def _validate_send_file_path(file_path: str | Path) -> Path | None:
    """Validate file path strictly before any HTTP call; return resolved path or None."""
    raw_str = str(file_path or "").strip()
    if not raw_str:
        return None
    requested = Path(raw_str)
    if (
        not requested.name
        or ":" in requested.name
        or any(":" in part for part in requested.parts[1:])
        or _is_sensitive_filename(requested.name)
    ):
        return None
    try:
        resolved = requested.resolve(strict=True)
        st = resolved.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_SEND_FILE_BYTES:
        return None
    if not resolved.name or ":" in resolved.name or _is_sensitive_filename(resolved.name):
        return None
    roots = allowed_file_roots()
    if not any(resolved != root and resolved.is_relative_to(root) for root in roots):
        return None
    return resolved


def _home(port: int) -> Path:
    if not 17890 <= port <= 17909:
        raise NativeError("Cổng ctdozlite không hợp lệ.")
    return Path(settings.connectors_state_dir) / "ctdozlite" / str(port)


def is_zalo_relay_mode_account(db: Session, account_id: str) -> bool:
    """Return True when an enabled `zalo_ctdozlite` connection on `account_id` explicitly has `relay_mode=True`."""
    from app.connectors.zalo_ownership import parse_strict_meta_json, parse_strict_relay_mode

    if not account_id:
        return False
    conns = (
        db.query(ExternalConnection)
        .filter(
            ExternalConnection.account_id == account_id,
            ExternalConnection.connector_type == "zalo_ctdozlite",
            ExternalConnection.enabled.is_(True),
        )
        .all()
    )
    for conn in conns:
        meta, meta_err = parse_strict_meta_json(conn.meta_json)
        if meta_err is not None or meta is None:
            continue
        relay_mode, relay_err = parse_strict_relay_mode(meta)
        if relay_err is None and relay_mode is True:
            return True
    return False


def resolve_desk_binary(home: Path) -> tuple[Path, bool]:
    """Prefer newest locally built CitiLap Desk fork binary when present; otherwise use pinned upstream v0.1.8."""
    existing: list[tuple[int, Path]] = []
    for candidate in DESK_LOCAL_BINARIES:
        if candidate.is_file():
            try:
                mtime_ns = candidate.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            existing.append((mtime_ns, candidate))
    if existing:
        existing.sort(key=lambda pair: pair[0], reverse=True)
        return existing[0][1], True
    return home.parent / "ctdozlite-0.1.8.exe", False


_ASFW_ANY = 0xFFFFFFFF
_SW_RESTORE = 9
_TCP_TABLE_OWNER_PID_LISTENER = 3
_MIB_TCP_STATE_LISTEN = 2
_AF_INET = 2
_LOOPBACK_IPV4_NET = 0x0100007F
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_GW_OWNER = 4
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_ALLOWED_DESK_BIN_PREFIXES = ("ctdozlite", "citilap-desk")
_EXCLUDED_WINDOW_CLASSES = frozenset({
    "ime",
    "msctfime ui",
    "cicmarshalwndclass",
    "olemainthreadwndclass",
    "workerw",
    "tooltips_class32",
})
_EXCLUDED_WINDOW_TITLES = frozenset({
    "default ime",
    "msctfime ui",
    "ctfmon",
    "cicmarshalwnd",
    "olemainthreadwndname",
})


def _load_win_dll(name: str) -> Any | None:
    if os.name != "nt":
        return None
    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        return None
    return win_dll_cls(name)


def _allow_set_foreground_window() -> None:
    if os.name != "nt":
        return
    try:
        user32 = _load_win_dll("user32")
        if user32 is not None:
            user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
            user32.AllowSetForegroundWindow.restype = wintypes.BOOL
            user32.AllowSetForegroundWindow(_ASFW_ANY)
    except Exception:
        pass


def _find_loopback_listener_pid(port: int) -> int | None:
    if os.name != "nt":
        return None
    try:
        iphlpapi = _load_win_dll("iphlpapi")
        if iphlpapi is None:
            return None
        get_table = iphlpapi.GetExtendedTcpTable
        get_table.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
            wintypes.ULONG,
            ctypes.c_int,
            wintypes.ULONG,
        ]
        get_table.restype = wintypes.DWORD
        size = wintypes.DWORD(0)
        # First call retrieves required buffer size (returns ERROR_INSUFFICIENT_BUFFER = 122).
        get_table(None, ctypes.byref(size), False, _AF_INET, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        rc = get_table(buf, ctypes.byref(size), False, _AF_INET, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc != 0:
            return None
        count = struct.unpack_from("<I", buf.raw, 0)[0]
        row_size = 24
        max_rows = max(0, (len(buf.raw) - 4) // row_size)
        for i in range(min(count, max_rows)):
            state, local_addr, local_port_raw, _remote_addr, _remote_port, pid = struct.unpack_from(
                "<6I", buf.raw, 4 + i * row_size
            )
            local_port = socket.ntohs(local_port_raw & 0xFFFF)
            if (
                state == _MIB_TCP_STATE_LISTEN
                and local_addr == _LOOPBACK_IPV4_NET
                and local_port == port
                and pid > 0
            ):
                return int(pid)
    except Exception:
        return None
    return None


def _process_image_basename(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    handle = None
    kernel32 = None
    try:
        kernel32 = _load_win_dll("kernel32")
        if kernel32 is None:
            return ""
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
        if not ok:
            return ""
        return Path(buf.value).name.lower()
    except Exception:
        return ""
    finally:
        if handle and kernel32 is not None:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _focus_window_for_pid(target_pid: int) -> bool:
    if os.name != "nt" or target_pid <= 0:
        return False
    try:
        user32 = _load_win_dll("user32")
        winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
        if user32 is None or winfunctype is None:
            return False
        enum_proc_type = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
        user32.GetWindow.restype = wintypes.HWND
        get_window_long = getattr(user32, "GetWindowLongPtrW", None)
        if get_window_long is not None:
            get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
            get_window_long.restype = ctypes.c_ssize_t
        else:
            get_window_long = user32.GetWindowLongW
            get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
            get_window_long.restype = wintypes.LONG
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        pid_candidates: list[tuple[int, int]] = []

        def _enum_cb(hwnd: Any, _lparam: Any) -> bool:
            win_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) != target_pid:
                return True
            if user32.GetWindow(hwnd, _GW_OWNER):
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            cls_len = user32.GetClassNameW(hwnd, cls_buf, 256)
            cls_low = cls_buf.value[:cls_len].strip().lower() if cls_len > 0 else ""
            if cls_low in _EXCLUDED_WINDOW_CLASSES or "ime" in cls_low or "notificationarea" in cls_low:
                return True
            title_len = user32.GetWindowTextLengthW(hwnd)
            if title_len <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(title_len + 1)
            user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
            low_title = title_buf.value.strip().lower()
            if not low_title or low_title in _EXCLUDED_WINDOW_TITLES:
                return True
            has_app_title = ("ctdozlite" in low_title) or ("citilap desk" in low_title)
            ex_style = int(get_window_long(hwnd, _GWL_EXSTYLE) or 0)
            # The native Winit main window also uses WS_EX_TOOLWINDOW on Windows.
            if (ex_style & _WS_EX_TOOLWINDOW) and not (cls_low == "window class" and has_app_title):
                return True
            is_visible = bool(user32.IsWindowVisible(hwnd))
            is_iconic = bool(user32.IsIconic(hwnd))
            if not is_visible and not is_iconic and not has_app_title:
                return True
            if has_app_title and (is_visible or is_iconic):
                score = 3
            elif has_app_title:
                score = 2
            else:
                score = 1
            pid_candidates.append((score, int(hwnd)))
            return True

        cb = enum_proc_type(_enum_cb)
        user32.EnumWindows(cb, 0)
        if not pid_candidates:
            return False
        pid_candidates.sort(key=lambda item: item[0], reverse=True)
        hwnd = wintypes.HWND(pid_candidates[0][1])
        user32.AllowSetForegroundWindow(_ASFW_ANY)
        if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _focus_existing_ctdozlite_window(port: int) -> bool:
    if settings.offline_test_mode or os.name != "nt":
        return False
    headers: dict[str, str] = {}
    try:
        key_file = _home(port) / "api.key"
        if key_file.is_file():
            tok = decrypt_secret(key_file.read_text("ascii"))
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
    except Exception:
        pass
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}/api/v1/",
            trust_env=False,
            follow_redirects=False,
            headers=headers,
            timeout=1.0,
        ) as client:
            resp = client.get("status")
        if resp.status_code == 200:
            data = resp.json()
            if not (isinstance(data, dict) and data.get("app") == "ctdozlite"):
                return False
        elif resp.status_code not in (401, 403):
            return False
    except (httpx.HTTPError, OSError, ValueError, RuntimeError):
        return False
    target_pid = _find_loopback_listener_pid(port)
    if target_pid is None:
        return False
    proc_name = _process_image_basename(target_pid)
    if not proc_name or not proc_name.startswith(_ALLOWED_DESK_BIN_PREFIXES):
        return False
    return _focus_window_for_pid(target_pid)


_DEFAULT_BRIDGE_URL = "http://127.0.0.1:8080"


def _clean_bridge_url(raw_url: str | None, native_token: str = "") -> str:
    candidate = (raw_url or "").strip().rstrip("/") or _DEFAULT_BRIDGE_URL
    tokens = (settings.admin_api_token.strip(), native_token)
    try:
        parsed = urlsplit(candidate)
        if (
            parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port == 0
            or parsed.username is not None or "%" in parsed.netloc
            or any(c in candidate for c in "?#\\")
            or not candidate.isprintable() or any(c.isspace() for c in candidate)
            or any(t and (t in candidate or t in unquote(candidate)) for t in tokens)
        ):
            raise ValueError
    except ValueError:
        raise NativeError("Địa chỉ Bridge không hợp lệ.") from None
    return candidate


def _write_local_desk_config(home: Path, bridge_url: str) -> os.stat_result | None:
    """Create non-secret defaults once. Existing config belongs to the user."""
    clean_url = _clean_bridge_url(bridge_url)
    cfg_path = home / "citilap_desk_config.json"
    if home.is_symlink() or home.is_junction() or cfg_path.is_symlink():
        return None

    try:
        home.mkdir(parents=True, exist_ok=True)
        # Set permissions on creation. A later chmod could follow a swapped symlink.
        fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            payload = {"base_url": clean_url, "sender_name": "Sale CitiLap"}
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.flush()
            created = os.fstat(output.fileno())
        # Windows finalizes the write timestamp when the handle closes.
        saved = cfg_path.lstat()
        return saved if os.path.samestat(saved, created) else None
    except OSError:
        return None


def start(port: int, *, bridge_url: str = _DEFAULT_BRIDGE_URL) -> bool:
    if settings.offline_test_mode or os.name != "nt":
        raise NativeError("Cần chạy trên máy Windows của CitiLap.")
    from app.connectors import ctdozlite_supervisor as _sup

    home = _home(port)
    if _focus_existing_ctdozlite_window(port):
        return False
    launch_mtx = _sup.get_shared_launch_mutex(home, port)
    if not launch_mtx.acquire(blocking=False):
        raise NativeError("Đang có tiến trình khác khởi chạy cùng cổng/thư mục ctdozlite. Vui lòng thử lại.")
    file_lock = None
    try:
        home = _sup.validate_safe_home(port)
        file_lock = _sup._acquire_launch_file_lock(home)
        if file_lock is None:
            raise NativeError("Đang có tiến trình khác khởi chạy cùng cổng/thư mục ctdozlite. Vui lòng thử lại.")
        try:
            lock_held = _sup._is_desk_instance_lock_held(home)
            port_busy = _sup._is_loopback_port_listening(port)
        except NativeError:
            raise
        except Exception as exc:
            raise NativeError("Không thể xác minh trạng thái cổng hoặc thư mục ctdozlite.") from exc
        if not isinstance(lock_held, bool) or not isinstance(port_busy, bool):
            raise NativeError("Không thể xác minh trạng thái cổng hoặc thư mục ctdozlite.")
        if lock_held or port_busy:
            if _focus_existing_ctdozlite_window(port):
                return False
            raise NativeError(
                "Cổng hoặc thư mục dữ liệu đang được tiến trình nền quản lý hoặc ứng dụng khác sử dụng. "
                "Hãy tắt giám sát nền trước khi mở cửa sổ GUI."
            )
        home.mkdir(parents=True, exist_ok=True)
        binary, is_local_desk_fork = resolve_desk_binary(home)
        if not is_local_desk_fork:
            if not binary.exists():
                response = httpx.get(URL, follow_redirects=True, timeout=60)
                response.raise_for_status()
                if hashlib.sha256(response.content).hexdigest() != SHA256:
                    raise NativeError("Bản tải về sai SHA-256.")
                with binary.open("xb") as output:
                    output.write(response.content)
            if hashlib.sha256(binary.read_bytes()).hexdigest() != SHA256:
                raise NativeError("Sai SHA-256 ctdozlite v0.1.8.")
        key = home / "api.key"
        if not key.exists():
            with key.open("x", encoding="ascii") as f:
                f.write(encrypt_secret(secrets.token_urlsafe(32)))
        # Keep Bridge keys and DB credentials out of the upstream desktop process;
        # only pass CITILAP_BRIDGE_* and CTDOZLITE_MCP_FILE_ROOTS to our locally built CitiLap Desk fork binary.
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "PATH", "USERPROFILE", "USERNAME",
                   "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "COMSPEC", "HOMEDRIVE", "HOMEPATH"}
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        child_env = dict(env, CTDOZLITE_API_TOKEN=_token(port))
        created_cfg: os.stat_result | None = None
        if is_local_desk_fork:
            clean_bridge_url = _clean_bridge_url(bridge_url, child_env["CTDOZLITE_API_TOKEN"])
            child_env["CITILAP_BRIDGE_URL"] = clean_bridge_url
            admin_tok = settings.admin_api_token.strip()
            if admin_tok:
                child_env["CITILAP_BRIDGE_TOKEN"] = admin_tok
            home_resolved = home.resolve(strict=False)
            roots = [
                p for p in allowed_file_roots()
                if not home_resolved.is_relative_to(p) and not p.is_relative_to(home_resolved)
            ]
            if roots:
                child_env["CTDOZLITE_MCP_FILE_ROOTS"] = os.pathsep.join(str(p) for p in roots)
            created_cfg = _write_local_desk_config(home, clean_bridge_url)
        _allow_set_foreground_window()
        launch_argv = [str(binary)]
        if is_local_desk_fork:
            launch_argv.extend(["--mode", "host"])
        launch_argv.extend(["--gui", "--api-port", str(port), "--data-dir", str(home)])
        try:
            subprocess.Popen(
                launch_argv,
                cwd=home, env=child_env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            if created_cfg is not None:
                try:
                    cfg_path = home / "citilap_desk_config.json"
                    current = cfg_path.lstat()
                    if (
                        stat.S_ISREG(current.st_mode) and os.path.samestat(current, created_cfg)
                        and current.st_size == created_cfg.st_size
                        and current.st_mtime_ns == created_cfg.st_mtime_ns
                    ):
                        cfg_path.unlink()
                except OSError:
                    pass
            raise
        return True
    finally:
        _sup._release_launch_file_lock(file_lock)
        launch_mtx.release()


def _token(port: int) -> str:
    key = _home(port) / "api.key"
    token = decrypt_secret(key.read_text("ascii")) if key.is_file() else ""
    if not token:
        raise NativeError("Mở ứng dụng ctdozlite từ CitiLap trước.")
    return token


def _client(port: int) -> httpx.Client:
    if settings.offline_test_mode:
        raise NativeError("Đang chạy ngoại tuyến.")
    return httpx.Client(
        base_url=f"http://127.0.0.1:{port}/api/v1/", trust_env=False, follow_redirects=False,
        headers={"Authorization": f"Bearer {_token(port)}"}, timeout=8,
    )


def _json(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("error") or data.get("ok") is False:
        raise NativeError("Phản hồi ctdozlite không hợp lệ.")
    return data


def _is_valid_uin(raw: Any) -> bool:
    return isinstance(raw, str) and bool(_UIN_RE.fullmatch(raw))


class SessionProblem(NativeError):
    pass


def _identity(client: httpx.Client, expected: str = "") -> dict[str, Any]:
    if expected and not _is_valid_uin(expected):
        raise NativeError("Chưa đăng nhập hoặc sai tài khoản ctdozlite.")
    data = _json(client.get("status"))
    uin = data.get("uin")
    managed_state = data.get("managed_state")
    if data.get("app") == "ctdozlite":
        if data.get("managed_mode") is True and (
            not isinstance(managed_state, str)
            or managed_state not in ("STARTING", "CONNECTED", "NEEDS_QR", "WRONG_UIN", "ERROR")
        ):
            raise NativeError("Phản hồi trạng thái quản lý ctdozlite không hợp lệ.")
        if expected:
            if managed_state == "NEEDS_QR" or data.get("logged_in") is False:
                raise SessionProblem("NEEDS_QR")
            if managed_state == "WRONG_UIN" or (
                data.get("logged_in") is True and _is_valid_uin(uin) and uin != expected
            ):
                raise SessionProblem("WRONG_UIN")
            if data.get("managed_mode") is True and managed_state == "ERROR":
                raise NativeError("Tiến trình quản lý ctdozlite đang ở trạng thái lỗi.")
    if (data.get("app") != "ctdozlite" or data.get("logged_in") is not True
            or not _is_valid_uin(uin)
            or (expected and uin != expected)):
        raise NativeError("Chưa đăng nhập hoặc sai tài khoản ctdozlite.")
    return data


def consolidate_orphan_zalo_threads(
    db: Session,
    conn: ExternalConnection,
    *,
    only_thread_id: str = "",
) -> int:
    """Migrate or merge orphaned `zalo:<old_conn_id>:<tid>` threads on `conn.account_id` into `conn.id`."""
    from app.core.message_semantics import upsert_conversation_context
    from app.core.models import (
        ConversationInboxState,
        ConversationInternalNote,
        ConversationTagAssignment,
        Message,
        Task,
        TaskStatus,
    )

    if not conn or not conn.id or not conn.account_id:
        return 0
    clean_only = (only_thread_id or "").strip()
    same_account_convs = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.ZALO.value,
            Conversation.account_id == conn.account_id,
        )
        .order_by(Conversation.created_at.asc(), Conversation.id.asc())
        .all()
    )
    canonical_by_tid: dict[str, Conversation] = {}
    orphans_by_tid: dict[str, list[Conversation]] = {}
    for cand in same_account_convs:
        parts = (cand.external_thread_id or "").split(":", 2)
        if len(parts) != 3 or parts[0] != "zalo":
            continue
        cid_ref, raw_tid = parts[1].strip(), parts[2].strip()
        if not raw_tid or (clean_only and raw_tid != clean_only):
            continue
        if cid_ref == conn.id:
            canonical_by_tid[raw_tid] = cand
            continue
        old_conn = db.get(ExternalConnection, cid_ref)
        if old_conn is None or (
            not old_conn.enabled
            and old_conn.connector_type in ("zalo_personal", "zalo_ctdozlite")
            and (
                old_conn.account_id == conn.account_id
                or (conn.external_id and old_conn.external_id == conn.external_id)
            )
        ):
            orphans_by_tid.setdefault(raw_tid, []).append(cand)

    consolidated = 0
    for raw_tid, orphan_list in orphans_by_tid.items():
        if not orphan_list:
            continue
        target = canonical_by_tid.get(raw_tid)
        remaining_orphans = list(orphan_list)
        if target is None:
            primary = remaining_orphans.pop(0)
            try:
                with db.begin_nested():
                    primary.external_thread_id = f"zalo:{conn.id}:{raw_tid}"
                    if not primary.source_tag or primary.source_tag.startswith("src:zalo:"):
                        primary.source_tag = f"src:zalo:{conn.id}"
                    db.flush()
                target = primary
                canonical_by_tid[raw_tid] = target
                consolidated += 1
            except IntegrityError:
                db.expire(primary)
                target = (
                    db.query(Conversation)
                    .filter(
                        Conversation.channel_type == ChannelType.ZALO.value,
                        Conversation.account_id == conn.account_id,
                        Conversation.external_thread_id == f"zalo:{conn.id}:{raw_tid}",
                    )
                    .first()
                )
                if target is None:
                    continue
                canonical_by_tid[raw_tid] = target

        existing_ctx = db.get(ConversationContext, target.id)
        is_grp = (existing_ctx.peer_kind == "GROUP") if existing_ctx else (not raw_tid.isdigit())
        if existing_ctx is None or existing_ctx.provider != "ctdozlite":
            upsert_conversation_context(
                db,
                conversation_id=target.id,
                peer_kind="GROUP" if is_grp else "PERSON",
                thread_type="group" if is_grp else "user",
                native_thread_id=raw_tid,
                display_name=(target.customer_name or raw_tid)[:256],
                provider="ctdozlite",
                evidence={"threadType": "group" if is_grp else "user", "threadName": target.customer_name or ""},
            )
            db.flush()

        for dup in remaining_orphans:
            has_live_task = (
                db.query(Task.id)
                .filter(
                    Task.conversation_id == dup.id,
                    Task.status == TaskStatus.SENDING.value,
                )
                .first()
                is not None
            )
            if has_live_task:
                continue
            if (
                dup.customer_name
                and (not target.customer_name or target.customer_name == raw_tid)
                and dup.customer_name != raw_tid
            ):
                target.customer_name = dup.customer_name
            target_ext_mids = {
                m.external_msg_id
                for m in db.query(Message).filter(Message.conversation_id == target.id).all()
                if m.external_msg_id
            }
            for m_row in db.query(Message).filter(Message.conversation_id == dup.id).all():
                if m_row.external_msg_id and m_row.external_msg_id in target_ext_mids:
                    db.delete(m_row)
                else:
                    m_row.conversation_id = target.id
                    if m_row.external_msg_id:
                        target_ext_mids.add(m_row.external_msg_id)
            target_tags = {
                t.tag_key
                for t in db.query(ConversationTagAssignment)
                .filter(ConversationTagAssignment.conversation_id == target.id)
                .all()
            }
            for t_row in (
                db.query(ConversationTagAssignment)
                .filter(ConversationTagAssignment.conversation_id == dup.id)
                .all()
            ):
                if t_row.tag_key in target_tags:
                    db.delete(t_row)
                else:
                    t_row.conversation_id = target.id
                    target_tags.add(t_row.tag_key)
            for n_row in (
                db.query(ConversationInternalNote)
                .filter(ConversationInternalNote.conversation_id == dup.id)
                .all()
            ):
                n_row.conversation_id = target.id
            for tsk_row in db.query(Task).filter(Task.conversation_id == dup.id).all():
                tsk_row.conversation_id = target.id
            dup_ctx = db.get(ConversationContext, dup.id)
            if dup_ctx is not None:
                db.delete(dup_ctx)
            dup_ist = db.get(ConversationInboxState, dup.id)
            if dup_ist is not None:
                db.delete(dup_ist)
            db.flush()
            db.delete(dup)
            db.flush()
            consolidated += 1

    return consolidated


def bind(db: Session, port: int, readonly: bool = False) -> str:
    from app.connectors.zalo_mcp import _ensure_zalo_sale_account

    del readonly  # Read-only mode removed for Sale chat connectors; safety is enforced by STOP_ALL & Account status.
    with _client(port) as client:
        status = _identity(client)
    uid = status["uin"]
    lock_zalo_registry(db)
    ver_meta = _status_version_meta(status)
    label = str(status.get("display_name") or uid)[:100]
    row = db.query(ExternalConnection).filter(
        ExternalConnection.connector_type.in_(("zalo_ctdozlite", "zalo_personal")),
        ExternalConnection.external_id == uid,
    ).with_for_update().one_or_none()
    if row and row.connector_type == "zalo_personal" and row.enabled:
        raise NativeError("Tắt kết nối Zalo cũ trước khi chuyển.")
    if row and _safe_meta_dict(row.meta_json).get("relay_mode") is True:
        raise PortConflict("UIN đang dùng Relay. Kiểm tra kết nối trước khi liên kết cục bộ.")
    if row is None or row.enabled:
        ensure_local_port_available(db, port, row)
    if row is None:
        acc = _ensure_zalo_sale_account(db, own_id=uid, label=label)
        row = ExternalConnection(
            id=f"conn_ctdo_{uid}", connector_type="zalo_ctdozlite", label=label,
            account_id=acc.id, external_id=uid, perm_level="full",
            enabled=True, status="CONNECTED", created_at=utcnow(), updated_at=utcnow(),
        )
        db.add(row)
    if row.account_id != f"acc_zalo_{uid}":
        raise NativeError("Sai liên kết tài khoản Zalo.")
    meta = _safe_meta_dict(row.meta_json)
    if row.connector_type == "zalo_personal":
        meta["legacy_home"] = row.home_dir
        meta["legacy_perm"] = row.perm_level
    managed = meta.get("managed_supervisor")
    if isinstance(managed, dict) and (
        managed.get("connection_id") != row.id
        or managed.get("account_id") != row.account_id
        or managed.get("uin") != uid
        or managed.get("port") != port
    ):
        meta.pop("managed_supervisor", None)
    row.home_dir = None
    row.meta_json = json.dumps({**meta, "api_port": port, **ver_meta})
    row.connector_type = "zalo_ctdozlite"
    row.perm_level = "full"
    row.last_synced_at = None
    row.updated_at = utcnow()
    if row.enabled:
        acc_row = db.get(Account, row.account_id)
        if acc_row is not None and acc_row.status == AccountStatus.PAUSED.value and not acc_row.stop_flag:
            acc_row.status = AccountStatus.ACTIVE.value
        consolidate_orphan_zalo_threads(db, row)
    db.commit()
    return row.id


class PortConflict(NativeError):
    pass


def lock_zalo_registry(db: Session) -> None:
    # Empty slots have no row to lock. Serialize these rare writes until commit.
    from sqlalchemy import text

    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(17890, 17909)"))
    elif dialect == "sqlite":
        db.execute(text("UPDATE external_connections SET enabled = enabled WHERE 0"))


def local_ports(db: Session, exclude: ExternalConnection | None = None) -> list[int]:
    ports = []
    for cid, raw in db.query(ExternalConnection.id, ExternalConnection.meta_json).filter(
        ExternalConnection.connector_type == "zalo_ctdozlite", ExternalConnection.enabled.is_(True)
    ).order_by(ExternalConnection.updated_at.desc(), ExternalConnection.id):
        meta = _safe_meta_dict(raw)
        if (exclude and cid == exclude.id) or meta.get("relay_mode") is True:
            continue
        port = meta.get("api_port")
        if isinstance(port, int) and 17890 <= port <= 17909:
            ports.append(port)
    return ports


def ensure_local_port_available(db: Session, port: Any, row: ExternalConnection | None) -> None:
    if not isinstance(port, int) or not 17890 <= port <= 17909:
        raise PortConflict("Cổng ctdozlite không hợp lệ.")
    if port in local_ports(db, row):
        raise PortConflict(f"Cổng {port} đã có Zalo khác sử dụng. Chọn cổng khác trên Mini PC.")


def _extract_native_message_fields(msg: dict[str, Any]) -> dict[str, Any]:
    """Extract safe normalized media, attachment, location, quote, alias, P1, type, and text fields."""
    from app.connectors.meta_graph import sanitize_safe_https_attachment_url
    from app.core.message_parity import (
        extract_cli_msg_id,
        extract_p1_message_metadata,
        extract_reply_preview_from_payload,
        extract_reply_ref_from_payload,
    )

    raw_json_val = msg.get("raw_json")
    raw: dict[str, Any] = {}
    if isinstance(raw_json_val, dict):
        raw = raw_json_val
    elif isinstance(raw_json_val, str) and raw_json_val and len(raw_json_val) <= 65536:
        try:
            parsed = json.loads(raw_json_val)
            if isinstance(parsed, dict):
                raw = parsed
        except ValueError:
            raw = {}

    vanished = raw.get("vanished") is True
    cli_msg_id = extract_cli_msg_id(msg, raw)
    reply_to_id = extract_reply_ref_from_payload(msg, raw)
    p1_meta = extract_p1_message_metadata(msg, raw)
    if vanished:
        p1_meta["is_recalled"] = True
    reply_to_preview = (
        None
        if (vanished or p1_meta.get("is_recalled") is True)
        else extract_reply_preview_from_payload(msg, raw)
    )

    raw_msg_type = str(msg.get("msgType") or msg.get("msg_type") or "").strip()[:64]
    raw_type_low = raw_msg_type.lower()

    def _safe_url(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            return ""
        return sanitize_safe_https_attachment_url(value.strip()) or ""

    photo = ""
    thumbnail_url = ""
    text_link_url = ""
    text_link_title = ""
    attachments: list[dict[str, Any]] = []
    seen_att_urls: set[str] = set()
    location_content: dict[str, Any] | None = None

    link_url = _safe_url(raw.get("link_url"))
    link_thumb = _safe_url(raw.get("link_thumb"))
    photo_orig = _safe_url(raw.get("photo_original_url"))
    link_src_low = str(raw.get("link_src") or "").strip().lower()
    link_name = str(raw.get("link_title") or raw.get("link_desc") or "").strip()[:160]
    explicit_image_url = ""
    for img_cand in (msg.get("imageUrl"), msg.get("image_url"), msg.get("photoUrl")):
        safe_u = _safe_url(img_cand)
        if safe_u:
            explicit_image_url = safe_u
            break

    is_voice = (
        "voice" in raw_type_low
        or "audio" in raw_type_low
        or "thoại" in link_src_low
        or "voice" in link_src_low
    )
    is_video = (not is_voice) and (
        "video" in raw_type_low
        or "video" in link_src_low
        or (
            bool(link_url)
            and any(p in link_url.lower() for p in ("/video/", ".mp4", "video-", ".dlmd.me"))
        )
    )
    is_file = (not is_voice and not is_video) and ("file" in raw_type_low or "doc" in raw_type_low)
    is_location = "location" in raw_type_low or isinstance(raw.get("location"), dict)
    is_sticker = "sticker" in raw_type_low or raw.get("stickerId") is not None
    is_photo_type = (
        not is_voice
        and not is_video
        and not is_file
        and not is_location
        and not is_sticker
        and (
            any(k in raw_type_low for k in ("photo", "image", "gif"))
            or "hình ảnh" in link_src_low
            or bool(photo_orig)
            or bool(explicit_image_url)
        )
    )
    is_link = (
        not is_voice
        and not is_video
        and not is_file
        and not is_location
        and not is_sticker
        and not is_photo_type
        and (
            "recommended" in raw_type_low
            or "link" in raw_type_low
            or "webcontent" in raw_type_low
            or (bool(link_url) and raw_type_low in ("", "webchat", "chat.text"))
        )
    )

    if not vanished:
        if is_photo_type:
            for cand_url in (explicit_image_url, photo_orig, link_url, link_thumb):
                if cand_url:
                    photo = cand_url
                    seen_att_urls.add(photo)
                    break
            if link_thumb and link_thumb != photo:
                thumbnail_url = link_thumb
                seen_att_urls.add(thumbnail_url)
        elif is_voice:
            media_url = link_url or explicit_image_url
            if media_url and media_url not in seen_att_urls:
                att_entry_v: dict[str, Any] = {"type": "audio", "url": media_url}
                if link_name:
                    att_entry_v["name"] = link_name[:120]
                attachments.append(att_entry_v)
                seen_att_urls.add(media_url)
        elif is_video:
            media_url = link_url or explicit_image_url
            if media_url and media_url not in seen_att_urls:
                att_entry_vid: dict[str, Any] = {"type": "video", "url": media_url}
                if link_name:
                    att_entry_vid["name"] = link_name[:120]
                attachments.append(att_entry_vid)
                seen_att_urls.add(media_url)
            if link_thumb and link_thumb != media_url:
                thumbnail_url = link_thumb
                seen_att_urls.add(thumbnail_url)
        elif is_file:
            media_url = link_url or explicit_image_url
            if media_url and media_url not in seen_att_urls:
                att_entry_f: dict[str, Any] = {"type": "file", "url": media_url}
                if link_name:
                    att_entry_f["name"] = link_name[:120]
                attachments.append(att_entry_f)
                seen_att_urls.add(media_url)
            if link_thumb and link_thumb != media_url:
                thumbnail_url = link_thumb
                seen_att_urls.add(thumbnail_url)
        elif is_link:
            if link_url:
                text_link_url = link_url
                text_link_title = link_name
                seen_att_urls.add(link_url)
            if link_thumb and link_thumb != link_url:
                thumbnail_url = link_thumb
                seen_att_urls.add(thumbnail_url)
        elif is_location:
            loc = raw.get("location")
            if isinstance(loc, dict):
                lat = loc.get("lat")
                lon = loc.get("lon") if loc.get("lon") is not None else loc.get("lng")
                valid_coords = (
                    not isinstance(lat, bool)
                    and not isinstance(lon, bool)
                    and isinstance(lat, (int, float))
                    and isinstance(lon, (int, float))
                    and math.isfinite(lat)
                    and math.isfinite(lon)
                    and -90.0 <= float(lat) <= 90.0
                    and -180.0 <= float(lon) <= 180.0
                    and (float(lat), float(lon)) != (0.0, 0.0)
                )
                params: dict[str, Any] = {}
                if valid_coords:
                    params["latitude"] = lat
                    params["longitude"] = lon
                label = str(loc.get("label") or loc.get("title") or "").strip()[:200]
                address = str(loc.get("address") or loc.get("description") or "").strip()[:200]
                map_url = _safe_url(loc.get("map_url"))
                if valid_coords or "location" in raw_type_low:
                    location_content = {
                        "title": label or address,
                        "description": address if (address and address != label) else map_url,
                        "params": params,
                    }
                loc_thumb = _safe_url(loc.get("thumb_url")) or link_thumb
                if loc_thumb:
                    thumbnail_url = loc_thumb
                    seen_att_urls.add(thumbnail_url)

        raw_att_items: list[Any] = []
        if isinstance(msg.get("attachments"), list):
            raw_att_items.extend(msg["attachments"])
        if isinstance(msg.get("attachment"), dict):
            raw_att_items.append(msg["attachment"])
        for att in raw_att_items:
            if not isinstance(att, dict):
                continue
            att_url = ""
            for uk in ("url", "href", "file_url", "image_url", "hd", "thumb"):
                att_url = _safe_url(att.get(uk))
                if att_url:
                    break
            if not att_url or att_url in seen_att_urls:
                continue
            seen_att_urls.add(att_url)
            att_entry: dict[str, Any] = {"url": att_url}
            for mk in ("type", "kind", "mime_type", "mimeType", "name", "file_name", "fileName", "title"):
                mv = att.get(mk)
                if isinstance(mv, str) and mv.strip():
                    att_entry[mk] = mv.strip()[:160]
            for nk in ("size_bytes", "sizeBytes", "fileSize", "width", "height"):
                nv = att.get(nk)
                if isinstance(nv, int) and not isinstance(nv, bool) and nv >= 0:
                    att_entry["size_bytes" if nk in ("sizeBytes", "fileSize") else nk] = nv
            for ak in ("album_index", "order", "index"):
                av = att.get(ak)
                if isinstance(av, int) and not isinstance(av, bool) and av >= 0:
                    att_entry["album_index"] = av
                    break
            t_url = _safe_url(att.get("thumb_url") or att.get("thumbUrl"))
            if t_url:
                att_entry["thumb_url"] = t_url
            attachments.append(att_entry)

    if is_voice and not raw_msg_type:
        final_msg_type = "chat.voice"
    elif is_video and not raw_msg_type:
        final_msg_type = "chat.video.msg"
    elif is_file and not raw_msg_type:
        final_msg_type = "chat.file"
    elif location_content is not None and not raw_msg_type:
        final_msg_type = "chat.location"
    elif is_photo_type and (not raw_msg_type or raw_type_low in ("webchat", "chat.text")):
        final_msg_type = "chat.photo"
    elif is_link and not raw_msg_type:
        final_msg_type = "chat.recommended"
    else:
        final_msg_type = raw_msg_type or "webchat"

    raw_text = str(msg.get("text") or "")[:16000]
    if raw_text:
        final_text = raw_text
    elif (
        photo
        or attachments
        or location_content is not None
        or text_link_url
        or any(
            k in final_msg_type.lower()
            for k in ("sticker", "voice", "audio", "photo", "image", "video", "file", "link", "recommended")
        )
    ):
        final_text = ""
    else:
        final_text = f"[{raw_msg_type or 'Zalo'}]"

    out: dict[str, Any] = {
        "msgType": final_msg_type,
        "imageUrl": photo or None,
        "replyToId": reply_to_id,
        "text": final_text,
    }
    if reply_to_preview:
        out["reply_to_preview"] = reply_to_preview
    if cli_msg_id:
        out["cliMsgId"] = cli_msg_id
    if attachments:
        out["attachments"] = attachments
    if location_content is not None:
        out["content"] = location_content
    if text_link_url:
        out["url"] = text_link_url
        if text_link_title:
            out["linkTitle"] = text_link_title
    if thumbnail_url:
        out["thumbnailUrl"] = thumbnail_url
    if p1_meta:
        for pk, pv in p1_meta.items():
            out[pk] = pv
    return out


def ensure_thread_conversation(
    db: Session,
    conn: ExternalConnection,
    *,
    thread_id: str,
    thread_name: str = "",
    is_group: bool = False,
    messages: list[dict[str, Any]] | None = None,
) -> tuple[Conversation, int]:
    """Ensure a canonical ctdozlite Zalo Conversation + ConversationContext exist and import recent history."""
    from app.connectors import zalo_mcp
    from app.core.message_semantics import upsert_conversation_context

    clean_tid = (thread_id or "").strip()
    clean_name = (thread_name or "").strip()[:200]
    if conn is None:
        raise NativeError("Kết nối ctdozlite chưa bật hoặc sai tài khoản.")
    if not _is_valid_native_thread_id(clean_tid, is_group=bool(is_group)):
        raise NativeError("Mã hội thoại Zalo không hợp lệ.")
    db.refresh(conn, with_for_update=True)
    if conn.connector_type != "zalo_ctdozlite" or not conn.enabled or not conn.account_id:
        raise NativeError("Kết nối ctdozlite chưa bật hoặc sai tài khoản.")

    canonical = f"zalo:{conn.id}:{clean_tid}"

    def _get_canonical() -> Conversation | None:
        return (
            db.query(Conversation)
            .filter(
                Conversation.channel_type == ChannelType.ZALO.value,
                Conversation.account_id == conn.account_id,
                Conversation.external_thread_id == canonical,
            )
            .first()
        )

    conv = _get_canonical()

    if conv is None:
        same_account_convs = (
            db.query(Conversation)
            .filter(
                Conversation.channel_type == ChannelType.ZALO.value,
                Conversation.account_id == conn.account_id,
            )
            .all()
        )
        orphans: list[Conversation] = []
        for cand in same_account_convs:
            parts = (cand.external_thread_id or "").split(":", 2)
            if len(parts) != 3 or parts[0] != "zalo" or parts[2] != clean_tid or parts[1] == conn.id:
                continue
            old_conn_id = parts[1]
            old_conn = db.get(ExternalConnection, old_conn_id)
            if old_conn is None or (
                old_conn.connector_type in ("zalo_personal", "zalo_ctdozlite")
                and not old_conn.enabled
                and (
                    old_conn.account_id == conn.account_id
                    or (conn.external_id and old_conn.external_id == conn.external_id)
                )
            ):
                orphans.append(cand)
        if len(orphans) == 1:
            orphan = orphans[0]
            try:
                with db.begin_nested():
                    orphan.external_thread_id = canonical
                    if not orphan.source_tag or orphan.source_tag.startswith("src:zalo:"):
                        orphan.source_tag = f"src:zalo:{conn.id}"
                    from app.core.message_semantics import is_generated_zalo_placeholder_name

                    if (
                        clean_name
                        and not is_generated_zalo_placeholder_name(clean_name, clean_tid, is_group=bool(is_group))
                        and is_generated_zalo_placeholder_name(orphan.customer_name, clean_tid, is_group=bool(is_group))
                    ):
                        orphan.customer_name = clean_name
                    db.flush()
                conv = orphan
            except IntegrityError:
                db.expire(orphan)
                conv = _get_canonical()
                if conv is None:
                    raise

    if conv is None:
        new_conv = Conversation(
            id=f"conv_zalo_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.ZALO.value,
            account_id=conn.account_id,
            external_thread_id=canonical,
            customer_name=(clean_name or clean_tid)[:200],
            source_tag=f"src:zalo:{conn.id}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            created_at=utcnow(),
        )
        try:
            with db.begin_nested():
                db.add(new_conv)
                db.flush()
            conv = new_conv
        except IntegrityError:
            conv = _get_canonical()
            if conv is None:
                raise
    elif clean_name and (
        not conv.customer_name
        or conv.customer_name == clean_tid
        or (is_group and conv.customer_name == f"Nhóm {clean_tid}" and clean_name != clean_tid)
    ):
        conv.customer_name = clean_name

    peer_kind = "GROUP" if is_group else "PERSON"
    thread_type_label = "group" if is_group else "user"

    def _upsert_ctx(target_conv: Conversation) -> None:
        try:
            with db.begin_nested():
                upsert_conversation_context(
                    db,
                    conversation_id=target_conv.id,
                    peer_kind=peer_kind,
                    thread_type=thread_type_label,
                    native_thread_id=clean_tid,
                    display_name=(clean_name or target_conv.customer_name or clean_tid)[:256],
                    provider="ctdozlite",
                    evidence={"threadType": thread_type_label, "threadName": clean_name},
                )
                db.flush()
        except IntegrityError:
            db.get(ConversationContext, target_conv.id, populate_existing=True)
            with db.begin_nested():
                upsert_conversation_context(
                    db,
                    conversation_id=target_conv.id,
                    peer_kind=peer_kind,
                    thread_type=thread_type_label,
                    native_thread_id=clean_tid,
                    display_name=(clean_name or target_conv.customer_name or clean_tid)[:256],
                    provider="ctdozlite",
                    evidence={"threadType": thread_type_label, "threadName": clean_name},
                )
                db.flush()

    _upsert_ctx(conv)

    imported = 0
    if messages:
        normalized: list[dict[str, Any]] = []
        for raw_msg in list(messages)[-500:]:
            if not isinstance(raw_msg, dict):
                continue
            item_tid = str(raw_msg.get("threadId") or raw_msg.get("thread_id") or "").strip()
            if item_tid and item_tid != clean_tid:
                continue
            clean_mid = str(raw_msg.get("msgId") or raw_msg.get("msg_id") or "").strip()[:128]
            if not clean_mid:
                continue
            is_self_val = raw_msg.get("isSelf")
            if is_self_val is None:
                is_self_val = raw_msg.get("is_self")
            if is_self_val is None:
                is_self_val = raw_msg.get("is_outgoing")
            extracted = _extract_native_message_fields(raw_msg)
            item_tname = str(raw_msg.get("threadName") or raw_msg.get("thread_name") or "").strip()[:256]
            norm_item: dict[str, Any] = {
                "threadId": clean_tid,
                "threadName": (clean_name or item_tname or conv.customer_name or "")[:256],
                "threadType": 1 if is_group else 0,
                "msgId": clean_mid,
                "isSelf": bool(is_self_val),
                "ts": raw_msg.get("ts"),
                "senderId": str(raw_msg.get("senderId") or raw_msg.get("sender_id") or "")[:128],
                "senderName": str(raw_msg.get("senderName") or raw_msg.get("sender_name") or "")[:256],
                **extracted,
            }
            for passthrough in ("senderAvatar", "mediaAssetIds", "media_asset_ids", "callMetadata", "call_metadata"):
                if raw_msg.get(passthrough) is not None and passthrough not in norm_item:
                    norm_item[passthrough] = raw_msg[passthrough]
            normalized.append(norm_item)

        if normalized:
            res = zalo_mcp.sync_zalo_messages_to_inbox(
                db,
                connection_id=conn.id,
                raw_messages=normalized,
                history=True,
                allow_desk_push=True,
            )
            if not res.get("ok"):
                raise NativeError(str(res.get("error") or "ZALO_HISTORY_IMPORT_FAILED"))
            imported = int(res.get("imported_messages") or 0)
            conv = db.get(Conversation, conv.id) or conv
            _upsert_ctx(conv)

    return conv, imported


def _port(conn: ExternalConnection) -> int:
    from app.connectors.zalo_ownership import parse_strict_meta_json, parse_strict_relay_mode

    if (
        conn is None
        or conn.connector_type != "zalo_ctdozlite"
        or not _is_valid_uin(conn.external_id)
        or conn.account_id != f"acc_zalo_{conn.external_id}"
        or not conn.enabled
    ):
        raise NativeError("Kết nối đã tắt hoặc sai tài khoản.")
    meta, meta_err = parse_strict_meta_json(conn.meta_json)
    if meta_err is not None or meta is None:
        raise NativeError("Cấu hình chế độ kết nối Zalo không hợp lệ.")
    relay_mode, relay_err = parse_strict_relay_mode(meta)
    if relay_err is not None or relay_mode is None:
        raise NativeError("Cấu hình chế độ kết nối Zalo không hợp lệ.")
    if relay_mode is True:
        raise NativeError("Relay không sử dụng cổng Mini PC.")
    raw_port = meta.get("api_port")
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (17890 <= raw_port <= 17909):
        raise NativeError("Cổng ctdozlite không hợp lệ.")
    return raw_port


def poll_messages(conn: ExternalConnection, *, history: bool = False) -> dict[str, Any]:
    from app.connectors.zalo_ownership import classify_zalo_session_owner

    port = _port(conn)
    db = object_session(conn)
    if db is None:
        raise NativeError("CTDOZLITE_OWNER_REQUIRED")
    owner = classify_zalo_session_owner(db, conn)
    if (
        not owner.allows_direct_http or owner.port != port
        or owner.uin != conn.external_id or owner.account_id != conn.account_id
    ):
        raise NativeError("CTDOZLITE_OWNER_CONFLICT")
    items: list[dict[str, Any]] = []
    unread_watermarks: dict[str, str] = {}
    with _client(port) as client:
        status = _identity(client, owner.uin)
        if classify_zalo_session_owner(db, conn) != owner:
            raise NativeError("CTDOZLITE_OWNER_CHANGED")
        ver_meta = _status_version_meta(status)
        cur_meta = _safe_meta_dict(conn.meta_json)
        first_page = _json(client.get("threads?limit=500"))
        threads = first_page.get("threads")
        if not isinstance(threads, list) or (not threads and status.get("threads_in_db")):
            raise NativeError("Không đọc được danh sách hội thoại.")
        total = first_page.get("total")
        paged = type(total) is int and total > len(threads) == 500 and first_page.get("offset") == 0
        partial = len(threads) >= 500 and total != len(threads)
        threads_by_id: dict[str, dict[str, Any]] = {
            t["id"]: t for t in threads if isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"]
        }
        unread_threads: list[dict[str, Any]] = []
        if not history and ver_meta["supports_v2_api"]:
            try:
                unread_data = _json(client.get("unread?limit=50"))
                raw_unread = unread_data.get("threads")
                if isinstance(raw_unread, list):
                    if len(raw_unread) >= 50:
                        partial = True
                    for u in raw_unread:
                        if not isinstance(u, dict):
                            continue
                        utid = u.get("thread_id") or u.get("id")
                        unread_count = u.get("unread_count")
                        last_read_msg_id = str(u.get("last_read_msg_id") or "").strip()
                        if (
                            isinstance(utid, str)
                            and _THREAD_ID_RE.fullmatch(utid)
                            and isinstance(unread_count, int)
                            and not isinstance(unread_count, bool)
                            and unread_count > 0
                            and _MSG_ID_RE.fullmatch(last_read_msg_id)
                        ):
                            unread_watermarks[utid] = last_read_msg_id
                        if isinstance(utid, str) and utid in threads_by_id:
                            unread_threads.append(threads_by_id[utid])
                        elif isinstance(utid, str) and isinstance(u.get("is_group"), bool):
                            unread_threads.append({"id": utid, "is_group": u["is_group"], "name": u.get("name") or ""})
                        else:
                            partial = True
                else:
                    partial = True
            except (NativeError, httpx.HTTPError, OSError, ValueError):
                unread_threads = []
                unread_watermarks.clear()
                partial = True
        # Always keep the newest 6 threads + any v2 unread threads hot, while rotating older threads by 12 per tick.
        next_offset: int | None = None
        if not history and len(threads) > 12:
            top_newest = threads[:6]
            # Older Desk builds ignore offset. Only page when the server advertises it.
            count = total if paged and isinstance(total, int) else len(threads)
            offset = int(cur_meta.get("offset", 0)) % count
            if paged and offset >= len(threads):
                page = _json(client.get(f"threads?limit=12&offset={offset}"))
                rotated = page.get("threads")
                if page.get("offset") != offset or not isinstance(rotated, list) or len(rotated) > 12:
                    raise NativeError("Sai trang hội thoại ctdozlite.")
            elif paged:
                rotated = threads[offset:offset + 12]
            else:
                rotated = (threads + threads)[offset:offset + 12]
            next_offset = (offset + len(rotated)) % count if rotated else 0
            candidates = (*top_newest, *unread_threads, *rotated)
        else:
            candidates = (*threads, *unread_threads)
        seen_ids: set[str] = set()
        batch: list[Any] = []
        for cand in candidates:
            cand_id = cand.get("id") if isinstance(cand, dict) else None
            if isinstance(cand_id, str) and cand_id in seen_ids:
                continue
            if isinstance(cand_id, str):
                seen_ids.add(cand_id)
            batch.append(cand)
        limit = 500 if history else 50
        for thread in batch:
            tid = thread.get("id") if isinstance(thread, dict) else None
            if (not isinstance(tid, str) or not _THREAD_ID_RE.fullmatch(tid)
                    or not isinstance(thread.get("is_group"), bool)
                    or (not thread["is_group"] and not tid.isdigit())):
                partial = True
                continue
            result = _json(client.get(f"threads/{tid}/messages?limit={limit}"))
            rows = result.get("messages")
            if result.get("thread_id") != tid or not isinstance(rows, list):
                raise NativeError("Sai hội thoại ctdozlite.")
            partial |= len(rows) >= limit
            for msg in rows:
                if (not isinstance(msg, dict) or msg.get("thread_id") != tid
                        or not isinstance(msg.get("is_outgoing"), bool)
                        or not isinstance(msg.get("msg_id"), str) or not 1 <= len(msg["msg_id"]) <= 128):
                    partial = True
                    continue
                extracted = _extract_native_message_fields(msg)
                items.append({
                    "threadId": tid, "threadName": thread.get("name"), "threadType": int(thread["is_group"]),
                    **({"memberCount": thread.get("member_count"), "groupAvatar": thread.get("group_avatar")}
                       if thread["is_group"] else {}),
                    "msgId": msg["msg_id"], "isSelf": msg["is_outgoing"], "ts": msg.get("ts"),
                    "senderId": msg.get("sender_id"), "senderName": msg.get("sender_name"),
                    **extracted,
                })
        # Always validate identity after polling (including empty items) before mutating version metadata or offset.
        _identity(client, owner.uin)
        if classify_zalo_session_owner(db, conn) != owner:
            raise NativeError("CTDOZLITE_OWNER_CHANGED")
        updated_meta = dict(cur_meta)
        meta_dirty = False
        if (
            cur_meta.get("api_version") != ver_meta["api_version"]
            or cur_meta.get("supports_v2_api") is not ver_meta["supports_v2_api"]
        ):
            updated_meta.update(ver_meta)
            meta_dirty = True
        if next_offset is not None and updated_meta.get("offset") != next_offset:
            updated_meta["offset"] = next_offset
            meta_dirty = True
        if meta_dirty:
            conn.meta_json = json.dumps(updated_meta)
    return {"ok": True, "messages": items, "partial_read": partial, "unread_watermarks": unread_watermarks}


def _ensure_live_ctdozlite_context(
    db: Session,
    conn: ExternalConnection,
    conv: Conversation,
) -> ConversationContext | None:
    """Return a valid ctdozlite ConversationContext, self-healing stale/orphaned Zalo thread links safely."""
    from app.core.message_semantics import upsert_conversation_context

    if conv.channel_type != ChannelType.ZALO.value or conv.account_id != conn.account_id:
        return None
    ctx = db.get(ConversationContext, conv.id)
    if (
        ctx is not None
        and ctx.provider == "ctdozlite"
        and ctx.peer_kind in ("PERSON", "GROUP")
        and _is_valid_native_thread_id(ctx.native_thread_id, is_group=ctx.peer_kind == "GROUP")
        and conv.external_thread_id == f"zalo:{conn.id}:{ctx.native_thread_id}"
    ):
        return ctx

    parts = (conv.external_thread_id or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "zalo" or not parts[2].strip():
        return None
    old_conn_id, raw_tid = parts[1], parts[2].strip()
    if old_conn_id != conn.id:
        old_conn = db.get(ExternalConnection, old_conn_id) if old_conn_id else None
        if old_conn is not None:
            same_owner = (
                old_conn.account_id == conn.account_id
                or (bool(conn.external_id) and old_conn.external_id == conn.external_id)
            )
            if old_conn.connector_type not in ("zalo_personal", "zalo_ctdozlite") or old_conn.enabled or not same_owner:
                return None

    is_grp = (
        (ctx.peer_kind == "GROUP")
        if (ctx is not None and ctx.peer_kind in ("PERSON", "GROUP"))
        else False
    )
    if not _is_valid_native_thread_id(raw_tid, is_group=is_grp):
        return None

    canonical = f"zalo:{conn.id}:{raw_tid}"
    if conv.external_thread_id != canonical:
        owner = (
            db.query(Conversation.id)
            .filter(
                Conversation.channel_type == ChannelType.ZALO.value,
                Conversation.account_id == conn.account_id,
                Conversation.external_thread_id == canonical,
                Conversation.id != conv.id,
            )
            .first()
        )
        if owner is not None:
            return None
        conv.external_thread_id = canonical
        if not conv.source_tag or conv.source_tag.startswith("src:zalo:"):
            conv.source_tag = f"src:zalo:{conn.id}"

    peer_kind = "GROUP" if is_grp else "PERSON"
    thread_type_label = "group" if is_grp else "user"
    ctx = upsert_conversation_context(
        db,
        conversation_id=conv.id,
        peer_kind=peer_kind,
        thread_type=thread_type_label,
        native_thread_id=raw_tid,
        display_name=(conv.customer_name or raw_tid)[:256],
        provider="ctdozlite",
        evidence={"threadType": thread_type_label, "threadName": conv.customer_name or ""},
    )
    db.flush()
    return ctx


def dispatch_text(db: Session, conn: ExternalConnection, conv: Conversation, text: str, origin: str = "HUMAN") -> dict[str, Any]:
    from app.connectors import zalo_sent_ledger
    from app.connectors.zalo_ownership import classify_zalo_session_owner

    ctx = _ensure_live_ctdozlite_context(db, conn, conv)
    if (not ctx or ctx.provider != "ctdozlite" or ctx.peer_kind not in ("PERSON", "GROUP")
            or conv.account_id != conn.account_id or conv.external_thread_id != f"zalo:{conn.id}:{ctx.native_thread_id}"
            or not text.strip() or len(text.encode()) > 16000):
        return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET_OR_TEXT"}
    ownership_pre = classify_zalo_session_owner(db, conn)
    fresh_conn_pre = db.get(ExternalConnection, conn.id, populate_existing=True)
    acc_pre = db.get(Account, conv.account_id, populate_existing=True)
    if (
        not ownership_pre.allows_direct_http
        or ownership_pre.port is None
        or ownership_pre.account_id != conv.account_id
        or fresh_conn_pre is None
        or not acc_pre
        or acc_pre.stop_flag
        or acc_pre.status != AccountStatus.ACTIVE.value
        or is_stop_all_enabled(db)
        or not fresh_conn_pre.enabled
        or fresh_conn_pre.status != "CONNECTED"
        or fresh_conn_pre.connector_type != "zalo_ctdozlite"
    ):
        return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    try:
        port = _port(fresh_conn_pre)
        uid = str(fresh_conn_pre.external_id)
        expected_account_id = ownership_pre.account_id
        if port != ownership_pre.port or uid != ownership_pre.uin:
            return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
        with _client(port) as client:
            _identity(client, uid)
            fresh_conn = db.get(ExternalConnection, conn.id, populate_existing=True)
            fresh_conv = db.get(Conversation, conv.id, populate_existing=True)
            ownership_post = classify_zalo_session_owner(db, fresh_conn)
            acc = db.get(Account, expected_account_id, populate_existing=True)
            if (
                fresh_conn is None
                or not ownership_post.allows_direct_http
                or ownership_post.owner_kind != ownership_pre.owner_kind
                or ownership_post.binding != ownership_pre.binding
                or ownership_post.port != port
                or ownership_post.uin != uid
                or ownership_post.account_id != expected_account_id
                or fresh_conv is None
                or fresh_conv.account_id != expected_account_id
                or fresh_conv.external_thread_id != f"zalo:{fresh_conn.id}:{ctx.native_thread_id}"
                or port != _port(fresh_conn)
                or uid != fresh_conn.external_id
                or not acc
                or acc.stop_flag
                or acc.status != AccountStatus.ACTIVE.value
                or is_stop_all_enabled(db)
                or not fresh_conn.enabled
                or fresh_conn.status != "CONNECTED"
                or fresh_conn.connector_type != "zalo_ctdozlite"
            ):
                return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
            tid = ctx.native_thread_id
            entry = zalo_sent_ledger.note(conn.id, tid, text=text, origin=origin)
            try:
                data = _json(client.post("messages/send", json={"to_id": tid, "text": text, "is_group": ctx.peer_kind == "GROUP"}))
                result = data.get("response")
                if (data.get("ok") is True and data.get("to_id") == tid and isinstance(result, dict)
                        and str(result.get("error_code", 0)) == "0" and isinstance(result.get("data"), dict)):
                    mid = str(result["data"].get("msgId", ""))
                    if _MSG_ID_RE.fullmatch(mid):
                        zalo_sent_ledger.confirm(entry, mid)
                        return {"ok": True, "message_id": mid}
            except (httpx.HTTPError, OSError, ValueError, NativeError):
                pass
            return {"ok": False, "uncertain": True, "error": "CTDOZLITE_UNCONFIRMED"}
    except SessionProblem as exc:
        return {"ok": False, "error": f"CTDOZLITE_{exc}"}
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}


def _is_valid_native_thread_id(tid: Any, *, is_group: bool) -> bool:
    if not isinstance(tid, str) or not _THREAD_ID_RE.fullmatch(tid):
        return False
    return is_group or tid.isdigit()


def dispatch_file(
    db: Session,
    conn: ExternalConnection,
    conv: Conversation,
    file_path: str | Path,
    *,
    caption: str = "",
    origin: str = "HUMAN",
) -> dict[str, Any]:
    """Send a validated media/spec-card file via ctdozlite v2 `POST /api/v1/messages/send-file`."""
    from app.connectors import zalo_sent_ledger
    from app.connectors.zalo_ownership import classify_zalo_session_owner

    ctx = _ensure_live_ctdozlite_context(db, conn, conv)
    if (
        not ctx
        or ctx.provider != "ctdozlite"
        or ctx.peer_kind not in ("PERSON", "GROUP")
        or not _is_valid_native_thread_id(ctx.native_thread_id, is_group=ctx.peer_kind == "GROUP")
        or conv.account_id != conn.account_id
        or conv.external_thread_id != f"zalo:{conn.id}:{ctx.native_thread_id}"
        or len((caption or "").strip().encode("utf-8")) > 16000
    ):
        return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET_OR_TEXT"}
    ownership_pre = classify_zalo_session_owner(db, conn)
    fresh_conn_pre = db.get(ExternalConnection, conn.id, populate_existing=True)
    if (
        fresh_conn_pre is None
        or not ownership_pre.allows_direct_http
        or ownership_pre.port is None
        or ownership_pre.account_id != conv.account_id
    ):
        return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    if not supports_v2_api(fresh_conn_pre):
        return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
    resolved = _validate_send_file_path(file_path)
    if resolved is None:
        return {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}
    acc_pre = db.get(Account, conv.account_id, populate_existing=True)
    if (
        not acc_pre
        or acc_pre.stop_flag
        or acc_pre.status != AccountStatus.ACTIVE.value
        or is_stop_all_enabled(db)
        or not fresh_conn_pre.enabled
        or fresh_conn_pre.status != "CONNECTED"
        or fresh_conn_pre.connector_type != "zalo_ctdozlite"
    ):
        return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    try:
        port = _port(fresh_conn_pre)
        uid = str(fresh_conn_pre.external_id)
        expected_account_id = ownership_pre.account_id
        if port != ownership_pre.port or uid != ownership_pre.uin:
            return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
        with _client(port) as client:
            status = _identity(client, uid)
            live_ver = parse_version_tuple(status.get("version"))
            if live_ver is None or live_ver < (0, 2, 0):
                return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
            fresh_conn = db.get(ExternalConnection, conn.id, populate_existing=True)
            fresh_conv = db.get(Conversation, conv.id, populate_existing=True)
            ownership_post = classify_zalo_session_owner(db, fresh_conn)
            acc = db.get(Account, expected_account_id, populate_existing=True)
            if (
                fresh_conn is None
                or not ownership_post.allows_direct_http
                or ownership_post.owner_kind != ownership_pre.owner_kind
                or ownership_post.binding != ownership_pre.binding
                or ownership_post.port != port
                or ownership_post.uin != uid
                or ownership_post.account_id != expected_account_id
                or fresh_conv is None
                or fresh_conv.account_id != expected_account_id
                or fresh_conv.external_thread_id != f"zalo:{fresh_conn.id}:{ctx.native_thread_id}"
                or port != _port(fresh_conn)
                or uid != fresh_conn.external_id
                or not acc
                or acc.stop_flag
                or acc.status != AccountStatus.ACTIVE.value
                or is_stop_all_enabled(db)
                or not fresh_conn.enabled
                or fresh_conn.status != "CONNECTED"
                or fresh_conn.connector_type != "zalo_ctdozlite"
                or not supports_v2_api(fresh_conn)
            ):
                return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
            tid = ctx.native_thread_id
            req_body: dict[str, Any] = {
                "to_id": tid,
                "file_path": str(resolved),
                "is_group": ctx.peer_kind == "GROUP",
            }
            if caption.strip():
                req_body["caption"] = caption
            entry = zalo_sent_ledger.note(conn.id, tid, text=caption, media=1, origin=origin)
            try:
                resp = client.post("messages/send-file", json=req_body)
            except (httpx.HTTPError, OSError, ValueError):
                return {"ok": False, "uncertain": True, "error": "CTDOZLITE_FILE_UNCONFIRMED"}

            if resp.status_code == 400:
                try:
                    err_payload = resp.json()
                except ValueError:
                    err_payload = None
                err_msg = err_payload.get("error") if isinstance(err_payload, dict) else None
                if isinstance(err_msg, str) and _is_confirmed_pre_send_file_400(err_msg):
                    zalo_sent_ledger.forget(entry)
                    return {"ok": False, "error": "CTDOZLITE_FILE_REJECTED"}
                # Any non-static 400 may originate from chat::send_attachment after network IO.
                return {"ok": False, "uncertain": True, "error": "CTDOZLITE_FILE_UNCONFIRMED"}

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    return {"ok": False, "uncertain": True, "error": "CTDOZLITE_FILE_UNCONFIRMED"}
                result = data.get("response") if isinstance(data, dict) else None
                if (
                    isinstance(data, dict)
                    and not data.get("error")
                    and data.get("ok") is True
                    and data.get("to_id") == tid
                    and isinstance(result, dict)
                    and str(result.get("error_code", 0)) == "0"
                    and isinstance(result.get("data"), dict)
                ):
                    mid = str(result["data"].get("msgId", ""))
                    if _MSG_ID_RE.fullmatch(mid):
                        zalo_sent_ledger.confirm(entry, mid)
                        return {"ok": True, "message_id": mid}
            return {"ok": False, "uncertain": True, "error": "CTDOZLITE_FILE_UNCONFIRMED"}
    except SessionProblem as exc:
        return {"ok": False, "error": f"CTDOZLITE_{exc}"}
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}


def mark_read(
    db: Session,
    conn: ExternalConnection,
    conv: Conversation,
    *,
    msg_id: str = "",
) -> dict[str, Any]:
    """Best-effort Zalo read receipt via ctdozlite v2 `POST /api/v1/threads/{tid}/read` under `AccountLock`."""
    from app.connectors.zalo_ownership import classify_zalo_session_owner

    try:
        if not supports_v2_api(conn):
            return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
        if (
            conv is None
            or conv.channel_type != ChannelType.ZALO.value
            or conv.account_id != conn.account_id
            or not _is_valid_uin(conn.external_id)
            or conn.account_id != f"acc_zalo_{conn.external_id}"
            or not (conv.external_thread_id or "").startswith(f"zalo:{conn.id}:")
        ):
            return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET"}
        ctx_pre = db.get(ConversationContext, conv.id, populate_existing=True)
        if ctx_pre is not None and (
            ctx_pre.provider != "ctdozlite"
            or ctx_pre.peer_kind not in ("PERSON", "GROUP")
            or not _is_valid_native_thread_id(ctx_pre.native_thread_id, is_group=ctx_pre.peer_kind == "GROUP")
            or conv.external_thread_id != f"zalo:{conn.id}:{ctx_pre.native_thread_id}"
        ):
            return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET"}
        acc_pre = db.get(Account, conv.account_id, populate_existing=True)
        if (
            not acc_pre
            or acc_pre.stop_flag
            or acc_pre.status != AccountStatus.ACTIVE.value
            or is_stop_all_enabled(db)
            or not conn.enabled
            or conn.connector_type != "zalo_ctdozlite"
            or conn.status != "CONNECTED"
            or conn.perm_level not in ("safe", "full")
        ):
            return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
        port = _port(conn)
        uid = str(conn.external_id)
        account_id = str(conv.account_id)
        owner = classify_zalo_session_owner(db, conn)
        if (
            not owner.allows_direct_http or owner.port != port
            or owner.uin != uid or owner.account_id != account_id
        ):
            return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
        conn_id = str(conn.id)
        conv_id = str(conv.id)
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}

    lock_owner = f"ctdo_read_{uuid.uuid4().hex}"
    try:
        # fence_callback=None fails closed for both busy active locks and unfenced expired locks.
        lock = acquire_account_lock(db, account_id, lock_owner, ttl_seconds=30)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
    if lock is None:
        return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}

    try:
        conn_locked = db.get(ExternalConnection, conn_id, populate_existing=True)
        conv_locked = db.get(Conversation, conv_id, populate_existing=True)
        if (
            conn_locked is None
            or classify_zalo_session_owner(db, conn_locked) != owner
            or conv_locked is None
            or conv_locked.channel_type != ChannelType.ZALO.value
            or conv_locked.account_id != account_id
            or conn_locked.account_id != account_id
            or not (conv_locked.external_thread_id or "").startswith(f"zalo:{conn_id}:")
        ):
            return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET"}
        ctx = _ensure_live_ctdozlite_context(db, conn_locked, conv_locked)
        if (
            not ctx
            or ctx.provider != "ctdozlite"
            or ctx.peer_kind not in ("PERSON", "GROUP")
            or not _is_valid_native_thread_id(ctx.native_thread_id, is_group=ctx.peer_kind == "GROUP")
            or conv_locked.account_id != conn_locked.account_id
            or conv_locked.external_thread_id != f"zalo:{conn_locked.id}:{ctx.native_thread_id}"
        ):
            return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET"}
        tid = ctx.native_thread_id
        peer_kind = ctx.peer_kind
        if db.new or db.dirty:
            db.commit()
        elif db.in_transaction():
            db.rollback()

        with _client(port) as client:
            status = _identity(client, uid)
            live_ver = parse_version_tuple(status.get("version"))
            if live_ver is None or live_ver < (0, 2, 0):
                return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}

            fresh_conn = db.get(ExternalConnection, conn_id, populate_existing=True)
            fresh_conv = db.get(Conversation, conv_id, populate_existing=True)
            fresh_ctx = db.get(ConversationContext, conv_id, populate_existing=True)
            fresh_acc = db.get(Account, account_id, populate_existing=True)
            fresh_lock = db.get(AccountLock, account_id, populate_existing=True)
            lock_until = fresh_lock.lock_until if fresh_lock is not None else None
            if lock_until is not None:
                lock_until = lock_until.replace(tzinfo=UTC) if lock_until.tzinfo is None else lock_until.astimezone(UTC)
            lock_still_valid = bool(
                fresh_lock is not None
                and fresh_lock.lock_owner == lock_owner
                and fresh_lock.lock_generation == lock.lock_generation
                and lock_until is not None
                and lock_until > utcnow()
            )
            if (
                not lock_still_valid
                or fresh_conn is None
                or classify_zalo_session_owner(db, fresh_conn) != owner
                or fresh_conv is None
                or fresh_ctx is None
                or port != _port(fresh_conn)
                or uid != fresh_conn.external_id
                or not _is_valid_uin(fresh_conn.external_id)
                or fresh_conn.account_id != account_id
                or fresh_conv.channel_type != ChannelType.ZALO.value
                or fresh_conv.account_id != account_id
                or fresh_conv.external_thread_id != f"zalo:{fresh_conn.id}:{tid}"
                or fresh_ctx.provider != "ctdozlite"
                or fresh_ctx.peer_kind != peer_kind
                or fresh_ctx.native_thread_id != tid
                or not fresh_acc
                or fresh_acc.stop_flag
                or fresh_acc.status != AccountStatus.ACTIVE.value
                or is_stop_all_enabled(db)
                or not fresh_conn.enabled
                or fresh_conn.connector_type != "zalo_ctdozlite"
                or fresh_conn.status != "CONNECTED"
                or fresh_conn.perm_level not in ("safe", "full")
                or not supports_v2_api(fresh_conn)
            ):
                return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
            if db.in_transaction():
                db.rollback()

            clean_mid = (msg_id or "").strip()
            body: dict[str, Any] = {"is_group": peer_kind == "GROUP"}
            if _MSG_ID_RE.fullmatch(clean_mid):
                body["msg_id"] = clean_mid
            try:
                resp = client.post(f"threads/{tid}/read", json=body)
            except (httpx.HTTPError, OSError, ValueError):
                return {"ok": False, "error": "CTDOZLITE_MARK_READ_FAILED"}
            if resp.status_code == 404:
                return {"ok": False, "error": "CTDOZLITE_THREAD_NO_HISTORY"}
            if resp.status_code == 502:
                return {"ok": False, "error": "CTDOZLITE_SEEN_UPSTREAM_FAILED"}
            if resp.status_code != 200:
                return {"ok": False, "error": "CTDOZLITE_MARK_READ_FAILED"}
            try:
                data = resp.json()
            except ValueError:
                return {"ok": False, "error": "CTDOZLITE_MARK_READ_FAILED"}
            if not isinstance(data, dict) or data.get("error") or data.get("ok") is not True:
                return {"ok": False, "error": "CTDOZLITE_MARK_READ_FAILED"}
            resp_tid = data.get("thread_id")
            if not isinstance(resp_tid, str) or resp_tid.strip() != tid:
                return {"ok": False, "error": "CTDOZLITE_MARK_READ_FAILED"}
            return {
                "ok": True,
                "thread_id": resp_tid.strip(),
                "msg_id": str(data.get("msg_id") or clean_mid),
                "is_group": bool(data.get("is_group", peer_kind == "GROUP")),
                "seen_receipt_sent": bool(data.get("seen_receipt_sent", True)),
            }
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}
    finally:
        try:
            if db.in_transaction():
                db.rollback()
            release_account_lock(
                db,
                account_id,
                lock_owner,
                lock.lock_generation,
                fence_callback=lambda a, w, g: (a, w, g) == (account_id, lock_owner, lock.lock_generation),
            )
        except Exception:
            pass


def list_unread(conn: ExternalConnection, *, limit: int = 50) -> dict[str, Any]:
    """Query unread Zalo threads via ctdozlite v2 `GET /api/v1/unread`."""
    try:
        if not supports_v2_api(conn):
            return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
        bounded_limit = max(1, min(500, int(limit)))
        with _client(_port(conn)) as client:
            status = _identity(client, str(conn.external_id))
            live_ver = parse_version_tuple(status.get("version"))
            if live_ver is None or live_ver < (0, 2, 0):
                return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
            data = _json(client.get(f"unread?limit={bounded_limit}"))
        threads = data.get("threads")
        total_unread = data.get("total_unread")
        if (
            not isinstance(threads, list)
            or not all(isinstance(item, dict) for item in threads)
            or isinstance(total_unread, bool)
            or not isinstance(total_unread, int)
            or total_unread < 0
        ):
            return {"ok": False, "error": "CTDOZLITE_LIST_UNREAD_FAILED"}
        return {"ok": True, "total_unread": total_unread, "threads": threads}
    except (NativeError, httpx.HTTPError, OSError, ValueError, TypeError):
        return {"ok": False, "error": "CTDOZLITE_LIST_UNREAD_FAILED"}


def audit_thread_history_gaps(
    db: Session,
    conn: ExternalConnection,
    *,
    thread_id: str,
    provider_messages: list[dict[str, Any]],
    is_group: bool = False,
    max_messages: int = 500,
) -> dict[str, Any]:
    """Strictly read-only gap audit comparing provider history against Bridge DB (external_msg_id + cli_msg_id)."""
    from sqlalchemy import select as sa_select

    from app.core.message_parity import (
        extract_cli_msg_id,
        extract_p1_message_metadata,
        extract_reply_preview_from_payload,
        extract_reply_ref_from_payload,
        merge_p1_metadata,
    )
    from app.core.models import Message, MessageContent

    clean_tid = (thread_id or "").strip()
    if not conn or conn.connector_type != "zalo_ctdozlite" or not conn.account_id:
        raise NativeError("Kết nối ctdozlite chưa bật hoặc sai tài khoản.")
    if not _is_valid_native_thread_id(clean_tid, is_group=bool(is_group)):
        raise NativeError("Mã hội thoại Zalo không hợp lệ.")

    canonical = f"zalo:{conn.id}:{clean_tid}"
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.ZALO.value,
            Conversation.account_id == conn.account_id,
            Conversation.external_thread_id == canonical,
        )
        .first()
    )

    existing_by_ext: dict[str, tuple[str, MessageContent | None]] = {}
    existing_by_cli: dict[str, set[str]] = {}
    if conv is not None:
        rows = db.execute(
            sa_select(Message.id, Message.external_msg_id, MessageContent)
            .outerjoin(MessageContent, MessageContent.message_id == Message.id)
            .where(
                Message.conversation_id == conv.id,
                Message.account_id == conn.account_id,
            )
        ).all()
        for mid, ext_id, mc in rows:
            if ext_id:
                existing_by_ext[ext_id] = (mid, mc)
            if mc is not None and mc.metadata_json:
                try:
                    info = json.loads(mc.metadata_json)
                except (TypeError, ValueError):
                    info = {}
                if isinstance(info, dict):
                    c_primary = str(info.get("cli_msg_id") or "").strip()
                    if c_primary:
                        existing_by_cli.setdefault(c_primary, set()).add(ext_id or mid)
                    c_list = info.get("cli_msg_ids")
                    if isinstance(c_list, list):
                        for alias in c_list:
                            a_str = str(alias or "").strip()
                            if a_str:
                                existing_by_cli.setdefault(a_str, set()).add(ext_id or mid)

    bounded = max(1, min(500, int(max_messages)))
    matched_ext = 0
    matched_cli = 0
    ambiguous_cli_count = 0
    missing_count = 0
    enrichable_count = 0
    missing_ids: list[str] = []
    enrichable_ids: list[str] = []
    total_valid = 0

    for raw_msg in list(provider_messages or [])[-bounded:]:
        if not isinstance(raw_msg, dict):
            continue
        item_tid = str(raw_msg.get("threadId") or raw_msg.get("thread_id") or "").strip()
        if item_tid and item_tid != clean_tid:
            continue
        ext_id = str(raw_msg.get("msgId") or raw_msg.get("msg_id") or "").strip()[:128]
        if not ext_id:
            continue
        total_valid += 1
        extracted = _extract_native_message_fields(raw_msg)
        cli_id = extract_cli_msg_id(raw_msg) or extracted.get("cliMsgId")
        if ext_id in existing_by_ext:
            matched_ext += 1
            _, mc_opt = existing_by_ext[ext_id]
            cur_meta = _safe_meta_dict(mc_opt.metadata_json if mc_opt is not None else None)
            needs_enrich = False
            if cli_id and not str(cur_meta.get("cli_msg_id") or "").strip():
                needs_enrich = True
            cur_sname = (mc_opt.sender_name or "").strip().lower() if mc_opt else ""
            if (raw_msg.get("senderName") or raw_msg.get("sender_name")) and cur_sname in (
                "",
                "thanh vien nhom",
                "thành viên nhóm",
                "khách",
                "khach",
            ):
                needs_enrich = True
            if (raw_msg.get("senderId") or raw_msg.get("sender_id")) and not (mc_opt and mc_opt.sender_id):
                needs_enrich = True
            if (extract_reply_ref_from_payload(raw_msg) or extracted.get("replyToId")) and not str(
                cur_meta.get("reply_to_id") or ""
            ).strip():
                needs_enrich = True
            if (extract_reply_preview_from_payload(raw_msg) or extracted.get("reply_to_preview")) and not cur_meta.get(
                "reply_to_preview"
            ):
                needs_enrich = True
            p1_in = extract_p1_message_metadata(raw_msg)
            if p1_in and merge_p1_metadata(dict(cur_meta), p1_in):
                needs_enrich = True
            if needs_enrich:
                enrichable_count += 1
                if len(enrichable_ids) < 200:
                    enrichable_ids.append(ext_id)
        elif cli_id and cli_id in existing_by_cli:
            cli_targets = existing_by_cli[cli_id]
            if len(cli_targets) == 1:
                matched_cli += 1
            else:
                ambiguous_cli_count += 1
        else:
            missing_count += 1
            if len(missing_ids) < 200:
                missing_ids.append(ext_id)

    return {
        "ok": True,
        "conversation_id": conv.id if conv is not None else None,
        "thread_id": clean_tid,
        "total_provider": total_valid,
        "matched_by_external_id": matched_ext,
        "matched_by_cli_msg_id": matched_cli,
        "ambiguous_cli_count": ambiguous_cli_count,
        "missing_count": missing_count,
        "missing_external_ids": missing_ids,
        "enrichable_count": enrichable_count,
        "enrichable_external_ids": enrichable_ids,
    }


def backfill_thread_history(
    db: Session,
    conn: ExternalConnection,
    *,
    thread_id: str,
    provider_messages: list[dict[str, Any]],
    thread_name: str = "",
    is_group: bool = False,
    max_messages: int = 500,
) -> dict[str, Any]:
    """Bounded, safe historical backfill + duplicate enrichment with history=True (no unread inflation or AI)."""
    bounded = max(1, min(500, int(max_messages)))
    slice_msgs = list(provider_messages or [])[-bounded:]
    conv, imported = ensure_thread_conversation(
        db,
        conn,
        thread_id=thread_id,
        thread_name=thread_name,
        is_group=is_group,
        messages=slice_msgs,
    )
    return {
        "ok": True,
        "conversation_id": conv.id,
        "thread_id": thread_id,
        "processed_messages": len(slice_msgs),
        "imported_messages": imported,
    }
