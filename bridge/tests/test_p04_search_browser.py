"""P0.4B offline headless Chromium regressions for /inbox scoped search and around-ID jump.

Exercises the real /inbox HTML, app.js, app.css, and real Bridge FastAPI TestClient
(POST /api/chat/{id}/messages/search and GET /api/chat/{id}/messages/around/{mid})
inside isolated synthetic Chromium contexts with all external requests aborted.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
)
from app.config import settings
from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.desk_reads import StaffRead
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ConversationInboxState,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    SyncState,
)

STATIC = Path(__file__).parents[1] / "app/web/static"
ORIGIN = "https://inbox.test"
BASE_STAMP = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)


def _chromium_executable() -> str | None:
    env_path = os.environ.get("P03_CHROMIUM_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    for cand in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(cand).exists():
            return cand
    return None


def _seed_conv(
    db,
    suffix: str,
    *,
    ext_thread: str | None = None,
    channel_type: str = ChannelType.FANPAGE.value,
    with_verified_conn: bool = False,
) -> tuple[Account, Conversation]:
    acc = Account(id=f"acc_b_{suffix}", name=f"Nick B {suffix}", channel_type=channel_type)
    eff_thread = ext_thread or (f"meta_msg:page_{suffix}:psid_{suffix}" if with_verified_conn else f"fb_thread_{suffix}")
    conv = Conversation(
        id=f"conv_b_{suffix}",
        account_id=acc.id,
        channel_type=acc.channel_type,
        external_thread_id=eff_thread,
        customer_name=f"Khách {suffix}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc, conv])
    if with_verified_conn:
        db.add(
            ExternalConnection(
                id=f"conn_b_{suffix}",
                label=f"Page {suffix}",
                connector_type="meta_page",
                external_id=f"page_{suffix}",
                account_id=acc.id,
                enabled=True,
                status="CONNECTED",
            )
        )
    db.flush()
    db.add(ConversationInboxState(conversation_id=conv.id, is_unread=True, unread_count=4))
    db.flush()
    return acc, conv


def _add_msg(
    db,
    conv: Conversation,
    *,
    msg_id: str,
    text: str,
    created_at: datetime,
    metadata: dict | None = None,
    content_kind: str = "TEXT",
) -> Message:
    m = Message(
        id=msg_id,
        account_id=conv.account_id,
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        external_msg_id=f"ext_{msg_id}",
        content_text=text,
        created_at=created_at,
    )
    db.add(m)
    if metadata is not None or content_kind != "TEXT":
        db.add(
            MessageContent(
                message_id=m.id,
                content_kind=content_kind,
                caption_text=text,
                metadata_json=json.dumps(metadata or {}),
            )
        )
    return m


def _make_bridge_router(
    api_client,
    *,
    sale_cookie: str,
    csrf_tok: str,
    requests_log: list[tuple[str, str, str]],
    search_override=None,
    get_override=None,
):
    """Route all same-origin requests to real FastAPI TestClient; abort all external requests."""

    def _cookie_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "Cookie": f"{SALE_SESSION_COOKIE_NAME}={sale_cookie}; {CSRF_COOKIE_NAME}={csrf_tok}",
            "Accept": "application/json",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def handle(route):
        req = route.request
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        u = urlsplit(req.url)
        path_with_q = f"{u.path}?{u.query}" if u.query else u.path
        requests_log.append((req.method, u.path, u.query))

        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)

        if u.path == "/inbox":
            res = api_client.get(path_with_q, headers=_cookie_headers({"Accept": "text/html"}))
            return route.fulfill(status=res.status_code, body=res.content, content_type="text/html")

        if u.path.startswith("/api/chat/") and u.path.endswith("/messages/search") and req.method == "POST":
            body = req.post_data_json or {}
            if search_override is not None:
                overridden = search_override(u.path, body, req.headers)
                if overridden is not None:
                    status, payload = overridden
                    return route.fulfill(
                        status=status,
                        headers={"Cache-Control": "no-store, private"},
                        json=payload,
                    )
            csrf_hdr = req.headers.get("x-csrf-token", "")
            res = api_client.post(
                u.path,
                json=body,
                headers=_cookie_headers({"X-CSRF-Token": csrf_hdr}),
            )
            return route.fulfill(
                status=res.status_code,
                headers={"Cache-Control": res.headers.get("cache-control", "no-store, private")},
                body=res.content,
                content_type="application/json",
            )

        if u.path.startswith("/api/chat/") and "/messages" in u.path and req.method == "GET":
            if get_override is not None:
                overridden = get_override(u.path, u.query, req.headers)
                if overridden is not None:
                    status, payload = overridden
                    return route.fulfill(
                        status=status,
                        headers={"Cache-Control": "no-store, private"},
                        json=payload,
                    )
            res = api_client.get(path_with_q, headers=_cookie_headers())
            return route.fulfill(
                status=res.status_code,
                headers={"Cache-Control": res.headers.get("cache-control", "no-store, private")},
                body=res.content,
                content_type="application/json",
            )

        if u.path == "/api/inbox/conversations-live":
            res = api_client.get(path_with_q, headers=_cookie_headers())
            return route.fulfill(
                status=res.status_code,
                headers={"Cache-Control": "no-store, private"},
                body=res.content,
                content_type="application/json",
            )
        if u.path == "/api/inbox/live":
            return route.fulfill(status=200, json={"ok": True, "conversations": []})

        return route.abort()

    return handle


def test_p04b_f05_ctrl_f_deep_search_around_jump_restore_anchor_draft_no_mark_read(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "f05", with_verified_conn=True)
    # F05: 150 messages, "điện thoại" at start (m005), middle recalled (m075), end (m145).
    for i in range(150):
        mid = f"m{i:03d}"
        if i == 5:
            _add_msg(db_session, conv, msg_id=mid, text="Khách hỏi điện thoại cũ giá rẻ", created_at=BASE_STAMP + timedelta(seconds=i))
        elif i == 75:
            _add_msg(
                db_session, conv, msg_id=mid,
                text="Tin điện thoại đã bị thu hồi",
                created_at=BASE_STAMP + timedelta(seconds=i),
                metadata={"is_recalled": True},
            )
        elif i == 145:
            _add_msg(db_session, conv, msg_id=mid, text="Chốt đơn điện thoại hôm nay", created_at=BASE_STAMP + timedelta(seconds=i))
        else:
            _add_msg(db_session, conv, msg_id=mid, text=f"Tin bình thường #{i}", created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session, username="p04b_sale_f05", display_name="Sale F05", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m149"]')).to_be_visible()
        assert page.locator('.pk-bubble[data-msg-id="m005"]').count() == 0

        # Enter unsent draft and scroll up to an anchor position before searching.
        draft_text = "Nháp tư vấn khách chưa gửi"
        page.locator("#pk-live-reply-input").fill(draft_text)
        anchor_before = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            box.scrollTop = Math.max(0, Math.floor(box.scrollHeight * 0.4));
            const sr = box.getBoundingClientRect();
            for (const b of box.querySelectorAll('.pk-bubble')) {
                const br = b.getBoundingClientRect();
                if (br.bottom >= sr.top + 2) {
                    return { id: b.dataset.msgId, relTop: br.top - sr.top };
                }
            }
            return null;
        }""")
        assert anchor_before and anchor_before["id"]

        requests_log.clear()
        # Open search via Ctrl+F.
        page.keyboard.press("Control+f")
        expect(page.locator("#pk-find-panel")).to_be_visible()
        expect(page.locator("#pk-find-query")).to_be_focused()

        # Search "dien thoai" (accent-insensitive) -> exactly 2 hits (m145, m005), recalled m075 excluded.
        page.locator("#pk-find-query").fill("dien thoai")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("1/2")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "m145")

        # Query never leaks into URL.
        assert "dien" not in page.url.lower() and "thoai" not in page.url.lower()

        # Navigate to second match (m005, deep history) -> opens around/m005.
        page.locator("#pk-find-prev").click()
        expect(page.locator("#pk-find-count")).to_have_text("2/2")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "m005")
        expect(page.locator("#pk-quote-return-btn")).to_be_visible()

        # Return to original timeline anchor -> re-fetches authorized window, restores exact anchor offset & draft!
        page.locator("#pk-quote-return-btn").click()
        expect(page.locator(f'.pk-bubble[data-msg-id="{anchor_before["id"]}"]')).to_be_visible()
        assert page.locator('.pk-bubble[data-msg-id="m005"]').count() == 0
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)
        anchor_after = page.evaluate("""(aid) => {
            const box = document.getElementById('pk-live-messages');
            const b = box.querySelector(`.pk-bubble[data-msg-id="${aid}"]`);
            const sr = box.getBoundingClientRect();
            const br = b.getBoundingClientRect();
            return { relTop: br.top - sr.top };
        }""", anchor_before["id"])
        assert abs(anchor_after["relTop"] - anchor_before["relTop"]) <= 2.0, (anchor_before, anchor_after)

        # Zero page errors, zero mark-read, zero send, ONLY expected search/around traffic.
        assert not errors, errors
        assert any(m == "POST" and p == f"/api/chat/{conv.id}/messages/search" for m, p, _ in requests_log)
        assert any(m == "GET" and p == f"/api/chat/{conv.id}/messages/around/m005" for m, p, _ in requests_log)
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log
        assert not any("dien" in q.lower() for _, _, q in requests_log)
        context.close()
        browser.close()

    # DB unread state & StaffRead untouched.
    db_session.expire_all()
    ist = db_session.get(ConversationInboxState, conv.id)
    assert ist is not None and ist.is_unread is True and ist.unread_count == 4
    assert db_session.scalars(select(StaffRead).where(StaffRead.user_id == user.id)).all() == []


