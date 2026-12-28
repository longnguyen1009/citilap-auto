"""Chromium trial client talks to actual synthetic Bridge TestClient routes.

Every browser request is intercepted. Only the local fixture assets and exact
v2 API paths are allowed; no real channel or customer content is available.
"""
from __future__ import annotations

import re
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client
from test_unified_inbox_p03 import A, B, Fake, PHONE, setup

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SALE_SESSION_COOKIE_NAME, issue_csrf_token, issue_sale_session_cookie_value
from app.api.routes_inbox_v2 import get_phone_lookup_connector
from app.config import settings
from app.core.desk_collab import create_desk_user
from app.core.models import Conversation, Task

ASSETS = Path(__file__).resolve().parents[1] / "app" / "web" / "inbox_p03"
ORIGIN = "http://127.0.0.1:17773"


def test_p03_shared_browser_real_bridge_routes(api_client, admin_headers, db_session, monkeypatch, tmp_path):
    user, session, token = setup(db_session)
    host_user, _, host_token = create_desk_user(
        db_session, username="p03_browser_host", display_name="Fixture Host", role="ADMIN",
        allowed_account_ids=[A, B], explicit_account_scope=True,
        permissions={"view": True, "send": True, "view_phone": True, "lookup_phone": True},
    )
    assert host_user.id != user.id
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    csrf = issue_csrf_token(settings.admin_api_token)
    cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    native_ids = []
    calls = []
    held = []
    leak = []
    lost = [False]
    hold = [False]
    mode = ["host"]

    def handler(route):
        req = route.request
        u = urlsplit(req.url)
        if f"{u.scheme}://{u.netloc}" != ORIGIN:
            leak.append(req.url)
            return route.abort()
        path = u.path
        allowed_asset = {"/": "index.html", "/inbox.css": "inbox.css", "/inbox.js": "inbox.js"}
        if path in allowed_asset:
            f = ASSETS / allowed_asset[path]
            return route.fulfill(status=200, body=f.read_bytes(), content_type={"/": "text/html", "/inbox.css": "text/css", "/inbox.js": "text/javascript"}[path])
        if not re.fullmatch(r"/api/inbox/v2/(bootstrap|crm/search|zalo/(phone-lookups|open-conversation)|conversations/[^/]+/(messages|operations)|operations/[^/]+)", path):
            leak.append(path)
            return route.abort()
        data = req.post_data_json if req.method == "POST" else None
        calls.append((mode[0], req.method, path, data))
        api_client.cookies.clear()
        headers = {}
        if mode[0] == "web":
            api_client.cookies.set(SALE_SESSION_COOKIE_NAME, cookie)
            api_client.cookies.set(CSRF_COOKIE_NAME, csrf)
            if req.method == "POST":
                headers["X-CSRF-Token"] = req.all_headers().get("x-csrf-token", "")
        else:
            headers["Authorization"] = f"Bearer {host_token if mode[0] == 'host' else token}"
        response = api_client.request(req.method, path + ("?" + u.query if u.query else ""), headers=headers, json=data)
        if hold[0] and path.endswith("phone-lookups"):
            held.append((route, response))
            return
        if lost[0] and req.method == "POST" and path.endswith("/messages"):
            lost[0] = False
            assert response.status_code == 200, response.text
            return route.abort("failed")
        return route.fulfill(status=response.status_code, body=response.content, content_type="application/json")

    with sync_playwright() as pw:
        opts = {"headless": True}
        if os.environ.get("P03_CHROMIUM_PATH"):
            opts["executable_path"] = os.environ["P03_CHROMIUM_PATH"]
        browser = pw.chromium.launch(**opts)
        try:
            for role in ("host", "web", "sale"):
                mode[0] = role
                context = browser.new_context(viewport={"width": 1440, "height": 850})
                if role == "web":
                    context.add_cookies([{"name": CSRF_COOKIE_NAME, "value": csrf, "url": ORIGIN}])
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.route("**/*", handler)
                page.goto(ORIGIN)
                expect(page.locator("#account option")).to_have_count(3)
                page.locator('input[value="zalo"]').check()
                page.locator("#query").fill(PHONE)
                assert not page.locator("#search").is_enabled()
                page.locator("#account").select_option(A)

                if role == "host":
                    # Save the genuine API response, switch nick before it arrives.
                    hold[0] = True
                    page.locator("#search").click()
                    for _ in range(50):
                        if held:
                            break
                        page.wait_for_timeout(20)
                    assert held, "fixture response never reached browser boundary"
                    page.locator("#account").select_option(B)
                    hold[0] = False
                    abandoned, response = held.pop()
                    try:
                        abandoned.fulfill(status=response.status_code, body=response.content, content_type="application/json")
                    except Exception:
                        pass  # browser AbortController may already have cancelled it
                    expect(page.locator("#results .result")).to_have_count(0)
                    page.locator("#account").select_option(A)

                page.locator("#search").click()
                expect(page.locator("#results .result")).to_have_count(1)
                assert db_session.query(Task).count() == 0
                page.get_by_role("button", name="Mở hội thoại").click()
                expect(page.locator("#title")).to_have_text("Synthetic person")
                cid = page.locator("#info-id").inner_text()
                native_ids.append(cid)
                assert db_session.query(Conversation).count() == 1
                assert db_session.query(Task).count() == 0

                if role == "sale":
                    # Local CRM lookup must return the same server-created thread.
                    page.locator('input[value="crm"]').check()
                    page.locator("#query").fill("Synthetic person")
                    page.locator("#search").click()
                    expect(page.locator("#results .result")).to_have_count(1)
                    page.get_by_role("button", name="Mở hội thoại").click()
                    expect(page.locator("#info-id")).to_have_text(cid)
                    page.locator("#draft").fill("Tin nhắn thử")
                    page.locator("#draft").dispatch_event("keydown", {"key": "Enter", "isComposing": True, "keyCode": 229})
                    assert db_session.query(Task).count() == 0
                    lost[0] = True
                    page.locator("#send").click()
                    expect(page.locator("#retry")).to_be_visible()
                    expect(page.locator("#draft")).to_have_value("Tin nhắn thử")
                    assert db_session.query(Task).count() == 1
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#retry")).to_be_visible()
                    assert len([c for c in calls if c[1] == "POST" and c[2].endswith("/messages")]) == 1
                    page.locator("#retry").click()
                    expect(page.locator("#check")).to_be_visible()
                    posts = [c for c in calls if c[1] == "POST" and c[2].endswith("/messages")]
                    assert len(posts) == 2 and posts[0][3] == posts[1][3]
                    assert db_session.query(Task).count() == 1
                    page.locator("#check").click()
                    expect(page.locator("#send-status")).to_contain_text("Đã xếp hàng")
                    # The UI must not claim sent merely on successful HTTP.
                    expect(page.locator("#send-status")).not_to_contain_text("Đã gửi")
                    expect(page.locator("#timeline .message")).to_have_count(1)
                    expect(page.locator("#timeline .message")).to_contain_text("Tin nhắn thử")
                    evidence = os.environ.get("P03_BROWSER_EVIDENCE")
                    if evidence:
                        Path(evidence).mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(Path(evidence) / "p03-sale-queued.png"))
                    # Real Bridge receipt after one synthetic transport execution.
                    api_client.cookies.clear()
                    host_auth = {"Authorization": f"Bearer {host_token}"}
                    lease = api_client.post("/api/desk/v1/zalo/outbound-lease", headers=host_auth,
                                            json={"uin": "777001"})
                    assert lease.status_code == 200 and lease.json()["leased"], lease.text
                    cmd = lease.json()["leased"]
                    ack = {"uin": "777001", "task_id": cmd["task_id"], "task_lease_generation": cmd["task_lease_generation"],
                           "account_lock_generation": cmd["account_lock_generation"], "outcome": "SUCCEEDED",
                           "external_msg_id": "9000000456"}
                    assert api_client.post("/api/desk/v1/zalo/outbound-complete", headers=host_auth, json=ack).status_code == 200
                    page.locator("#check").click()
                    expect(page.locator("#send-status")).to_contain_text("Đã gửi · biên nhận xác nhận")
                    expect(page.locator("#draft")).to_have_value("")
                    expect(page.locator("#timeline .message")).to_have_count(1)
                    expect(page.locator("#timeline .message")).to_contain_text("Đã gửi · biên nhận xác nhận")
                    assert db_session.query(Task).count() == 1
                    if evidence:
                        page.screenshot(path=str(Path(evidence) / "p03-sale-sent.png"))
                    # A second intentional request commits, but its response is lost.
                    # Reload and a completely fresh browser context must both recover
                    # the same server task, not create another message.
                    lost[0] = True
                    page.locator("#draft").fill("Tin thử sau khi mở lại")
                    page.locator("#send").click()
                    expect(page.locator("#retry")).to_be_visible()
                    assert db_session.query(Task).count() == 2
                    posts_before = len([c for c in calls if c[1] == "POST" and c[2].endswith("/messages")])
                    storage = page.evaluate("sessionStorage.getItem('citilap_p03_receipt_v1')")
                    assert "Tin thử sau khi mở lại" not in storage and token not in storage
                    second = db_session.query(Task).filter(Task.id != cmd["task_id"]).one()

                    def reopen(p):
                        expect(p.locator("#account option")).to_have_count(3)
                        p.locator("#account").select_option(A)
                        p.locator('input[value="crm"]').check()
                        p.locator("#query").fill("Synthetic person")
                        p.locator("#search").click()
                        expect(p.locator("#results .result")).to_have_count(1)
                        p.get_by_role("button", name="Mở hội thoại").click()
                        expect(p.locator("#info-id")).to_have_text(cid)
                        expect(p.locator("#send-status")).to_contain_text("Đã xếp hàng")
                        expect(p.locator("#info-operation")).to_contain_text(second.id)
                        expect(p.locator("#send")).to_be_disabled()
                        expect(p.locator("#retry")).not_to_be_visible()

                    page.reload()
                    reopen(page)
                    fresh = browser.new_context(viewport={"width": 1440, "height": 850})
                    fresh_page = fresh.new_page()
                    fresh_page.on("pageerror", lambda error: page_errors.append(str(error)))
                    fresh_page.route("**/*", handler)
                    fresh_page.goto(ORIGIN)
                    reopen(fresh_page)
                    assert db_session.query(Task).count() == 2
                    assert len([c for c in calls if c[1] == "POST" and c[2].endswith("/messages")]) == posts_before
                    if evidence:
                        fresh_page.screenshot(path=str(Path(evidence) / "p03-reopened-queued.png"))
                    api_client.cookies.clear()
                    lease = api_client.post("/api/desk/v1/zalo/outbound-lease", headers=host_auth, json={"uin": "777001"})
                    assert lease.status_code == 200 and lease.json()["leased"], lease.text
                    cmd2 = lease.json()["leased"]
                    assert cmd2["task_id"] == second.id
                    ack2 = {**ack, "task_id": cmd2["task_id"], "task_lease_generation": cmd2["task_lease_generation"],
                            "account_lock_generation": cmd2["account_lock_generation"], "external_msg_id": "9000000457"}
                    assert api_client.post("/api/desk/v1/zalo/outbound-complete", headers=host_auth, json=ack2).status_code == 200
                    fresh_page.locator("#check").click()
                    expect(fresh_page.locator("#send-status")).to_contain_text("Đã gửi · biên nhận xác nhận")
                    expect(fresh_page.locator("#timeline .message")).to_have_count(2)
                    assert db_session.query(Task).count() == 2
                    fresh.close()
                assert not page_errors, page_errors
                context.close()
        finally:
            browser.close()
    assert len(set(native_ids)) == 1
    assert not leak, leak
    assert fake.calls and all(c[0] == A for c in fake.calls)


