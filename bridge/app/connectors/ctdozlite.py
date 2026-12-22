"""ctdozlite local REST connector (v0.1.8 text-only + version-gated v0.2.0+ file/read/unread APIs).

Only the fenced dispatch worker can send outbound messages or files.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import REPO_ROOT, settings
from app.connectors.secrets_store import decrypt_secret, encrypt_secret
from app.core.engine import is_stop_all_enabled
from app.core.models import Account, AccountStatus, Conversation, ConversationContext, ExternalConnection, utcnow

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


def start(port: int, *, bridge_url: str = "http://127.0.0.1:8080") -> None:
    if settings.offline_test_mode or os.name != "nt":
        raise NativeError("Cần chạy trên máy Windows của CitiLap.")
    home = _home(port)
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
    subprocess.Popen(
        [str(binary), "--gui", "--api-port", str(port), "--data-dir", str(home)],
        cwd=home, env=child_env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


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


def bind(db: Session, port: int, readonly: bool) -> str:
    from app.connectors.zalo_mcp import _ensure_zalo_sale_account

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
            account_id=acc.id, external_id=uid, perm_level="readonly" if readonly else "safe",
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
    row.perm_level = "readonly" if readonly or meta.get("legacy_perm") == "readonly" else "safe"
    row.last_synced_at = None
    row.updated_at = utcnow()
    db.commit()
    return row.id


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
        # ponytail: v0.1.8 has no cursor. Rotate a bounded page between full history scans.
        if not history and len(threads) > 12:
            latest_meta = _safe_meta_dict(conn.meta_json)
            offset = int(latest_meta.get("offset", 0)) % len(threads)
            batch = (threads + threads)[offset:offset + 12]
            conn.meta_json = json.dumps({**latest_meta, "offset": (offset + 12) % len(threads)})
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


def dispatch_text(db: Session, conn: ExternalConnection, conv: Conversation, text: str, origin: str = "HUMAN") -> dict[str, Any]:
    from app.connectors import zalo_sent_ledger

    ctx = db.get(ConversationContext, conv.id)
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
                    or not conn.enabled or conn.perm_level not in ("safe", "full") or conn.connector_type != "zalo_ctdozlite"):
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

    ctx = db.get(ConversationContext, conv.id)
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
        or conn.perm_level not in ("safe", "full")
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
                or conn.perm_level not in ("safe", "full")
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
        ctx = db.get(ConversationContext, conv.id)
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
            or conn.perm_level not in ("safe", "full")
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
                or conn.perm_level not in ("safe", "full")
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
