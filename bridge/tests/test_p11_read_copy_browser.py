"""P1.1 offline headless Chromium regressions for /inbox explicit text copy revalidation.

Exercises real /inbox HTML, app.js, app.css, and real Bridge FastAPI TestClient
(GET /api/chat/{id}/messages/around/{mid}?before_limit=0&after_limit=0) inside
isolated synthetic Chromium contexts with all external requests aborted and
navigator.clipboard strictly mocked (never touching the real OS clipboard).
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
BASE_STAMP = datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)

MOCK_CLIPBOARD_INIT_SCRIPT = """
window.__copiedTexts = [];
window.__clipboardFail = false;
window.__fetchMeta = [];
Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
        writeText: async (text) => {
            if (window.__clipboardFail) {
                throw new Error('Clipboard permission denied (mock)');
            }
            window.__copiedTexts.push(String(text));
        },
    },
});
const __origFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    window.__fetchMeta.push({
        url,
        method: (init && init.method) || 'GET',
        cache: (init && init.cache) || '',
    });
    if (window.__copyGateUrl && url.includes(window.__copyGateUrl)) {
        const res = await __origFetch(input, { ...(init || {}), signal: undefined });
        await new Promise((resolve) => { window.__copyGateResolve = resolve; });
        return res;
    }
    return __origFetch(input, init);
};
"""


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
    channel_type: str = ChannelType.FANPAGE.value,
    with_verified_conn: bool = True,
) -> tuple[Account, Conversation]:
    acc = Account(id=f"acc_p11_{suffix}", name=f"Nick P11 {suffix}", channel_type=channel_type)
    eff_thread = (
        f"meta_msg:page_{suffix}:psid_{suffix}" if with_verified_conn else f"fb_thread_{suffix}"
    )
    conv = Conversation(
        id=f"conv_p11_{suffix}",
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
                id=f"conn_p11_{suffix}",
                label=f"Page {suffix}",
                connector_type="meta_page",
                external_id=f"page_{suffix}",
                account_id=acc.id,
                enabled=True,
                status="CONNECTED",
            )
        )
    db.flush()
    db.add(ConversationInboxState(conversation_id=conv.id, is_unread=True, unread_count=3))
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

        # Periodic inbox refresh must retain the seeded threads during delayed actions.
        if u.path in ("/api/inbox/conversations-live", "/api/inbox/live"):
            res = api_client.get(path_with_q, headers=_cookie_headers())
            return route.fulfill(
                status=res.status_code,
                headers={"Cache-Control": "no-store, private"},
                body=res.content,
                content_type="application/json",
            )

        return route.abort()

    return handle


def test_p11_copy_readonly_revalidates_edit_phone_acl_and_strips_auth_urls_without_side_effects(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "ro")
    from app.autosale.inbox_projection import build_thread_contract

    contract = build_thread_contract(conv, acc, None, [], False)
    assert contract["capabilities"]["translate"] is False
    assert contract["translate_block_reason"] == "NO_APPROVED_PROVIDER"
    for i in range(15):
        _add_msg(
            db_session,
            conv,
            msg_id=f"pad_top_{i:02d}",
            text=f"Tin đệm trên #{i}",
            created_at=BASE_STAMP + timedelta(seconds=i),
        )
    _add_msg(
        db_session,
        conv,
        msg_id="m_edit",
        text="Nội dung cũ chưa sửa 0912345678",
        created_at=BASE_STAMP + timedelta(seconds=20),
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_phone",
        text="Gọi khách 0987654321 để chốt máy",
        created_at=BASE_STAMP + timedelta(seconds=21),
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_links",
        text="Xem cấu hình tại https://citilap.vn/thinkpad-x1",
        created_at=BASE_STAMP + timedelta(seconds=22),
    )
    for i in range(15):
        _add_msg(
            db_session,
            conv,
            msg_id=f"pad_bot_{i:02d}",
            text=f"Tin đệm dưới #{i}",
            created_at=BASE_STAMP + timedelta(seconds=30 + i),
        )
    db_session.commit()

    # Read-only user: view=True, send=False.
    user, session, _tok = create_desk_user(
        db_session,
        username="p11_ro_sale",
        display_name="Sale ReadOnly",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "read_attachments": True,
            "view_phone": True,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []

    def get_override(path, query, headers):
        if path.endswith("/messages/around/m_links"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_links",
                        "sender_origin": "CUSTOMER",
                        "content_kind": "TEXT",
                        "content_text": (
                            "Xem [Liên kết: CitiLap X1](https://citilap.vn/thinkpad-x1?ref=zalo)\n"
                            "[Ảnh đính kèm: secret.jpg](/api/media/files/secret_asset_99)\n"
                            "Tệp riêng https://cdn.zalo.me/doc.pdf?token=SECRET_TOK_1&sig=abc "
                            "và /api/desk/v1/media/asset_1/bytes?variant=original"
                        ),
                    }
                ],
            }
        return None

    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        get_override=get_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_CLIPBOARD_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="pad_bot_14"]')).to_be_visible()
        translate = page.locator('.pk-bubble[data-msg-id="m_edit"]').get_by_role(
            "button", name="Dịch", exact=True, include_hidden=True
        )
        expect(translate).to_be_disabled()
        expect(translate).to_have_attribute("title", "Bridge chưa có dịch vụ dịch được phê duyệt.")
        before_translation = list(requests_log)
        translate.evaluate("button => button.click()")
        assert requests_log == before_translation

        # Scroll into mid-history so m_edit, m_phone, m_links are visible and well above bottom.
        scroll_before = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const target = box.querySelector('.pk-bubble[data-msg-id="m_phone"]');
            target.scrollIntoView({ block: 'center' });
            return box.scrollTop;
        }""")
        assert scroll_before > 0
        bubble_count_before = page.locator(".pk-bubble").count()

        # 1. Server-side edit + attachment markdown before explicit copy click.
        m_edit = db_session.get(Message, "m_edit")
        assert m_edit is not None
        m_edit.content_text = (
            "Nội dung mới đã sửa, xem https://citilap.vn/t14?ref=zalo\n"
            "[Ảnh đính kèm: bao_gia.jpg](/api/media/files/secret_pic_42)"
        )
        db_session.commit()

        requests_log.clear()
        page.locator('[data-pk-copy-msg-id="m_edit"]').click()
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép tin nhắn.")

        copied = page.evaluate("() => window.__copiedTexts")
        assert copied == ["Nội dung mới đã sửa, xem https://citilap.vn/t14?ref=zalo"]
        assert "Nội dung cũ" not in copied[0]
        assert "/api/media/files/" not in copied[0]

        # Verify smallest scoped GET around with before_limit=0&after_limit=0 and cache=no-store.
        around_reqs = [
            (m, p, q) for m, p, q in requests_log if p == f"/api/chat/{conv.id}/messages/around/m_edit"
        ]
        assert around_reqs == [
            ("GET", f"/api/chat/{conv.id}/messages/around/m_edit", "before_limit=0&after_limit=0")
        ]
        fetch_meta = page.evaluate("() => window.__fetchMeta")
        around_meta = [x for x in fetch_meta if "/messages/around/m_edit" in x["url"]]
        assert around_meta and around_meta[-1]["cache"] == "no-store"

        # 2. Downgrade view_phone ACL on server before clicking copy on m_phone.
        update_desk_user_policy(
            db_session,
            user.id,
            allowed_account_ids=[acc.id],
            explicit_account_scope=True,
            permissions={
                "view": True,
                "send": False,
                "read_attachments": False,
                "view_phone": False,
                "ai": False,
            },
        )
        page.locator('[data-pk-copy-msg-id="m_phone"]').click()
        page.wait_for_function("() => window.__copiedTexts.length === 2", timeout=5000)
        phone_copied = page.evaluate("() => window.__copiedTexts[1]")
        assert "0987654321" not in phone_copied
        assert "[SĐT đã ẩn]" in phone_copied

        # 3. Authenticated attachment URLs & query tokens stripped; normal public link preserved.
        page.locator('[data-pk-copy-msg-id="m_links"]').click()
        page.wait_for_function("() => window.__copiedTexts.length === 3", timeout=5000)
        links_copied = page.evaluate("() => window.__copiedTexts[2]")
        assert "CitiLap X1 (https://citilap.vn/thinkpad-x1?ref=zalo)" in links_copied
        assert "SECRET_TOK_1" not in links_copied
        assert "sig=abc" not in links_copied
        assert "/api/media/files/" not in links_copied
        assert "/api/desk/v1/media/" not in links_copied

        # History, scroll position, and read/send invariants untouched.
        assert page.locator(".pk-bubble").count() == bubble_count_before
        scroll_after = page.evaluate("() => document.getElementById('pk-live-messages').scrollTop")
        assert abs(scroll_after - scroll_before) <= 1.0
        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log

        context.close()
        browser.close()

    db_session.expire_all()
    ist = db_session.get(ConversationInboxState, conv.id)
    assert ist is not None and ist.is_unread is True and ist.unread_count == 3
    assert db_session.scalars(select(StaffRead).where(StaffRead.user_id == user.id)).all() == []


