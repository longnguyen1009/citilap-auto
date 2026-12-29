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
from collections import deque
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import and_, case, func, literal, not_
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
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.core.message_semantics import (
    classify_message_content, is_generated_zalo_placeholder_name, native_group_auto_copied_name,
    native_group_avatar, native_group_count, normalize_thread_kind, safe_group_avatar,
    upsert_conversation_context, upsert_message_content,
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


# ==================== Live Push Token & Persistent MCP Stdio Pool (Javis OS parity) ====================

_ZALO_PUSH_TOKEN: str = secrets.token_urlsafe(24)


def get_zalo_push_token() -> str:
    """Return the per-process bearer token expected on `POST /api/webhooks/zalo-push`."""
    return _ZALO_PUSH_TOKEN


def verify_zalo_push_token(authorization_header: str | None) -> bool:
    """Fail-closed constant-time verification for `javis-zalo` live-push wake-ups."""
    raw = str(authorization_header or "").strip()
    if raw[:7].lower() != "bearer ":
        return False
    token = raw[7:].strip()
    if not token or not _ZALO_PUSH_TOKEN:
        return False
    return hmac.compare_digest(token.encode("utf-8"), _ZALO_PUSH_TOKEN.encode("utf-8"))


def build_zalo_mcp_start_argv() -> list[str] | None:
    """Build `javis-zalo mcp start` argv (without `--json`, for persistent stdio MCP server)."""
    head = npx_head_command()
    if head is None:
        return None
    return [*head, "-y", "--prefer-offline", settings.zalo_cli_package, "mcp", "start"]


def parse_mcp_tool_json(resp: dict[str, Any]) -> Any:
    """Unwrap an MCP JSON-RPC `tools/call` response into parsed JSON or `{'text': ...}`."""
    if not isinstance(resp, dict):
        return None
    if resp.get("error"):
        err = resp["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(str(msg or "MCP_TOOL_ERROR")[:300])
    result = resp.get("result")
    if not isinstance(result, dict):
        return result
    if result.get("isError"):
        content = result.get("content") or []
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("text")
        ]
        raise RuntimeError((" ".join(parts).strip() or "MCP tool returned isError")[:300])
    structured = result.get("structuredContent")
    if isinstance(structured, (dict, list)):
        return structured
    content = result.get("content")
    if isinstance(content, list):
        chunks = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and item.get("text")
        ]
        joined = "\n".join(c for c in chunks if c).strip()
        if not joined:
            return {}
        parsed = parse_cli_json(joined)
        return parsed if parsed is not None else {"text": joined}
    return result


def _as_non_neg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


class ZaloMcpLiveClient:
    """Persistent stdio JSON-RPC 2.0 client running `javis-zalo mcp start` for one Zalo account."""

    def __init__(self, *, connection_id: str, home_dir: str, push_url: str) -> None:
        self.connection_id = connection_id
        self.home_dir = str(home_dir)
        self.push_url = push_url
        self.epoch = int(time.time() * 1000)
        self._proc: subprocess.Popen[str] | None = None
        self._io_lock = threading.Lock()
        self._req_id = 0
        self._initialized = False
        self._stderr: deque[str] = deque(maxlen=40)
        self._stderr_thread: threading.Thread | None = None
        self.last_error = ""
        self.since_seq = 0
        self.thread_names: dict[str, str] = {}
        self.thread_types: dict[str, int] = {}
        self.thread_names_at = 0.0

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def pid(self) -> int | None:
        return self._proc.pid if self.is_alive() and self._proc is not None else None

    def _drain_stderr(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stderr is None:
                return
            for line in iter(proc.stderr.readline, ""):
                clean = _ANSI_RE.sub("", line or "").strip()
                if clean:
                    self._stderr.append(clean[:300])
        except Exception:
            pass

    def _start_process(self) -> None:
        argv = build_zalo_mcp_start_argv()
        if argv is None:
            raise RuntimeError("Chưa cài Node.js 20+ (npx) trên máy chủ.")
        unsafe = check_cmd_safety(argv)
        if unsafe:
            raise RuntimeError(unsafe)
        env = dict(os.environ)
        env["HOME"] = self.home_dir
        env["USERPROFILE"] = self.home_dir
        if self.push_url:
            env["JAVIS_ZALO_PUSH_URL"] = self.push_url
            env["JAVIS_ZALO_PUSH_TOKEN"] = get_zalo_push_token()

        self._stderr.clear()
        self._initialized = False
        self._req_id = 0
        self.since_seq = 0
        self.epoch = int(time.time() * 1000)

        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=_no_window_flags(),
        )
        self._proc = proc
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            args=(proc,),
            name=f"zalo-mcp-err-{self.connection_id[-6:]}",
            daemon=True,
        )
        self._stderr_thread.start()

    def _send_line(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("Zalo MCP process exited")
        raw = json.dumps(payload, ensure_ascii=False) + "\n"
        proc.stdin.write(raw)
        proc.stdin.flush()

    def _read_response(self, expected_id: int, timeout: float = 25.0) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise RuntimeError("Zalo MCP stdout unavailable")
        result_box: dict[str, Any] = {}
        err_box: list[BaseException] = []

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, ""):
                    s = (raw_line or "").strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        obj = json.loads(s)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == expected_id:
                        result_box["msg"] = obj
                        return
            except BaseException as exc:  # noqa: BLE001
                err_box.append(exc)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=max(1.0, float(timeout)))
        if err_box:
            raise RuntimeError(f"MCP read error: {err_box[0]}")
        if "msg" not in result_box:
            tail = " | ".join(list(self._stderr)[-4:])
            raise TimeoutError(f"Zalo MCP timeout after {timeout:.0f}s" + (f" ({tail[:160]})" if tail else ""))
        return result_box["msg"]

    def ensure_initialized(self) -> None:
        with self._io_lock:
            if not self.is_alive():
                self._start_process()
            if self._initialized:
                return
            self._req_id += 1
            init_id = self._req_id
            self._send_line(
                {
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "citilap-auto", "version": "2.0"},
                    },
                }
            )
            self._read_response(init_id, timeout=45.0)
            self._send_line(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                }
            )
            self._initialized = True
            self.last_error = ""

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 25.0) -> Any:
        try:
            self.ensure_initialized()
            with self._io_lock:
                self._req_id += 1
                req_id = self._req_id
                self._send_line(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {
                            "name": tool_name,
                            "arguments": arguments or {},
                        },
                    }
                )
                resp = self._read_response(req_id, timeout=timeout)
            return parse_mcp_tool_json(resp)
        except Exception as exc:
            self.last_error = str(exc)[:240]
            if not self.is_alive():
                self._initialized = False
            raise

    def close(self) -> None:
        with self._io_lock:
            proc = self._proc
            self._proc = None
            self._initialized = False
            self.since_seq = 0
        if proc is not None and proc.poll() is None:
            try:
                if not kill_process_tree(proc.pid):
                    proc.terminate()
            except Exception:
                pass