def test_p04b_empty_scan_continuation_delayed_reply_changed_term_and_error_retry(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "cont")
    # 210 messages: match at m002 (oldest end) and m205 (for fast/retry checks).
    for i in range(210):
        mid = f"c{i:03d}"
        if i == 2:
            txt = "Khớp sâu vượt mười trang deep_needle"
        elif i == 205:
            txt = "Kết quả nhanh fast_needle và retry_needle"
        else:
            txt = f"Tin nền #{i}"
        _add_msg(db_session, conv, msg_id=mid, text=txt, created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session, username="p04b_sale_cont", display_name="Sale Cont", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    retry_state = {"fail_once": True}

    def search_override(path, body, headers):
        q = str(body.get("query") or "").strip()
        if q == "retry_needle" and retry_state["fail_once"]:
            retry_state["fail_once"] = False
            return 500, {"detail": "Temporary search failure"}
        if q == "deep_needle":
            # Force tiny scan_limit=15 on real Bridge endpoint => >12 empty scan pages before c002!
            small_body = {**body, "scan_limit": 15}
            res = api_client.post(
                path,
                json=small_body,
                headers={
                    "Cookie": f"{SALE_SESSION_COOKIE_NAME}={sale_cookie}; {CSRF_COOKIE_NAME}={csrf_tok}",
                    "X-CSRF-Token": headers.get("x-csrf-token", ""),
                    "Accept": "application/json",
                },
            )
            return res.status_code, res.json()
        return None

    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        search_override=search_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        # Deterministic fetch gate to simulate delayed response for "slow_needle".
        page.add_init_script("""
            window.__slowGate = null;
            const origFetch = window.fetch.bind(window);
            window.fetch = async (input, init) => {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.endsWith('/messages/search') && init && typeof init.body === 'string' && init.body.includes('slow_needle')) {
                    const res = await origFetch(input, init);
                    await new Promise(resolve => { window.__slowGate = resolve; });
                    return res;
                }
                return origFetch(input, init);
            };
        """)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="c209"]')).to_be_visible()

        # 1. Empty scan continuation beyond 12 bounded steps -> honest partial result + "Tìm tiếp tin cũ".
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("deep_needle")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("0+")
        expect(page.locator("#pk-find-older")).to_be_visible()

        # Clicking "Tìm tiếp tin cũ" continues past page 12 and finds c002!
        page.locator("#pk-find-older").click()
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "c002")
        expect(page.locator("#pk-find-older")).to_be_hidden()

        # 2. Delayed response race: start slow_needle, immediately change to fast_needle, then release slow_needle.
        page.locator("#pk-find-query").fill("slow_needle")
        page.locator("#pk-find-query").press("Enter")
        page.wait_for_function("() => typeof window.__slowGate === 'function'", timeout=5000)

        page.locator("#pk-find-query").fill("fast_needle")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "c205")

        # Release delayed slow_needle response -> must be suppressed, fast_needle stays active!
        page.evaluate("() => { if (window.__slowGate) window.__slowGate(); }")
        page.wait_for_timeout(150)
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "c205")

        # 3. Error & retry control.
        page.locator("#pk-find-query").fill("retry_needle")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-retry")).to_be_visible()
        expect(page.locator("#pk-find-status")).to_be_visible()

        page.locator("#pk-find-retry").click()
        expect(page.locator("#pk-find-retry")).to_be_hidden()
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "c205")

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()


