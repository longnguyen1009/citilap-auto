"""
Zalo Agent MCP (`javis-zalo` via `zca-js`) Multi-Account QR Login, Safe CLI Runner & Inbox Sync
(adapted from Javis OS server/zalo_login.py, zalo_cli.py, winproc.py — MIT License).

Key Architectural Guarantees:
- Each Zalo Sale account runs inside its own isolated `HOME`/`USERPROFILE` folder
  (`<connectors_state_dir>/zalo-homes/zalo-<slug>-<sid>/`) so multiple Zalo accounts
  never clobber each other's active session.
- Duplicate `ownId` protection: scanning the same Zalo account twice is rejected cleanly so two
  connections never evict each other off Zalo's single live Web socket.
- Windows safety: runs `node npx-cli.js` directly (avoiding `cmd.exe` `& | < > ^ % !` shell
  injection), uses `CREATE_NO_WINDOW`, and tears down child trees with `taskkill /F /T`.
- CitiLap Safety Invariants: `zalo_send_message` strictly honors `STOP_ALL`, `Account.stop_flag`,
  `ExternalConnection.enabled`, and `perm_level != readonly`.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.brain.customer_profiles import refresh_customer_profile
from app.config import settings
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    GroupMode,
    HandoffState,
    Message,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import SessionLocal

QR_TIMEOUT_SECONDS = 180
SESSION_TTL_SECONDS = 900
DEFAULT_CLI_TIMEOUT = 90

_SUCCESS_EVENTS = {"login", "login_success", "success", "ready", "logged_in", "authenticated"}
_ERROR_EVENTS = {"error", "failed", "login_error"}
_CMD_UNSAFE_RE = re.compile(r'[&|<>^%!"\r\n]')
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SLUG_RE = re.compile(r"[^a-z0-9-]+")

_qr_lock = threading.Lock()
_qr_sessions: dict[str, dict[str, Any]] = {}


# ==================== Cross-Platform Silent Process & Tree Cleanup ====================


def _no_window_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


def kill_process_tree(pid: int) -> bool:
    """Terminate a subprocess and all its descendants cleanly (Windows taskkill /T, POSIX killpg)."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
                creationflags=_no_window_flags(),
            )
            return True
        except Exception:
            return False
    try:
        import signal

        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", getattr(signal, "SIGTERM", 9))
        if callable(getpgid) and callable(killpg) and pid != getpgid(0):
            killpg(pid, sigkill)
            return True
    except Exception:
        pass
    return False


# ==================== Safe Node / npx Command Builder (from Javis OS zalo_cli.py) ====================


def _slugify(raw: str) -> str:
    clean = _SLUG_RE.sub("-", (raw or "zalo").strip().lower()).strip("-")
    return clean[:32] or "zalo"


def npx_head_command() -> list[str] | None:
    """Prefer direct `node npx-cli.js` on Windows to bypass cmd.exe metacharacter parsing."""
    npx = shutil.which("npx")
    if not npx:
        return None
    if os.name != "nt":
        return [npx]
    node = shutil.which("node")
    if node:
        cli_js = Path(node).parent / "node_modules" / "npm" / "bin" / "npx-cli.js"
        if cli_js.is_file():
            return [node, str(cli_js)]
    return ["cmd.exe", "/c", npx]


def build_zalo_cli_argv(
    subcommand: list[str],
    *,
    positionals: list[str] | None = None,
    options: list[str] | None = None,
) -> list[str] | None:
    """Build safe `javis-zalo --json <subcommand> ...` argv with `--` guard for leading dashes."""
    head = npx_head_command()
    if head is None:
        return None
    argv = [*head, "-y", "--prefer-offline", settings.zalo_cli_package, "--json", *subcommand]
    pos = [str(p) for p in (positionals or [])]
    opts = [str(o) for o in (options or [])]
    if any(p.startswith("-") for p in pos):
        argv.extend([*opts, "--", *pos])
    else:
        argv.extend([*pos, *opts])
    return argv


def check_cmd_safety(argv: list[str]) -> str | None:
    """Reject arguments containing cmd.exe metacharacters if forced to run through cmd.exe."""
    if not argv or os.path.basename(argv[0]).lower() != "cmd.exe":
        return None
    for arg in argv[3:]:
        if _CMD_UNSAFE_RE.search(arg):
            return (
                "Máy Windows thiếu npx-cli.js nên không thể gửi nội dung chứa ký tự & | < > ^ % ! \" "
                "hoặc xuống dòng qua cmd.exe an toàn. Vui lòng cài Node.js 20+ bản chuẩn."
            )
    return None


