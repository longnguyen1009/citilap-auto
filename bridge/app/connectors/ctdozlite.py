"""ctdozlite v0.1.8 local REST. Only the fenced dispatch worker can send."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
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


class NativeError(RuntimeError):
    pass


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
    # only pass CITILAP_BRIDGE_* to our locally built CitiLap Desk fork binary.
    allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "PATH", "USERPROFILE", "USERNAME",
               "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "COMSPEC", "HOMEDRIVE", "HOMEPATH"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    child_env = dict(env, CTDOZLITE_API_TOKEN=_token(port))
    if is_local_desk_fork:
        child_env["CITILAP_BRIDGE_URL"] = bridge_url.rstrip("/")
        admin_tok = settings.admin_api_token.strip()
        if admin_tok:
            child_env["CITILAP_BRIDGE_TOKEN"] = admin_tok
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
    meta = json.loads(row.meta_json or "{}")
    if row.connector_type == "zalo_personal":
        meta["legacy_home"] = row.home_dir
        meta["legacy_perm"] = row.perm_level
    row.home_dir = None
    row.meta_json = json.dumps({**meta, "api_port": port})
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
        threads = _json(client.get("threads?limit=500")).get("threads")
        if not isinstance(threads, list) or (not threads and status.get("threads_in_db")):
            raise NativeError("Không đọc được danh sách hội thoại.")
        partial = len(threads) >= 500
        # ponytail: v0.1.8 has no cursor. Rotate a bounded page between full history scans.
        if not history and len(threads) > 12:
            offset = int(json.loads(conn.meta_json).get("offset", 0)) % len(threads)
            batch = (threads + threads)[offset:offset + 12]
            conn.meta_json = json.dumps({**json.loads(conn.meta_json), "offset": (offset + 12) % len(threads)})
        else:
            batch = threads
        limit = 500 if history else 50
        for thread in batch:
            tid = thread.get("id") if isinstance(thread, dict) else None
            if (not isinstance(tid, str) or not re.fullmatch(r"(?:group_|g)?[1-9][0-9]{0,31}", tid)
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
                    if re.fullmatch(r"[1-9][0-9]{0,127}", mid):
                        zalo_sent_ledger.confirm(entry, mid)
                        return {"ok": True, "message_id": mid}
            except (httpx.HTTPError, ValueError, NativeError):
                pass
            return {"ok": False, "uncertain": True, "error": "CTDOZLITE_UNCONFIRMED"}
    except (NativeError, httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "error": "CTDOZLITE_NOT_READY"}