def test_p04b_h1_return_refetches_fresh_authorized_state_handles_404_and_transient_error(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "h1ret", with_verified_conn=True)
    for i in range(150):
        mid = f"h{i:03d}"
        if i == 5:
            _add_msg(db_session, conv, msg_id=mid, text="Từ khóa điện thoại sâu lịch sử", created_at=BASE_STAMP + timedelta(seconds=i))
        elif i == 145:
            _add_msg(
                db_session, conv, msg_id=mid,
                text="Gọi khách 0912345678 xem ảnh",
                created_at=BASE_STAMP + timedelta(seconds=i),
                content_kind="IMAGE",
                metadata={"attachments": [{"kind": "IMAGE", "url": "/api/media/files/secret_pic_1", "file_name": "secret_pic_1.jpg"}]},
            )
        elif i == 146:
            _add_msg(db_session, conv, msg_id=mid, text="NOI_DUNG_SE_BI_THU_HOI_146", created_at=BASE_STAMP + timedelta(seconds=i))
        elif i == 147:
            _add_msg(db_session, conv, msg_id=mid, text="NOI_DUNG_CU_TRUOC_KHI_SUA_147", created_at=BASE_STAMP + timedelta(seconds=i))
        else:
            _add_msg(db_session, conv, msg_id=mid, text=f"Tin thường #{i}", created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session, username="p04b_sale_h1", display_name="Sale H1", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    fail_return = {"once": True}

    def get_override(path, query, headers):
        if fail_return["once"] and "/messages/around/" in path and not path.endswith("/h005"):
            fail_return["once"] = False
            return 500, {"detail": "Transient return failure"}
        return None

    handle = _make_bridge_router(
        api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok,
        requests_log=requests_log, get_override=get_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="h147"]')).to_be_visible()
        expect(page.locator("#pk-live-messages")).to_contain_text("0912345678")
        expect(page.locator("#pk-live-messages")).to_contain_text("NOI_DUNG_SE_BI_THU_HOI_146")

        draft_text = "Nháp còn nguyên khi quay về"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # Jump to h005 via search.
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("dien thoai sau lich su")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "h005")

        # Downgrade permissions, recall h146, edit h147 on server BEFORE clicking Return!
        update_desk_user_policy(
            db_session, user.id, allowed_account_ids=[acc.id], explicit_account_scope=True,
            permissions={"view": True, "send": True, "read_attachments": False, "view_phone": False, "ai": False},
        )
        db_session.add(MessageContent(message_id="h146", content_kind="RECALLED", caption_text="", metadata_json=json.dumps({"is_recalled": True})))
        m147 = db_session.get(Message, "h147")
        assert m147 is not None
        m147.content_text = "NOI_DUNG_MOI_SAU_SUA_147"
        db_session.add(MessageContent(message_id="h147", content_kind="TEXT", caption_text="NOI_DUNG_MOI_SAU_SUA_147", metadata_json=json.dumps({"is_edited": True})))
        db_session.commit()

        requests_log.clear()
        # 1. Transient 500 on return fails closed: no stale snapshot resurrected, retry stays available.
        page.locator("#pk-quote-return-btn").click()
        expect(page.locator("#pk-find-retry")).to_be_visible()
        expect(page.locator("#pk-quote-return-btn")).to_be_visible()
        assert "0912345678" not in page.locator("#pk-live-messages").inner_text()

        # 2. Retry return succeeds with fresh authorized server state!
        page.locator("#pk-find-retry").click()
        expect(page.locator('.pk-bubble[data-msg-id="h147"]')).to_contain_text("NOI_DUNG_MOI_SAU_SUA_147")
        stream_html = page.locator("#pk-live-messages").inner_html()
        assert "0912345678" not in stream_html
        assert "/api/media/files/secret_pic_1" not in stream_html
        assert "NOI_DUNG_SE_BI_THU_HOI_146" not in stream_html
        assert "NOI_DUNG_CU_TRUOC_KHI_SUA_147" not in stream_html
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)

        # 3. 404 fallback when anchor message was deleted before return.
        page.locator("#pk-find-query").fill("dien thoai sau lich su")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "h005")
        # Delete the captured anchor message (likely near h130-h149) by returning 404 on around/{anchor}.
        def force_404(path, query, headers):
            if "/messages/around/" in path and not path.endswith("/h005"):
                return 404, {"detail": "Message not found in conversation"}
            return None
        page.unroute("**/*", handle)
        page.route("**/*", _make_bridge_router(
            api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok,
            requests_log=requests_log, get_override=force_404,
        ))
        page.locator("#pk-quote-return-btn").click()
        expect(page.locator('.pk-bubble[data-msg-id="h149"]')).to_be_visible()
        expect(page.locator("#pk-quote-return-btn")).to_be_hidden()

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()


