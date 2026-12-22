"""ctdozlite local REST connector (v0.1.8 text-only + version-gated v0.2.0+ file/read/unread APIs).

Only the fenced dispatch worker can send outbound messages or files.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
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

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import REPO_ROOT, settings
from app.connectors.secrets_store import decrypt_secret, encrypt_secret
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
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
        inbox_pro.MEDIA_LIBRARY_DIR,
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


def resolve_desk_binary(home: Path) -> tuple[Path, bool]:
    """Prefer locally built CitiLap Desk fork binary when present; otherwise use pinned upstream v0.1.8."""
    for candidate in DESK_LOCAL_BINARIES:
        if candidate.is_file():
            return candidate, True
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
            ex_style = int(get_window_long(hwnd, _GWL_EXSTYLE) or 0)
            if ex_style & _WS_EX_TOOLWINDOW:
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            cls_len = user32.GetClassNameW(hwnd, cls_buf, 256)
            cls_low = cls_buf.value[:cls_len].strip().lower() if cls_len > 0 else ""
            if cls_low in _EXCLUDED_WINDOW_CLASSES or "ime" in cls_low:
                return True
            title_len = user32.GetWindowTextLengthW(hwnd)
            if title_len <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(title_len + 1)
            user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
            low_title = title_buf.value.strip().lower()
            if not low_title or low_title in _EXCLUDED_WINDOW_TITLES:
                return True
            is_visible = bool(user32.IsWindowVisible(hwnd))
            is_iconic = bool(user32.IsIconic(hwnd))
            has_app_title = ("ctdozlite" in low_title) or ("citilap desk" in low_title)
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


def _write_local_desk_config(home: Path, bridge_url: str) -> None:
    """Persist Bridge URL & token for the locally built CitiLap Desk fork only (never upstream v0.1.8)."""
    clean_url = (bridge_url or "http://127.0.0.1:8080").strip().rstrip("/")
    admin_tok = settings.admin_api_token.strip()
    cfg_path = home / "citilap_desk_config.json"
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, ValueError):
            existing = {}
    payload: dict[str, Any] = {
        "base_url": clean_url,
        "api_token": admin_tok or str(existing.get("api_token") or ""),
        "sender_name": str(existing.get("sender_name") or "Sale CitiLap")[:64],
    }
    try:
        home.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def start(port: int, *, bridge_url: str = "http://127.0.0.1:8080") -> bool:
    if settings.offline_test_mode or os.name != "nt":
        raise NativeError("Cần chạy trên máy Windows của CitiLap.")
    home = _home(port)
    _binary_chk, is_local_fork_chk = resolve_desk_binary(home)
    if is_local_fork_chk:
        _write_local_desk_config(home, bridge_url)
    if _focus_existing_ctdozlite_window(port):
        return False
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
    else:
        _write_local_desk_config(home, bridge_url)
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
    if is_local_desk_fork:
        child_env["CITILAP_BRIDGE_URL"] = bridge_url.rstrip("/")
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
    _allow_set_foreground_window()
    subprocess.Popen(
        [str(binary), "--gui", "--api-port", str(port), "--data-dir", str(home)],
        cwd=home, env=child_env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return True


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


def _identity(client: httpx.Client, expected: str = "") -> dict[str, Any]:
    data = _json(client.get("status"))
    uin = data.get("uin")
    if (data.get("app") != "ctdozlite" or data.get("logged_in") is not True
            or not isinstance(uin, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", uin)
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
    ver_meta = _status_version_meta(status)
    label = str(status.get("display_name") or uid)[:100]
    row = db.query(ExternalConnection).filter(
        ExternalConnection.connector_type.in_(("zalo_ctdozlite", "zalo_personal")),
        ExternalConnection.external_id == uid,
    ).with_for_update().one_or_none()
    if row and row.connector_type == "zalo_personal" and row.enabled:
        raise NativeError("Tắt kết nối Zalo cũ trước khi chuyển.")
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
                    if clean_name and (
                        not orphan.customer_name
                        or orphan.customer_name == clean_tid
                        or orphan.customer_name.startswith(("Khach Zalo ", "Khách Zalo ", "Nhom Zalo "))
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
    elif clean_name and (not conv.customer_name or conv.customer_name == clean_tid):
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
        for raw_msg in list(messages)[-60:]:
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
            photo = str(raw_msg.get("imageUrl") or raw_msg.get("image_url") or "").strip()[:2048]
            raw_json_val = raw_msg.get("raw_json")
            if not photo and isinstance(raw_json_val, str) and raw_json_val and len(raw_json_val) <= 32768:
                try:
                    raw_obj = json.loads(raw_json_val)
                    if isinstance(raw_obj, dict):
                        photo = str(raw_obj.get("photo_original_url") or "").strip()[:2048]
                except ValueError:
                    pass
            msg_type = str(
                raw_msg.get("msgType") or raw_msg.get("msg_type") or ("chat.photo" if photo else "webchat")
            )[:64]
            item_tname = str(raw_msg.get("threadName") or raw_msg.get("thread_name") or "").strip()[:256]
            reply_to_val = raw_msg.get("replyToId") or raw_msg.get("reply_to_id")
            norm_item: dict[str, Any] = {
                "threadId": clean_tid,
                "threadName": (clean_name or item_tname or conv.customer_name or "")[:256],
                "threadType": 1 if is_group else 0,
                "msgId": clean_mid,
                "isSelf": bool(is_self_val),
                "ts": raw_msg.get("ts"),
                "senderId": str(raw_msg.get("senderId") or raw_msg.get("sender_id") or "")[:128],
                "senderName": str(raw_msg.get("senderName") or raw_msg.get("sender_name") or "")[:256],
                "msgType": "chat.photo" if photo else msg_type,
                "imageUrl": photo or None,
                "replyToId": str(reply_to_val)[:128] if reply_to_val else None,
                "text": str(raw_msg.get("text") or "")[:16000],
            }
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
    if not conn.external_id or conn.account_id != f"acc_zalo_{conn.external_id}" or not conn.enabled:
        raise NativeError("Kết nối đã tắt hoặc sai tài khoản.")
    return int(json.loads(conn.meta_json)["api_port"])


def poll_messages(conn: ExternalConnection, *, history: bool = False) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    with _client(_port(conn)) as client:
        status = _identity(client, str(conn.external_id))
        ver_meta = _status_version_meta(status)
        cur_meta = _safe_meta_dict(conn.meta_json)
        if (
            cur_meta.get("api_version") != ver_meta["api_version"]
            or cur_meta.get("supports_v2_api") is not ver_meta["supports_v2_api"]
        ):
            conn.meta_json = json.dumps({**cur_meta, **ver_meta})
        threads = _json(client.get("threads?limit=500")).get("threads")
        if not isinstance(threads, list) or (not threads and status.get("threads_in_db")):
            raise NativeError("Không đọc được danh sách hội thoại.")
        partial = len(threads) >= 500
        # Always keep the newest 6 threads + any v2 unread threads hot, while rotating older threads by 12 per tick.
        if not history and len(threads) > 12:
            latest_meta = _safe_meta_dict(conn.meta_json)
            top_newest = threads[:6]
            unread_rows: list[dict[str, Any]] = []
            if ver_meta["supports_v2_api"]:
                try:
                    unread_data = _json(client.get("unread?limit=20"))
                    raw_unread = unread_data.get("threads")
                    if isinstance(raw_unread, list):
                        unread_rows = [u for u in raw_unread if isinstance(u, dict)]
                except (NativeError, httpx.HTTPError, OSError, ValueError):
                    unread_rows = []
            offset = int(latest_meta.get("offset", 0)) % len(threads)
            rotated = (threads + threads)[offset:offset + 12]
            conn.meta_json = json.dumps({**latest_meta, "offset": (offset + 12) % len(threads)})
            seen_ids: set[str] = set()
            batch = []
            for cand in (*top_newest, *unread_rows, *rotated):
                cand_id = cand.get("id") if isinstance(cand, dict) else None
                if isinstance(cand_id, str) and cand_id in seen_ids:
                    continue
                if isinstance(cand_id, str):
                    seen_ids.add(cand_id)
                batch.append(cand)
        else:
            batch = threads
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
                try:
                    raw = json.loads(msg.get("raw_json") or "{}")
                except ValueError:
                    raw = {}
                photo = raw.get("photo_original_url") if isinstance(raw, dict) else ""
                items.append({
                    "threadId": tid, "threadName": thread.get("name"), "threadType": int(thread["is_group"]),
                    "msgId": msg["msg_id"], "isSelf": msg["is_outgoing"], "ts": msg.get("ts"),
                    "senderId": msg.get("sender_id"), "senderName": msg.get("sender_name"),
                    "msgType": "chat.photo" if photo else msg.get("msg_type"), "imageUrl": photo,
                    "text": msg.get("text") or ("" if photo else f"[{msg.get('msg_type') or 'Zalo'}]"),
                })
        _identity(client, str(conn.external_id))
    return {"ok": True, "messages": items, "partial_read": partial}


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
        else (not raw_tid.isdigit())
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

    ctx = _ensure_live_ctdozlite_context(db, conn, conv)
    if (not ctx or ctx.provider != "ctdozlite" or ctx.peer_kind not in ("PERSON", "GROUP")
            or conv.account_id != conn.account_id or conv.external_thread_id != f"zalo:{conn.id}:{ctx.native_thread_id}"
            or not text.strip() or len(text.encode()) > 16000):
        return {"ok": False, "error": "CTDOZLITE_INVALID_TARGET_OR_TEXT"}
    try:
        port = _port(conn)
        uid = str(conn.external_id)
        with _client(port) as client:
            _identity(client, uid)
            db.refresh(conn)
            acc = db.get(Account, conv.account_id, populate_existing=True)
            if (port != _port(conn) or uid != conn.external_id or not acc or acc.stop_flag or acc.status != AccountStatus.ACTIVE.value or is_stop_all_enabled(db)
                    or not conn.enabled or conn.connector_type != "zalo_ctdozlite"):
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
            except (httpx.HTTPError, ValueError, NativeError):
                pass
            return {"ok": False, "uncertain": True, "error": "CTDOZLITE_UNCONFIRMED"}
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
    if not supports_v2_api(conn):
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
        or not conn.enabled
        or conn.connector_type != "zalo_ctdozlite"
    ):
        return {"ok": False, "error": "CTDOZLITE_SEND_BLOCKED"}
    try:
        port = _port(conn)
        uid = str(conn.external_id)
        with _client(port) as client:
            status = _identity(client, uid)
            live_ver = parse_version_tuple(status.get("version"))
            if live_ver is None or live_ver < (0, 2, 0):
                return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
            db.refresh(conn)
            acc = db.get(Account, conv.account_id, populate_existing=True)
            if (
                port != _port(conn)
                or uid != conn.external_id
                or not acc
                or acc.stop_flag
                or acc.status != AccountStatus.ACTIVE.value
                or is_stop_all_enabled(db)
                or not conn.enabled
                or conn.connector_type != "zalo_ctdozlite"
                or not supports_v2_api(conn)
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
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}


def mark_read(
    db: Session,
    conn: ExternalConnection,
    conv: Conversation,
    *,
    msg_id: str = "",
) -> dict[str, Any]:
    """Best-effort Zalo read receipt via ctdozlite v2 `POST /api/v1/threads/{tid}/read`."""
    try:
        if not supports_v2_api(conn):
            return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
        ctx = _ensure_live_ctdozlite_context(db, conn, conv)
        if (
            not ctx
            or ctx.provider != "ctdozlite"
            or ctx.peer_kind not in ("PERSON", "GROUP")
            or not _is_valid_native_thread_id(ctx.native_thread_id, is_group=ctx.peer_kind == "GROUP")
            or conv.account_id != conn.account_id
            or conv.external_thread_id != f"zalo:{conn.id}:{ctx.native_thread_id}"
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
        ):
            return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
        port = _port(conn)
        uid = str(conn.external_id)
        with _client(port) as client:
            status = _identity(client, uid)
            live_ver = parse_version_tuple(status.get("version"))
            if live_ver is None or live_ver < (0, 2, 0):
                return {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
            db.refresh(conn)
            acc = db.get(Account, conv.account_id, populate_existing=True)
            if (
                port != _port(conn)
                or uid != conn.external_id
                or not acc
                or acc.stop_flag
                or acc.status != AccountStatus.ACTIVE.value
                or is_stop_all_enabled(db)
                or not conn.enabled
                or conn.connector_type != "zalo_ctdozlite"
                or not supports_v2_api(conn)
            ):
                return {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
            tid = ctx.native_thread_id
            clean_mid = (msg_id or "").strip()
            body: dict[str, Any] = {"is_group": ctx.peer_kind == "GROUP"}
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
            return {
                "ok": True,
                "thread_id": str(data.get("thread_id") or tid),
                "msg_id": str(data.get("msg_id") or clean_mid),
                "is_group": bool(data.get("is_group", ctx.peer_kind == "GROUP")),
                "seen_receipt_sent": bool(data.get("seen_receipt_sent", True)),
            }
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}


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