def test_p11_copy_rejects_recalled_deleted_failed_empty_wrong_id_404_transient_and_clipboard_error(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "reject")
    msgs = [
        ("m_rec", "Tin sắp bị thu hồi"),
        ("m_404", "Tin sắp bị xóa khỏi DB"),
        ("m_del", "Tin sắp gắn cờ is_deleted"),
        ("m_fail", "Tin sắp chuyển trạng thái failed"),
        ("m_empty", "Tin sắp sửa thành chỉ còn ảnh"),
        ("m_wrong", "Tin bị trả sai message id"),
        ("m_500", "Tin bị lỗi 500 tạm thời"),
        ("m_clip", "Tin gặp lỗi từ chối clipboard"),
    ]
    for idx, (mid, txt) in enumerate(msgs):
        _add_msg(db_session, conv, msg_id=mid, text=txt, created_at=BASE_STAMP + timedelta(seconds=idx))
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_reject_sale",
        display_name="Sale Reject",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": True,
            "read_attachments": True,
            "view_phone": True,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []

    def get_override(path, query, headers):
        if path.endswith("/messages/around/m_del"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_del",
                        "sender_origin": "CUSTOMER",
                        "content_kind": "TEXT",
                        "content_text": "Không được sao chép",
                        "is_deleted": True,
                    }
                ],
            }
        if path.endswith("/messages/around/m_fail"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_fail",
                        "sender_origin": "SALE",
                        "content_kind": "TEXT",
                        "content_text": "Tin gửi lỗi",
                        "delivery_status": "failed",
                    }
                ],
            }
        if path.endswith("/messages/around/m_wrong"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_other_id",
                        "sender_origin": "CUSTOMER",
                        "content_kind": "TEXT",
                        "content_text": "Sai ID",
                    }
                ],
            }
        if path.endswith("/messages/around/m_500"):
            return 500, {"detail": "Transient upstream error"}
        return None

    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        get_override=get_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_CLIPBOARD_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m_clip"]')).to_be_visible()

        draft_text = "Nháp không bị mất khi sao chép lỗi"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # Mutate real DB for recalled, 404 deleted, and attachment-only empty edit.
        db_session.add(
            MessageContent(
                message_id="m_rec",
                content_kind="RECALLED",
                caption_text="",
                metadata_json=json.dumps({"is_recalled": True}),
            )
        )
        m_404 = db_session.get(Message, "m_404")
        assert m_404 is not None
        db_session.delete(m_404)
        m_empty = db_session.get(Message, "m_empty")
        assert m_empty is not None
        m_empty.content_text = "[Ảnh đính kèm: only.jpg](/api/media/files/only_pic_1)"
        db_session.commit()

        requests_log.clear()
        cases = [
            ("m_rec", "Tin nhắn đã bị thu hồi — không thể sao chép."),
            ("m_404", "Tin nhắn này không còn tồn tại để sao chép."),
            ("m_del", "Tin nhắn đã bị xóa — không thể sao chép."),
            ("m_fail", "Tin nhắn gửi không thành công — không thể sao chép."),
            ("m_empty", "Tin nhắn không có nội dung văn bản để sao chép."),
            ("m_wrong", "Không xác minh được đúng tin nhắn cần sao chép."),
            ("m_500", "Không thể xác thực lại tin nhắn để sao chép. Vui lòng thử lại."),
        ]
        for mid, expected_toast in cases:
            page.locator(f'[data-pk-copy-msg-id="{mid}"]').click()
            expect(page.locator("#app-toast-text")).to_have_text(expected_toast)

        # Clipboard failure must report honest Vietnamese error.
        page.evaluate("() => { window.__clipboardFail = true; }")
        page.locator('[data-pk-copy-msg-id="m_clip"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Không thể sao chép vào bộ nhớ tạm — trình duyệt đã từ chối quyền clipboard."
        )

        # Zero writes to mocked clipboard, draft preserved, zero mark-read/send.
        assert page.evaluate("() => window.__copiedTexts") == []
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)
        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log

        context.close()
        browser.close()