@pytest.mark.parametrize("endpoint", ["search", "before", "after"])
def test_expired_session_purges_inbox_storage_on_history_reads(
    api_client, admin_headers, db_session, endpoint,
):
    acc, conv = _seed_conv(db_session, "expired")
    for i in range(150):
        mid = f"r{i:03d}"
        txt = "Tìm sâu r005_target" if i == 5 else f"Tin số #{i}"
        _add_msg(db_session, conv, msg_id=mid, text=txt, created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session, username="p04b_expired", display_name="Sale H2", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="r149"]')).to_be_visible()
        page.evaluate("""() => {
            sessionStorage.setItem("citilap_inbox_drafts_v1:other", "reply");
            sessionStorage.setItem("citilap_inbox_note_drafts_v1:other", "note");
            localStorage.setItem("citilap_saved_views_other", "view");
            sessionStorage.setItem("unrelated", "keep");
        }""")
        pattern = "**/messages/search" if endpoint == "search" else f"**/messages?{endpoint}=*"
        page.route(pattern, lambda route: route.fulfill(status=401, body="{}"))
        if endpoint == "before":
            page.locator("[data-pk-load-older]").dispatch_event("click")
        else:
            page.locator("#pk-find-toggle").click()
            page.locator("#pk-find-query").fill("r005_target")
            page.locator("#pk-find-query").press("Enter")
            if endpoint == "after":
                expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "r005")
                page.evaluate("""() => {
                    const box = document.getElementById("pk-live-messages");
                    box.scrollTop = box.scrollHeight;
                }""")
        expect(page.locator(".pk-bubble")).to_have_count(0)
        assert page.evaluate("""() => [
            sessionStorage.getItem("citilap_inbox_drafts_v1:other"),
            sessionStorage.getItem("citilap_inbox_note_drafts_v1:other"),
            localStorage.getItem("citilap_saved_views_other"),
            sessionStorage.getItem("unrelated"),
        ]""") == [None, None, None, "keep"]
        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()