def parse_cli_json(stdout_text: str) -> Any:
    """Extract the first valid JSON object/array from CLI stdout (ignoring npx startup noise)."""
    s = (stdout_text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for idx, ch in enumerate(s):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(s[idx:])
                return obj
            except ValueError:
                continue
    return None


def interpret_zalo_cli_result(rc: int | None, stdout: str | None, stderr: str) -> tuple[bool, Any, str]:
    """
    Interpret `javis-zalo --json` output:
    CLI exits 0 even on Zalo API rejections, writing empty stdout + error on stderr.
    Success therefore requires `rc == 0` AND valid JSON output without an `error` flag.
    """
    if rc is None:
        return False, None, stderr or "Lệnh javis-zalo hết thời gian chờ."
    parsed = parse_cli_json(stdout or "")
    clean_err = _ANSI_RE.sub("", stderr or "").strip()
    if rc != 0:
        return False, parsed, clean_err[-300:] or f"javis-zalo thoát mã {rc}"
    if parsed is None:
        return False, None, clean_err[-300:] or "javis-zalo không trả dữ liệu JSON."
    if isinstance(parsed, dict) and (parsed.get("ok") is False or parsed.get("error")):
        return False, parsed, str(parsed.get("error") or parsed.get("message") or clean_err or "Zalo từ chối thao tác")
    return True, parsed, ""


# ==================== Account Identity & Duplicate Detection ====================


def read_zalo_own_ids(home_dir: str | Path) -> set[str]:
    """Read signed-in Zalo `ownId`s from `<home>/.zalo-agent-cli/`."""
    base = Path(str(home_dir or "")) / ".zalo-agent-cli"
    ids: set[str] = set()
    accts_file = base / "accounts.json"
    if accts_file.is_file():
        try:
            data = json.loads(accts_file.read_text(encoding="utf-8", errors="replace"))
            rows = data.get("accounts") if isinstance(data, dict) else data
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and str(row.get("ownId") or "").strip():
                        ids.add(str(row["ownId"]).strip())
        except Exception:
            pass
    cred_dir = base / "credentials"
    if cred_dir.is_dir():
        for fp in cred_dir.glob("cred_*.json"):
            stem = fp.stem
            if len(stem) > 5:
                ids.add(stem[5:])
    return ids


def find_duplicate_zalo_connection(db: Session, own_ids: set[str], home_dir: str) -> ExternalConnection | None:
    """Prevent connecting the same Zalo account twice (avoids socket eviction & missed messages)."""
    if not own_ids:
        return None
    rows = db.query(ExternalConnection).filter(ExternalConnection.connector_type == "zalo_personal").all()
    real_home = os.path.realpath(home_dir)
    for row in rows:
        if row.external_id and row.external_id in own_ids:
            if not row.home_dir or os.path.realpath(row.home_dir) != real_home:
                return row
        if row.home_dir and os.path.realpath(row.home_dir) != real_home:
            if own_ids & read_zalo_own_ids(row.home_dir):
                return row
    return None


def _ensure_zalo_sale_account(db: Session, *, own_id: str, label: str) -> Account:
    acc_id = f"acc_zalo_{(own_id or uuid.uuid4().hex[:8])[:24]}"
    acc = db.get(Account, acc_id)
    if acc is None:
        acc = Account(
            id=acc_id,
            name=f"Zalo {label}"[:120],
            persona_id="sale_1",
            channel_type=ChannelType.ZALO.value,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
            created_at=utcnow(),
        )
        db.add(acc)
        db.flush()
    else:
        acc.name = f"Zalo {label}"[:120]
    return acc


def register_zalo_connection_record(
    db: Session,
    *,
    label: str,
    home_dir: str,
    own_id: str = "",
    perm_level: str = "safe",
) -> dict[str, Any]:
    """Persist a completed Zalo QR connection + linked CitiLap `Account(channel_type=ZALO)`."""
    ids = read_zalo_own_ids(home_dir)
    if own_id.strip():
        ids.add(own_id.strip())
    dup = find_duplicate_zalo_connection(db, ids, home_dir)
    if dup is not None:
        return {
            "ok": False,
            "duplicate": True,
            "error": (
                f"Nick Zalo vừa quét đã kết nối sẵn ở \"{dup.label}\". "
                "Hai kết nối cùng một nick sẽ đá nhau làm mất tin nhắn. Hãy đăng nhập nick Zalo khác trên điện thoại rồi quét lại."
            ),
        }

    primary_own = own_id.strip() or (sorted(ids)[0] if ids else "")
    clean_label = (label or primary_own or "Zalo Sale").strip()[:80]
    acc = _ensure_zalo_sale_account(db, own_id=primary_own, label=clean_label)
    now = utcnow()
    conn = ExternalConnection(
        id=f"conn_zalo_{uuid.uuid4().hex[:10]}",
        connector_type="zalo_personal",
        label=clean_label,
        external_id=primary_own or None,
        account_id=acc.id,
        perm_level=perm_level if perm_level in ("readonly", "safe", "full") else "safe",
        comment_mode="off",
        enabled=True,
        status="CONNECTED",
        home_dir=str(home_dir),
        credentials_encrypted="",
        meta_json=json.dumps({"own_id": primary_own, "cli_package": settings.zalo_cli_package}, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    db.add(conn)
    db.commit()
    return {"ok": True, "connection_id": conn.id, "account_id": acc.id, "label": clean_label, "own_id": primary_own}


# ==================== Interactive QR Login Sessions (Background Thread) ====================


def _extract_qr_data_url(obj: dict[str, Any], home_dir: str) -> str:
    for key in ("dataUrl", "data_url", "image"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith("data:image"):
            return val
    candidates = []
    if isinstance(obj.get("file"), str):
        candidates.append(Path(obj["file"]))
    candidates.append(Path(home_dir) / ".zalo-agent-cli" / "qr.png")
    for fp in candidates:
        if fp.is_file():
            try:
                encoded = base64.b64encode(fp.read_bytes()).decode("ascii")
                return f"data:image/png;base64,{encoded}"
            except OSError:
                pass
    return ""


def _sweep_expired_qr_sessions() -> None:
    now = time.time()
    with _qr_lock:
        expired = [sid for sid, sess in _qr_sessions.items() if now - float(sess.get("ts", 0)) > SESSION_TTL_SECONDS]
    for sid in expired:
        cancel_zalo_qr_login(sid)
        with _qr_lock:
            _qr_sessions.pop(sid, None)


def _qr_reader_worker(sid: str) -> None:
    with _qr_lock:
        sess = _qr_sessions.get(sid)
    if not sess:
        return
    proc: subprocess.Popen[str] = sess["proc"]
    got_qr = False
    try:
        if proc.stdout is not None:
            for raw_line in iter(proc.stdout.readline, ""):
                with _qr_lock:
                    if sess.get("state") in ("done", "error"):
                        break
                line = (raw_line or "").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev = str(obj.get("event") or "").lower()
                if ev == "qr":
                    qr = _extract_qr_data_url(obj, str(sess["home"]))
                    if qr:
                        got_qr = True
                        with _qr_lock:
                            sess["state"] = "qr"
                            sess["qr"] = qr
                    continue
                if ev in _SUCCESS_EVENTS or (not ev and (obj.get("ownId") or obj.get("own_id"))):
                    _finalize_qr_login(sid, obj)
                    break
                if ev in _ERROR_EVENTS:
                    with _qr_lock:
                        sess["state"] = "error"
                        sess["error"] = str(obj.get("message") or obj.get("error") or "Đăng nhập Zalo thất bại.")
                    break
    except Exception as exc:
        with _qr_lock:
            if sess.get("state") not in ("done", "error"):
                sess["state"] = "error"
                sess["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        rc: int | None
        try:
            rc = proc.wait(timeout=5)
        except Exception:
            rc = None
        with _qr_lock:
            dup_flag = bool(sess.get("duplicate"))
            cur_state = str(sess.get("state") or "")
        if dup_flag:
            cancel_zalo_qr_login(sid, keep_state=True)
            shutil.rmtree(str(sess["home"]), ignore_errors=True)
        elif cur_state not in ("done", "error"):
            if rc == 0 and got_qr:
                _finalize_qr_login(sid, {})
            else:
                err_tail = ""
                try:
                    if proc.stderr is not None:
                        err_tail = (proc.stderr.read() or "")[-300:]
                except Exception:
                    pass
                with _qr_lock:
                    sess["state"] = "error"
                    sess["error"] = "Đăng nhập Zalo chưa hoàn tất" + (f" (exit {rc}): {err_tail}" if rc else "")


def _finalize_qr_login(sid: str, obj: dict[str, Any]) -> None:
    with _qr_lock:
        sess = _qr_sessions.get(sid)
    if not sess:
        return
    own_id = str(obj.get("ownId") or obj.get("own_id") or "").strip()
    display = str(
        obj.get("displayName") or obj.get("display_name") or obj.get("name") or sess.get("label") or own_id or "Zalo Sale"
    ).strip()
    with SessionLocal() as db:
        res = register_zalo_connection_record(
            db,
            label=display,
            home_dir=str(sess["home"]),
            own_id=own_id,
        )
    with _qr_lock:
        if res.get("ok"):
            sess["state"] = "done"
            sess["label"] = res["label"]
            sess["conn_id"] = res["connection_id"]
        else:
            sess["state"] = "error"
            sess["duplicate"] = bool(res.get("duplicate"))
            sess["error"] = str(res.get("error") or "Không lưu được kết nối Zalo.")


def _qr_watchdog_worker(sid: str) -> None:
    time.sleep(QR_TIMEOUT_SECONDS)
    with _qr_lock:
        sess = _qr_sessions.get(sid)
        should_expire = bool(sess and sess.get("state") in ("starting", "qr"))
        if should_expire and sess is not None:
            sess["state"] = "error"
            sess["error"] = "Mã QR Zalo đã hết hạn (3 phút). Bấm thử lại để tạo mã mới."
    if should_expire:
        cancel_zalo_qr_login(sid, keep_state=True)


def start_zalo_qr_login(*, label: str = "") -> dict[str, Any]:
    """Start an isolated `javis-zalo login --json` QR scan session."""
    _sweep_expired_qr_sessions()
    head = npx_head_command()
    if head is None:
        return {
            "ok": False,
            "error": "Cần cài Node.js 20+ (lệnh npx) trên máy chạy CitiLap Auto — tải tại nodejs.org.",
        }
    argv = [*head, "-y", "--prefer-offline", settings.zalo_cli_package, "login", "--json"]
    sid = uuid.uuid4().hex[:10]
    slug = _slugify(label or "zalo")
    home = Path(settings.connectors_state_dir) / "zalo-homes" / f"zalo-{slug}-{sid[:6]}"
    home.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)

    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=_no_window_flags(),
        )
    except OSError as exc:
        return {"ok": False, "error": f"Không khởi chạy được tiến trình javis-zalo: {exc}"}

    with _qr_lock:
        _qr_sessions[sid] = {
            "state": "starting",
            "qr": "",
            "label": (label or "").strip(),
            "conn_id": "",
            "error": "",
            "duplicate": False,
            "proc": proc,
            "home": str(home),
            "ts": time.time(),
        }
    threading.Thread(target=_qr_reader_worker, args=(sid,), name=f"zalo-qr-{sid}", daemon=True).start()
    threading.Thread(target=_qr_watchdog_worker, args=(sid,), name=f"zalo-qr-wd-{sid}", daemon=True).start()
    return {"ok": True, "sid": sid, "state": "starting"}


def get_zalo_qr_status(sid: str) -> dict[str, Any]:
    with _qr_lock:
        sess = _qr_sessions.get(sid)
        if not sess:
            return {"ok": False, "state": "error", "error": "Phiên đăng nhập QR không tồn tại hoặc đã hết hạn."}
        return {
            "ok": True,
            "state": sess["state"],
            "qr": sess.get("qr", ""),
            "label": sess.get("label", ""),
            "conn_id": sess.get("conn_id", ""),
            "error": sess.get("error", ""),
        }


def cancel_zalo_qr_login(sid: str, *, keep_state: bool = False) -> dict[str, Any]:
    with _qr_lock:
        sess = _qr_sessions.get(sid)
    if not sess:
        return {"ok": True}
    proc = sess.get("proc")
    if proc is not None:
        try:
            if proc.poll() is None:
                if not kill_process_tree(proc.pid):
                    proc.kill()
        except Exception:
            pass
    if not keep_state:
        with _qr_lock:
            if sess.get("state") != "done":
                sess["state"] = "error"
                sess["error"] = sess.get("error") or "Đã hủy phiên quét QR."
    return {"ok": True}


# ==================== Zalo CLI Execution, Inbox Sync & Safe Sending ====================


def list_zalo_connections(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "zalo_personal")
        .order_by(ExternalConnection.created_at.desc())
        .all()
    )
    return [
        {
            "id": r.id,
            "label": r.label,
            "own_id": r.external_id,
            "account_id": r.account_id,
            "enabled": r.enabled,
            "perm_level": r.perm_level,
            "status": r.status,
            "home_dir": r.home_dir,
            "last_synced_at": r.last_synced_at.isoformat() if r.last_synced_at else None,
        }
        for r in rows
    ]


def _resolve_zalo_conn(db: Session, connection_id: str | None = None) -> tuple[ExternalConnection | None, str]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "zalo_personal", ExternalConnection.enabled.is_(True))
        .order_by(ExternalConnection.created_at.asc())
        .all()
    )
    if not rows:
        return None, "Chưa kết nối tài khoản Zalo nào. Vào trang Kết nối (/connections) quét QR để thêm nick Zalo Sale."
    cid = (connection_id or "").strip()
    if cid:
        for r in rows:
            if r.id == cid or r.external_id == cid or cid.lower() in (r.label or "").lower():
                return r, ""
        return None, f"Không tìm thấy kết nối Zalo '{cid}'."
    if len(rows) == 1:
        return rows[0], ""
    opts = ", ".join(f"{r.label} ({r.id})" for r in rows)
    return None, f"Đang có {len(rows)} nick Zalo, hãy chỉ rõ connection_id: {opts}"