@pytest.mark.parametrize("denial_status", [401, 403])
def test_p11_copy_401_and_403_trigger_scoped_denial_cleanup_without_copying(
    api_client, admin_headers, db_session, denial_status,
):
    acc, conv = _seed_conv(db_session, f"deny_{denial_status}")
    _add_msg(
        db_session,
        conv,
        msg_id="m_secret",
        text="Nội dung nhạy cảm cần thu hồi quyền",
        created_at=BASE_STAMP + timedelta(seconds=1),
    )
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session,
        username=f"p11_deny_{denial_status}",
        display_name=f"Sale Deny {denial_status}",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "read_attachments": True,
            "view_phone": True,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []

    def get_override(path, query, headers):
        if denial_status == 401 and "/messages/around/" in path:
            return 401, {"detail": "Session expired"}
        return None

    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        get_override=get_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_CLIPBOARD_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m_secret"]')).to_be_visible()
        page.locator('[data-msg-id="m_secret"] [data-pk-private="save"]').click()
        expect(page.locator("#pk-pinned-bar select")).to_be_visible()

        page.evaluate("""() => {
            sessionStorage.setItem("citilap_inbox_drafts_v1:other", "reply");
            sessionStorage.setItem("citilap_inbox_note_drafts_v1:other", "note");
            localStorage.setItem("citilap_saved_views_other", "view");
            sessionStorage.setItem("unrelated", "keep");
        }""")

        if denial_status == 403:
            # Real server-side permission revocation -> real Bridge around endpoint returns 403.
            update_desk_user_policy(
                db_session,
                user.id,
                allowed_account_ids=[acc.id],
                explicit_account_scope=True,
                permissions={
                    "view": False,
                    "send": False,
                    "read_attachments": False,
                    "view_phone": False,
                    "ai": False,
                },
            )

        requests_log.clear()
        page.locator('[data-pk-copy-msg-id="m_secret"]').click()

        expect(page.locator(".pk-bubble")).to_have_count(0)
        expect(page.locator("#pk-pinned-bar")).to_be_hidden()
        expect(page.locator("#pk-pinned-bar")).to_have_text("")
        expect(page.locator("#pk-live-messages")).to_contain_text(
            "Bạn không còn quyền xem hội thoại này."
        )
        expected_toast = (
            "Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể sao chép."
            if denial_status == 401
            else "Bạn không còn quyền xem hoặc sao chép tin nhắn trong hội thoại này."
        )
        expect(page.locator("#app-toast-text")).to_have_text(expected_toast)
        assert page.evaluate("() => window.__copiedTexts") == []

        storage_after = page.evaluate("""() => [
            sessionStorage.getItem("citilap_inbox_drafts_v1:other"),
            sessionStorage.getItem("citilap_inbox_note_drafts_v1:other"),
            localStorage.getItem("citilap_saved_views_other"),
            sessionStorage.getItem("unrelated"),
        ]""")
        if denial_status == 401:
            assert storage_after == [None, None, None, "keep"]
        else:
            assert storage_after[3] == "keep"

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log

        context.close()
        browser.close()


