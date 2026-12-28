"""P0.1 shared synthetic UI: fixture validity and offline Chromium only."""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from playwright.sync_api import sync_playwright

from app.inbox_preview import ASSETS, navigation_destination, resource_allowed, serve_preview


def test_fixture_contract_and_isolated_server() -> None:
    data = json.loads((ASSETS / "fixture.json").read_text(encoding="utf-8"))
    assert data["synthetic"] is True
    assert set(data["cases"]) == {f"F{i:02}" for i in range(1, 11)}
    # Explicit expectations live in the fixture, independently of the renderer.
    assert data["cases"]["F03"]["expected"]["album_message_ids"] == [f"album4-{i}" for i in range(4)]
    assert data["cases"]["F05"]["expected"]["ids"] == ["a-history-000", "a-history-149"]
    assert data["cases"]["F07"]["expected"] == {"channel_calls": 1, "status": "UNCERTAIN", "auto_retry": False}
    with serve_preview() as url:
        with urlopen(url, timeout=5) as response:
            assert response.status == 200
            assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
            assert "camera=()" in response.headers["Permissions-Policy"]
        with pytest.raises(HTTPError) as exc:
            urlopen(url + "api/inbox/v2/bootstrap", timeout=5)
        assert exc.value.code == 404
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(url, headers={"Host": "not-loopback.invalid"}), timeout=5)
        assert exc.value.code == 403
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(url, data=b"test"), timeout=5)
        assert exc.value.code == 501
        with urlopen(url + "album4.zip", timeout=5) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                assert archive.namelist() == [f"image-{i:02}.svg" for i in range(1, 5)]


def test_webview_navigation_boundary() -> None:
    trusted = "http://127.0.0.1:49152/"
    for path in ("", "index.html", "album4.zip", "#timeline"):
        assert navigation_destination(trusted + path, trusted) == "local"
    for target in ("https://example.invalid/a", "http://example.invalid/a#b"):
        assert navigation_destination(target, trusted) == "browser"
    for target in (
        "file:///C:/synthetic.txt", "ms-settings:", "javascript:alert(1)", "data:text/html,test",
        "https://user:secret@example.invalid", "http://127.0.0.1:49153/", "http://localhost:49152/",
        "http://127.1/", "http://0x7f.1/", "https://10.0.0.1/", "http://[::1]/",
        trusted + "api/inbox/v2/bootstrap", trusted + "?q=x", "http://example.invalid:bad/",
        "https://example.invalid/\\bad", "https://example.invalid/ bad",
    ):
        assert navigation_destination(target, trusted) == "block", target
    assert resource_allowed(trusted + "fixture.json", trusted)
    assert resource_allowed("blob:" + trusted + "00000000-0000-4000-8000-000000000001", trusted)
    assert not resource_allowed("https://example.invalid/a", trusted)
    assert not resource_allowed("http://127.0.0.1:49153/", trusted)
    assert not resource_allowed("blob:http://127.0.0.1:49153/other", trusted)