def run_zalo_cli_command(
    home_dir: str,
    subcommand: list[str],
    *,
    positionals: list[str] | None = None,
    options: list[str] | None = None,
    timeout: int = DEFAULT_CLI_TIMEOUT,
) -> tuple[bool, Any, str]:
    """Execute one `javis-zalo --json` command inside the account's isolated HOME directory."""
    argv = build_zalo_cli_argv(subcommand, positionals=positionals, options=options)
    if argv is None:
        return False, None, "Chưa cài Node.js 20+ (npx) trên máy chủ."
    unsafe = check_cmd_safety(argv)
    if unsafe:
        return False, None, unsafe
    env = dict(os.environ)
    env["HOME"] = home_dir
    env["USERPROFILE"] = home_dir
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_no_window_flags(),
        )
        return interpret_zalo_cli_result(completed.returncode, completed.stdout, completed.stderr)
    except subprocess.TimeoutExpired:
        return False, None, f"Lệnh javis-zalo quá {timeout} giây chưa xong."
    except OSError as exc:
        return False, None, f"Lỗi chạy javis-zalo: {exc}"


def zalo_list_threads(db: Session, *, connection_id: str | None = None) -> dict[str, Any]:
    conn, err = _resolve_zalo_conn(db, connection_id)
    if err or conn is None or not conn.home_dir:
        return {"ok": False, "error": err or "Thiếu thư mục phiên Zalo."}
    ok, data, cli_err = run_zalo_cli_command(conn.home_dir, ["thread", "list"])
    if not ok:
        return {"ok": False, "connection_id": conn.id, "error": cli_err}
    threads = data if isinstance(data, list) else (data.get("threads") or data.get("data") or [] if isinstance(data, dict) else [])
    return {"ok": True, "connection_id": conn.id, "label": conn.label, "threads": threads}