def test_p11_copy_concurrent_switch_ignores_delayed_response(
    api_client, admin_headers, db_session,
):
    acc_a, conv_a = _seed_conv(db_session, "sw_a")
    acc_b, conv_b = _seed_conv(db_session, "sw_b")
    _add_msg(
        db_session,
        conv_a,
        msg_id="ma_delayed",
        text="Tin nhắn của hội thoại A không được rò sang B",
        created_at=BASE_STAMP + timedelta(seconds=1),
    )
    _add_msg(
        db_session,
        conv_b,
        msg_id="mb_fresh",
        text="Tin nhắn hợp lệ của hội thoại B",
        created_at=BASE_STAMP + timedelta(seconds=2),
    )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_switch_sale",
        display_name="Sale Switch",
        role="SALE",
        allowed_account_ids=[acc_a.id, acc_b.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "read_attachments": True,
            "view_phone": True,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok, requests_log=requests_log
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_CLIPBOARD_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?focus={conv_a.id}")
        expect(page.locator('.pk-bubble[data-msg-id="ma_delayed"]')).to_be_visible()

        bubble = page.locator('.pk-bubble[data-msg-id="ma_delayed"]')
        saved = page.locator("#pk-pinned-bar select")
        bubble.dispatch_event("contextmenu")
        page.locator(".pk-context-tools").get_by_text("Lưu riêng", exact=True).click()
        expect(saved).to_be_visible()
        expect(saved.locator("option").nth(1)).to_have_attribute("value", "ma_delayed")
        page.once("dialog", lambda dialog: dialog.dismiss())
        bubble.locator('[data-pk-private="hide"]').click()
        expect(saved).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        bubble.locator('[data-pk-private="hide"]').click()
        expect(saved).to_have_count(0)
        expect(bubble.locator(".pk-bubble-content")).to_have_count(0)
        bubble.get_by_text("Hiện lại", exact=False).click()
        expect(bubble.locator(".pk-bubble-content")).to_be_visible()
        bubble.locator('[data-pk-private="save"]').click()
        expect(saved).to_be_visible()

        # Hold conv_a's copy revalidation response behind a deterministic gate.
        page.evaluate("() => { window.__copyGateUrl = '/messages/around/ma_delayed'; }")
        requests_log.clear()
        page.locator('[data-pk-copy-msg-id="ma_delayed"]').click()
        page.wait_for_function("() => typeof window.__copyGateResolve === 'function'", timeout=5000)

        # Switch to conv_b BEFORE conv_a's around response resolves.
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="mb_fresh"]')).to_be_visible()
        expect(saved).to_have_count(0)

        # Release delayed conv_a copy response -> must be completely ignored!
        page.evaluate("() => { window.__copyGateResolve(); }")
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__copiedTexts") == []
        expect(page.locator('.pk-bubble[data-msg-id="mb_fresh"]')).to_be_visible()
        assert page.locator('.pk-bubble[data-msg-id="ma_delayed"]').count() == 0
        assert not any(
            conv_a.id in p and ("mark-read" in p or "/send" in p) for _, p, _ in requests_log
        ), requests_log

        # Explicit copy on conv_b works cleanly and copies only conv_b's fresh text, with no mark-read/send.
        requests_log.clear()
        page.locator('[data-pk-copy-msg-id="mb_fresh"]').click()
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép tin nhắn.")
        assert page.evaluate("() => window.__copiedTexts") == ["Tin nhắn hợp lệ của hội thoại B"]

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log

        context.close()
        browser.close()