class ZaloMcpLivePool:
    """Thread-safe pool keeping 1 persistent `javis-zalo mcp start` process per Zalo Personal account."""

    THREAD_CACHE_TTL = 180.0
    MAX_POLL_PAGES = 5

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, ZaloMcpLiveClient] = {}
        self._push_stats: dict[str, dict[str, Any]] = {}

    def _get_or_create_client(self, *, connection_id: str, home_dir: str, push_url: str) -> ZaloMcpLiveClient:
        real_home = os.path.realpath(home_dir)
        to_close: list[ZaloMcpLiveClient] = []
        with self._lock:
            # One Zalo account = ONE live WebSocket: close any other client claiming the same HOME
            for cid, cl in list(self._clients.items()):
                if cid != connection_id and os.path.realpath(cl.home_dir) == real_home:
                    to_close.append(self._clients.pop(cid))
            client = self._clients.get(connection_id)
            if client is None or os.path.realpath(client.home_dir) != real_home:
                if client is not None:
                    to_close.append(client)
                client = ZaloMcpLiveClient(connection_id=connection_id, home_dir=home_dir, push_url=push_url)
                self._clients[connection_id] = client
            elif push_url and not client.push_url:
                client.push_url = push_url
        for old in to_close:
            old.close()
        return client

    def ensure_running(self, *, connection_id: str, home_dir: str, push_url: str = "") -> bool:
        try:
            client = self._get_or_create_client(connection_id=connection_id, home_dir=home_dir, push_url=push_url)
            client.ensure_initialized()
            return client.is_alive()
        except Exception:
            return False

    def _refresh_thread_names(self, client: ZaloMcpLiveClient, *, force: bool = False) -> dict[str, str]:
        now = time.time()
        if not force and client.thread_names and (now - client.thread_names_at) < self.THREAD_CACHE_TTL:
            return client.thread_names
        try:
            raw = client.call_tool("zalo_list_threads", {}, timeout=12.0)
            rows = (
                raw
                if isinstance(raw, list)
                else (raw.get("threads") or raw.get("data") or [] if isinstance(raw, dict) else [])
            )
            mapping: dict[str, str] = {}
            type_mapping: dict[str, int] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                tid = str(row.get("threadId") or row.get("thread_id") or row.get("id") or "").strip()
                tname = str(row.get("name") or row.get("dName") or row.get("title") or "").strip()
                if tid and tname:
                    mapping[tid] = tname[:160]
                kind = normalize_thread_kind(row.get("threadType") or row.get("thread_type") or row.get("type"))
                if tid and kind is not None:
                    type_mapping[tid] = 1 if kind == "GROUP" else 0
            if mapping:
                client.thread_names = mapping
                client.thread_names_at = now
            if type_mapping:
                client.thread_types = type_mapping
        except Exception:
            pass
        return client.thread_names

    def poll_messages(self, *, connection_id: str, home_dir: str, push_url: str = "") -> dict[str, Any]:
        client = self._get_or_create_client(connection_id=connection_id, home_dir=home_dir, push_url=push_url)
        client.ensure_initialized()
        all_items: list[dict[str, Any]] = []
        since = client.since_seq
        next_cursor = None
        has_more = False
        epoch_before = client.epoch

        for _ in range(self.MAX_POLL_PAGES):
            args: dict[str, Any] = {"limit": 100}
            if since > 0:
                args["since"] = since
            data = client.call_tool("zalo_get_messages", args, timeout=20.0)
            if since > 0 and client.epoch != epoch_before:
                since = 0
                epoch_before = client.epoch
                data = client.call_tool("zalo_get_messages", {"limit": 100}, timeout=20.0)

            dict_batch = data.get("messages", data.get("data")) if isinstance(data, dict) else data
            if (isinstance(data, dict) and (data.get("error") or data.get("ok") is False)
                    or not isinstance(dict_batch, list) or not all(isinstance(m, dict) for m in dict_batch)):
                return {"ok": False, "error": "ZALO_INVALID_BATCH"}
            all_items.extend(dict_batch)

            next_cursor = None
            has_more = False
            if isinstance(data, dict):
                next_cursor = _as_non_neg_int(data.get("cursor"))
                if next_cursor is None:
                    next_cursor = _as_non_neg_int(data.get("nextCursor"))
                has_more = bool(data.get("hasMore"))

            if next_cursor is not None:
                if not (has_more and dict_batch and next_cursor > since):
                    break
                since = next_cursor
            else:
                break

        if all_items:
            tmap = self._refresh_thread_names(client)
            missing_name = any(
                not (m.get("threadName") or m.get("senderName") or m.get("dName"))
                and str(m.get("threadId") or m.get("thread_id") or "").strip() not in tmap
                for m in all_items
            )
            if missing_name:
                tmap = self._refresh_thread_names(client, force=True)
            for m in all_items:
                tid = str(m.get("threadId") or m.get("thread_id") or "").strip()
                if tid and tid in tmap and not m.get("threadName"):
                    m["threadName"] = tmap[tid]
                thread_types = getattr(client, "thread_types", {})
                if not isinstance(thread_types, dict):
                    thread_types = {}
                if tid and tid in thread_types and not any(
                    k in m for k in ("threadType", "thread_type", "chatType", "chat_type")
                ):
                    m["threadType"] = thread_types[tid]

        # Moving the cursor before commit loses the batch on rollback.
        def acknowledge() -> None:
            with client._io_lock:
                if client.epoch == epoch_before and next_cursor is not None:
                    client.since_seq = max(client.since_seq, next_cursor)

        return {"ok": True, "messages": all_items, "alive": client.is_alive(),
                "since_seq": next_cursor, "partial_read": has_more, "acknowledge": acknowledge}

    def send_message_live(
        self,
        *,
        connection_id: str,
        home_dir: str,
        thread_id: str,
        message: str,
        thread_type: int = 0,
        push_url: str = "",
        reply_to: str = "",
    ) -> dict[str, Any]:
        client = self._get_or_create_client(connection_id=connection_id, home_dir=home_dir, push_url=push_url)
        data = client.call_tool(
            "zalo_send_message",
            {
                "threadId": str(thread_id),
                "text": str(message),
                **({"replyToMsgId": reply_to} if reply_to else {}),
                "message": str(message),
                "threadType": 1 if int(thread_type) == 1 else 0,
                "type": 1 if int(thread_type) == 1 else 0,
            },
            timeout=20.0,
        )
        return {"ok": True, "data": data}

    def mark_push_received(self, connection_id: str, payload: dict[str, Any] | None = None) -> None:
        cid = str(connection_id or "").strip()
        if not cid:
            return
        with self._lock:
            st = self._push_stats.setdefault(cid, {"seq": 0})
            st["seq"] = int(st.get("seq") or 0) + 1
            st["last_push_at"] = time.time()
            if isinstance(payload, dict):
                st["events"] = payload.get("events") or []
                if isinstance(payload.get("connected"), bool):
                    st["connected"] = payload["connected"]

    def get_status(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        with self._lock:
            cl = self._clients.get(cid)
            pst = dict(self._push_stats.get(cid) or {})
        return {
            "alive": bool(cl and cl.is_alive()),
            "pid": cl.pid() if cl else None,
            "last_error": cl.last_error if cl else "",
            "last_push_at": pst.get("last_push_at"),
            "push_seq": int(pst.get("seq") or 0),
            "push_active": bool(pst.get("last_push_at")) and bool(cl and cl.is_alive()),
        }

    def stop_connection(self, connection_id: str) -> None:
        cid = str(connection_id or "").strip()
        with self._lock:
            cl = self._clients.pop(cid, None)
            self._push_stats.pop(cid, None)
        if cl is not None:
            cl.close()

    def stop_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._push_stats.clear()
        for cl in clients:
            cl.close()


zalo_live_pool = ZaloMcpLivePool()


def build_zalo_push_url(connection_id: str) -> str:
    """Build local `POST /api/webhooks/zalo-push?conn=...` callback URL for `javis-zalo`."""
    return f"http://127.0.0.1:{int(settings.server_port)}/api/webhooks/zalo-push?conn={quote(connection_id, safe='')}"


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
    rows = db.query(ExternalConnection).filter(ExternalConnection.connector_type.in_(("zalo_personal", "zalo_ctdozlite"))).all()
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


def _read_qr_png_from_folder(home_dir: str) -> str:
    base = Path(str(home_dir or "")) / ".zalo-agent-cli"
    candidates = [base / "qr.png"]
    if base.is_dir():
        for fp in sorted(base.glob("qr*.png")):
            if fp not in candidates:
                candidates.append(fp)
    for fp in candidates:
        if fp.is_file():
            try:
                raw = fp.read_bytes()
                if len(raw) > 64:
                    encoded = base64.b64encode(raw).decode("ascii")
                    return f"data:image/png;base64,{encoded}"
            except OSError:
                pass
    return ""


def _qr_stderr_tail(sess: dict[str, Any]) -> str:
    buf = sess.get("stderr_tail")
    if isinstance(buf, deque):
        text = "".join(str(x) for x in buf).strip()
        return _ANSI_RE.sub("", text)[-240:]
    return ""


def _qr_drain_stderr_worker(sess: dict[str, Any]) -> None:
    proc = sess.get("proc")
    if proc is None or proc.stderr is None:
        return
    buf: deque[str] = sess.setdefault("stderr_tail", deque(maxlen=40))
    try:
        for line in iter(proc.stderr.readline, ""):
            if line:
                buf.append(line)
    except Exception:
        pass


def _qr_watch_folder_worker(sid: str) -> None:
    """Poll the isolated session folder as a fallback when CLI stdout JSON lines are delayed (Javis OS #2238)."""
    saved_seen_at: float | None = None
    while True:
        with _qr_lock:
            sess = _qr_sessions.get(sid)
            if not sess or sess.get("state") in ("done", "error"):
                return
            home_dir = str(sess.get("home") or "")
            cur_qr = str(sess.get("qr") or "")
            proc = sess.get("proc")

        if not cur_qr and home_dir:
            qr_url = _read_qr_png_from_folder(home_dir)
            if qr_url:
                with _qr_lock:
                    s2 = _qr_sessions.get(sid)
                    if s2 and s2.get("state") == "starting":
                        s2["state"] = "qr"
                        s2["qr"] = qr_url

        if home_dir:
            ids = read_zalo_own_ids(home_dir)
            if ids:
                if saved_seen_at is None:
                    saved_seen_at = time.time()
                # Grace period (3s) so stdout JSON with displayName arrives first if it's about to
                if time.time() - saved_seen_at >= 3.0 or (proc is not None and proc.poll() is not None):
                    _finalize_qr_login(sid, {"ownId": sorted(ids)[0]})
                    return

        if proc is not None and proc.poll() is not None:
            return
        time.sleep(1.0)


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
            if sess.get("qr"):
                got_qr = True
        if dup_flag:
            cancel_zalo_qr_login(sid, keep_state=True)
        elif cur_state not in ("done", "error"):
            if rc == 0 and (got_qr or read_zalo_own_ids(str(sess["home"]))):
                _finalize_qr_login(sid, {})
            else:
                err_tail = _qr_stderr_tail(sess)
                with _qr_lock:
                    sess["state"] = "error"
                    sess["error"] = "Đăng nhập Zalo chưa hoàn tất" + (f" (exit {rc})" if rc else "") + (f": {err_tail}" if err_tail else "")
        with _qr_lock:
            final_state = str(sess.get("state") or "")
        if final_state != "done":
            # Javis OS #2238: never leave unused/duplicate/failed session folders on disk
            shutil.rmtree(str(sess["home"]), ignore_errors=True)


def _finalize_qr_login(sid: str, obj: dict[str, Any]) -> None:
    with _qr_lock:
        sess = _qr_sessions.get(sid)
        if not sess or sess.get("state") == "done":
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
        if sess.get("state") == "done":
            return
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
            if sess.get("state") == "qr":
                sess["error"] = "Mã QR Zalo đã hết hạn (3 phút). Bấm thử lại để tạo mã mới."
            else:
                tail = _qr_stderr_tail(sess)
                sess["error"] = (
                    "Sau 3 phút Zalo vẫn chưa gửi mã QR. Kiểm tra kết nối mạng rồi bấm thử lại."
                    + (f" ({tail})" if tail else "")
                )
            sess["state"] = "error"
    if should_expire:
        cancel_zalo_qr_login(sid, keep_state=True)


def start_zalo_qr_login(*, label: str = "") -> dict[str, Any]:
    """Start an isolated `javis-zalo login --json` QR scan session (reusing an active pending session)."""
    _sweep_expired_qr_sessions()
    with _qr_lock:
        for existing_sid, existing in list(_qr_sessions.items()):
            proc_ex = existing.get("proc")
            if (
                existing.get("state") in ("starting", "qr")
                and proc_ex is not None
                and proc_ex.poll() is None
            ):
                if (label or "").strip():
                    existing["label"] = label.strip()
                return {
                    "ok": True,
                    "sid": existing_sid,
                    "state": str(existing.get("state") or "starting"),
                    "qr": str(existing.get("qr") or ""),
                    "reused": True,
                }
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
        shutil.rmtree(home, ignore_errors=True)
        return {"ok": False, "error": f"Không khởi chạy được tiến trình javis-zalo: {exc}"}

    with _qr_lock:
        sess_obj: dict[str, Any] = {
            "state": "starting",
            "qr": "",
            "label": (label or "").strip(),
            "conn_id": "",
            "error": "",
            "duplicate": False,
            "proc": proc,
            "home": str(home),
            "ts": time.time(),
            "stderr_tail": deque(maxlen=40),
        }
        _qr_sessions[sid] = sess_obj
    threading.Thread(target=_qr_reader_worker, args=(sid,), name=f"zalo-qr-{sid}", daemon=True).start()
    threading.Thread(target=_qr_watch_folder_worker, args=(sid,), name=f"zalo-qr-dir-{sid}", daemon=True).start()
    threading.Thread(target=_qr_drain_stderr_worker, args=(sess_obj,), name=f"zalo-qr-err-{sid}", daemon=True).start()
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


def zalo_resolve_thread_by_name_safe(
    threads: list[dict[str, Any]],
    query_name: str,
) -> dict[str, Any]:
    """
    Safe Zalo thread name matching (adapted from Javis OS 0.689.6 / javis-zalo 1.15.0+):
    Classifies matches as `exact`, `word`, or `partial` so messaging "Quý" never accidentally
    picks "Quỳnh". Sends only when there is a single unambiguous safe match.
    """
    q = re.sub(r"\s+", " ", (query_name or "").strip().lower())
    if not q:
        return {"ok": False, "ambiguous": False, "match": None, "candidates": [], "error": "EMPTY_QUERY_NAME"}

    exact: list[dict[str, Any]] = []
    word: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    word_re = re.compile(rf"(?<!\w){re.escape(q)}(?!\w)", re.IGNORECASE)

    for t in threads:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("threadId") or t.get("thread_id") or t.get("id") or "").strip()
        name = re.sub(r"\s+", " ", str(t.get("name") or t.get("dName") or t.get("title") or "").strip())
        if not tid or not name:
            continue
        low = name.lower()
        row = {"thread_id": tid, "name": name, "type": t.get("type", 0)}
        if low == q:
            exact.append({**row, "match_kind": "exact"})
        elif word_re.search(name):
            word.append({**row, "match_kind": "word"})
        elif q in low:
            partial.append({**row, "match_kind": "partial"})

    if len(exact) == 1:
        return {"ok": True, "ambiguous": False, "match": exact[0], "candidates": exact}
    if len(exact) > 1:
        return {"ok": False, "ambiguous": True, "match": None, "candidates": exact, "error": "AMBIGUOUS_EXACT_MATCH"}
    if len(word) == 1 and not partial:
        return {"ok": True, "ambiguous": False, "match": word[0], "candidates": word}
    if len(word) == 1:
        return {"ok": True, "ambiguous": False, "match": word[0], "candidates": word + partial}
    if len(word) > 1:
        return {"ok": False, "ambiguous": True, "match": None, "candidates": word, "error": "AMBIGUOUS_WORD_MATCH"}
    if partial:
        return {"ok": False, "ambiguous": True, "match": None, "candidates": partial, "error": "PARTIAL_MATCH_REQUIRES_CONFIRMATION"}
    return {"ok": False, "ambiguous": False, "match": None, "candidates": [], "error": "NO_THREAD_MATCH"}


# ==================== Zalo CLI Execution, Inbox Sync & Safe Sending ====================


def list_zalo_connections(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type.in_(("zalo_personal", "zalo_ctdozlite")))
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
        .filter(ExternalConnection.connector_type.in_(("zalo_personal", "zalo_ctdozlite")), ExternalConnection.enabled.is_(True))
        .order_by(ExternalConnection.created_at.asc())
        .all()
    )
    if not rows:
        return None, "Chưa kết nối tài khoản Zalo nào. Vào trang Kết nối (/connections) quét QR để thêm nick Zalo Sale."
    cid = (connection_id or "").strip()
    if cid:
        for r in rows:
            if r.id == cid or (not cid.startswith("conn_") and (r.external_id == cid or cid.lower() in (r.label or "").lower())):
                if r.connector_type == "zalo_ctdozlite":
                    return None, "CTDOZLITE_USE_INBOX"
                return r, ""
        return None, f"Không tìm thấy kết nối Zalo '{cid}'."
    if len(rows) == 1:
        if rows[0].connector_type == "zalo_ctdozlite":
            return None, "CTDOZLITE_USE_INBOX"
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


def _coerce_valid_zalo_msg_id(val: Any) -> str:
    if isinstance(val, bool):
        return ""
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return val.strip()
    return ""