def zalo_send_message(
    db: Session,
    *,
    thread_id: str,
    message: str,
    thread_type: int = 0,
    connection_id: str | None = None,
) -> dict[str, Any]:
    """Send a Zalo message via `javis-zalo` (strictly enforces STOP_ALL & Account.stop_flag)."""
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
    conn, err = _resolve_zalo_conn(db, connection_id)
    if err or conn is None or not conn.home_dir:
        return {"ok": False, "error": err or "Thiếu thư mục phiên Zalo."}
    if conn.perm_level == "readonly":
        return {"ok": False, "error": "CONNECTION_READONLY"}
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_INACTIVE_OR_STOPPED:{acc.id}"}

    clean_tid = thread_id.strip()
    clean_msg = message.strip()
    if not clean_tid or not clean_msg:
        return {"ok": False, "error": "Thiếu thread_id hoặc nội dung tin nhắn."}

    t_type = "1" if int(thread_type) == 1 else "0"
    ok, data, cli_err = run_zalo_cli_command(
        conn.home_dir,
        ["msg", "send"],
        positionals=[clean_tid, clean_msg],
        options=["-t", t_type],
    )
    if not ok:
        return {"ok": False, "connection_id": conn.id, "error": cli_err}
    return {"ok": True, "connection_id": conn.id, "thread_id": clean_tid, "result": data}