def test_p11_copy_url_edge_cases_and_formatting_preservation(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "url_fmt")
    _add_msg(
        db_session,
        conv,
        msg_id="m_probes",
        text="Tin kiểm thử URL và định dạng",
        created_at=BASE_STAMP + timedelta(seconds=1),
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_fmt",
        text="  - RAM:   16GB\n\n\n  - SSD:   512GB",
        created_at=BASE_STAMP + timedelta(seconds=2),
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_proto_only",
        text="Placeholder để thử từ chối link ký",
        created_at=BASE_STAMP + timedelta(seconds=3),
    )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_url_fmt_sale",
        display_name="Sale UrlFmt",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "read_attachments": True,
            "view_phone": True,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []

    def get_override(path, query, headers):
        if path.endswith("/messages/around/m_probes"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_probes",
                        "sender_origin": "CUSTOMER",
                        "content_kind": "TEXT",
                        "content_text": (
                            "Sách https://example.com/book?author=Long&amp;page=2\n"
                            "Công khai số https://example.com/item?lang=vi&#38;page=3&oh=1&oe=2\n"
                            "Tài liệu https://example.com/api/docs và [https://example.com/public]\n"
                            "IPv6 công khai https://[2001:db8::1]/public?lang=vi\n"
                            "Ký1 //cdn.example/x?token=SYNTH\n"
                            "Ký2 https://cdn.example/q(2).jpg?sig=SYNTH\n"
                            "Ký3 [File](https://cdn.example/q(2).jpg?sig=SYNTH)\n"
                            "Ký4 https://cdn.example/doc?ids[]=1&sig=SYNTH\n"
                            "Ký5 https://cdn.example/doc?lang=vi&amp;token=SYNTH\n"
                            "Ký6 https://[2001:db8::1]:8443/doc?ids[]=1&sig=SYNTH\n"
                            "Ký7 https://cdn.example/doc?lang=vi&#38;token=SYNTH\n"
                            "Ký8 https://cdn.example/doc?lang=vi&#x26;token=SYNTH\n"
                            "Ký9 https://cdn.example/doc?lang=vi&amp;#00038;token[]=SYNTH\n"
                            "Ký10 https://cdn.example/doc?sig[0]=SYNTH\n"
                            "Ký11 https://scontent.fsgn5-1.fna.fbcdn.net/v/t1.15752-9/a.jpg?oh=SYNTH_OH&oe=SYNTH_OE"
                        ),
                    }
                ],
            }
        if path.endswith("/messages/around/m_proto_only"):
            return 200, {
                "ok": True,
                "conversation": {"id": conv.id},
                "messages": [
                    {
                        "id": "m_proto_only",
                        "sender_origin": "CUSTOMER",
                        "content_kind": "TEXT",
                        "content_text": (
                            "//cdn.example/x?token=SYNTH "
                            "https://cdn.example/q(2).jpg?sig=SYNTH "
                            "https://cdn.example/doc?ids[]=1&sig=SYNTH "
                            "https://cdn.example/doc?lang=vi&amp;token=SYNTH "
                            "https://cdn.example/doc?lang=vi&#38;token=SYNTH "
                            "https://cdn.example/doc?lang=vi&#x26;token=SYNTH"
                        ),
                    }
                ],
            }
        return None

    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        get_override=get_override,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_CLIPBOARD_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m_proto_only"]')).to_be_visible()

        requests_log.clear()
        # 1. Mixed public links (incl. IPv6, numeric entities & non-fbcdn oh/oe) + signed URLs.
        page.locator('[data-pk-copy-msg-id="m_probes"]').click()
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép tin nhắn.")
        probes_copied = page.evaluate("() => window.__copiedTexts[0]")
        assert "https://example.com/book?author=Long&amp;page=2" in probes_copied
        assert "https://example.com/item?lang=vi&#38;page=3&oh=1&oe=2" in probes_copied
        assert "https://example.com/api/docs" in probes_copied
        assert "[https://example.com/public]" in probes_copied
        assert "https://[2001:db8::1]/public?lang=vi" in probes_copied
        assert "SYNTH" not in probes_copied
        assert "cdn.example" not in probes_copied
        assert "fbcdn.net" not in probes_copied
        assert "ids[]" not in probes_copied
        assert "q(2)" not in probes_copied
        assert ").jpg" not in probes_copied
        assert "token=" not in probes_copied
        assert "token[]=" not in probes_copied
        assert "sig=" not in probes_copied
        assert "sig[0]=" not in probes_copied
        assert ":8443" not in probes_copied
        assert "Ký3 File" in probes_copied

        # 2. Indentation, repeated spaces, and multiple blank lines preserved verbatim.
        page.locator('[data-pk-copy-msg-id="m_fmt"]').click()
        page.wait_for_function("() => window.__copiedTexts.length === 2", timeout=5000)
        fmt_copied = page.evaluate("() => window.__copiedTexts[1]")
        assert fmt_copied == "  - RAM:   16GB\n\n\n  - SSD:   512GB"

        # 3. Signed-URL-only content is rejected as empty with zero clipboard write.
        page.locator('[data-pk-copy-msg-id="m_proto_only"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Tin nhắn không có nội dung văn bản để sao chép."
        )
        assert page.evaluate("() => window.__copiedTexts.length") == 2

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log

        context.close()
        browser.close()