def _payload_signals_uncertain_or_error(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("uncertain") is True or data.get("ok") is False or bool(data.get("error")):
        return True
    for key in ("data", "message"):
        sub = data.get(key)
        if isinstance(sub, dict) and (
            sub.get("uncertain") is True or sub.get("ok") is False or bool(sub.get("error"))
        ):
            return True
    return False


def _extract_zalo_cli_msg_id(data: Any) -> str:
    if isinstance(data, dict):
        for k in ("msgId", "msg_id", "messageId", "message_id", "id"):
            mid = _coerce_valid_zalo_msg_id(data.get(k))
            if mid:
                return mid
        sub = data.get("data") or data.get("message")
        if isinstance(sub, dict):
            for k in ("msgId", "msg_id", "messageId", "message_id", "id"):
                mid = _coerce_valid_zalo_msg_id(sub.get(k))
                if mid:
                    return mid
    return ""


def _image_receipt(data: Any) -> str:
    # javis-zalo sends one path per call. A caption or client ID cannot confirm the image.
    if not isinstance(data, dict) or _payload_signals_uncertain_or_error(data):
        return ""
    result = data.get("data", data)
    if not isinstance(result, dict):
        return ""
    if "attachment" in result:
        parts = result["attachment"]
        if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
            return ""
        result = parts[0]
    if _payload_signals_uncertain_or_error(result) or result.get("error_code") not in (None, 0, "0"):
        return ""
    mid = _coerce_valid_zalo_msg_id(result.get("msgId") or result.get("message_id") or result.get("messageId"))
    return mid if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", mid) and mid.lower() not in {
        "0", "null", "none", "undefined", "false", "true"
    } else ""


def _is_zalo_timeout_error(cli_err: str) -> bool:
    low = (cli_err or "").lower()
    return any(
        tok in low
        for tok in (
            "timeout",
            "timed out",
            "etimedout",
            "giây chưa xong",
            "quá thời gian",
            "hết thời gian chờ",
        )
    )


def _is_zalo_cli_uncertain_error(cli_err: str) -> bool:
    if _is_zalo_timeout_error(cli_err):
        return True
    low = (cli_err or "").lower()
    return any(
        tok in low
        for tok in (
            "không trả dữ liệu json",
            "econnreset",
            "socket hang up",
            "connection reset",
            "broken pipe",
            "remoteprotocolerror",
            "read error",
        )
    )


def zalo_send_message(
    db: Session,
    *,
    thread_id: str,
    message: str,
    reply_to: str = "",
    thread_type: int = 0,
    connection_id: str | None = None,
    sender_origin: str = "AI",
    expected_account_id: str | None = None,
) -> dict[str, Any]:
    """Send a Zalo message via `javis-zalo` (strictly enforces STOP_ALL & Account.stop_flag).

    The send is noted in the Zalo Sent Ledger first (Javis OS #1775) so its own-account echo is never mistaken
    for the Sale typing on the phone (which would flip the chat to HUMAN_ACTIVE and cancel AI work).
    Ambiguous outcomes fail closed with `uncertain=True`, never fall back to a second transport,
    and keep the ledger entry so a late echo from a possible remote delivery is still absorbed.
    """
    from app.connectors import zalo_sent_ledger
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
    if expected_account_id is not None and not (connection_id or "").strip():
        return {"ok": False, "error": "ZALO_MISSING_CONNECTION_ID"}
    conn, err = _resolve_zalo_conn(db, connection_id)
    if err or conn is None or not conn.home_dir:
        return {"ok": False, "error": err or "Thiếu thư mục phiên Zalo."}
    if expected_account_id is not None and conn.account_id != expected_account_id:
        return {"ok": False, "error": f"ZALO_SOURCE_BINDING_MISMATCH:{conn.id}"}
    if getattr(conn, "status", None) != "CONNECTED":
        return {"ok": False, "error": f"ZALO_CONNECTION_NOT_CONNECTED:{conn.id}"}
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_INACTIVE_OR_STOPPED:{acc.id}"}

    clean_tid = thread_id.strip()
    clean_msg = message.strip()
    if reply_to and (not re.fullmatch(r"[0-9]{1,128}", reply_to) or settings.ai_provider_mode == "heuristic_fallback"):
        return {"ok": False, "error": "ZALO_QUOTE_UNAVAILABLE"}
    if not clean_tid or not clean_msg:
        return {"ok": False, "error": "Thiếu thread_id hoặc nội dung tin nhắn."}

    t_type = "1" if int(thread_type) == 1 else "0"
    ledger_entry = zalo_sent_ledger.note(conn.id, clean_tid, text=clean_msg, origin=sender_origin)

    if settings.ai_provider_mode != "heuristic_fallback":
        try:
            live_res = zalo_live_pool.send_message_live(
                connection_id=conn.id,
                home_dir=conn.home_dir,
                thread_id=clean_tid,
                message=clean_msg,
                **({"reply_to": reply_to} if reply_to else {}),
                thread_type=int(t_type),
                push_url=build_zalo_push_url(conn.id),
            )
        except TimeoutError:
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_LIVE_SEND_TIMEOUT",
            }
        except Exception:
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_LIVE_SEND_UNCERTAIN",
            }

        if not isinstance(live_res, dict) or live_res.get("ok") is not True or live_res.get("uncertain") is True:
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_LIVE_SEND_UNCERTAIN",
            }

        data = live_res.get("data")
        if _payload_signals_uncertain_or_error(data):
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_LIVE_SEND_UNCERTAIN",
            }
        sent_mid = _extract_zalo_cli_msg_id(data)
        if not sent_mid:
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_LIVE_SEND_UNCONFIRMED",
            }
        zalo_sent_ledger.confirm(ledger_entry, sent_mid)
        return {
            "ok": True,
            "connection_id": conn.id,
            "thread_id": clean_tid,
            "message_id": sent_mid,
            "result": data,
        }

    try:
        ok, data, cli_err = run_zalo_cli_command(
            conn.home_dir,
            ["msg", "send"],
            positionals=[clean_tid, clean_msg],
            options=["-t", t_type],
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_CLI_SEND_TIMEOUT",
        }
    except Exception:
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_CLI_SEND_UNCERTAIN",
        }

    if not ok:
        if (isinstance(data, dict) and data.get("uncertain") is True) or _is_zalo_cli_uncertain_error(cli_err):
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_CLI_SEND_TIMEOUT" if _is_zalo_timeout_error(cli_err) else "ZALO_CLI_SEND_UNCERTAIN",
            }
        zalo_sent_ledger.forget(ledger_entry)
        return {"ok": False, "uncertain": False, "connection_id": conn.id, "error": cli_err}

    if _payload_signals_uncertain_or_error(data):
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_CLI_SEND_UNCERTAIN",
        }
    sent_mid = _extract_zalo_cli_msg_id(data)
    if not sent_mid:
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_CLI_SEND_UNCONFIRMED",
        }
    zalo_sent_ledger.confirm(ledger_entry, sent_mid)
    return {
        "ok": True,
        "connection_id": conn.id,
        "thread_id": clean_tid,
        "message_id": sent_mid,
        "result": data,
    }


def zalo_send_image(
    db: Session,
    *,
    thread_id: str,
    image_path: str | Path,
    caption: str = "",
    thread_type: int = 0,
    connection_id: str | None = None,
    sender_origin: str = "AI",
    expected_account_id: str | None = None,
) -> dict[str, Any]:
    """
    Ported from Javis OS `zalo_personal_channel.py`:
    Send a local image file to a Zalo conversation via `javis-zalo msg send-image`
    (fail-closed: never falls back to a second send attempt after error/timeout/ambiguous output).
    """
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
    if expected_account_id is not None and not (connection_id or "").strip():
        return {"ok": False, "error": "ZALO_MISSING_CONNECTION_ID"}
    conn, err = _resolve_zalo_conn(db, connection_id)
    if err or conn is None or not conn.home_dir:
        return {"ok": False, "error": err or "Thiếu thư mục phiên Zalo."}
    if expected_account_id is not None and conn.account_id != expected_account_id:
        return {"ok": False, "error": f"ZALO_SOURCE_BINDING_MISMATCH:{conn.id}"}
    if getattr(conn, "status", None) != "CONNECTED":
        return {"ok": False, "error": f"ZALO_CONNECTION_NOT_CONNECTED:{conn.id}"}
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_INACTIVE_OR_STOPPED:{acc.id}"}

    clean_tid = thread_id.strip()
    fpath = Path(str(image_path))
    if not clean_tid or not fpath.is_file():
        return {"ok": False, "error": "Thiếu thread_id hoặc tệp ảnh đính kèm không tồn tại."}

    from app.connectors import zalo_sent_ledger

    t_type = "1" if int(thread_type) == 1 else "0"
    ledger_entry = zalo_sent_ledger.note(
        conn.id, clean_tid, text=caption.strip()[:1000], media=1, origin=sender_origin
    )
    opts = ["-t", t_type]
    if caption.strip():
        opts.extend(["-m", caption.strip()[:1000]])
    try:
        ok, data, cli_err = run_zalo_cli_command(
            conn.home_dir,
            ["msg", "send-image"],
            positionals=[clean_tid, str(fpath)],
            options=opts,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_IMAGE_SEND_TIMEOUT",
        }
    except Exception:
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_IMAGE_SEND_UNCERTAIN",
        }

    if not ok:
        if (isinstance(data, dict) and data.get("uncertain") is True) or _is_zalo_cli_uncertain_error(cli_err):
            return {
                "ok": False,
                "uncertain": True,
                "connection_id": conn.id,
                "error": "ZALO_IMAGE_SEND_TIMEOUT" if _is_zalo_timeout_error(cli_err) else "ZALO_IMAGE_SEND_UNCERTAIN",
            }
        zalo_sent_ledger.forget(ledger_entry)
        return {"ok": False, "uncertain": False, "connection_id": conn.id, "error": cli_err}

    if _payload_signals_uncertain_or_error(data):
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_IMAGE_SEND_UNCERTAIN",
        }
    sent_mid = _image_receipt(data)
    if not sent_mid:
        return {
            "ok": False,
            "uncertain": True,
            "connection_id": conn.id,
            "error": "ZALO_IMAGE_SEND_UNCONFIRMED",
        }
    zalo_sent_ledger.confirm(ledger_entry, sent_mid)
    return {
        "ok": True,
        "connection_id": conn.id,
        "thread_id": clean_tid,
        "message_id": sent_mid,
        "result": data,
    }


def zalo_rename_thread(
    db: Session,
    *,
    thread_id: str,
    name: str,
    is_group: bool = False,
    connection_id: str | None = None,
) -> dict[str, Any]:
    """
    Ported from Javis OS `channels/zalo_personal.py` (`rename`):
    Rename a Zalo group (`group rename`) or set a friend's alias (`friend alias`) via `javis-zalo`,
    and mirror the new name onto the local Inbox Conversation row if present.
    """
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}
    conn, err = _resolve_zalo_conn(db, connection_id)
    if err or conn is None or not conn.home_dir:
        return {"ok": False, "error": err or "Thiếu thư mục phiên Zalo."}
    if conn.account_id:
        acc = db.get(Account, conn.account_id)
        if acc is not None and (acc.stop_flag or acc.status != AccountStatus.ACTIVE.value):
            return {"ok": False, "error": f"ACCOUNT_INACTIVE_OR_STOPPED:{acc.id}"}

    clean_tid = (thread_id or "").strip()
    clean_name = re.sub(r"\s+", " ", (name or "")).strip()[:120]
    if not clean_tid or not clean_name:
        return {"ok": False, "error": "Thiếu thread_id hoặc tên mới."}

    cmd = ["group", "rename"] if is_group else ["friend", "alias"]
    ok, data, cli_err = run_zalo_cli_command(
        conn.home_dir,
        cmd,
        positionals=[clean_tid, clean_name],
    )
    if not ok:
        return {"ok": False, "connection_id": conn.id, "error": cli_err}

    ext_thread = f"zalo:{conn.id}:{clean_tid}"
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.ZALO.value,
            Conversation.external_thread_id == ext_thread,
        )
        .first()
    )
    if conv is not None:
        conv.customer_name = clean_name[:200]
        db.commit()

    return {
        "ok": True,
        "connection_id": conn.id,
        "thread_id": clean_tid,
        "name": clean_name,
        "is_group": bool(is_group),
        "result": data,
    }