def sync_zalo_messages_to_inbox(
    db: Session,
    *,
    connection_id: str,
    raw_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Import Zalo messages (either fetched live via `javis-zalo` or passed directly for tests/push)
    idempotently into CitiLap `Conversation` (`ChannelType.ZALO`) + `Message` + `CustomerProfile`.
    """
    conn = db.get(ExternalConnection, connection_id)
    if conn is None or conn.connector_type != "zalo_personal":
        return {"ok": False, "error": f"ZALO_CONNECTION_NOT_FOUND:{connection_id}"}
    acc_id = conn.account_id or _ensure_zalo_sale_account(db, own_id=conn.external_id or conn.id, label=conn.label).id

    items: list[dict[str, Any]]
    if raw_messages is not None:
        items = raw_messages
    else:
        if not conn.home_dir:
            return {"ok": False, "error": "Thiếu thư mục phiên Zalo."}
        ok, data, cli_err = run_zalo_cli_command(conn.home_dir, ["msg", "list"])
        if not ok:
            return {"ok": False, "error": cli_err}
        if isinstance(data, list):
            items = [x for x in data if isinstance(x, dict)]
        elif isinstance(data, dict):
            raw_list = data.get("messages") or data.get("data") or []
            items = [x for x in raw_list if isinstance(x, dict)]
        else:
            items = []

    imported = 0
    touched_convs: set[str] = set()
    for item in items:
        tid = str(item.get("threadId") or item.get("thread_id") or "").strip()
        mid = str(item.get("msgId") or item.get("msg_id") or item.get("id") or "").strip()
        text = str(item.get("content") or item.get("text") or item.get("message") or "").strip()
        if not tid or not mid or not text:
            continue
        is_self = bool(item.get("isSelf") or item.get("is_self"))
        sender_name = str(item.get("senderName") or item.get("dName") or item.get("threadName") or f"Khách Zalo {tid[-6:]}").strip()

        ext_thread = f"zalo:{conn.id}:{tid}"
        conv = (
            db.query(Conversation)
            .filter(
                Conversation.channel_type == ChannelType.ZALO.value,
                Conversation.account_id == acc_id,
                Conversation.external_thread_id == ext_thread,
            )
            .first()
        )
        if conv is None:
            conv = Conversation(
                id=f"conv_zalo_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.ZALO.value,
                account_id=acc_id,
                external_thread_id=ext_thread,
                customer_name=sender_name[:200],
                source_tag=f"src:zalo:{conn.id}",
                handoff_state=HandoffState.HUMAN_ACTIVE.value,
                handoff_version=1,
                context_version=1,
                sync_state=SyncState.READY.value,
                created_at=utcnow(),
            )
            db.add(conv)
            db.flush()

        exists = (
            db.query(Message)
            .filter(
                Message.channel_type == ChannelType.ZALO.value,
                Message.account_id == acc_id,
                Message.external_msg_id == mid,
            )
            .first()
        )
        if exists is None:
            db.add(
                Message(
                    id=f"msg_zalo_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=ChannelType.ZALO.value,
                    account_id=acc_id,
                    external_msg_id=mid,
                    sender_origin=SenderOrigin.HUMAN_CHATWOOT.value if is_self else SenderOrigin.CUSTOMER.value,
                    content_text=text,
                    created_at=utcnow(),
                )
            )
            conv.context_version = (conv.context_version or 1) + 1
            db.flush()
            imported += 1
            touched_convs.add(conv.id)

    for conv_id in touched_convs:
        refresh_customer_profile(db, conversation_id=conv_id)

    conn.last_synced_at = utcnow()
    db.commit()
    return {
        "ok": True,
        "connection_id": conn.id,
        "imported_messages": imported,
        "conversations_updated": len(touched_convs),
    }
