"""P0.1 synthetic-only Inbox prototype; no imports from Bridge runtime or connectors."""
from __future__ import annotations

import argparse
import contextlib
import http.server
import io
import sys
import threading
import zipfile
from collections.abc import Callable
from pathlib import Path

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


def run_webview(on_started: Callable[..., None] | None = None) -> None:
    if sys.platform != "win32":
        raise RuntimeError("WebView2 must be tested on Windows; use --browser on other systems.")
    import webview  # only load the native dependency on Windows

    with serve_preview() as url:
        # No JS API, credentials, app backend, account or session. Only fixed demo assets.
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        # pywebview disables downloads by default; use its native save dialog.
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window("CitiLap Inbox · P0.1 (Dữ liệu giả)", url=url, width=1280, height=800,
                              min_size=(480, 600), js_api=None)
        webview.start(on_started, (window, url) if on_started else None,
                      gui="edgechromium", debug=False, private_mode=True)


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