def test_production_inbox_phone_dialog(api_client, admin_headers, db_session, monkeypatch):
    _, session, _ = setup(db_session)
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    api_client.cookies.clear()
    api_client.cookies.set(SALE_SESSION_COOKIE_NAME, issue_sale_session_cookie_value(session.id, settings.admin_api_token))
    api_client.cookies.set(CSRF_COOKIE_NAME, issue_csrf_token(settings.admin_api_token))
    requests = []

    def handle(route):
        req = route.request
        u = urlsplit(req.url)
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        if u.path == "/static/app.js":
            return route.fulfill(path=ASSETS.parent / "static" / "app.js", content_type="text/javascript")
        if u.path != "/inbox" and not u.path.startswith("/api/inbox/v2/"):
            return route.abort()
        headers = {}
        if req.method == "POST":
            headers["X-CSRF-Token"] = req.all_headers().get("x-csrf-token", "")
        requests.append(req.url)
        response = api_client.request(req.method, req.url[len(ORIGIN):], headers=headers,
                                      json=req.post_data_json if req.method == "POST" else None)
        return route.fulfill(status=response.status_code, body=response.content,
                             content_type=response.headers["content-type"])

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("P03_CHROMIUM_PATH"))
        page = browser.new_page()
        page.route("**/*", handle)
        page.goto(ORIGIN + "/inbox")
        page.locator("#pk-phone-start").click(timeout=5000)
        page.locator("#pk-phone-account").select_option(A, timeout=5000)
        page.locator("#pk-phone-input").fill(PHONE)
        page.locator("#pk-phone-submit").click()
        expect(page.locator("#pk-phone-status")).to_have_text("Synthetic person")
        page.locator("#pk-phone-account").select_option(B)
        expect(page.locator("#pk-phone-open")).to_be_hidden()
        page.locator("#pk-phone-submit").click()
        expect(page.locator("#pk-phone-open")).to_be_visible()
        page.locator("#pk-phone-open").click()
        page.wait_for_url("**/inbox?conv=*", timeout=5000)
        browser.close()
    assert all(PHONE not in url for url in requests)
    assert db_session.query(Conversation).one().account_id == B
    assert not db_session.query(Task).count()
