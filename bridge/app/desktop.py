"""Native Windows Desktop Application Shell for CitiLap Studio (Edge WebView2 + Embedded FastAPI)."""
from __future__ import annotations

import ctypes
import logging
import os
import secrets
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from app.api.routes_ui import set_desktop_launch_token
from app.core.worker import worker_manager
from app.api import app as fastapi_app

logger = logging.getLogger("citilap.desktop")

REPO_ROOT = Path(__file__).resolve().parents[2]
ICON_PATH = REPO_ROOT / "assets" / "citilap_studio.ico"


def find_available_port(preferred: int = 8080, host: str = "127.0.0.1") -> int:
    """Return `preferred` if bindable on localhost, otherwise an OS-assigned free port."""
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
                return int(sock.getsockname()[1])
            except OSError:
                if candidate == 0:
                    raise
    return preferred


def wait_for_server_ready(base_url: str, timeout_seconds: float = 20.0) -> bool:
    """Poll `/health` until the embedded FastAPI server is ready to serve the desktop window."""
    deadline = time.monotonic() + timeout_seconds
    health_url = f"{base_url.rstrip('/')}/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _apply_windows_dark_titlebar_and_icon(window_title: str, icon_path: Path) -> None:
    """Enable native Windows 10/11 dark title bar (DWMWA_USE_IMMERSIVE_DARK_MODE) & custom icon."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = 0
        for _ in range(30):
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return

        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 10 20H1+ / Windows 11)
        dark_val = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(
            hwnd,
            20,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
        # Optional Windows 11 caption color (#0b0b0e in COLORREF 0x00BBGGRR -> 0x000E0B0B)
        caption_color = ctypes.c_int(0x000E0B0B)
        dwmapi.DwmSetWindowAttribute(
            hwnd,
            35,
            ctypes.byref(caption_color),
            ctypes.sizeof(caption_color),
        )

        if icon_path.exists():
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            LR_DEFAULTSIZE = 0x0040
            WM_SETICON = 0x0080
            hicon = user32.LoadImageW(
                None,
                str(icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if hicon:
                user32.SendMessageW(hwnd, WM_SETICON, 0, hicon)
                user32.SendMessageW(hwnd, WM_SETICON, 1, hicon)

        # Ensure window is visible and brought to foreground even if launched from a shell wrapper
        SW_SHOW = 5
        user32.ShowWindow(hwnd, SW_SHOW)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        logger.debug("Optional Win32 dark titlebar/icon styling skipped", exc_info=True)


def run_desktop_app() -> None:
    """Boot the embedded FastAPI backend and open the native Windows CitiLap Studio window."""
    # Under Windows pythonw.exe (zero-console mode), sys.stdout/sys.stderr are None;
    # redirect them to os.devnull so libraries calling .isatty()/.write() never crash.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    import webview  # type: ignore[import-untyped]

    host = "127.0.0.1"
    port = find_available_port(preferred=8080, host=host)
    base_url = f"http://{host}:{port}"

    launch_token = secrets.token_urlsafe(32)
    set_desktop_launch_token(launch_token)

    uvi_config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(uvi_config)
    server_thread = threading.Thread(
        target=server.run,
        name="citilap-studio-backend",
        daemon=True,
    )
    server_thread.start()

    if not wait_for_server_ready(base_url, timeout_seconds=25.0):
        raise RuntimeError(f"CitiLap Auto backend did not become ready on {base_url}")

    window_title = "Trang chủ · CitiLap Auto"
    start_url = f"{base_url}/desktop-launch?token={launch_token}"

    def _on_shown() -> None:
        threading.Thread(
            target=_apply_windows_dark_titlebar_and_icon,
            args=(window_title, ICON_PATH),
            daemon=True,
        ).start()

    def _on_closed() -> None:
        try:
            worker_manager.stop()
        except Exception:
            pass
        server.should_exit = True

    window: Any = webview.create_window(
        title=window_title,
        url=start_url,
        width=1380,
        height=860,
        min_size=(1024, 680),
        background_color="#0b0b0e",
        text_select=True,
    )
    window.events.shown += _on_shown
    window.events.closed += _on_closed

    webview.start(gui="edgechromium", debug=False)

    # Ensure clean shutdown if main loop exits
    try:
        worker_manager.stop()
    except Exception:
        pass
    server.should_exit = True
    server_thread.join(timeout=3.0)


if __name__ == "__main__":
    try:
        run_desktop_app()
    except Exception as exc:
        import traceback

        err_log = REPO_ROOT / "assets" / "desktop_crash.log"
        try:
            err_log.parent.mkdir(parents=True, exist_ok=True)
            err_log.write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(
                0,
                f"Không thể khởi chạy CitiLap Auto:\n{type(exc).__name__}: {exc}\n\nXem chi tiết tại: {err_log}",
                "CitiLap Auto",
                0x10,
            )
        raise
