"""Exercise the actual Windows WebView2 preview, using only synthetic fixtures.

Run exclusively on an ephemeral Windows CI runner. CDP is enabled only in this
test process; normal preview launches never expose a debugging port.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.inbox_preview import run_webview


def smoke() -> None:
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Native smoke is restricted to disposable Windows CI runners.")
    import webview

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    webview.settings["REMOTE_DEBUGGING_PORT"] = port
    capture = Path(os.environ["CITILAP_P01_NATIVE_CAPTURE_DIR"])
    capture.mkdir(parents=True, exist_ok=True)
    checks: list[str] = []
    report: dict[str, object] = {"renderer": None, "checks": checks, "manual_remaining": [
        "Physical Windows DPI 100/125/150%, Windows Vietnamese IME",
        "Native file drag/drop and SaveFileDialog",
        "Default browser launch on real device and Mini PC comparison",
        "Independent Gemini Neon Medium review",
    ]}
    errors: list[str] = []
    external_urls: list[str] = []
    sentinel_hits: list[str] = []
    class Sentinel(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            sentinel_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"synthetic sentinel")
        def log_message(self, *_args):
            pass
    sentinel = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sentinel)
    sentinel_worker = threading.Thread(target=sentinel.serve_forever, daemon=True)
    sentinel_worker.start()
    sentinel_url = f"http://127.0.0.1:{sentinel.server_port}/probe"

    def loaded(window, url: str) -> None:
        try:
            assert window.events.loaded.wait(40), "Native page failed to load"
            assert webview.renderer == "edgechromium", f"Unexpected renderer {webview.renderer!r}"
            report["renderer"] = webview.renderer
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=30_000)
                pages = [page for context in browser.contexts for page in context.pages if page.url == url]
                assert len(pages) == 1, "Expected actual native preview target"
                page = pages[0]
                page.set_default_timeout(10_000)
                page.wait_for_function("document.querySelector('#conversation-title').textContent.includes('Nhóm mẫu')")
                report["user_agent"] = page.evaluate("navigator.userAgent")
                report["device_pixel_ratio"] = page.evaluate("devicePixelRatio")
                report["native_initial_viewport"] = page.evaluate("({width:innerWidth,height:innerHeight})")
                checks.append("Actual pywebview edgechromium host and loopback page")
                external_requests: list[str] = []
                sentinel_attempts: list[str] = []
                def restrict_request(route):
                    if route.request.url == sentinel_url:
                        # Intentional local-only probe: let native guard handle it.
                        sentinel_attempts.append(route.request.url)
                        route.continue_()
                    elif route.request.url.startswith(url):
                        route.continue_()
                    else:
                        external_requests.append(route.request.url)
                        route.abort()
                page.context.route("**/*", restrict_request)

                def click_test_link(target, destination):
                    page.evaluate("""([target, destination])=>{
                        const old=document.querySelector('#ci-external-link'); old?.remove();
                        const a=document.createElement('a'); a.id='ci-external-link';
                        a.href=destination; a.target=target; a.textContent='CI link';
                        document.querySelector('header.top').prepend(a);
                    }""", [target, destination])
                    page.locator("#ci-external-link").click(no_wait_after=True)

                for target, dest in (("_self", "https://example.invalid/same"),
                                     ("_blank", "https://example.invalid/popup")):
                    click_test_link(target, dest)
                    deadline = time.monotonic() + 5
                    while dest not in external_urls and time.monotonic() < deadline:
                        page.wait_for_timeout(100)
                    assert external_urls.count(dest) == 1, (target, external_urls)
                    assert page.url == url
                # An outside HTTP(S) link may only be handed off on a gesture.
                page.wait_for_timeout(6000)  # clear transient user activation
                # Playwright page.evaluate marks evaluation as a user gesture;
                # use CDP explicitly without one after transient activation expires.
                cdp = page.context.new_cdp_session(page)
                try:
                    cdp.send("Runtime.evaluate", {
                        "expression": "void window.open('https://example.invalid/scripted','_blank')",
                        "userGesture": False,
                    })
                finally:
                    cdp.detach()
                page.wait_for_timeout(300)
                click_test_link("_blank", "file:///C:/synthetic-ci-not-a-real-file.txt")
                page.wait_for_timeout(300)
                assert page.url == url
                report["observed_external_handoffs"] = external_urls.copy()
                assert external_urls == ["https://example.invalid/same", "https://example.invalid/popup"], external_urls
                # CDP can announce a navigation intent even if WebView2 cancels.
                # The route firewall aborted it; prove actual no-network access
                # independently with a disallowed second loopback listener.
                assert set(external_requests) <= {"https://example.invalid/same", "https://example.invalid/popup"}, external_requests
                report["cdp_cancelled_intents"] = external_requests.copy()
                click_test_link("_self", sentinel_url)
                page.wait_for_timeout(300)
                assert page.url == url
                assert not sentinel_hits
                # Bypass CSP *only in this disposable test* so a fetch reaches
                # native WebResourceRequested rather than failing in the renderer.
                attempts_before_fetch = len(sentinel_attempts)
                cdp = page.context.new_cdp_session(page)
                try:
                    cdp.send("Page.setBypassCSP", {"enabled": True})
                    # CSP bypass is established at document load, not retroactive.
                    page.reload(wait_until="domcontentloaded")
                    report["sentinel_fetch_result"] = page.evaluate(
                        "(target)=>fetch(target,{mode:'no-cors',cache:'no-store',signal:AbortSignal.timeout(5000)})"
                        ".then(r=>r.type).catch(e=>String(e))", sentinel_url
                    )
                finally:
                    cdp.send("Page.setBypassCSP", {"enabled": False})
                    page.reload(wait_until="domcontentloaded")
                    cdp.detach()
                page.wait_for_function("document.querySelector('#conversation-title').textContent.includes('Nhóm mẫu')")
                report["native_sentinel_attempts"] = len(sentinel_attempts)
                report["native_sentinel_hits"] = len(sentinel_hits)
                assert len(sentinel_attempts) > attempts_before_fetch, "No subresource probe reached the request boundary"
                assert not sentinel_hits, "Disallowed resource reached the sentinel server"
                assert external_urls == ["https://example.invalid/same", "https://example.invalid/popup"]
                page.evaluate("document.querySelector('#ci-external-link')?.remove()")
                checks.append("Native top-level and popup navigation isolated; mocked external browser handoff")
                assert page.locator("#conversation-subtitle").inner_text().startswith("25 thành viên")
                for album, rows, count in (("album4", [2, 2], 4), ("album5", [2, 3], 5), ("album9", [3, 3, 3], 9)):
                    grid = page.locator(f'.album[data-album-id="{album}"]').filter(
                        has=page.locator(f'[data-message-id="{album}-0"]'))
                    assert grid.locator(".album-row").evaluate_all("(r)=>r.map(e=>Number(e.dataset.count))") == rows
                    assert grid.locator(".tile").evaluate_all("(r)=>r.map(e=>e.dataset.messageId)") == [
                        f"{album}-{i}" for i in range(count)]
                page.locator('#timeline [data-message-id="album4-2"]').click()
                assert page.locator("#viewer-label").inner_text() == "album4-2"
                page.locator("#close-viewer").click()
                assert page.locator(".album-download").first.get_attribute("download") == "album4.zip"
                checks.append("Native engine album layout and exact viewer target")
                # Test actual WebView2 DownloadStarting + bytes with a runner-local
                # destination. The manual SaveFileDialog itself remains unverified.
                from System import Action
                download_path = (capture / "native-album4.zip").resolve()
                download_seen = threading.Event()
                def download_handler(_sender, args):
                    if str(args.DownloadOperation.Uri) != url + "album4.zip":
                        args.Cancel = True
                        return
                    args.ResultFilePath = str(download_path)
                    args.Handled = True
                    download_seen.set()
                control = window.native.webview
                def install_download_handler():
                    control.CoreWebView2.DownloadStarting -= window.native.browser.on_download_starting
                    control.CoreWebView2.DownloadStarting += download_handler
                def restore_download_handler():
                    control.CoreWebView2.DownloadStarting -= download_handler
                    control.CoreWebView2.DownloadStarting += window.native.browser.on_download_starting
                control.Invoke(Action(install_download_handler))
                try:
                    page.locator('.album[data-album-id="album4"] .album-download').first.click(no_wait_after=True)
                    deadline = time.monotonic() + 10
                    while not (download_seen.is_set() and zipfile.is_zipfile(download_path)) and time.monotonic() < deadline:
                        page.wait_for_timeout(100)
                    assert download_seen.is_set(), "No native DownloadStarting"
                    with zipfile.ZipFile(download_path) as archive:
                        assert archive.namelist() == [f"image-{i:02}.svg" for i in range(1, 5)]
                        assert archive.testzip() is None
                    checks.append("Native WebView2 downloaded the 4-image synthetic ZIP to CI-only path")
                finally:
                    control.Invoke(Action(restore_download_handler))
                page.locator("#draft").fill("điện thoại")
                page.locator("#draft").dispatch_event("compositionstart")
                page.locator("#draft").press("Enter")
                assert page.locator("#draft").input_value().startswith("điện thoại")
                assert page.locator("#timeline").get_by_text("[Mô phỏng, không gửi] điện thoại", exact=True).count() == 0
                page.locator("#draft").dispatch_event("compositionend")
                page.locator("#draft").fill("Nháp mẫu")
                page.locator("#connection").click()
                assert page.locator("#send").is_disabled()
                page.locator("#connection").click()
                assert page.locator("#draft").input_value() == "Nháp mẫu"
                checks.append("Native engine synthetic composition event and offline draft")
                page.locator("#show-search").click()
                page.locator("#message-search").fill("dien thoai")
                assert page.locator("#search-results button").evaluate_all("(els)=>els.map(e=>e.dataset.resultId)") == [
                    "a-history-000", "a-history-149"]
                page.locator("#close-search").click()
                if page.evaluate("innerWidth") < 640:
                    page.locator("#show-list").click()
                page.locator("#principal").select_option("sale-b")
                assert page.locator("#timeline .tile").count() == 0
                assert page.locator("#media-grid .tile").count() == 0
                page.locator("#principal").select_option("sale-a")
                checks.append("Native engine history search and mock principal switch")
                # Actual distinct native sizes, no DPR / viewport emulation. The
                # hosted desktop may constrain the larger requested window.
                viewports = []
                for width, height in ((800, 700), (1024, 768)):
                    window.resize(width, height)
                    page.wait_for_timeout(700)
                    bounds = page.evaluate("({width:innerWidth,height:innerHeight,dpr:devicePixelRatio})")
                    send = page.locator("#send").bounding_box()
                    assert send and send["x"] >= 0 and send["x"] + send["width"] <= bounds["width"]
                    assert send["y"] >= 0 and send["y"] + send["height"] <= bounds["height"]
                    viewports.append({"requested": [width, height], "actual": bounds})
                    page.locator("#timeline [data-message-id='album4-0']").scroll_into_view_if_needed()
                    actual = f"{bounds['width']}x{bounds['height']}"
                    page.screenshot(path=str(capture / f"native-light-{actual}.png"))
                    page.locator("#theme").click()
                    page.screenshot(path=str(capture / f"native-dark-{actual}.png"))
                    page.locator("#theme").click()
                report["native_viewports"] = viewports
                assert viewports[0]["actual"]["width"] + 100 <= viewports[1]["actual"]["width"], viewports
                checks.append("Distinct actual native window sizes and screenshots at runner DPI")
                # A Windows clipboard bitmap is generated solely for this isolated runner.
                # CDP keyboard input targets the native WebView2; this is not a physical IME test.
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "Add-Type -AssemblyName System.Drawing; "
                    "$b=New-Object System.Drawing.Bitmap(16,16); "
                    "try { $b.SetPixel(0,0,[System.Drawing.Color]::Red); "
                    "[System.Windows.Forms.Clipboard]::SetImage($b) } finally { $b.Dispose() }"
                )
                try:
                    subprocess.run(["powershell.exe", "-NoProfile", "-Sta", "-Command", ps], check=True, timeout=15)
                    page.locator("#draft").click()
                    page.keyboard.press("Control+v")
                    page.wait_for_function("document.querySelector('#attachments').textContent.includes('1 ảnh mẫu')",
                                           timeout=5000)
                    report["os_clipboard"] = "passed: Windows clipboard bitmap → native engine paste event"
                except Exception as exc:
                    report["os_clipboard"] = f"not verified: {type(exc).__name__}"
                finally:
                    try:
                        subprocess.run(["powershell.exe", "-NoProfile", "-Sta", "-Command",
                                        "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Clipboard]::Clear()"],
                                       check=False, timeout=15)
                    except (OSError, subprocess.TimeoutExpired):
                        report["clipboard_cleanup"] = "runner cleanup unavailable"
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            window.destroy()

    try:
        run_webview(loaded, open_external=external_urls.append)
    finally:
        sentinel.shutdown()
        sentinel.server_close()
        sentinel_worker.join(timeout=3)
    report["errors"] = errors
    (capture / "native-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
    if errors or not report["renderer"] or len(checks) != 7:
        raise RuntimeError("WebView2 native smoke did not complete")


if __name__ == "__main__":
    smoke()