def test_browser_shared_ui_offline() -> None:
    capture_dir = os.environ.get("CITILAP_P01_CAPTURE_DIR")
    executable = os.environ.get("CITILAP_CHROMIUM")
    with serve_preview() as url, sync_playwright() as p:
        kwargs = {"headless": True}
        if executable:
            kwargs["executable_path"] = executable
        browser = p.chromium.launch(**kwargs)
        try:
            for width, height, dpr in ((1280, 800, 1), (1600, 900, 1), (1280, 800, 1.25), (1280, 800, 1.5), (480, 760, 1)):
                context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=dpr)
                outside = []
                context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else (outside.append(route.request.url), route.abort()))
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                page.locator("#conversation-title").wait_for()
                page.wait_for_function("document.querySelector('#conversation-title').textContent.includes('Nhóm mẫu')")
                assert page.locator("#conversation-subtitle").inner_text().startswith("25 thành viên")
                assert page.locator("#crm-alias").inner_text() == "Biệt danh CRM mẫu"
                for album, expected_rows, total in (("album4", [2,2], 4), ("album5", [2,3], 5), ("album9", [3,3,3], 9)):
                    grid = page.locator(f'.album[data-album-id="{album}"]').filter(has=page.locator(f'[data-message-id="{album}-0"]'))
                    assert grid.locator(".album-row").evaluate_all("(rows)=>rows.map(r=>Number(r.dataset.count))") == expected_rows
                    assert grid.locator(".tile").evaluate_all("(tiles)=>tiles.map(t=>t.dataset.messageId)") == [f"{album}-{i}" for i in range(total)]
                assert page.locator('#timeline [data-message-id="a-other-sender"]').count() == 1
                page.locator('#timeline [data-message-id="album4-2"]').click()
                assert page.locator("#viewer-label").inner_text() == "album4-2"
                page.locator("#close-viewer").click()
                with page.expect_download() as pending:
                    page.locator('.album[data-album-id="album4"] .album-download').click()
                assert pending.value.suggested_filename == "album4.zip"
                page.locator("#draft").fill("điện thoại")
                page.locator("#draft").dispatch_event("compositionstart")
                page.locator("#draft").press("Enter")
                assert page.locator("#draft").input_value().startswith("điện thoại")
                assert page.locator("#timeline").get_by_text("[Mô phỏng, không gửi] điện thoại", exact=True).count() == 0
                page.locator("#draft").dispatch_event("compositionend")
                page.locator("#draft").fill("Nháp mẫu")
                page.locator("#timeline").evaluate("(e)=>e.scrollTop=0")
                page.locator("#show-search").click()
                page.locator("#message-search").fill("dien thoai")
                assert page.locator("#search-results button").evaluate_all("(els)=>els.map(e=>e.dataset.resultId)") == ["a-history-000","a-history-149"]
                page.locator('[data-result-id="a-history-149"]').click()
                page.locator("#close-search").click()
                assert page.locator("#draft").input_value() == "Nháp mẫu"
                assert page.locator("#timeline").evaluate("(e)=>e.scrollTop") == 0
                page.locator("#connection").click()
                assert page.locator("#send").is_disabled()
                page.locator("#connection").click()
                assert page.locator("#draft").input_value() == "Nháp mẫu"
                # Synthetic image clipboard/drop, no OS clipboard access.
                page.locator("#draft").evaluate("""(node)=>{
                    const f=new File([new Uint8Array([1,2,3])],'sample.png',{type:'image/png',lastModified:1});
                    const d=new DataTransfer();d.items.add(f);d.items.add(f);
                    node.dispatchEvent(new DragEvent('drop',{dataTransfer:d,bubbles:true,cancelable:true}));
                }""")
                assert page.locator("#attachments").inner_text() == "1 ảnh mẫu đã chọn"
                if width < 640:
                    page.locator("#show-list").click()
                page.locator("#account").select_option("demo-b")
                assert page.locator("#timeline").get_by_text("Nội dung B riêng", exact=True).count() == 1
                assert page.locator("#timeline").get_by_text("Nội dung A riêng", exact=True).count() == 0
                page.locator("#account").select_option("demo-a")
                assert page.locator("#draft").input_value() == "Nháp mẫu"
                if width < 640:
                    page.keyboard.press("Escape")
                page.locator("#principal").select_option("sale-b")
                assert page.locator("#account option").evaluate_all("(els)=>els.map(e=>e.value)") == ["demo-b"]
                assert page.locator("#draft").input_value() == ""
                assert page.locator("#timeline .tile").count() == 0
                assert page.locator("#media-grid .tile").count() == 0
                assert page.locator("#conversation-subtitle").inner_text().startswith("Số thành viên chưa đồng bộ")
                assert page.locator("#send").is_disabled()
                # Pancake-inspired navigation is a UI mock; no business API.
                page.locator("#principal").select_option("sale-a")
                page.locator("#quick-reply").click()
                page.locator("#quick-search").fill("/chao")
                assert page.locator("#quick-results button").count() == 1
                page.locator('[data-shortcut="/chao"]').click()
                assert page.locator("#draft").input_value() == "Chào bạn, đây là nội dung thử nghiệm."
                assert page.locator("#timeline").get_by_text("[Mô phỏng, không gửi] Chào bạn, đây là nội dung thử nghiệm.", exact=True).count() == 0
                page.locator("#draft").fill("")
                if width >= 1280:
                    page.locator("#tag-filter summary").click()
                    page.locator('#include-tags input[value="needs"]').check()
                    assert page.locator("#conversations button").evaluate_all("(els)=>els.map(e=>e.dataset.conversationId)") == ["a-person"]
                    page.locator('#include-tags input[value="visit"]').check()
                    assert page.locator("#count").inner_text() == "1"
                    page.locator('#exclude-tags input[value="visit"]').check()
                    assert page.locator("#count").inner_text() == "0"
                    page.locator("#clear-tags").click()
                    page.locator("#tag-filter summary").click()
                    page.locator("#order-tab").click()
                    assert page.locator("#order-policy").inner_text().startswith("Cần mở hội thoại cá nhân")
                    assert not page.locator("#order-preview").is_visible()
                    page.locator('[data-conversation-id="a-person"]').click()
                    page.locator("#order-tab").click()
                    assert page.locator("#order-preview").is_visible()
                    assert page.locator("#order-preview button").is_disabled()
                    page.locator('[data-conversation-id="a-group"]').click()
                    page.locator('[data-tag-id="visit"]').click()
                    assert page.locator('[data-tag-id="visit"]').get_attribute("aria-pressed") == "true"
                    assert page.locator("#info-tags").get_by_text("Hẹn mẫu").is_visible()
                assert page.locator("#send").bounding_box()["x"] + page.locator("#send").bounding_box()["width"] <= width
                assert not errors and not outside
                if capture_dir:
                    page.locator("#principal").select_option("sale-a")
                    page.locator("#timeline [data-message-id='album4-0']").scroll_into_view_if_needed()
                    path = Path(capture_dir)
                    path.mkdir(parents=True, exist_ok=True)
                    for theme in ["light", "dark"]:
                        if theme == "dark":
                            page.locator("#theme").click()
                        page.screenshot(path=str(path / f"{theme}-{width}x{height}-{dpr}.png"))
                context.close()
        finally:
            browser.close()
