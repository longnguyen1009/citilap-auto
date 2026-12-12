"""Playwright Supervisor, Persistent Profiles, Live Login Verification, Fencing, Checkpoint Detector & Canary Selector."""
from __future__ import annotations

import html
import inspect
import json
import os
import queue
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from sqlalchemy.orm import Session

from app.config import settings
from app.core.engine import mark_account_checkpoint, mark_account_restricted
from app.core.models import AuditLog, utcnow
from app.notify import notifier

# Versioned Selector Registry for Facebook Group & Personal Messenger
SELECTOR_REGISTRY_V1: dict[str, Any] = {
    "version": "sel_v1.3_20261124",
    "checkpoint_patterns": [
        "/checkpoint/",
        "security_check",
        "two_step_verification",
        "captcha",
        "e2ee_pin_prompt",
        "Nhập mã bảo mật",
        "Xác nhận danh tính của bạn",
    ],
    "facebook_restriction_patterns": [
        "bạn tạm thời bị chặn",
        "you're temporarily blocked",
        "you’re temporarily blocked",
        "chúng tôi hạn chế tần suất bạn",
        "we restrict how often you can post, comment",
        "we restrict certain activity to protect our community",
        "hành động này đã bị chặn",
        "action blocked",
        "bình luận của bạn vi phạm tiêu chuẩn cộng đồng",
        "your comment goes against our community standards",
    ],
    "facebook_group": {
        "feed_article": "div[role='feed'] div[role='article']",
        "comment_box": "div[role='textbox'][contenteditable='true']",
        "composer_trigger": "div[role='button']:has-text('Bạn viết gì đi')",
    },
    "messenger_personal": {
        "thread_list": "div[aria-label='Đoạn chat'], div[aria-label='Chats']",
        "message_input": "div[role='textbox'][contenteditable='true']",
        "e2ee_pin_modal": "input[type='password'][aria-label*='PIN']",
    },
}

LOGIN_STATE_NOT_LOGGED_IN = "NOT_LOGGED_IN"
LOGIN_STATE_WAITING_LOGIN = "WAITING_LOGIN"
LOGIN_STATE_LOGGED_IN = "LOGGED_IN"
LOGIN_STATE_CHECKPOINT_REQUIRED = "CHECKPOINT_REQUIRED"
LOGIN_STATE_ERROR = "ERROR"

_LOGIN_URL_MARKERS = (
    "/login",
    "login.php",
    "r.php",
    "/reg/",
)


class ClosableContext(Protocol):
    """Real Playwright BrowserContext or test mock closable handle."""

    def close(self) -> Any: ...


@dataclass
class ActiveContextHandle:
    account_id: str
    worker_id: str
    lock_generation: int
    profile_path: str
    browser_context: ClosableContext | None = None
    is_closed: bool = False


@dataclass
class _BrowserCommand:
    fn: Callable[[Any, Any], Any]
    done_event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Exception | None = None


@dataclass
class ManagedBrowserSession:
    account_id: str
    stop_event: threading.Event
    thread: threading.Thread | None = None
    running: bool = False
    starting: bool = False
    login_state: str = LOGIN_STATE_NOT_LOGGED_IN
    fb_user_id: str | None = None
    fb_display_name: str | None = None
    current_url: str | None = None
    last_verified_at: str | None = None
    last_error: str | None = None
    command_queue: queue.Queue[_BrowserCommand] = field(default_factory=queue.Queue)


def evaluate_facebook_cookies_and_url(
    cookies: list[dict[str, Any]],
    current_url: str,
    page_text_snippet: str = "",
) -> tuple[str, str | None]:
    """
    Pure helper to determine truthful Facebook login status from Playwright cookies & URL.
    NEVER stores or returns secret cookies like `xs`.
    Returns `(login_state, fb_user_id)`.
    """
    combined = f"{current_url} {page_text_snippet}".lower()
    for pat in SELECTOR_REGISTRY_V1["checkpoint_patterns"]:
        if pat.lower() in combined:
            return LOGIN_STATE_CHECKPOINT_REQUIRED, None

    cookie_map: dict[str, str] = {}
    for c in cookies:
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        domain = str(c.get("domain") or "").lower()
        if name and val and ("facebook.com" in domain or not domain):
            cookie_map[name] = val

    c_user = cookie_map.get("c_user", "").strip()
    xs = cookie_map.get("xs", "").strip()
    url_lower = (current_url or "").lower()
    is_login_page = any(marker in url_lower for marker in _LOGIN_URL_MARKERS)

    if c_user and xs and not is_login_page:
        return LOGIN_STATE_LOGGED_IN, c_user
    return LOGIN_STATE_WAITING_LOGIN, None