def test_p04b_h2_return_invalidates_delayed_newer_and_403_older_clears_dom(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "h2race")
    for i in range(150):
        mid = f"r{i:03d}"
        txt = "Tìm sâu r005_target" if i == 5 else f"Tin số #{i}"
        _add_msg(db_session, conv, msg_id=mid, text=txt, created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session, username="p04b_sale_h2", display_name="Sale H2", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script("""
            window.__newerGate = null;
            const origFetch = window.fetch.bind(window);
            window.fetch = async (input, init) => {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.includes('/messages?after=')) {
                    const res = await origFetch(input, init);
                    await new Promise(resolve => { window.__newerGate = resolve; });
                    return res;
                }
                return origFetch(input, init);
            };
        """)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="r149"]')).to_be_visible()

        # Jump to r005 (detached history view with has_newer=True).
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("r005_target")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "r005")

        # Scroll to bottom of detached window to trigger loadNewerMessages(), held behind __newerGate.
        page.evaluate("() => { const b = document.getElementById('pk-live-messages'); b.scrollTop = b.scrollHeight; }")
        page.wait_for_function("() => typeof window.__newerGate === 'function'", timeout=5000)

        # Click Return BEFORE delayed loadNewerMessages resolves.
        page.locator("#pk-quote-return-btn").click()
        expect(page.locator('.pk-bubble[data-msg-id="r149"]')).to_be_visible()
        count_before_release = page.locator(".pk-bubble").count()

        # Release delayed loadNewerMessages -> must be invalidated, NOT injected into restored stream!
        page.evaluate("() => { if (window.__newerGate) window.__newerGate(); }")
        page.wait_for_timeout(150)
        assert page.locator(".pk-bubble").count() == count_before_release
        assert page.locator('.pk-bubble[data-msg-id="r050"]').count() == 0

        # Revoke view permission and trigger loadOlderMessages (scroll to top) -> 403 clears DOM!
        page.locator("#pk-find-close").click()
        update_desk_user_policy(
            db_session, user.id, allowed_account_ids=[acc.id], explicit_account_scope=True,
            permissions={"view": False, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
        )
        page.evaluate("() => { const b = document.getElementById('pk-live-messages'); b.scrollTop = 0; }")
        expect(page.locator("#pk-live-messages")).to_contain_text("Bạn không còn quyền xem hội thoại này.")
        assert page.locator(".pk-bubble").count() == 0

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()


def test_p04b_m1_recalled_idx0_does_not_trap_navigation_and_m2_clipped_bubble_offset_within_2px(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "m1m2")
    tall_lines = "\n".join(f"Dòng nội dung rất dài để tạo bong bóng cao #{k}" for k in range(12))
    for i in range(150):
        mid = f"z{i:03d}"
        if i == 5:
            txt = "Khớp cũ nhất m1_needle"
        elif i == 135:
            txt = f"Bong bóng cao m2_anchor\n{tall_lines}"
        elif i == 148:
            txt = "Khớp mới nhất m1_needle"
        else:
            txt = f"Tin thường #{i}"
        _add_msg(db_session, conv, msg_id=mid, text=txt, created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session, username="p04b_sale_m1m2", display_name="Sale M1M2", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="z135"]')).to_be_visible()

        # M2: Scroll so tall bubble z135 is partially clipped above viewport top (relTop ~ -100px).
        before_metrics = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const b = box.querySelector('.pk-bubble[data-msg-id="z135"]');
            const br = b.getBoundingClientRect();
            const sr = box.getBoundingClientRect();
            box.scrollTop += (br.top - sr.top) + 100;
            const br2 = b.getBoundingClientRect();
            const sr2 = box.getBoundingClientRect();
            return { scrollTop: box.scrollTop, relTop: br2.top - sr2.top, height: br2.height };
        }""")
        assert before_metrics["height"] > 150
        assert before_metrics["relTop"] < -60

        # Search m1_needle -> 2 hits: z148 (idx 0), z005 (idx 1).
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("m1_needle")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("1/2")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "z148")

        # Navigate to z005 (2/2), then recall z148 (idx 0) on server and click Next (↓) back to idx 0!
        page.locator("#pk-find-prev").click()
        expect(page.locator("#pk-find-count")).to_have_text("2/2")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "z005")

        db_session.add(MessageContent(message_id="z148", content_kind="RECALLED", caption_text="", metadata_json=json.dumps({"is_recalled": True})))
        db_session.commit()
        page.locator("#pk-find-next").click()
        expect(page.locator("#pk-find-status")).to_have_text("Tin nhắn này đã bị thu hồi.")
        expect(page.locator("#pk-find-count")).to_have_text("0/1")
        assert page.locator(".pk-focus-hit").count() == 0
        # M1: Neither prev nor next is trapped; clicking prev reaches remaining hit z005!
        expect(page.locator("#pk-find-prev")).to_be_enabled()
        expect(page.locator("#pk-find-next")).to_be_enabled()
        page.locator("#pk-find-prev").click()
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "z005")

        # M2: Return to anchor -> tall bubble z135 relative viewport offset preserved within 2px!
        page.locator("#pk-quote-return-btn").click()
        expect(page.locator('.pk-bubble[data-msg-id="z135"]')).to_be_visible()
        after_metrics = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const b = box.querySelector('.pk-bubble[data-msg-id="z135"]');
            const br = b.getBoundingClientRect();
            const sr = box.getBoundingClientRect();
            return { scrollTop: box.scrollTop, relTop: br.top - sr.top };
        }""")
        assert abs(after_metrics["relTop"] - before_metrics["relTop"]) <= 2.0, (before_metrics, after_metrics)

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()