def _parse_zalo_item_timestamp(item: dict[str, Any]):
    from datetime import UTC, datetime

    for k in ("ts", "timestamp", "createdAt", "created_at", "time"):
        raw = item.get(k)
        if raw is None or raw == "":
            continue
        try:
            fval = float(raw)
            if fval > 1e12:
                fval = fval / 1000.0
            if fval > 946684800:  # >= year 2000
                return datetime.fromtimestamp(fval, tz=UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            if isinstance(raw, str):
                try:
                    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
                except (ValueError, OverflowError):
                    continue
    return None


_ZALO_NUMERIC_MSG_ID_RE = re.compile(r"[1-9][0-9]{0,127}")
_ZALO_UIN_RE = re.compile(r"[1-9][0-9]{0,23}")


def _first_present(item: dict[str, Any], *keys: str) -> Any:
    """Return the first field value that is neither None nor empty string (preserves 0/False)."""
    for key in keys:
        val = item.get(key)
        if val is not None and val != "":
            return val
    return None


def _extract_reply_to_id(item: dict[str, Any]) -> str | None:
    from app.core.message_parity import extract_reply_ref_from_payload

    return extract_reply_ref_from_payload(item)


def _is_numeric_msg_id_gt(candidate: str, baseline: str) -> bool:
    if not (
        isinstance(candidate, str)
        and isinstance(baseline, str)
        and _ZALO_NUMERIC_MSG_ID_RE.fullmatch(candidate)
        and _ZALO_NUMERIC_MSG_ID_RE.fullmatch(baseline)
    ):
        return False
    return (len(candidate), candidate) > (len(baseline), baseline)


def _max_numeric_msg_id(a: str | None, b: str | None) -> str | None:
    valid_a = a if (isinstance(a, str) and _ZALO_NUMERIC_MSG_ID_RE.fullmatch(a)) else None
    valid_b = b if (isinstance(b, str) and _ZALO_NUMERIC_MSG_ID_RE.fullmatch(b)) else None
    if valid_a is None:
        return valid_b
    if valid_b is None:
        return valid_a
    return valid_a if (len(valid_a), valid_a) >= (len(valid_b), valid_b) else valid_b


def _normalize_utc_dt(raw: Any):
    from datetime import UTC, datetime

    if isinstance(raw, datetime):
        return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except (ValueError, OverflowError):
            return None
    return None


def _max_utc_dt(a: Any, b: Any):
    dt_a = _normalize_utc_dt(a)
    dt_b = _normalize_utc_dt(b)
    if dt_a is None:
        return dt_b
    if dt_b is None:
        return dt_a
    return dt_a if dt_a >= dt_b else dt_b


def _load_prior_message_watermarks(
    db: Session,
    conv_ids: list[str],
    *,
    fallback_recent_limit: int = 200,
) -> tuple[dict[str, str], dict[str, str], dict[str, Any], dict[str, Any]]:
    """Load max numeric external_msg_id and max created_at per conversation via bounded SQL."""
    prior_max_any_mid: dict[str, str] = {}
    prior_max_self_mid: dict[str, str] = {}
    prior_max_any_ts: dict[str, Any] = {}
    prior_max_self_ts: dict[str, Any] = {}
    if not conv_ids:
        return prior_max_any_mid, prior_max_self_mid, prior_max_any_ts, prior_max_self_ts

    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    is_self_expr = case((Message.sender_origin != SenderOrigin.CUSTOMER.value, 1), else_=0)

    if dialect_name in ("sqlite", "postgresql"):
        if dialect_name == "sqlite":
            is_valid_num = and_(
                Message.external_msg_id != "",
                func.length(Message.external_msg_id) <= 128,
                Message.external_msg_id.op("NOT GLOB")("*[^0-9]*"),
                not_(Message.external_msg_id.startswith("0")),
            )
            padded_num = func.substr(literal("0" * 128).concat(Message.external_msg_id), -128)
        else:
            is_valid_num = Message.external_msg_id.op("~")(r"^[1-9][0-9]{0,127}$")
            padded_num = func.lpad(Message.external_msg_id, 128, "0")
        max_num_expr = func.max(case((is_valid_num, padded_num), else_=None))
        for i in range(0, len(conv_ids), 500):
            chunk = conv_ids[i:i + 500]
            rows = (
                db.query(
                    Message.conversation_id,
                    is_self_expr.label("is_self"),
                    max_num_expr.label("max_padded_id"),
                    func.max(Message.created_at).label("max_ts"),
                )
                .filter(Message.conversation_id.in_(chunk))
                .group_by(Message.conversation_id, is_self_expr)
                .all()
            )
            for m_cid, is_self_flag, max_padded_id, max_ts in rows:
                unpadded = str(max_padded_id).lstrip("0") if max_padded_id else None
                best_any = _max_numeric_msg_id(prior_max_any_mid.get(m_cid), unpadded)
                if best_any is not None:
                    prior_max_any_mid[m_cid] = best_any
                best_any_ts = _max_utc_dt(prior_max_any_ts.get(m_cid), max_ts)
                if best_any_ts is not None:
                    prior_max_any_ts[m_cid] = best_any_ts
                if int(is_self_flag or 0) == 1:
                    best_self = _max_numeric_msg_id(prior_max_self_mid.get(m_cid), unpadded)
                    if best_self is not None:
                        prior_max_self_mid[m_cid] = best_self
                    best_self_ts = _max_utc_dt(prior_max_self_ts.get(m_cid), max_ts)
                    if best_self_ts is not None:
                        prior_max_self_ts[m_cid] = best_self_ts
        return prior_max_any_mid, prior_max_self_mid, prior_max_any_ts, prior_max_self_ts

    # Fallback for other dialects: bounded recent rows per conversation via ix_messages_thread_time.
    row_limit = max(1, min(500, int(fallback_recent_limit)))
    for m_cid in conv_ids:
        recent_rows = (
            db.query(Message.external_msg_id, Message.sender_origin, Message.created_at)
            .filter(Message.conversation_id == m_cid)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(row_limit)
            .all()
        )
        for m_ext_id, m_origin, m_created_at in recent_rows:
            best_any = _max_numeric_msg_id(prior_max_any_mid.get(m_cid), m_ext_id)
            if best_any is not None:
                prior_max_any_mid[m_cid] = best_any
            best_any_ts = _max_utc_dt(prior_max_any_ts.get(m_cid), m_created_at)
            if best_any_ts is not None:
                prior_max_any_ts[m_cid] = best_any_ts
            if m_origin != SenderOrigin.CUSTOMER.value:
                best_self = _max_numeric_msg_id(prior_max_self_mid.get(m_cid), m_ext_id)
                if best_self is not None:
                    prior_max_self_mid[m_cid] = best_self
                best_self_ts = _max_utc_dt(prior_max_self_ts.get(m_cid), m_created_at)
                if best_self_ts is not None:
                    prior_max_self_ts[m_cid] = best_self_ts
    return prior_max_any_mid, prior_max_self_mid, prior_max_any_ts, prior_max_self_ts


_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv")
_AUDIO_EXTS = (".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac")
_FILE_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar", ".txt", ".csv")


def _classify_zalo_attachment_kind(att_probe: str, msg_type_low: str, safe_url: str) -> str:
    """Classify attachment kind strictly without forcing non-image zdn.vn URLs to IMAGE."""
    probe = (att_probe or "").lower()
    mtype = (msg_type_low or "").lower()
    path_low = safe_url.lower().split("?", 1)[0]
    if any(k in probe for k in ("audio", "voice")):
        return "audio"
    if any(k in probe for k in ("video", "clip")):
        return "video"
    if any(k in probe for k in ("file", "doc", "pdf", "spreadsheet", "application/")):
        return "file"
    if any(k in probe for k in ("link", "url", "recommended")):
        return "link"
    if any(k in probe for k in ("image", "photo", "gif")):
        return "image"
    if "audio" in mtype or "voice" in mtype:
        return "audio"
    if "video" in mtype:
        return "video"
    if "file" in mtype or "doc" in mtype:
        return "file"
    if "link" in mtype or "recommended" in mtype or "webcontent" in mtype:
        return "link"
    if any(k in mtype for k in ("photo", "image", "gif")):
        return "image"
    if path_low.endswith(_AUDIO_EXTS):
        return "audio"
    if path_low.endswith(_VIDEO_EXTS):
        return "video"
    if path_low.endswith(_FILE_EXTS):
        return "file"
    if path_low.endswith(_IMAGE_EXTS):
        return "image"
    return "file"


def _format_zalo_attachment_tag(kind: str, safe_url: str, name: str = "") -> str:
    clean_name = (name or "").strip()[:80]
    if kind == "image":
        return f"[Ảnh đính kèm: {clean_name or 'Ảnh Zalo'}]({safe_url})"
    if kind == "audio":
        return f"[Tin nhắn thoại từ Zalo]({safe_url})"
    if kind == "video":
        return f"[Video đính kèm]({safe_url})"
    if kind == "link":
        return f"[Liên kết: {clean_name}]({safe_url})" if clean_name else safe_url
    return f"[Tệp đính kèm]({safe_url})"


def _format_zalo_item_content(item: dict[str, Any]) -> tuple[str, str, bool]:
    """
    Ported from Javis OS `zalo_personal_channel.chuan_hoa_tin`:
    Extract text caption AND safe HTTPS image/file attachments so captionless Zalo photos are never dropped!
    Returns `(formatted_text, raw_caption, has_attachments)`.
    """
    from app.connectors.meta_graph import sanitize_safe_https_attachment_url
    from app.connectors.zalo_content import (
        E2EE_PLACEHOLDER,
        describe_raw_kind,
        is_e2ee_ciphertext,
        location_of,
        location_text,
        raw_zalo_kind,
    )

    # Javis OS 0.708.2 (issue #2216): a shared location is a customer message the AI must see (delivery quotes).
    loc = location_of(item)
    if loc is not None:
        loc_line = location_text(loc)
        return loc_line, loc_line, False

    raw_content = item.get("content")
    raw_caption = ""
    att_lines: list[str] = []
    seen_att_urls: set[str] = set()
    msg_type_low = str(item.get("msgType") or item.get("type") or "").lower()

    if isinstance(raw_content, dict):
        raw_caption = str(raw_content.get("title") or raw_content.get("description") or raw_content.get("text") or "").strip()
        raw_img = str(raw_content.get("href") or raw_content.get("hd") or raw_content.get("thumb") or raw_content.get("url") or "").strip()
        safe_u = sanitize_safe_https_attachment_url(raw_img)
        if "sticker" in msg_type_low:
            att_lines.append("[Sticker từ Zalo]")
        elif safe_u:
            kind = _classify_zalo_attachment_kind(
                str(raw_content.get("type") or ""),
                msg_type_low,
                safe_u,
            )
            if kind == "file" and "zdn.vn" in safe_u.lower() and not any(
                k in msg_type_low for k in ("file", "doc", "video", "audio", "voice", "link", "recommended")
            ) and not any(h in safe_u.lower() for h in ("files.", "video.", "video-", "voice.", "audio.")):
                kind = "image"
            tag = _format_zalo_attachment_tag(kind, safe_u, str(raw_content.get("name") or ""))
            if tag not in att_lines:
                att_lines.append(tag)
                seen_att_urls.add(safe_u)
    else:
        raw_caption = str(raw_content if raw_content is not None else (item.get("text") or item.get("message") or "")).strip()

    # Javis OS zalo_e2ee: Signal ciphertext from an end-to-end encrypted chat -> placeholder, never an AI question.
    if raw_caption and is_e2ee_ciphertext(raw_caption):
        return E2EE_PLACEHOLDER, "", False
    # A flattened `[chat.sticker: {...}]` data line is not something the customer typed.
    raw_kind = raw_zalo_kind(raw_caption)
    if raw_kind:
        att_lines.append(describe_raw_kind(raw_kind))
        raw_caption = ""

    is_explicit_non_image = any(
        k in msg_type_low for k in ("file", "doc", "video", "audio", "voice", "link", "recommended", "webcontent")
    )
    for img_key in ("imageUrl", "image_url", "photoUrl", "thumb"):
        u_cand = str(item.get(img_key) or "").strip()
        if u_cand:
            safe_img = sanitize_safe_https_attachment_url(u_cand)
            if safe_img and safe_img not in seen_att_urls:
                kind = _classify_zalo_attachment_kind("", msg_type_low, safe_img)
                if not is_explicit_non_image and kind == "file":
                    kind = "image"
                tag = _format_zalo_attachment_tag(kind, safe_img, "Ảnh Zalo" if kind == "image" else "")
                if tag not in att_lines:
                    att_lines.append(tag)
                    seen_att_urls.add(safe_img)
                break

    att_obj = item.get("attachment")
    if isinstance(att_obj, dict):
        raw_att_url = str(
            _first_present(att_obj, "url", "href", "file_url", "image_url", "hd", "thumb") or ""
        ).strip()
        safe_att = sanitize_safe_https_attachment_url(raw_att_url)
        if safe_att and safe_att not in seen_att_urls:
            att_probe = " ".join(str(att_obj.get(k) or "") for k in ("type", "kind", "mime_type", "mimeType"))
            kind = _classify_zalo_attachment_kind(att_probe, msg_type_low, safe_att)
            tag = _format_zalo_attachment_tag(kind, safe_att, str(att_obj.get("name") or ""))
            if tag not in att_lines:
                att_lines.append(tag)
                seen_att_urls.add(safe_att)

    raw_atts = item.get("attachments")
    if isinstance(raw_atts, list):
        for att_item in raw_atts:
            if not isinstance(att_item, dict):
                continue
            raw_att_url = str(
                _first_present(att_item, "url", "href", "file_url", "image_url", "hd", "thumb") or ""
            ).strip()
            safe_att = sanitize_safe_https_attachment_url(raw_att_url)
            if not safe_att or safe_att in seen_att_urls:
                continue
            att_probe = " ".join(str(att_item.get(k) or "") for k in ("type", "kind", "mime_type", "mimeType"))
            kind = _classify_zalo_attachment_kind(att_probe, msg_type_low, safe_att)
            tag = _format_zalo_attachment_tag(kind, safe_att, str(att_item.get("name") or ""))
            if tag not in att_lines:
                att_lines.append(tag)
                seen_att_urls.add(safe_att)

    top_url = str(item.get("url") or "").strip()
    if top_url:
        safe_top = sanitize_safe_https_attachment_url(top_url)
        if safe_top and safe_top not in seen_att_urls and safe_top not in raw_caption:
            kind = _classify_zalo_attachment_kind("", msg_type_low or "link", safe_top)
            tag = _format_zalo_attachment_tag(kind, safe_top, str(item.get("linkTitle") or ""))
            if tag not in att_lines:
                att_lines.append(tag)
                seen_att_urls.add(safe_top)

    if "sticker" in msg_type_low and raw_caption and raw_caption.startswith("[") and raw_caption.endswith("]"):
        raw_caption = ""
        if "[Sticker từ Zalo]" not in att_lines:
            att_lines.append("[Sticker từ Zalo]")
    if not raw_caption and not att_lines:
        if "sticker" in msg_type_low:
            att_lines.append("[Sticker từ Zalo]")
        elif "voice" in msg_type_low or "audio" in msg_type_low:
            att_lines.append("[Tin nhắn thoại từ Zalo]")
        elif "video" in msg_type_low:
            att_lines.append("[Video từ Zalo]")
        elif "file" in msg_type_low:
            att_lines.append("[Tệp đính kèm từ Zalo]")
        elif "link" in msg_type_low or "recommended" in msg_type_low:
            att_lines.append("[Liên kết từ Zalo]")
        elif "photo" in msg_type_low or "image" in msg_type_low:
            att_lines.append("[Ảnh đính kèm từ Zalo]")

    if raw_caption and any(line.endswith(f"]({raw_caption})") for line in att_lines):
        raw_caption = ""

    # If raw_caption itself is just a bare photo URL, convert it into an image attachment tag
    if raw_caption and not att_lines and raw_caption.startswith("https://") and not is_explicit_non_image:
        safe_bare = sanitize_safe_https_attachment_url(raw_caption)
        if safe_bare:
            bare_low = safe_bare.lower()
            bare_path = bare_low.split("?", 1)[0]
            if bare_path.endswith(_IMAGE_EXTS) or (
                "zdn.vn" in bare_low
                and not bare_path.endswith(_FILE_EXTS + _VIDEO_EXTS + _AUDIO_EXTS)
                and not any(h in bare_low for h in ("files.", "video.", "video-", "voice.", "audio."))
            ):
                att_lines.append(f"[Ảnh đính kèm: Ảnh Zalo]({safe_bare})")
                raw_caption = ""

    parts = ([raw_caption] if raw_caption else []) + att_lines
    return "\n".join(parts).strip(), raw_caption, bool(att_lines)


def _item_has_late_enrichment_payload(
    item: dict[str, Any],
    *,
    known_sender: tuple[str, str] | None = None,
) -> bool:
    """Return True when an inbound Zalo message item carries alias/media/call/P1 or missing sender fields."""
    from app.core.message_parity import (
        extract_cli_msg_id,
        extract_p1_message_metadata,
        extract_reply_preview_from_payload,
    )

    if _extract_reply_to_id(item) or extract_cli_msg_id(item) or extract_reply_preview_from_payload(item):
        return True
    if extract_p1_message_metadata(item):
        return True
    for key in (
        "attachments",
        "imageUrl",
        "image_url",
        "thumbnailUrl",
        "mediaAssetIds",
        "media_asset_ids",
        "callMetadata",
        "call_metadata",
        "call",
    ):
        val = item.get(key)
        if val not in (None, "", [], {}):
            return True
    if known_sender is not None:
        cur_sid, cur_sname = known_sender
        in_sid = str(item.get("senderId") or item.get("sender_id") or "").strip()
        if in_sid and not cur_sid:
            return True
        in_sname = str(item.get("senderName") or item.get("sender_name") or "").strip()
        _placeholders = (
            "",
            "thanh vien nhom",
            "thành viên nhóm",
            "chưa xác định người gửi",
            "chua xac dinh nguoi gui",
            "khách",
            "khach",
        )
        if in_sname and in_sname.lower() not in _placeholders and cur_sname.lower() in _placeholders:
            return True
    if item.get("mentions") or item.get("mention") or item.get("senderAvatar"):
        return True
    raw_json = item.get("raw_json")
    if isinstance(raw_json, dict) and raw_json:
        return True
    if isinstance(raw_json, str) and raw_json.strip() and raw_json.strip() != "{}":
        low = raw_json.lower()
        if any(
            tok in low
            for tok in (
                "photo", "image", "file", "attachment", "link_url", "call",
                "duration", "reply_to", "climsgid", "cli_msg_id", "quote",
                "reaction", "vanished", "recalled", "edited", "pinned", "mention",
            )
        ):
            return True
    return False


def _extract_zalo_enrichment_args(db: Session, item: dict[str, Any]) -> dict[str, Any]:
    """Build keyword arguments for `merge_late_message_metadata` from a Zalo message item."""
    from app.connectors.ctdozlite import _extract_native_message_fields
    from app.core.desk_media import build_attachment_descriptor
    from app.core.message_parity import (
        extract_cli_msg_id,
        extract_p1_message_metadata,
        extract_reply_preview_from_payload,
    )
    from app.core.models import MediaAsset

    working = dict(item)
    if working.get("raw_json"):
        extracted = _extract_native_message_fields(working)
        for ek, ev in extracted.items():
            if ev not in (None, "", [], {}) and working.get(ek) in (None, "", [], {}):
                working[ek] = ev

    raw_atts = working.get("attachments")
    att_list: list[dict[str, Any]] = [
        dict(a) for a in (raw_atts if isinstance(raw_atts, list) else []) if isinstance(a, dict)
    ]
    media_urls: list[str] = []
    for k in ("imageUrl", "image_url"):
        val = working.get(k)
        if isinstance(val, str) and val.strip():
            media_urls.append(val.strip())

    raw_asset_ids = working.get("mediaAssetIds") or working.get("media_asset_ids")
    if isinstance(raw_asset_ids, list):
        for aid in raw_asset_ids[:8]:
            if isinstance(aid, str) and aid.strip():
                asset_row = db.get(MediaAsset, aid.strip())
                if asset_row is not None:
                    desc = build_attachment_descriptor(asset_row)
                    att_list.append(desc)
                    media_urls.append(desc["url"])

    call_meta = _first_present(working, "callMetadata", "call_metadata", "call")
    call_dict = dict(call_meta) if isinstance(call_meta, dict) else None
    reply_id = _extract_reply_to_id(working)
    cli_mid = extract_cli_msg_id(working)
    p1_meta = extract_p1_message_metadata(working)
    reply_preview = (
        None
        if p1_meta.get("is_recalled") is True
        else extract_reply_preview_from_payload(working)
    )

    classification = classify_message_content(working, str(working.get("text") or ""))
    for u in classification.get("media_urls") or []:
        if isinstance(u, str) and u not in media_urls:
            media_urls.append(u)

    c_kind = str(classification.get("content_kind") or "")
    if call_dict:
        c_kind = "CALL"
    elif att_list and c_kind in ("", "UNKNOWN", "TEXT"):
        kinds = {str(a.get("kind") or "").upper() for a in att_list if a.get("kind")}
        if len(kinds) > 1:
            c_kind = "MIXED"
        elif kinds == {"IMAGE"}:
            c_kind = "IMAGE_LIST" if len(att_list) > 1 else "IMAGE"
        elif kinds:
            c_kind = next(iter(kinds))

    edited_text = str(working.get("text") or "").strip() if p1_meta.get("is_edited") is True else None
    formatted_orig_text, _, _ = _format_zalo_item_content(working)
    original_text = None if p1_meta.get("is_recalled") is True else (formatted_orig_text or None)

    return {
        "content_kind": c_kind or None,
        "media_urls": media_urls or None,
        "attachments": att_list or None,
        "call_metadata": call_dict,
        "caption_text": None,
        "sender_id": str(working.get("senderId") or working.get("sender_id") or "").strip() or None,
        "sender_name": str(working.get("senderName") or working.get("sender_name") or "").strip() or None,
        "reply_to_id": reply_id or None,
        "cli_msg_id": cli_mid or None,
        "p1_metadata": p1_meta or None,
        "edited_text": edited_text or None,
        "original_text": original_text,
        "extra_metadata": {"reply_to_preview": reply_preview} if reply_preview else None,
    }


def sync_zalo_messages_to_inbox(
    db: Session,
    *,
    connection_id: str,
    raw_messages: list[dict[str, Any]] | None = None,
    history: bool = False,
    allow_desk_push: bool = False,
    defer_profile_refresh: bool = False,
) -> dict[str, Any]:
    """
    Import Zalo messages (either fetched live via `javis-zalo` or passed directly for tests/push)
    idempotently into CitiLap `Conversation` (`ChannelType.ZALO`) + `Message` + `CustomerProfile`.
    """
    from app.autosale.inbox_pro import (
        clear_conversation_ai_draft,
        find_matching_recent_outbound_message,
        get_account_yield_minutes,
        is_likely_channel_auto_greeting,
        mark_conversation_read,
        mark_conversation_unread,
        record_human_yield_window,
        can_reply_to_import,
        trigger_ai_for_inbound_conversation,
    )
    from app.core.models import (
        ConversationContext,
        ConversationInboxState,
        Task,
        TaskOrigin,
        TaskStatus,
    )

    conn = db.get(ExternalConnection, connection_id)
    if conn is None or conn.connector_type not in ("zalo_personal", "zalo_ctdozlite"):
        return {"ok": False, "error": f"ZALO_CONNECTION_NOT_FOUND:{connection_id}"}
    acc_id = conn.account_id or _ensure_zalo_sale_account(db, own_id=conn.external_id or conn.id, label=conn.label).id

    native = conn.connector_type == "zalo_ctdozlite"
    caller_history = bool(history)
    native_uid = conn.external_id
    poll_offset = None
    poll_version_meta: dict[str, Any] | None = None
    poll_res: dict[str, Any] = {}
    items: list[dict[str, Any]]
    if native and raw_messages is not None and not allow_desk_push:
        return {"ok": False, "error": "CTDOZLITE_REST_ONLY"}
    if raw_messages is not None:
        items = raw_messages
    else:
        try:
            if native:
                from app.connectors.ctdozlite import SessionProblem, poll_messages

                before_poll = json.loads(conn.meta_json or "{}")
                if before_poll.get("relay_mode"):
                    return {"ok": False, "error": "ZALO_RELAY_PUSH_ONLY"}
                try:
                    poll_res = poll_messages(conn, history=history)
                except SessionProblem as problem:
                    db.rollback()
                    return {"ok": False, "error": str(problem)}
                after_poll = json.loads(conn.meta_json or "{}")
                poll_offset = after_poll.get("offset")
                if "api_version" in after_poll or "supports_v2_api" in after_poll:
                    poll_version_meta = {
                        "api_version": str(after_poll.get("api_version") or ""),
                        "supports_v2_api": bool(after_poll.get("supports_v2_api")),
                    }
                history = True  # REST returns stored history, never a live delivery.
            else:
                if not conn.home_dir:
                    return {"ok": False, "error": "Thiếu thư mục phiên Zalo."}
                if settings.ai_provider_mode == "heuristic_fallback":
                    return {"ok": True, "connection_id": conn.id, "imported_messages": 0, "skipped_offline": True}
                poll_res = zalo_live_pool.poll_messages(
                    connection_id=conn.id,
                    home_dir=conn.home_dir,
                    push_url=build_zalo_push_url(conn.id),
                )
            if not poll_res.get("ok") or poll_res.get("alive") is False:
                return {"ok": False, "error": "ZALO_POLL_FAILED"}
            items = [x for x in (poll_res.get("messages") or []) if isinstance(x, dict)]
        except Exception as exc:
            if native:
                db.rollback()
                return {"ok": False, "error": "Không đọc được ctdozlite. Kiểm tra ứng dụng và tài khoản đang đăng nhập."}
            return {"ok": False, "connection_id": conn.id, "error": f"Lỗi đọc Zalo Live MCP: {str(exc)[:240]}"}

    unread_watermarks: dict[str, str] = {}
    if native and raw_messages is None and not caller_history:
        raw_wm = poll_res.get("unread_watermarks")
        if isinstance(raw_wm, dict):
            for wm_tid, wm_mid in raw_wm.items():
                if (
                    isinstance(wm_tid, str)
                    and wm_tid.strip()
                    and isinstance(wm_mid, str)
                    and _ZALO_NUMERIC_MSG_ID_RE.fullmatch(wm_mid.strip())
                ):
                    unread_watermarks[wm_tid.strip()] = wm_mid.strip()

    lock_wait_ms = 0.0
    if native:
        # Serialize concurrent REST and Desk batches only after all provider IO is complete.
        t_lock_start = time.perf_counter()
        db.refresh(conn, with_for_update=True)
        t_lock_acquired = time.perf_counter()
        lock_wait_ms = (t_lock_acquired - t_lock_start) * 1000.0
        if (
            not conn.enabled
            or conn.account_id != acc_id
            or conn.external_id != native_uid
            or conn.connector_type != "zalo_ctdozlite"
            or not isinstance(conn.external_id, str)
            or not _ZALO_UIN_RE.fullmatch(conn.external_id)
        ):
            return {"ok": False, "error": "CTDOZLITE_ACCOUNT_CHANGED"}
        if raw_messages is None:
            current = json.loads(conn.meta_json or "{}")
            if current.get("relay_mode") or current.get("api_port") != before_poll.get("api_port"):
                return {"ok": False, "error": "CTDOZLITE_ACCOUNT_CHANGED"}
            updated_meta = dict(current)
            meta_changed = False
            # refresh discards the unflushed rotating cursor and detected version metadata.
            # Keep newer settings and competing polls.
            if poll_offset is not None and current.get("offset") == before_poll.get("offset"):
                if updated_meta.get("offset") != poll_offset:
                    updated_meta["offset"] = poll_offset
                    meta_changed = True
            if (
                poll_version_meta is not None
                and current.get("api_version") == before_poll.get("api_version")
                and current.get("supports_v2_api") == before_poll.get("supports_v2_api")
            ):
                if (
                    updated_meta.get("api_version") != poll_version_meta["api_version"]
                    or updated_meta.get("supports_v2_api") is not poll_version_meta["supports_v2_api"]
                ):
                    updated_meta.update(poll_version_meta)
                    meta_changed = True
            if meta_changed:
                conn.meta_json = json.dumps(updated_meta)
    else:
        t_lock_acquired = time.perf_counter()

    acked_msg_ids: list[str] = []
    acked_msg_id_set: set[str] = set()
    rejected_items: list[dict[str, str]] = []
    rejected_keys: set[tuple[str, str]] = set()

    def _mark_acked(mid_val: str) -> None:
        if mid_val and mid_val not in acked_msg_id_set:
            acked_msg_id_set.add(mid_val)
            acked_msg_ids.append(mid_val)
            # Ensure strict disjointness: a msg_id legitimately acked in this batch
            # cannot also appear in rejected_items.
            rejected_items[:] = [r for r in rejected_items if r.get("msg_id") != mid_val]
            rejected_keys.difference_update({k for k in rejected_keys if k[0] == mid_val})

    def _mark_rejected(mid_val: str, reason: str) -> None:
        if mid_val and mid_val in acked_msg_id_set:
            return
        key = (mid_val, reason)
        if key not in rejected_keys:
            rejected_keys.add(key)
            rejected_items.append({"msg_id": mid_val, "reason": reason})

    valid_items: list[tuple[dict[str, Any], str, str]] = []
    for raw_item in items:
        if not isinstance(raw_item, dict):
            _mark_rejected("", "INVALID_ITEM_TYPE")
            continue
        raw_tid = _first_present(raw_item, "threadId", "thread_id")
        raw_mid = _first_present(raw_item, "msgId", "msg_id", "id")
        tid_s = str(raw_tid).strip() if raw_tid is not None and not isinstance(raw_tid, bool) else ""
        mid_s = str(raw_mid).strip() if raw_mid is not None and not isinstance(raw_mid, bool) else ""
        if not tid_s or not mid_s:
            _mark_rejected(mid_s, "MISSING_REQUIRED_ID")
            continue
        valid_items.append((raw_item, tid_s, mid_s))

    unique_mids = list(dict.fromkeys(mid_s for _, _, mid_s in valid_items))
    known_ids: dict[str, tuple[str, bool]] = {}
    known_ext_threads: dict[str, str] = {}
    known_senders: dict[str, tuple[str, str]] = {}
    prior_max_any_mid_by_conv: dict[str, str] = {}
    prior_max_self_mid_by_conv: dict[str, str] = {}
    prior_max_any_ts_by_conv: dict[str, Any] = {}
    prior_max_self_ts_by_conv: dict[str, Any] = {}
    for i in range(0, len(unique_mids), 500):
        for m_ext_id, m_cid, m_origin, mc_sid, mc_sname, c_ext_thread in (
            db.query(
                Message.external_msg_id,
                Message.conversation_id,
                Message.sender_origin,
                MessageContent.sender_id,
                MessageContent.sender_name,
                Conversation.external_thread_id,
            )
            .outerjoin(MessageContent, MessageContent.message_id == Message.id)
            .outerjoin(Conversation, Conversation.id == Message.conversation_id)
            .filter(
                Message.account_id == acc_id,
                Message.channel_type == ChannelType.ZALO.value,
                Message.external_msg_id.in_(unique_mids[i:i + 500]),
            )
        ):
            known_ids[m_ext_id] = (m_cid, m_origin != SenderOrigin.CUSTOMER.value)
            known_ext_threads[m_ext_id] = str(c_ext_thread or "")
            known_senders[m_ext_id] = (str(mc_sid or "").strip(), str(mc_sname or "").strip())
            if unread_watermarks and m_cid:
                best_any = _max_numeric_msg_id(prior_max_any_mid_by_conv.get(m_cid), m_ext_id)
                if best_any is not None:
                    prior_max_any_mid_by_conv[m_cid] = best_any
                if m_origin != SenderOrigin.CUSTOMER.value:
                    best_self = _max_numeric_msg_id(prior_max_self_mid_by_conv.get(m_cid), m_ext_id)
                    if best_self is not None:
                        prior_max_self_mid_by_conv[m_cid] = best_self

    batch_max_self_mid_by_tid: dict[str, str] = {}
    if unread_watermarks:
        for item, tid_s, mid_s in valid_items:
            if bool(_first_present(item, "isSelf", "is_self", "is_outgoing")):
                best = _max_numeric_msg_id(batch_max_self_mid_by_tid.get(tid_s), mid_s)
                if best is not None:
                    batch_max_self_mid_by_tid[tid_s] = best

    confirmed_tids: set[str] = set()
    deduped = 0
    work_items: list[tuple[dict[str, Any], str, str]] = []
    if native:
        # Confirm the provider on an existing thread even when all of its IDs were imported by javis-zalo.
        confirmed_tids = set(
            db.scalars(
                db.query(ConversationContext.native_thread_id)
                .join(Conversation)
                .filter(
                    Conversation.account_id == acc_id,
                    ConversationContext.provider == "ctdozlite",
                )
                .statement
            )
        )
        for entry in valid_items:
            raw_item, tid_s, mid_s = entry
            if (
                mid_s in known_ids
                and tid_s in confirmed_tids
                and not _item_has_late_enrichment_payload(raw_item, known_sender=known_senders.get(mid_s))
            ):
                is_self_in = bool(_first_present(raw_item, "isSelf", "is_self", "is_outgoing"))
                owner_info = known_ids[mid_s]
                expected_ext = f"zalo:{conn.id}:{tid_s}"
                if known_ext_threads.get(mid_s) == expected_ext and owner_info[1] == is_self_in:
                    _mark_acked(mid_s)
                else:
                    _mark_rejected(mid_s, "OWNER_MISMATCH")
                deduped += 1
            else:
                work_items.append(entry)
    else:
        work_items = valid_items

    conv_by_ext_thread: dict[str, Conversation] = {}
    ctx_by_conv_id: dict[str, ConversationContext] = {}
    prior_inbox_snapshot_by_conv: dict[str, tuple[bool, int]] = {}
    acc_obj: Account | None = None

    if work_items:
        acc_obj = db.get(Account, acc_id)
        ext_threads = list(dict.fromkeys(f"zalo:{conn.id}:{tid_s}" for _, tid_s, _ in work_items))
        for i in range(0, len(ext_threads), 500):
            for c_row in (
                db.query(Conversation)
                .filter(
                    Conversation.channel_type == ChannelType.ZALO.value,
                    Conversation.account_id == acc_id,
                    Conversation.external_thread_id.in_(ext_threads[i:i + 500]),
                )
                .all()
            ):
                conv_by_ext_thread[c_row.external_thread_id] = c_row

        conv_ids = [c_row.id for c_row in conv_by_ext_thread.values()]
        for i in range(0, len(conv_ids), 500):
            for ctx_row in (
                db.query(ConversationContext)
                .filter(ConversationContext.conversation_id.in_(conv_ids[i:i + 500]))
                .all()
            ):
                ctx_by_conv_id[ctx_row.conversation_id] = ctx_row

        if unread_watermarks:
            wm_conv_ids = [
                c_row.id
                for ext, c_row in conv_by_ext_thread.items()
                if ext.split(":", 2)[2] in unread_watermarks
            ]
            for i in range(0, len(wm_conv_ids), 500):
                chunk = wm_conv_ids[i:i + 500]
                for st_row in (
                    db.query(ConversationInboxState)
                    .filter(ConversationInboxState.conversation_id.in_(chunk))
                    .all()
                ):
                    prior_inbox_snapshot_by_conv[st_row.conversation_id] = (
                        bool(st_row.is_unread),
                        int(st_row.unread_count or 0),
                    )
            agg_any_mid, agg_self_mid, agg_any_ts, agg_self_ts = _load_prior_message_watermarks(db, wm_conv_ids)
            for m_cid, agg_id in agg_any_mid.items():
                best_any = _max_numeric_msg_id(prior_max_any_mid_by_conv.get(m_cid), agg_id)
                if best_any is not None:
                    prior_max_any_mid_by_conv[m_cid] = best_any
            for m_cid, agg_sid in agg_self_mid.items():
                best_self = _max_numeric_msg_id(prior_max_self_mid_by_conv.get(m_cid), agg_sid)
                if best_self is not None:
                    prior_max_self_mid_by_conv[m_cid] = best_self
            prior_max_any_ts_by_conv.update(agg_any_ts)
            prior_max_self_ts_by_conv.update(agg_self_ts)

    rest_unread_candidate_by_conv: dict[str, str] = {}

    imported = 0
    enriched_messages = 0
    touched_convs: set[str] = set()
    from datetime import datetime

    latest_customer_text_by_conv: dict[str, tuple[str, datetime | None, str | None]] = {}
    expected_provider = "ctdozlite" if native else "zalo"

    for item, tid, mid in work_items:
        is_self = bool(_first_present(item, "isSelf", "is_self", "is_outgoing"))
        if (
            native
            and mid in known_ids
            and tid in confirmed_tids
            and not _item_has_late_enrichment_payload(item, known_sender=known_senders.get(mid))
        ):
            expected_ext = f"zalo:{conn.id}:{tid}"
            if known_ext_threads.get(mid) == expected_ext and known_ids[mid][1] == is_self:
                _mark_acked(mid)
            else:
                _mark_rejected(mid, "OWNER_MISMATCH")
            deduped += 1
            continue
        ext_thread = f"zalo:{conn.id}:{tid}"
        conv = conv_by_ext_thread.get(ext_thread)
        owner = known_ids.get(mid)
        if owner is not None and (conv is None or owner != (conv.id, is_self)):
            # Reject misrouted replays before they can rename a peer or attach media.
            _mark_rejected(mid, "OWNER_MISMATCH")
            deduped += 1
            continue
        text, raw_caption, has_attachments = _format_zalo_item_content(item)
        from app.core.message_parity import extract_p1_message_metadata as _extract_p1_for_gate

        item_p1_gate = _extract_p1_for_gate(item)
        has_out_of_order_p1_event = bool(
            item_p1_gate.get("is_recalled") is True
            or item_p1_gate.get("is_edited") is True
            or isinstance(item_p1_gate.get("is_pinned"), bool)
            or (owner is not None and isinstance(item_p1_gate.get("reactions"), list))
            or bool(item_p1_gate.get("reactions"))
        )
        if not text and not has_out_of_order_p1_event and not (
            owner and _item_has_late_enrichment_payload(item, known_sender=known_senders.get(mid))
        ):
            _mark_rejected(mid, "EMPTY_CONTENT")
            continue
        existing_ctx = ctx_by_conv_id.get(conv.id) if conv is not None else None

        raw_thread_type = _first_present(item, "threadType", "thread_type", "chatType", "chat_type")
        explicit_kind = normalize_thread_kind(raw_thread_type)
        if explicit_kind is not None:
            thread_kind = explicit_kind
        elif existing_ctx is not None and existing_ctx.peer_kind in ("PERSON", "GROUP"):
            thread_kind = existing_ctx.peer_kind
        else:
            thread_kind = "PERSON"
        is_group = thread_kind == "GROUP"
        peer_kind = "GROUP" if is_group else "PERSON"
        thread_type_str = str(raw_thread_type) if raw_thread_type is not None else ("1" if is_group else "0")

        sent_at = _parse_zalo_item_timestamp(item)
        if sent_at is not None:
            msg_ts = sent_at
        elif history:
            from datetime import UTC, timedelta

            # Never stamp a timestamp-less historical backfill message with utcnow(),
            # which would falsely displace newer messages as the latest message.
            earliest_existing = (
                db.query(func.min(Message.created_at))
                .filter(Message.conversation_id == conv.id)
                .scalar()
                if conv is not None
                else None
            )
            earliest_norm = _normalize_utc_dt(earliest_existing)
            if earliest_norm is not None:
                msg_ts = earliest_norm - timedelta(seconds=1)
            else:
                msg_ts = datetime(2000, 1, 1, tzinfo=UTC)
        else:
            msg_ts = utcnow()
        thread_name = str(item.get("threadName") or item.get("thread_name") or "").strip()
        sender_name = str(item.get("senderName") or item.get("sender_name") or item.get("dName") or "").strip()
        if is_group:
            display_name = thread_name or f"Nhom Zalo {tid[-6:]}"
            sender_name = sender_name or str(item.get("fromName") or "").strip() or ("" if is_self else "Thanh vien nhom")
        elif is_self:
            # Own message sender is Sale. Conversation identity remains customer thread.
            display_name = thread_name or f"Khach Zalo {tid[-6:]}"
        else:
            display_name = sender_name or thread_name or f"Khach Zalo {tid[-6:]}"
        is_placeholder_display = is_generated_zalo_placeholder_name(display_name, tid, is_group=is_group)
        prev_source_title = (
            (existing_ctx.display_name or "").strip()
            if (existing_ctx is not None and existing_ctx.peer_kind == peer_kind and existing_ctx.native_thread_id == tid)
            else ""
        )
        auto_copied_name = ""
        if conv is None:
            init_ho = HandoffState.HUMAN_ACTIVE.value
            if not native and not is_self and acc_obj is not None:
                if acc_obj.messenger_mode == MessengerMode.AI_AUTO.value:
                    init_ho = HandoffState.AI_AUTO.value
                elif acc_obj.messenger_mode == MessengerMode.AI_DRAFT.value:
                    init_ho = HandoffState.AI_DRAFT.value
            conv = Conversation(
                id=f"conv_zalo_{uuid.uuid4().hex[:10]}",
                channel_type=ChannelType.ZALO.value,
                account_id=acc_id,
                external_thread_id=ext_thread,
                customer_name=display_name[:200],
                source_tag=f"src:zalo:{conn.id}",
                handoff_state=init_ho,
                handoff_version=1,
                context_version=1,
                sync_state=SyncState.READY.value,
                created_at=utcnow(),
            )
            db.add(conv)
            db.flush()
            conv_by_ext_thread[ext_thread] = conv
            if is_group and not is_placeholder_display:
                auto_copied_name = conv.customer_name
        elif display_name and not is_placeholder_display and is_generated_zalo_placeholder_name(
            conv.customer_name, tid, is_group=is_group
        ):
            conv.customer_name = display_name[:200]
            if is_group:
                auto_copied_name = conv.customer_name
        elif (
            is_group
            and existing_ctx is not None
            and not native_group_auto_copied_name(existing_ctx)
            and bool(prev_source_title)
            and not is_generated_zalo_placeholder_name(prev_source_title, tid, is_group=True)
            and (conv.customer_name or "").strip().casefold() == prev_source_title.casefold()
        ):
            auto_copied_name = (conv.customer_name or "").strip()

        avatar = (
            safe_group_avatar(item.get("groupAvatar"), allow_reset=True)
            if native and is_group and (allow_desk_push or raw_messages is None) else ""
        )
        count = item.get("memberCount") if native and is_group else None
        if type(count) is not int or not 0 < count <= 2**31 - 1:
            count = None
        avatar_update = "" if avatar.endswith("/default") else avatar
        needs_ctx_upsert = (
            existing_ctx is None
            or (bool(auto_copied_name) and auto_copied_name != native_group_auto_copied_name(existing_ctx))
            or (count is not None and count != native_group_count(existing_ctx))
            or (bool(avatar) and avatar_update != native_group_avatar(existing_ctx))
            or existing_ctx.peer_kind != peer_kind
            or existing_ctx.provider != expected_provider
            or existing_ctx.native_thread_id != tid
            or (
                bool(display_name)
                and not is_placeholder_display
                and existing_ctx.display_name != display_name[:256]
            )
            or (raw_thread_type is not None and existing_ctx.thread_type != thread_type_str[:32])
        )
        if needs_ctx_upsert:
            existing_ctx = upsert_conversation_context(
                db,
                conversation_id=conv.id,
                peer_kind=peer_kind,
                thread_type=thread_type_str,
                native_thread_id=tid,
                display_name=(
                    existing_ctx.display_name if is_placeholder_display and native and is_group
                    and existing_ctx and existing_ctx.native_thread_id == tid and existing_ctx.peer_kind == "GROUP"
                    and existing_ctx.display_name else display_name
                ),
                provider=expected_provider,
                evidence={
                    "threadType": raw_thread_type if raw_thread_type is not None else thread_type_str,
                    "threadName": thread_name,
                    **({"groupAvatar": avatar_update} if avatar else {}),
                    **({"memberCount": count} if count is not None else {}),
                    **({"autoCopiedCustomerName": auto_copied_name} if auto_copied_name else {}),
                },
            )
            ctx_by_conv_id[conv.id] = existing_ctx
            if native:
                confirmed_tids.add(tid)

        member_id = str(item.get("senderId") or "").strip()
        member_avatar = (
            safe_group_avatar(item.get("senderAvatar"))
            if native and allow_desk_push and is_group and not is_self and member_id != "0"
            and member_id.isascii() and member_id.isdigit() and len(member_id) <= 128 else ""
        )
        already_known = mid in known_ids
        if already_known:
            deduped += 1
            if _item_has_late_enrichment_payload(item, known_sender=known_senders.get(mid)):
                existing_msg_row = (
                    db.query(Message)
                    .filter(
                        Message.channel_type == ChannelType.ZALO.value,
                        Message.account_id == acc_id,
                        Message.conversation_id == conv.id,
                        Message.external_msg_id == mid,
                    )
                    .first()
                )
                if existing_msg_row is not None:
                    from app.core.desk_sync import merge_late_message_metadata

                    enrich_args = _extract_zalo_enrichment_args(db, item)
                    if member_avatar and existing_msg_row.sender_origin == SenderOrigin.CUSTOMER.value:
                        enrich_args["extra_metadata"] = {
                            **(enrich_args.get("extra_metadata") or {}), "sender_avatar_url": member_avatar,
                        }
                    enrich_res = merge_late_message_metadata(
                        db,
                        message=existing_msg_row,
                        source="zalo_late_enrichment",
                        commit=False,
                        **enrich_args,
                    )
                    if enrich_res.get("updated"):
                        enriched_messages += 1
                        touched_convs.add(existing_msg_row.conversation_id)
            _mark_acked(mid)
            if is_self:
                latest_customer_text_by_conv.pop(conv.id, None)
            continue

        matched_own_echo: Message | None = None
        if is_self:
            _LOCAL_OUTBOUND_PREFIXES = ("m_hum_ui_", "m_desk_", "m_ai_", "zalo_sent_")
            matched_own_echo = find_matching_recent_outbound_message(
                db,
                conversation_id=conv.id,
                content_text=text,
                remote_msg_id=mid,
            )
            if matched_own_echo is not None:
                cur_ext = str(matched_own_echo.external_msg_id or "").strip()
                if cur_ext and cur_ext != mid and not cur_ext.startswith(_LOCAL_OUTBOUND_PREFIXES):
                    # T05: Already bound to a different provider msg_id; look for an unbound local outbound echo instead.
                    from app.autosale.inbox_pro import normalize_message_text_for_dedup

                    norm_in = normalize_message_text_for_dedup(text)
                    matched_own_echo = None
                    if norm_in:
                        from datetime import UTC, timedelta

                        cutoff = utcnow() - timedelta(seconds=180)
                        recent_unbound = (
                            db.query(Message)
                            .filter(
                                Message.conversation_id == conv.id,
                                Message.sender_origin != SenderOrigin.CUSTOMER.value,
                            )
                            .order_by(Message.created_at.desc())
                            .limit(12)
                            .all()
                        )
                        for cand in recent_unbound:
                            c_dt = cand.created_at
                            if c_dt is not None:
                                if c_dt.tzinfo is None:
                                    c_dt = c_dt.replace(tzinfo=UTC)
                                if c_dt < cutoff:
                                    continue
                            c_ext = str(cand.external_msg_id or "").strip()
                            if c_ext.startswith(_LOCAL_OUTBOUND_PREFIXES) and (
                                normalize_message_text_for_dedup(cand.content_text) == norm_in
                            ):
                                matched_own_echo = cand
                                break
            if matched_own_echo is not None:
                ext_id_updated = False
                if str(matched_own_echo.external_msg_id or "").startswith(_LOCAL_OUTBOUND_PREFIXES):
                    matched_own_echo.external_msg_id = mid[:128]
                    ext_id_updated = True
                enrich_updated = False
                if _item_has_late_enrichment_payload(item, known_sender=known_senders.get(mid)):
                    from app.core.desk_sync import merge_late_message_metadata

                    enrich_args = _extract_zalo_enrichment_args(db, item)
                    enrich_res = merge_late_message_metadata(
                        db,
                        message=matched_own_echo,
                        source="zalo_echo_reconcile",
                        commit=False,
                        **enrich_args,
                    )
                    enrich_updated = bool(enrich_res.get("updated"))
                if ext_id_updated and not enrich_updated:
                    from app.core.desk_sync import record_desk_sync_event
                    from app.core.message_parity import build_message_sync_payload

                    echo_mc = db.get(MessageContent, matched_own_echo.id, populate_existing=True)
                    echo_payload = build_message_sync_payload(
                        db,
                        msg=matched_own_echo,
                        meta=echo_mc,
                        conv=conv,
                        context=existing_ctx,
                        account_name=(acc_obj.name if acc_obj and acc_obj.name else ""),
                        is_historical=bool(history),
                    )
                    record_desk_sync_event(
                        db,
                        event_type="message.updated",
                        conversation_id=conv.id,
                        account_id=acc_id,
                        entity_id=matched_own_echo.id,
                        source="zalo_echo_reconcile",
                        payload=echo_payload,
                        commit=False,
                        defer_broadcast=True,
                    )
                known_ids[mid] = (conv.id, True)
                known_ext_threads[mid] = ext_thread
                _mark_acked(mid)
                deduped += 1
                latest_customer_text_by_conv.pop(conv.id, None)
                continue

        ledger_hit: dict[str, Any] | None = None
        if not history and is_self:
            # Javis OS #1775: echo of something CitiLap itself sent (AI reply, AI Director tool, follow-up,
            # Closing-Suite greeting) that arrived before/without a local Message row, or came back cut/tagged.
            from app.connectors import zalo_sent_ledger

            ledger_hit = zalo_sent_ledger.take(
                conn.id,
                tid,
                text=raw_caption or text,
                message_id=mid,
                is_media=has_attachments and not raw_caption,
            )

        # Only an AI-origin ledger echo skips the takeover; a HUMAN-origin send keeps the conservative behaviour.
        if not history and is_self and (ledger_hit is None or ledger_hit.get("origin") != "AI"):
            from app.autosale.smart_delay import cancel_inbound_message_batch

            cancel_inbound_message_batch(db, conversation_id=conv.id)
            # Owner/Sale sent directly from Zalo phone/desktop app -> apply takeover or Javis yield cooldown
            yield_min = get_account_yield_minutes(db, acc_id)
            if yield_min < 0:
                conv.handoff_state = HandoffState.HUMAN_ACTIVE.value
                conv.takeover_acked_at = utcnow()
            elif yield_min > 0 and not is_likely_channel_auto_greeting(db, conv.id, echo_timestamp=msg_ts):
                record_human_yield_window(db, conv.id, minutes=yield_min, now_utc=utcnow(), commit=False)
            conv.handoff_version = (conv.handoff_version or 1) + 1
            for pending_ai in (
                db.query(Task)
                .filter(
                    Task.conversation_id == conv.id,
                    Task.origin == TaskOrigin.AI.value,
                    Task.status.in_([TaskStatus.PENDING.value, TaskStatus.LEASED.value]),
                )
                .all()
            ):
                pending_ai.status = TaskStatus.CANCELLED_STALE.value
                pending_ai.error_message = "Cancelled by external Zalo phone/app reply"
            clear_conversation_ai_draft(db, conv.id, commit=False)
            mark_conversation_read(db, conv.id, commit=False)
            latest_customer_text_by_conv.pop(conv.id, None)

        if ledger_hit is not None:
            own_origin = (
                SenderOrigin.AI.value if ledger_hit.get("origin") == "AI" else SenderOrigin.HUMAN_CHATWOOT.value
            )
        else:
            own_origin = SenderOrigin.HUMAN_CHATWOOT.value
        from app.core.message_parity import (
            build_message_sync_payload,
            extract_cli_msg_id,
            extract_p1_message_metadata,
            extract_reply_preview_from_payload,
        )

        working_item = dict(item)
        if working_item.get("raw_json"):
            from app.connectors.ctdozlite import _extract_native_message_fields

            extracted_native = _extract_native_message_fields(working_item)
            for ek, ev in extracted_native.items():
                if ev not in (None, "", [], {}) and working_item.get(ek) in (None, "", [], {}):
                    working_item[ek] = ev
        cli_msg_id = extract_cli_msg_id(working_item)
        p1_meta = extract_p1_message_metadata(working_item)
        is_recalled_new = p1_meta.get("is_recalled") is True
        final_content_text = "[Tin nhắn đã thu hồi]" if is_recalled_new else text
        effective_caption = "" if is_recalled_new else raw_caption

        stored_message = Message(
            id=f"msg_zalo_{uuid.uuid4().hex[:10]}",
            conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_msg_id=mid,
            sender_origin=own_origin if is_self else SenderOrigin.CUSTOMER.value,
            source_id="zalo_ledger_echo" if ledger_hit is not None else None,
            content_text=final_content_text,
            created_at=msg_ts,
        )
        db.add(stored_message)
        known_ids[mid] = (conv.id, is_self)
        known_ext_threads[mid] = ext_thread
        classification = classify_message_content({} if is_recalled_new else working_item, final_content_text)
        classification.update({
            "caption_text": effective_caption, "is_historical": history,
            "source_provider": conn.connector_type, "connection_id": conn.id,
        })
        if member_avatar and not is_recalled_new:
            classification["sender_avatar_url"] = member_avatar
        if is_recalled_new:
            classification["media_urls"] = []
        reply_to_id = _extract_reply_to_id(working_item)
        if reply_to_id:
            classification["reply_to_id"] = reply_to_id
            if not is_recalled_new:
                reply_preview = extract_reply_preview_from_payload(working_item)
                if reply_preview:
                    classification["reply_to_preview"] = reply_preview
        if cli_msg_id:
            classification["cli_msg_id"] = cli_msg_id
            classification["cli_msg_ids"] = [cli_msg_id]
        if p1_meta:
            for pk, pv in p1_meta.items():
                if is_recalled_new and pk in ("media_metadata", "mentions"):
                    continue
                classification[pk] = pv
        if not is_recalled_new:
            thumb_url = working_item.get("thumbnailUrl")
            if isinstance(thumb_url, str) and thumb_url.strip():
                classification["thumbnail_url"] = thumb_url.strip()[:1024]
            raw_atts_in = working_item.get("attachments")
            if isinstance(raw_atts_in, list) and raw_atts_in:
                from app.core.desk_sync import _sanitize_attachment_entry

                sanitized_atts = [
                    sa for a in raw_atts_in[:50]
                    if isinstance(a, dict) and (sa := _sanitize_attachment_entry(a)) is not None
                ]
                if sanitized_atts:
                    if any(isinstance(a.get("album_index"), int) for a in sanitized_atts):
                        sanitized_atts = [
                            a for _, a in sorted(
                                enumerate(sanitized_atts),
                                key=lambda pair: (
                                    0 if isinstance(pair[1].get("album_index"), int) else 1,
                                    pair[1].get("album_index", 0) if isinstance(pair[1].get("album_index"), int) else pair[0],
                                    pair[0],
                                ),
                            )
                        ]
                        ordered_urls = [
                            u for u in (a.get("url") for a in sanitized_atts)
                            if isinstance(u, str)
                        ]
                        existing_cls_urls = [
                            u for u in (classification.get("media_urls") or [])
                            if isinstance(u, str) and u not in ordered_urls
                        ]
                        classification["media_urls"] = (ordered_urls + existing_cls_urls)[:50]
                    classification["attachments"] = sanitized_atts
        stored_mc = upsert_message_content(
            db,
            message_id=stored_message.id,
            classification=classification,
            sender_id=str(working_item.get("senderId") or working_item.get("sender_id") or ""),
            sender_name=sender_name,
        )
        conv.context_version = (conv.context_version or 1) + 1
        db.flush()
        from app.core.desk_sync import merge_late_message_metadata, record_desk_sync_event

        enrich_extra_ids = working_item.get("mediaAssetIds") or working_item.get("media_asset_ids")
        enrich_call = _first_present(working_item, "callMetadata", "call_metadata", "call")
        if (isinstance(enrich_extra_ids, list) and enrich_extra_ids) or isinstance(enrich_call, dict):
            merge_late_message_metadata(
                db,
                message=stored_message,
                source="zalo_personal",
                commit=False,
                **_extract_zalo_enrichment_args(db, working_item),
            )
            stored_mc = db.get(MessageContent, stored_message.id, populate_existing=True) or stored_mc
        created_payload = build_message_sync_payload(
            db,
            msg=stored_message,
            meta=stored_mc,
            conv=conv,
            context=existing_ctx,
            account_name=(acc_obj.name if acc_obj and acc_obj.name else ""),
            is_historical=bool(history),
        )
        record_desk_sync_event(
            db,
            event_type="message.created",
            conversation_id=conv.id,
            account_id=acc_id,
            entity_id=stored_message.id,
            source="zalo_personal",
            payload=created_payload,
            commit=False,
            defer_broadcast=True,
        )
        imported += 1
        _mark_acked(mid)
        touched_convs.add(conv.id)
        if not is_self and not history:
            from app.autosale.closing_suite import capture_customer_phones_from_text

            unread_res_z = mark_conversation_unread(db, conv.id, increment=True, commit=False)
            record_desk_sync_event(
                db,
                event_type="read_watermark.updated",
                conversation_id=conv.id,
                account_id=acc_id,
                entity_id=conv.id,
                source="zalo_personal",
                payload={
                    "conversation_id": conv.id,
                    "is_unread": bool(unread_res_z.get("is_unread", True)),
                    "unread_count": int(unread_res_z.get("unread_count") or 1),
                    "unread_version": unread_res_z.get("unread_version"),
                },
                commit=False,
                defer_broadcast=True,
            )
            if has_attachments:
                latest_customer_text_by_conv.pop(conv.id, None)
            elif raw_caption:
                latest_customer_text_by_conv[conv.id] = (raw_caption, sent_at, mid)
            if raw_caption:
                capture_customer_phones_from_text(
                    db,
                    text=raw_caption,
                    conversation_id=conv.id,
                    channel_type=ChannelType.ZALO.value,
                    customer_name=conv.customer_name or "",
                    source_label=f"Zalo {conn.label}",
                    account_id=acc_id,
                    commit=False,
                )
        elif not is_self and history and native and raw_messages is None and not caller_history:
            watermark = unread_watermarks.get(tid)
            batch_self = batch_max_self_mid_by_tid.get(tid)
            prior_self = prior_max_self_mid_by_conv.get(conv.id)
            prior_snapshot = prior_inbox_snapshot_by_conv.get(conv.id)
            prior_any = prior_max_any_mid_by_conv.get(conv.id)
            prior_any_ts = prior_max_any_ts_by_conv.get(conv.id)
            prior_was_read = prior_snapshot is not None and prior_snapshot[0] is False
            newer_than_prior_any = (
                (prior_any is None or _is_numeric_msg_id_gt(mid, prior_any))
                and (
                    not prior_was_read
                    or prior_any is not None
                    or prior_any_ts is None
                    or (sent_at is not None and sent_at > prior_any_ts)
                )
            )
            if (
                watermark is not None
                and _is_numeric_msg_id_gt(mid, watermark)
                and (batch_self is None or _is_numeric_msg_id_gt(mid, batch_self))
                and (prior_self is None or _is_numeric_msg_id_gt(mid, prior_self))
                and newer_than_prior_any
            ):
                best_cand = _max_numeric_msg_id(rest_unread_candidate_by_conv.get(conv.id), mid)
                if best_cand is not None:
                    rest_unread_candidate_by_conv[conv.id] = best_cand

    for unread_conv_id in rest_unread_candidate_by_conv:
        wm_res = mark_conversation_unread(db, unread_conv_id, increment=True, commit=False)
        from app.core.desk_sync import record_desk_sync_event

        record_desk_sync_event(
            db,
            event_type="read_watermark.updated",
            conversation_id=unread_conv_id,
            account_id=acc_id,
            entity_id=unread_conv_id,
            source="zalo_rest_unread",
            payload={
                "conversation_id": unread_conv_id,
                "is_unread": bool(wm_res.get("is_unread", True)),
                "unread_count": int(wm_res.get("unread_count") or 1),
                "unread_version": wm_res.get("unread_version"),
            },
            commit=False,
            defer_broadcast=True,
        )

    if not poll_res.get("partial_read"):
        conn.last_synced_at = utcnow()
    t_before_commit = time.perf_counter()
    tx_hold_ms = (t_before_commit - t_lock_acquired) * 1000.0
    db.commit()
    t_after_commit = time.perf_counter()
    commit_ms = (t_after_commit - t_before_commit) * 1000.0
    if poll_res.get("acknowledge"):
        poll_res["acknowledge"]()

    # Run local-only deterministic profile refresh strictly after the sync transaction
    # commits (ExternalConnection lock released) and ack completes; historical imports
    # skip profile generation altogether so backfills never trigger model/network I/O.
    profile_refresh_conv_ids = sorted(touched_convs) if (not history and touched_convs) else []
    if not defer_profile_refresh and profile_refresh_conv_ids:
        for conv_id in profile_refresh_conv_ids:
            try:
                refresh_customer_profile(
                    db,
                    conversation_id=conv_id,
                    on_sync=True,
                    local_only=True,
                )
            except Exception:
                db.rollback()

    # Desktop REST exposes a history window, not a live inbound event.
    if native or history:
        latest_customer_text_by_conv.clear()
    for cid, (cust_txt, sent_at, ext_mid) in latest_customer_text_by_conv.items():
        if poll_res.get("partial_read") or not can_reply_to_import(db, cid, sent_at):
            continue
        try:
            trigger_ai_for_inbound_conversation(
                db, conversation_id=cid, customer_text=cust_txt, event_id=ext_mid, commit=True
            )
        except Exception:
            pass

    if raw_messages is None and settings.chatwoot_api_access_token.strip():
        from app.transport.chatwoot import sync_single_conversation_to_chatwoot

        for conv_id in touched_convs:
            conv_row = db.get(Conversation, conv_id)
            if conv_row is not None:
                try:
                    sync_single_conversation_to_chatwoot(db, conv_row)
                except Exception:
                    pass

    result: dict[str, Any] = {
        "ok": True,
        "connection_id": conn.id,
        "imported_messages": imported,
        "enriched_messages": enriched_messages,
        "deduped_messages": deduped,
        "partial_read": bool(poll_res.get("partial_read")),
        "conversations_updated": len(touched_convs),
        "acked_msg_ids": acked_msg_ids,
        "rejected_items": rejected_items,
        "timing_ms": {
            "lock_wait_ms": round(lock_wait_ms, 3),
            "tx_hold_ms": round(tx_hold_ms, 3),
            "commit_ms": round(commit_ms, 3),
        },
    }
    if defer_profile_refresh:
        result["profile_refresh_conv_ids"] = profile_refresh_conv_ids
    return result