class PlaywrightSupervisor:
    """
    Playwright-first supervisor managing 1 isolated persistent Chrome profile per Sale account
    (`launch_persistent_context`), real Facebook login verification, out-of-DB fencing
    (`fence_callback`), Checkpoint/CAPTCHA/2FA/E2EE detection, and Canary health checks.
    """

    def __init__(self, profiles_base_dir: str | None = None):
        self.profiles_base_dir = Path(profiles_base_dir or settings.profiles_base_dir)
        self.active_contexts: dict[str, ActiveContextHandle] = {}
        self.fenced_history: list[tuple[str, str, int]] = []
        self._sessions_lock = threading.Lock()
        self._managed_sessions: dict[str, ManagedBrowserSession] = {}

    def get_profile_dir(self, account_id: str) -> Path:
        p = self.profiles_base_dir / f"profile_{account_id}"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _session_state_path(self, account_id: str) -> Path:
        return self.get_profile_dir(account_id) / "citilap_session_state.json"

    def _read_persisted_session_state(self, account_id: str) -> dict[str, Any]:
        path = self._session_state_path(account_id)
        if not path.is_file():
            return {
                "login_state": LOGIN_STATE_NOT_LOGGED_IN,
                "fb_user_id": None,
                "fb_display_name": None,
                "last_verified_at": None,
                "last_error": None,
            }
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "login_state": str(data.get("login_state") or LOGIN_STATE_NOT_LOGGED_IN),
                    "fb_user_id": data.get("fb_user_id"),
                    "fb_display_name": data.get("fb_display_name"),
                    "last_verified_at": data.get("last_verified_at"),
                    "last_error": data.get("last_error"),
                }
        except Exception:
            pass
        return {
            "login_state": LOGIN_STATE_NOT_LOGGED_IN,
            "fb_user_id": None,
            "fb_display_name": None,
            "last_verified_at": None,
            "last_error": None,
        }

    def _write_persisted_session_state(
        self,
        account_id: str,
        *,
        login_state: str,
        fb_user_id: str | None = None,
        fb_display_name: str | None = None,
        last_verified_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        """Persist non-sensitive verification metadata only (NEVER writes `xs` or passwords)."""
        path = self._session_state_path(account_id)
        payload = {
            "account_id": account_id,
            "login_state": login_state,
            "fb_user_id": fb_user_id,
            "fb_display_name": fb_display_name,
            "last_verified_at": last_verified_at,
            "last_error": last_error,
            "updated_at": utcnow().isoformat(),
        }
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def get_account_session_state(self, account_id: str) -> dict[str, Any]:
        """Return truthful live + persisted browser/Facebook login status for an account."""
        persisted = self._read_persisted_session_state(account_id)
        with self._sessions_lock:
            sess = self._managed_sessions.get(account_id)
            if sess is not None and (sess.running or sess.starting):
                return {
                    "account_id": account_id,
                    "browser_running": True,
                    "browser_starting": sess.starting,
                    "login_state": sess.login_state,
                    "fb_user_id": sess.fb_user_id or persisted.get("fb_user_id"),
                    "fb_display_name": sess.fb_display_name or persisted.get("fb_display_name"),
                    "current_url": sess.current_url,
                    "last_verified_at": sess.last_verified_at or persisted.get("last_verified_at"),
                    "last_error": sess.last_error,
                }
        return {
            "account_id": account_id,
            "browser_running": False,
            "browser_starting": False,
            "login_state": persisted["login_state"],
            "fb_user_id": persisted["fb_user_id"],
            "fb_display_name": persisted["fb_display_name"],
            "current_url": None,
            "last_verified_at": persisted["last_verified_at"],
            "last_error": persisted["last_error"],
        }

    def ensure_account_profile_initialized(
        self,
        *,
        account_id: str,
        account_name: str,
        persona_id: str,
        group_mode: str = "SHADOW",
        messenger_mode: str = "HUMAN_ONLY",
    ) -> dict[str, Any]:
        """
        Ensure isolated Chrome persistent profile directory (`data/profiles/profile_<account_id>`)
        exists on disk with manifest and a clear local landing page (`profile_home.html`).
        """
        p_dir = self.get_profile_dir(account_id)
        manifest_path = p_dir / "citilap_profile.json"
        home_html_path = p_dir / "profile_home.html"

        manifest: dict[str, Any] = {
            "account_id": account_id,
            "account_name": account_name,
            "persona_id": persona_id,
            "channel": settings.playwright_channel,
            "headless": settings.playwright_headless,
            "profile_dir": str(p_dir.resolve()),
            "group_mode": group_mode,
            "messenger_mode": messenger_mode,
            "updated_at": utcnow().isoformat(),
        }
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        safe_id = html.escape(account_id)
        safe_name = html.escape(account_name)
        safe_persona = html.escape(persona_id)
        safe_dir = html.escape(str(p_dir.resolve()))

        home_html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
    <meta charset="UTF-8">
    <meta name="color-scheme" content="light dark">
    <title>CitiLap Chrome Profile — {safe_name}</title>
    <style>
        body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 36px 20px; }}
        .box {{ max-width: 640px; margin: 0 auto; background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 28px; box-shadow: 0 12px 28px rgba(0,0,0,0.35); }}
        .tag {{ display: inline-block; background: #2563eb; color: #fff; padding: 4px 12px; border-radius: 999px; font-weight: 700; font-size: 12px; }}
        .cta {{ display: inline-block; margin-top: 18px; background: #16a34a; color: #fff; text-decoration: none; font-weight: 700; padding: 12px 20px; border-radius: 8px; font-size: 15px; }}
        .cta:hover {{ background: #15803d; }}
        code {{ background: #0f172a; padding: 3px 8px; border-radius: 6px; color: #38bdf8; font-size: 12px; }}
    </style>
</head>
<body>
    <div class="box">
        <span class="tag">HỒ SƠ CHROME ĐỘC LẬP — {safe_id}</span>
        <h1 style="margin: 14px 0 6px;">{safe_name}</h1>
        <p style="margin: 0 0 14px; color: #94a3b8;">Phong cách: <code>{safe_persona}</code> · Thư mục tách biệt: <code>{safe_dir}</code></p>
        <p style="line-height: 1.6; color: #cbd5e1;">
            Trình duyệt này lưu cookie tách biệt hoàn toàn với 4 tài khoản Sale còn lại.
            Hãy bấm nút bên dưới để đăng nhập Facebook của đúng nhân viên Sale này. Sau khi đăng nhập xong,
            bảng điều khiển CitiLap sẽ tự động xác nhận trạng thái xanh.
        </p>
        <a class="cta" href="https://www.facebook.com/">Mở Facebook để đăng nhập →</a>
    </div>
</body>
</html>"""
        home_html_path.write_text(home_html, encoding="utf-8")

        has_chromium_cookies = (p_dir / "Default").exists() or (p_dir / "Local State").exists()
        session_state = self.get_account_session_state(account_id)
        manifest["has_browser_state"] = has_chromium_cookies
        manifest["home_html_path"] = str(home_html_path.resolve())
        manifest["login_state"] = session_state["login_state"]
        manifest["browser_running"] = session_state["browser_running"]
        manifest["browser_starting"] = session_state["browser_starting"]
        manifest["fb_user_id"] = session_state["fb_user_id"]
        manifest["fb_display_name"] = session_state["fb_display_name"]
        manifest["last_verified_at"] = session_state["last_verified_at"]
        manifest["last_error"] = session_state["last_error"]
        return manifest

    def list_sale_profiles_status(self, accounts: list[Any]) -> list[dict[str, Any]]:
        """Return truthful initialization, login verification, and lock status for all personal Sale profiles."""
        statuses: list[dict[str, Any]] = []
        for acc in accounts:
            if getattr(acc, "channel_type", "") != "PERSONAL":
                continue
            info = self.ensure_account_profile_initialized(
                account_id=acc.id,
                account_name=acc.name or acc.id,
                persona_id=acc.persona_id or "sale_1",
                group_mode=acc.group_mode,
                messenger_mode=acc.messenger_mode,
            )
            active_handle = self.active_contexts.get(acc.id)
            info["active_worker"] = (
                active_handle.worker_id
                if active_handle is not None and not active_handle.is_closed
                else None
            )
            info["lock_generation"] = (
                active_handle.lock_generation
                if active_handle is not None and not active_handle.is_closed
                else None
            )
            statuses.append(info)
        return statuses

    def open_account_login_browser(
        self,
        *,
        account_id: str,
        account_name: str,
        persona_id: str,
        group_mode: str = "SHADOW",
        messenger_mode: str = "HUMAN_ONLY",
        target_url: str = "https://www.facebook.com/",
        on_checkpoint_detected: Callable[[str, str], None] | None = None,
    ) -> tuple[bool, str]:
        """
        Playwright-first login browser launcher (Decision 1A):
        Opens a dedicated persistent Chrome window for `account_id` directly on Facebook,
        monitors real Facebook login cookies (`c_user` + `xs`) and checkpoint URLs in real time,
        and updates `citilap_session_state.json` without needing any Chrome Extension or manual token setup.
        """
        info = self.ensure_account_profile_initialized(
            account_id=account_id,
            account_name=account_name,
            persona_id=persona_id,
            group_mode=group_mode,
            messenger_mode=messenger_mode,
        )
        profile_dir = info["profile_dir"]

        with self._sessions_lock:
            existing = self._managed_sessions.get(account_id)
            if existing is not None and (existing.running or existing.starting):
                return True, "BROWSER_ALREADY_RUNNING"

            stop_event = threading.Event()
            session_obj = ManagedBrowserSession(
                account_id=account_id,
                stop_event=stop_event,
                running=False,
                starting=True,
                login_state=LOGIN_STATE_WAITING_LOGIN,
                fb_user_id=info.get("fb_user_id"),
                fb_display_name=info.get("fb_display_name"),
                last_verified_at=info.get("last_verified_at"),
                last_error=None,
            )
            self._managed_sessions[account_id] = session_obj

        def _worker() -> None:
            pw_cm: Any = None
            context: Any = None
            checkpoint_notified = False
            try:
                from playwright.sync_api import sync_playwright

                pw_cm = sync_playwright()
                pw = pw_cm.start()

                launch_args = [
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                channels_to_try: list[str | None] = [
                    settings.playwright_channel or "chrome",
                    "msedge",
                    None,
                ]
                # Deduplicate while preserving order
                unique_channels: list[str | None] = []
                for ch in channels_to_try:
                    if ch not in unique_channels:
                        unique_channels.append(ch)

                last_launch_err: Exception | None = None
                for ch in unique_channels:
                    try:
                        kwargs: dict[str, Any] = {
                            "user_data_dir": profile_dir,
                            "headless": False,
                            "no_viewport": True,
                            "args": launch_args,
                        }
                        if ch is not None:
                            kwargs["channel"] = ch
                        context = pw.chromium.launch_persistent_context(**kwargs)
                        break
                    except Exception as exc:
                        last_launch_err = exc
                        # If profile is locked by another Chrome instance, don't retry other channels blindly
                        if "user data directory" in str(exc).lower() or "in use" in str(exc).lower():
                            break

                if context is None:
                    raise RuntimeError(str(last_launch_err or "Không thể khởi chạy trình duyệt Chrome/Edge."))

                with self._sessions_lock:
                    session_obj.starting = False
                    session_obj.running = True
                    session_obj.last_error = None

                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    # User may be offline or page slow; keep window open for manual navigation
                    pass

                last_cookie_check = 0.0
                while not stop_event.is_set():
                    try:
                        pages = context.pages
                    except Exception:
                        break
                    if not pages:
                        break

                    active_page = pages[-1]

                    # Execute any queued worker commands directly on the Playwright owner thread
                    while not stop_event.is_set():
                        try:
                            cmd = session_obj.command_queue.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            cmd.result = cmd.fn(context, active_page)
                        except Exception as cmd_exc:
                            cmd.error = cmd_exc
                        finally:
                            cmd.done_event.set()

                    now_mono = time.monotonic()
                    if (now_mono - last_cookie_check) >= 2.0:
                        last_cookie_check = now_mono
                        try:
                            cur_url = str(active_page.url or "")
                        except Exception:
                            cur_url = ""

                        try:
                            cookies = context.cookies(["https://www.facebook.com", "https://facebook.com"])
                        except Exception:
                            break

                        state, fb_uid = evaluate_facebook_cookies_and_url(cookies, cur_url)
                        display_name: str | None = session_obj.fb_display_name

                        if state == LOGIN_STATE_LOGGED_IN and not display_name:
                            try:
                                # Best-effort non-destructive extraction of profile name from Facebook top nav
                                candidate = active_page.evaluate(
                                    """() => {
                                        const el = document.querySelector('a[href*="/me/"] span, div[role="navigation"] a[aria-label] span');
                                        const txt = el ? (el.textContent || '').trim() : '';
                                        if (txt && txt.length >= 2 && txt.length <= 60 && !/^(Trang chủ|Home|Facebook|Watch|Video|Marketplace|Nhóm|Groups)$/i.test(txt)) {
                                            return txt;
                                        }
                                        return null;
                                    }"""
                                )
                                if isinstance(candidate, str) and candidate.strip():
                                    display_name = candidate.strip()[:80]
                            except Exception:
                                pass

                        now_iso = utcnow().isoformat()
                        with self._sessions_lock:
                            session_obj.current_url = cur_url
                            session_obj.login_state = state
                            if fb_uid:
                                session_obj.fb_user_id = fb_uid
                            if display_name:
                                session_obj.fb_display_name = display_name
                            if state in (LOGIN_STATE_LOGGED_IN, LOGIN_STATE_CHECKPOINT_REQUIRED):
                                session_obj.last_verified_at = now_iso
                            session_obj.last_error = None

                        if state == LOGIN_STATE_LOGGED_IN:
                            self._write_persisted_session_state(
                                account_id,
                                login_state=LOGIN_STATE_LOGGED_IN,
                                fb_user_id=fb_uid,
                                fb_display_name=display_name,
                                last_verified_at=now_iso,
                                last_error=None,
                            )
                        elif state == LOGIN_STATE_CHECKPOINT_REQUIRED:
                            self._write_persisted_session_state(
                                account_id,
                                login_state=LOGIN_STATE_CHECKPOINT_REQUIRED,
                                fb_user_id=session_obj.fb_user_id,
                                fb_display_name=display_name,
                                last_verified_at=now_iso,
                                last_error="Phát hiện yêu cầu xác minh Checkpoint / 2FA. Vui lòng hoàn tất thủ công trên cửa sổ Chrome.",
                            )
                            if not checkpoint_notified and on_checkpoint_detected is not None:
                                checkpoint_notified = True
                                try:
                                    on_checkpoint_detected(account_id, cur_url)
                                except Exception:
                                    pass

                    try:
                        cmd_wait = session_obj.command_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    try:
                        pages = context.pages
                        if pages:
                            cmd_wait.result = cmd_wait.fn(context, pages[-1])
                        else:
                            cmd_wait.error = RuntimeError("BROWSER_NO_ACTIVE_PAGES")
                    except Exception as cmd_exc:
                        cmd_wait.error = cmd_exc
                    finally:
                        cmd_wait.done_event.set()

            except Exception as exc:
                raw_msg = str(exc)
                if "in use" in raw_msg.lower() or "lock" in raw_msg.lower() or "exitcode=21" in raw_msg.lower():
                    friendly_err = (
                        "Hồ sơ Chrome của tài khoản này đang được mở bởi một cửa sổ khác. "
                        "Hãy đóng cửa sổ Chrome đó trước rồi bấm mở lại."
                    )
                else:
                    friendly_err = f"Không thể mở trình duyệt cho {account_id}: {raw_msg[:220]}"
                with self._sessions_lock:
                    session_obj.starting = False
                    session_obj.running = False
                    session_obj.login_state = LOGIN_STATE_ERROR
                    session_obj.last_error = friendly_err
                self._write_persisted_session_state(
                    account_id,
                    login_state=info.get("login_state") or LOGIN_STATE_NOT_LOGGED_IN,
                    fb_user_id=info.get("fb_user_id"),
                    fb_display_name=info.get("fb_display_name"),
                    last_verified_at=info.get("last_verified_at"),
                    last_error=friendly_err,
                )
            finally:
                while True:
                    try:
                        pending_cmd = session_obj.command_queue.get_nowait()
                    except queue.Empty:
                        break
                    pending_cmd.error = RuntimeError("BROWSER_CLOSED")
                    pending_cmd.done_event.set()
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                if pw_cm is not None:
                    try:
                        pw_cm.stop()
                    except Exception:
                        pass
                with self._sessions_lock:
                    session_obj.starting = False
                    session_obj.running = False
                    if session_obj.login_state == LOGIN_STATE_WAITING_LOGIN:
                        persisted = self._read_persisted_session_state(account_id)
                        session_obj.login_state = persisted["login_state"]

        t = threading.Thread(
            target=_worker,
            name=f"playwright-login-{account_id}",
            daemon=True,
        )
        with self._sessions_lock:
            session_obj.thread = t
        t.start()
        return True, f"PLAYWRIGHT_BROWSER_STARTING:{profile_dir}"

    def close_account_browser(self, account_id: str) -> tuple[bool, str]:
        """Request clean shutdown of the managed Playwright browser window for `account_id`."""
        with self._sessions_lock:
            sess = self._managed_sessions.get(account_id)
            if sess is None or (not sess.running and not sess.starting):
                return False, "BROWSER_NOT_RUNNING"
            sess.stop_event.set()
            thread = sess.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        return True, "BROWSER_CLOSED"

    def has_live_managed_session(self, account_id: str) -> bool:
        """Return True when `account_id` has an open, Facebook-authenticated Playwright browser thread."""
        with self._sessions_lock:
            sess = self._managed_sessions.get(account_id)
            return bool(
                sess is not None
                and sess.running
                and sess.login_state == LOGIN_STATE_LOGGED_IN
            )

    def run_on_account_page(
        self,
        account_id: str,
        fn: Callable[[Any, Any], Any],
        *,
        timeout: float = 45.0,
    ) -> tuple[bool, Any]:
        """Dispatch `fn(context, page)` onto the account's Playwright owner thread safely."""
        with self._sessions_lock:
            sess = self._managed_sessions.get(account_id)
            if sess is None or not sess.running or sess.stop_event.is_set():
                return False, "BROWSER_NOT_RUNNING"
            cmd = _BrowserCommand(fn=fn)
            sess.command_queue.put(cmd)

        if not cmd.done_event.wait(timeout=max(1.0, float(timeout))):
            return False, "BROWSER_COMMAND_TIMEOUT"
        if cmd.error is not None:
            return False, f"{type(cmd.error).__name__}:{cmd.error}"
        return True, cmd.result

    def launch_local_chrome_profile_preview(
        self,
        *,
        account_id: str,
        account_name: str,
        persona_id: str,
        group_mode: str = "SHADOW",
        messenger_mode: str = "HUMAN_ONLY",
    ) -> tuple[bool, str]:
        """Backwards-compatible alias delegating to the Playwright-first persistent login launcher."""
        return self.open_account_login_browser(
            account_id=account_id,
            account_name=account_name,
            persona_id=persona_id,
            group_mode=group_mode,
            messenger_mode=messenger_mode,
        )

    def register_context(
        self,
        account_id: str,
        worker_id: str,
        lock_generation: int,
        browser_context: ClosableContext | None = None,
    ) -> ActiveContextHandle:
        handle = ActiveContextHandle(
            account_id=account_id,
            worker_id=worker_id,
            lock_generation=lock_generation,
            profile_path=str(self.get_profile_dir(account_id)),
            browser_context=browser_context,
            is_closed=False,
        )
        self.active_contexts[account_id] = handle
        return handle

    def fence_callback(self, account_id: str, old_owner: str, old_generation: int) -> bool:
        """
        05-data-and-contracts.md §4.2:
        Out-of-DB Fencing: Verify exact (account_id, old_owner, old_generation) handle and
        successfully close the real BrowserContext / closable handle BEFORE granting an expired
        account_lock. Never treats RAM `is_closed` alone as proof.

        ponytail: In-process `browser_context.close()` only proves closure for contexts owned
        by this supervisor process; missing cross-process handles fail closed (`False`).
        Upgrade path: persist worker process identity (PID + start time / container lease) and
        verify OS process death (or terminate + waitpid + profile-lock verification) before
        returning `True` across process boundaries.
        """
        handle = self.active_contexts.get(account_id)
        if (
            handle is None
            or handle.account_id != account_id
            or handle.worker_id != old_owner
            or handle.lock_generation != old_generation
        ):
            return False

        ctx = handle.browser_context
        close_fn = getattr(ctx, "close", None)
        if ctx is None or not callable(close_fn):
            return False

        try:
            res = close_fn()
            if inspect.isawaitable(res):
                if hasattr(res, "close"):
                    res.close()
                return False
            if res is False:
                return False
        except Exception:
            return False

        handle.is_closed = True
        self.fenced_history.append((account_id, old_owner, old_generation))
        return True

    def is_fenced(self, account_id: str, worker_id: str, lock_generation: int) -> bool:
        handle = self.active_contexts.get(account_id)
        if not handle:
            return False
        if handle.is_closed:
            return True
        return handle.worker_id != worker_id or handle.lock_generation != lock_generation

    def inspect_url_or_dom_for_checkpoint(
        self,
        session: Session,
        account_id: str,
        current_url: str,
        page_text_snippet: str = "",
    ) -> bool:
        """
        FR-01 & Safety Guideline:
        Never attempt to solve or bypass a CAPTCHA, checkpoint, 2FA, or E2EE PIN prompt.
        Immediately transition account to NEEDS_HUMAN_AUTH, set stop_flag=True, and alert Telegram.
        """
        combined = f"{current_url} {page_text_snippet}".lower()
        for pat in SELECTOR_REGISTRY_V1["checkpoint_patterns"]:
            if pat.lower() in combined:
                mark_account_checkpoint(
                    session, account_id=account_id, reason=f"Detected pattern: {pat}"
                )
                notifier.send_alert(
                    title=f"CẢNH BÁO CHECKPOINT / XÁC MINH ({account_id})",
                    body=f"Tài khoản `{account_id}` gặp yêu cầu xác minh (`{pat}`). Đã tự động DỪNG tài khoản (`NEEDS_HUMAN_AUTH`). Vui lòng mở trình duyệt xử lý thủ công.",
                )
                return True
        return False

    def inspect_dom_for_facebook_restriction(
        self,
        session: Session,
        account_id: str,
        page_text_snippet: str = "",
    ) -> str | None:
        """
        Detect Facebook soft rate-limit, temporary block, or Community Standards warning banners
        in the page DOM. Immediately transitions account to `RESTRICTED` (`stop_flag=True`),
        cancels pending tasks, and alerts the owner to let the account rest 24-48h.
        """
        if not page_text_snippet:
            return None
        lowered = page_text_snippet.lower()
        for pat in SELECTOR_REGISTRY_V1.get("facebook_restriction_patterns", ()):
            if pat.lower() in lowered:
                mark_account_restricted(
                    session,
                    account_id=account_id,
                    reason=f"Facebook restriction banner: {pat}",
                )
                notifier.send_alert(
                    title=f"CẢNH BÁO FACEBOOK HẠN CHẾ TÍNH NĂNG ({account_id})",
                    body=(
                        f"Tài khoản `{account_id}` gặp thông báo hạn chế từ Facebook (`{pat}`).\n"
                        "Hệ thống đã TỰ ĐỘNG TẠM DỪNG tài khoản (`RESTRICTED`) và hủy hàng đợi AI "
                        "để bảo vệ nick không bị khóa nặng hơn. Khuyến nghị cho tài khoản nghỉ 24–48h."
                    ),
                )
                return pat
        return None

    def run_canary_selector_check(
        self,
        session: Session,
        simulated_dom_selectors: list[str] | None = None,
        *,
        page: Any | None = None,
        account_id: str | None = None,
    ) -> tuple[bool, str]:
        """
        Canary health check for critical Facebook Group & Messenger selectors.
        - Never assumes selectors are present when no live DOM/page observation is supplied:
          if neither `page` nor `simulated_dom_selectors` is provided, logs `UNVERIFIED`
          and returns `(False, "CANARY_UNVERIFIED_NOT_RUN")`.
        """
        required = [
            SELECTOR_REGISTRY_V1["facebook_group"]["feed_article"],
            SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"],
        ]

        target_page = page
        if target_page is None and account_id is not None:
            handle = self.active_contexts.get(account_id)
            if handle is not None and not handle.is_closed and handle.browser_context is not None:
                ctx = handle.browser_context
                if callable(getattr(ctx, "query_selector", None)):
                    target_page = ctx
                else:
                    pages_attr = getattr(ctx, "pages", None)
                    pages_list = pages_attr() if callable(pages_attr) else pages_attr
                    if isinstance(pages_list, list) and pages_list:
                        target_page = pages_list[0]

        if target_page is not None:
            query_fn = getattr(target_page, "query_selector", None)
            if not callable(query_fn):
                session.add(
                    AuditLog(
                        actor="canary",
                        action="CANARY_CHECK",
                        result="UNVERIFIED",
                        details_json=json.dumps(
                            {
                                "status": "NOT_RUN",
                                "reason": "INVALID_PAGE_HANDLE",
                                "version": SELECTOR_REGISTRY_V1["version"],
                            }
                        ),
                        created_at=utcnow(),
                    )
                )
                session.commit()
                return False, "CANARY_UNVERIFIED_NOT_RUN"

            page_url = str(getattr(target_page, "url", "") or "")
            body_text = ""
            inner_text_fn = getattr(target_page, "inner_text", None)
            if callable(inner_text_fn):
                try:
                    body_text = str(inner_text_fn("body") or "")
                except Exception:
                    body_text = ""
            if account_id and self.inspect_url_or_dom_for_checkpoint(
                session, account_id, page_url, body_text
            ):
                return False, "CANARY_CHECKPOINT_DETECTED"

            present: list[str] = []
            for sel in required:
                try:
                    if query_fn(sel) is not None:
                        present.append(sel)
                except Exception:
                    continue
        elif simulated_dom_selectors is not None:
            present = list(simulated_dom_selectors)
        else:
            session.add(
                AuditLog(
                    actor="canary",
                    action="CANARY_CHECK",
                    result="UNVERIFIED",
                    details_json=json.dumps(
                        {
                            "status": "NOT_RUN",
                            "reason": "NO_LIVE_DOM_OBSERVATION",
                            "version": SELECTOR_REGISTRY_V1["version"],
                        }
                    ),
                    created_at=utcnow(),
                )
            )
            session.commit()
            return False, "CANARY_UNVERIFIED_NOT_RUN"

        missing = [s for s in required if s not in present]

        if missing:
            reason = f"CANARY_SELECTOR_BROKEN:{missing}"
            session.add(
                AuditLog(
                    actor="canary",
                    action="CANARY_CHECK",
                    result="FAILED",
                    details_json=json.dumps({"missing": missing, "version": SELECTOR_REGISTRY_V1["version"]}),
                    created_at=utcnow(),
                )
            )
            session.commit()
            notifier.send_alert(
                title="CẢNH BÁO GIAO DIỆN FACEBOOK THAY ĐỔI (Canary Failed)",
                body=f"Không tìm thấy selector: `{missing}` (version `{SELECTOR_REGISTRY_V1['version']}`). Đã tạm dừng worker Group.",
            )
            return False, reason

        session.add(
            AuditLog(
                actor="canary",
                action="CANARY_CHECK",
                result="PASSED",
                details_json=json.dumps({"version": SELECTOR_REGISTRY_V1["version"]}),
                created_at=utcnow(),
            )
        )
        session.commit()
        return True, "CANARY_OK"


def detect_available_browser_channel() -> dict[str, Any]:
    """
    Detect installed Chromium browser channel on host (Javis OS PR #2254 parity):
    prefers Google Chrome, then falls back to Microsoft Edge (`msedge`) on Windows, then Playwright Chromium.
    """
    configured = (settings.playwright_channel or "").strip().lower()
    if os.name == "nt":
        chrome_paths = (
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        )
        edge_paths = (
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        )
        has_chrome = any(p.is_file() for p in chrome_paths if str(p))
        has_edge = any(p.is_file() for p in edge_paths if str(p))
        if configured == "msedge" and has_edge:
            return {"channel": "msedge", "label": "Microsoft Edge", "executable_found": True}
        if has_chrome:
            return {"channel": "chrome", "label": "Google Chrome", "executable_found": True}
        if has_edge:
            return {"channel": "msedge", "label": "Microsoft Edge (Fallback)", "executable_found": True}
        return {"channel": None, "label": "Playwright Chromium", "executable_found": False}
    return {
        "channel": configured or "chrome",
        "label": "Chromium / Chrome",
        "executable_found": bool(shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("microsoft-edge")),
    }


supervisor = PlaywrightSupervisor()
