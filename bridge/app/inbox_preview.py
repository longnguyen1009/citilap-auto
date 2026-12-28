"""P0.1 synthetic-only Inbox prototype; no imports from Bridge runtime or connectors."""
from __future__ import annotations

import argparse
import contextlib
import http.server
import io
import ipaddress
import sys
import threading
import webbrowser
import zipfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

ASSETS = Path(__file__).resolve().parent / "web" / "inbox_p01"
FILES = frozenset({"index.html", "inbox.css", "inbox.js", "fixture.json", *(f"media-{i}.svg" for i in range(4))})
MIME_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
              ".js": "text/javascript; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml"}
ALBUM_DOWNLOADS = {"album4.zip": 4, "album5.zip": 5, "album9.zip": 9}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' blob:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'; object-src 'none'; frame-ancestors 'none'"
)

class PreviewHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        host, port = self.server.server_address
        if self.headers.get("Host") != f"{host}:{port}":
            self.send_error(403)
            return
        name = "index.html" if self.path == "/" else self.path.removeprefix("/")
        if name in ALBUM_DOWNLOADS:
            # Only fixed synthetic assets; the demo has no access to real media.
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for i in range(ALBUM_DOWNLOADS[name]):
                    archive.writestr(f"image-{i + 1:02}.svg", (ASSETS / f"media-{i % 4}.svg").read_bytes())
            content = stream.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)
            return
        if name not in FILES:
            self.send_error(404)
            return
        content = (ASSETS / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", MIME_TYPES[Path(name).suffix])
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args: object) -> None:
        pass


@contextlib.contextmanager
def serve_preview():
    """Serve exactly the demo assets on a random loopback port."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PreviewHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def navigation_destination(uri: str, trusted_url: str) -> str:
    """Classify top-level navigation; never hand local/OS schemes to the OS."""
    if not uri or any(ord(char) <= 32 or ord(char) == 127 for char in uri) or "\\" in uri:
        return "block"
    try:
        target = urlsplit(uri)
        trusted = urlsplit(trusted_url)
        hostname = target.hostname
        _ = target.port  # reject malformed ports
    except ValueError:
        return "block"
    if target.scheme not in {"http", "https"} or not hostname or target.username is not None or target.password is not None:
        return "block"
    if (target.scheme, target.netloc) == (trusted.scheme, trusted.netloc):
        allowed_paths = {"/", *("/" + name for name in FILES | ALBUM_DOWNLOADS.keys())}
        return "local" if target.path in allowed_paths and not target.query else "block"
    # Never hand off to another loopback/service URL, including numeric IP aliases.
    hostname = hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost") or "." not in hostname:
        return "block"
    try:
        if not ipaddress.ip_address(hostname).is_global:
            return "block"
    except ValueError:
        # Reject alternate numeric IPv4 forms (e.g., 127.1).
        if all(part.isdigit() or part.startswith("0x") for part in hostname.split(".")):
            return "block"
    return "browser"



def resource_allowed(uri: str, trusted_url: str) -> bool:
    """Only fixture URLs and originating local blob objects may load in the shell."""
    return navigation_destination(uri, trusted_url) == "local" or (
        uri.startswith("blob:" + trusted_url) and len(uri) > len("blob:" + trusted_url)
    )


def run_webview(
    on_started: Callable[..., None] | None = None,
    *,
    open_external: Callable[[str], object] = webbrowser.open,
) -> None:
    if sys.platform != "win32":
        raise RuntimeError("WebView2 must be tested on Windows; use --browser on other systems.")
    import webview  # only load the native dependency on Windows

    with serve_preview() as url:
        # Only the fixed demo assets, no JS API, account, token or session.
        # Disable pywebview's permissive fallback on popup events. We enforce
        # the boundary before showing a native window, on the WinForms STA.
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window("CitiLap Inbox · P0.1 (Dữ liệu giả)", url=url, width=1280, height=800,
                                      min_size=(480, 600), hidden=True, js_api=None)
        guard_ready = threading.Event()
        errors: list[str] = []

        def handoff(uri: str) -> None:
            threading.Thread(target=open_external, args=(uri,), daemon=True).start()

        def navigation(_sender, args) -> None:
            uri = str(args.Uri)
            destination = navigation_destination(uri, url)
            if destination != "local":
                args.Cancel = True
                if destination == "browser" and args.IsUserInitiated:
                    handoff(uri)

        def popup(_sender, args) -> None:
            args.Handled = True  # never create another embedded shell
            uri = str(args.Uri)
            if navigation_destination(uri, url) == "browser" and args.IsUserInitiated:
                handoff(uri)

        def install_core(sender, args=None) -> None:
            try:
                if args is not None and not args.IsSuccess:
                    raise RuntimeError("WebView2 initialization failed")
                core = sender.CoreWebView2
                # pywebview 6.2.1 registers its handler before initialization.
                # Remove it so a popup cannot launch a file/custom OS scheme.
                core.NewWindowRequested -= window.native.browser.on_new_window_request
                core.NewWindowRequested += popup
                # NavigationStarting cancels the page transition, but the
                # browser can announce a request before cancellation. Deny
                # non-fixture network resources independently at the native
                # WebResourceRequested boundary, even if CSP is bypassed.
                def restrict_resource(_sender, event):
                    if not resource_allowed(str(event.Request.Uri), url):
                        event.Response = core.Environment.CreateWebResourceResponse(
                            None, 403, "Forbidden", "Cache-Control: no-store\r\nContent-Type: text/plain"
                        )
                # The pinned pywebview backend already installs an All filter.
                core.WebResourceRequested += restrict_resource
            except Exception as exc:
                errors.append(f"Cannot install popup boundary: {exc}")
            finally:
                guard_ready.set()

        def before_show() -> None:
            try:
                if window.gui.renderer != "edgechromium":
                    raise RuntimeError("Expected WebView2, not fallback renderer")
                control = window.native.webview
                control.NavigationStarting += navigation
                if control.CoreWebView2 is None:
                    control.CoreWebView2InitializationCompleted += install_core
                else:
                    install_core(control)
            except Exception as exc:
                errors.append(f"Cannot install navigation boundary: {exc}")
                guard_ready.set()

        def start_guarded() -> None:
            if not guard_ready.wait(40) or errors:
                if not errors:
                    errors.append("Navigation boundary did not initialize")
                window.destroy()
                return
            window.show()
            if on_started is not None:
                on_started(window, url)

        window.events.before_show += before_show
        webview.start(start_guarded, gui="edgechromium", debug=False, private_mode=True)
        if errors:
            raise RuntimeError("; ".join(errors))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true", help="Print the isolated preview URL; Ctrl-C to stop.")
    args = parser.parse_args()
    if not args.browser:
        run_webview()
        return
    with serve_preview() as url:
        print(url, flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