def test_p04b_two_accounts_conflicting_ids_edits_recall_revalidation_and_revoked_permission(
    api_client, admin_headers, db_session,
):
    # Two accounts with identical external_thread_id (F01).
    acc_a, conv_a = _seed_conv(db_session, "acc_a", ext_thread="zalo:shared:same_thread")
    acc_b, conv_b = _seed_conv(db_session, "acc_b", ext_thread="zalo:shared:same_thread")
    _add_msg(db_session, conv_a, msg_id="ma_edit", text="Từ khóa reval_probe bản đầu", created_at=BASE_STAMP + timedelta(seconds=1))
    _add_msg(db_session, conv_a, msg_id="ma_rec", text="Từ khóa reval_probe sắp thu hồi", created_at=BASE_STAMP + timedelta(seconds=2))
    _add_msg(db_session, conv_a, msg_id="ma_keep", text="Từ khóa reval_probe giữ nguyên", created_at=BASE_STAMP + timedelta(seconds=3))
    _add_msg(db_session, conv_b, msg_id="mb_only", text="Nội dung riêng của nick B", created_at=BASE_STAMP + timedelta(seconds=1))
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session, username="p04b_sale_two", display_name="Sale Two", role="SALE",
        allowed_account_ids=[acc_a.id, acc_b.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?focus={conv_a.id}")
        expect(page.locator('.pk-bubble[data-msg-id="ma_keep"]')).to_be_visible()

        # Search in conv_a -> 3 matches: ma_keep (1/3), ma_rec (2/3), ma_edit (3/3).
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("reval_probe")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("1/3")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "ma_keep")

        # Recall ma_rec on server BEFORE user jumps to it -> around/ma_rec revalidates and notices recall!
        db_session.add(
            MessageContent(
                message_id="ma_rec",
                content_kind="RECALLED",
                caption_text="",
                metadata_json=json.dumps({"is_recalled": True}),
            )
        )
        db_session.commit()
        page.locator("#pk-find-prev").click()
        expect(page.locator("#pk-find-status")).to_have_text("Tin nhắn này đã bị thu hồi.")
        expect(page.locator('.pk-bubble[data-msg-id="ma_rec"]')).to_contain_text("Tin nhắn đã được thu hồi")

        # Edit ma_edit on server BEFORE user jumps to it -> around/ma_edit revalidates and removes non-matching hit!
        m_edit_row = db_session.get(Message, "ma_edit")
        assert m_edit_row is not None
        m_edit_row.content_text = "Nội dung đã sửa khác hoàn toàn"
        db_session.add(
            MessageContent(
                message_id="ma_edit",
                content_kind="TEXT",
                caption_text="Nội dung đã sửa khác hoàn toàn",
                metadata_json=json.dumps({"is_edited": True}),
            )
        )
        db_session.commit()
        page.locator("#pk-find-prev").click()
        expect(page.locator("#pk-find-status")).to_have_text("Tin nhắn này đã được chỉnh sửa.")
        expect(page.locator("#pk-find-count")).to_have_text("0/1")
        assert page.locator(".pk-focus-hit").count() == 0
        expect(page.locator('.pk-bubble[data-msg-id="ma_edit"]')).to_contain_text("Nội dung đã sửa khác hoàn toàn")

        # Search & around-ID revalidation on conv_a never triggers mark-read or send.
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)

        # Switch to conv_b -> find panel closes, conv_b loads cleanly with zero conv_a leakage.
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator("#pk-find-panel")).to_be_hidden()
        expect(page.locator('.pk-bubble[data-msg-id="mb_only"]')).to_be_visible()
        assert page.locator('.pk-bubble[data-msg-id="ma_keep"]').count() == 0

        # Revoke view permission mid-session -> next search returns 403 and clears denied data from DOM!
        requests_log.clear()
        update_desk_user_policy(
            db_session,
            user.id,
            allowed_account_ids=[acc_a.id, acc_b.id],
            explicit_account_scope=True,
            permissions={"view": False, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
        )
        page.locator("#pk-find-toggle").click()
        page.locator("#pk-find-query").fill("nick B")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-status")).to_have_text("Bạn không còn quyền xem hội thoại này.")
        assert page.locator('.pk-bubble[data-msg-id="mb_only"]').count() == 0
        expect(page.locator("#pk-live-messages")).to_contain_text("Bạn không còn quyền xem hội thoại này.")

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log)
        context.close()
        browser.close()
