"""Run with uv run python tests/check_inbox_mobile.py (headless Chrome, local fixtures only)."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright


def test_mobile_inbox(db_session, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import app
    from app.config import settings
    from app.core.models import Conversation
    from app.db import get_db

    monkeypatch.setattr(settings, "admin_api_token", "mobile-fixture")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    db_session.add_all(Conversation(
        id=str(i), channel_type="PERSONAL", account_id="acc_sale_1",
        external_thread_id=f"thread_{i}", customer_name=f"Khách thử {i}",
    ) for i in range(24))
    db_session.commit()
    client = TestClient(app, headers={"X-Admin-Token": "mobile-fixture"})
    static = Path(__file__).resolve().parents[1] / "app/web/static"
    pages = {}
    for url in ("/inbox", "/inbox?account_id=acc_sale_1&focus=7"):
        response = client.get(url)
        assert response.status_code == 200
        pages[url] = response.text

    def handle(route):
        url = urlsplit(route.request.url)
        if url.hostname == "fixture.test" and url.path == "/inbox":
            route.fulfill(body=pages[url.path + ("?" + url.query if url.query else "")], content_type="text/html; charset=utf-8")
        elif url.path in ("/static/app.css", "/static/app.js"):
            route.fulfill(path=static / Path(url.path).name)
        else:
            route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 360, "height": 800})
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", handle)
        page.add_init_script(r"""
          window.EventSource = undefined;
          window.setInterval = (fn, ms) => { if (ms === 10000) window.heartbeat = fn; };
          window.actions = [];
          window.fetch = async (url, opts) => {
            const id = String(url).split('/')[3];
            if (String(url).endsWith('/human-reply')) {
              window.sent = Object.fromEntries(opts.body);
              return Response.json({ok:true, delivery_status:"blocked"});
            }
            if (/\/(mark-read|heartbeat)$/.test(url)) window.actions.push(url);
            if (window.holdMessages && String(url).endsWith('/messages')) {
              await new Promise(resolve => { window.resumeMessages = resolve; });
            }
            if (String(url).endsWith('/messages')) return Response.json({
              ok:true, conversation:{id,is_fanpage_comment:id==='7',is_unread:true,handoff_state:'HUMAN_ACTIVE',
                handoff_version:3,has_unresolved_send:id==='7',customer_name:'Khách thử '+id},
              messages:[{id:'m'+id,content_text:'Shop còn máy không?',sender_origin:'CUSTOMER'}]
            });
            return Response.json({ok:true,is_fanpage_comment:id==='7',notes:[],tags:[],stop_all:true,stop_version:"1"});
          };
        """)
        page.goto("http://fixture.test/inbox")
        sidebar = page.locator(".pk-conv-sidebar")
        chat = page.locator(".pk-chat-main")
        profile = page.locator(".pk-crm-panel")
        draft = page.locator("#pk-live-reply-input")
        assert sidebar.is_visible() and not chat.is_visible() and not profile.is_visible()
        assert page.evaluate("""() => document.querySelector('.pk-sidebar-header-row').getBoundingClientRect().top
            >= document.querySelector('.topbar').getBoundingClientRect().bottom - 1""")
        button = page.locator("[data-select-conv]").last
        button.click()
        assert not sidebar.is_visible() and chat.is_visible() and not profile.is_visible()
        draft.fill("Nháp của khách")
        page.locator("#pk-toggle-crm-btn").click()
        assert profile.is_visible() and not chat.is_visible()
        page.locator("#pk-back-chat").click()
        page.locator("#pk-back-list").click()
        assert sidebar.is_visible() and button.evaluate("el => el === document.activeElement")
        assert page.locator("#pk-conv-list").evaluate("el => el.scrollTop > 0")
        button.click()
        assert draft.input_value() == "Nháp của khách"
        for width in [360, 390, 760, 1366]:
            page.set_viewport_size({"width": width, "height": 800})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.locator("#pk-live-send-btn").evaluate("el => el.getBoundingClientRect().bottom <= innerHeight")
            assert chat.is_visible()
            assert sidebar.is_visible() == (width > 760)
            assert profile.is_visible() == (width > 760)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto("http://fixture.test/inbox?account_id=acc_sale_1&focus=7")
        assert chat.is_visible() and not sidebar.is_visible()
        assert page.locator("#pancake-inbox-root").get_attribute("data-selected-conv") == "7"
        warning = page.locator("#pk-unresolved-send")
        warning.wait_for()
        draft.fill("Nháp riêng")
        page.locator('[data-pk-reply-mode="private_reply"]').click()
        page.locator("#pk-back-list").click()
        page.locator('[data-select-conv="4"]').click()
        assert not warning.is_visible()
        assert draft.input_value() != "Nháp riêng"
        page.locator("#pk-back-list").click()
        page.locator('[data-select-conv="7"]').click()
        page.locator("#pk-private-target").wait_for()
        assert warning.is_visible()
        assert draft.input_value() == "Nháp riêng"
        page.reload()
        page.locator("#pk-private-target").wait_for()
        assert "Shop còn máy không?" in page.locator("#pk-private-target").inner_text()
        assert draft.input_value() == "Nháp riêng"
        page.locator("#pk-live-reply-form").evaluate("form => form.requestSubmit()")
        sent = page.evaluate("window.sent")
        assert sent["reply_mode"] == "private_reply" and sent["private_target_id"] == "m7"
        assert draft.input_value() == "Nháp riêng"
        page.evaluate("""() => {
          const key = "citilap_inbox_drafts_v1";
          const data = JSON.parse(sessionStorage.getItem(key));
          delete data.drafts["7"].privateTargetId;
          sessionStorage.setItem(key, JSON.stringify(data));
        }""")
        page.reload()
        page.locator("#pk-private-target").wait_for()
        page.locator("#pk-live-send-btn").click()
        assert page.evaluate("window.sent === undefined")
        assert draft.input_value() == "Nháp riêng"
        page.locator("#pk-back-list").click()
        page.evaluate("window.holdMessages = true; window.actions = []")
        page.locator("[data-select-conv]").last.click()
        page.wait_for_function("!!window.resumeMessages")
        page.locator("#pk-back-list").click()
        page.evaluate("window.resumeMessages(); window.heartbeat()")
        page.evaluate("new Promise(resolve => requestAnimationFrame(resolve))")
        assert page.evaluate("window.actions") == []
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "--tb=short"]))
