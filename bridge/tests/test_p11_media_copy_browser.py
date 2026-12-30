"""P1.1 offline headless Chromium regressions for explicit image copy and safe file saving.

Exercises real /inbox HTML, app.js, app.css, and real Bridge FastAPI TestClient
inside isolated synthetic Chromium contexts with all external requests aborted,
navigator.clipboard / ClipboardItem strictly mocked, and File System Access APIs
strictly mocked (never touching real system clipboard, real files, or network).
"""
from __future__ import annotations

import base64
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image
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
BASE_STAMP = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)

MOCK_MEDIA_APIS_INIT_SCRIPT = """
window.__copiedImages = [];
window.__copiedTexts = [];
window.__clipboardWriteFail = false;
window.__savedFiles = [];
window.__albumSaved = [];
window.__fetchMeta = [];

class MockClipboardItem {
    constructor(items) {
        this.types = Object.keys(items || {});
        this._items = items || {};
    }
    async getType(type) {
        return this._items[type];
    }
}
window.ClipboardItem = MockClipboardItem;

Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
        writeText: async (text) => {
            window.__copiedTexts.push(String(text));
        },
        write: async (items) => {
            if (window.__clipboardWriteFail) {
                throw new Error('Clipboard write denied (mock)');
            }
            for (const item of (items || [])) {
                for (const t of (item.types || [])) {
                    const blob = await item.getType(t);
                    const buf = new Uint8Array(await blob.arrayBuffer());
                    let bin = '';
                    for (let i = 0; i < buf.length; i += 1) bin += String.fromCharCode(buf[i]);
                    window.__copiedImages.push({ type: t, size: buf.length, b64: btoa(bin) });
                }
            }
        },
    },
});

window.showSaveFilePicker = async (opts) => ({
    createWritable: async () => {
        const chunks = [];
        return {
            write: async (data) => {
                const u8 = data instanceof Uint8Array ? data : new Uint8Array(await new Blob([data]).arrayBuffer());
                chunks.push(u8);
            },
            close: async () => {
                const total = chunks.reduce((acc, c) => acc + c.byteLength, 0);
                const merged = new Uint8Array(total);
                let off = 0;
                for (const c of chunks) {
                    merged.set(c, off);
                    off += c.byteLength;
                }
                let bin = '';
                for (let i = 0; i < merged.length; i += 1) bin += String.fromCharCode(merged[i]);
                window.__savedFiles.push({
                    name: (opts && opts.suggestedName) || '',
                    size: merged.byteLength,
                    b64: btoa(bin),
                });
            },
            abort: async () => {},
        };
    },
});

window.showDirectoryPicker = async () => ({
    getFileHandle: async (name) => ({
        createWritable: async () => new WritableStream({
            write(chunk) {
                const u8 = chunk instanceof Uint8Array ? chunk : new Uint8Array(chunk);
                let bin = '';
                for (let i = 0; i < u8.length; i += 1) bin += String.fromCharCode(u8[i]);
                window.__albumSaved.push({ name, size: u8.byteLength, b64: btoa(bin) });
            },
        }),
    }),
});

const __origFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    window.__fetchMeta.push({
        url,
        method: (init && init.method) || 'GET',
        cache: (init && init.cache) || '',
        redirect: (init && init.redirect) || '',
    });
    if (window.__mediaGateUrl && url.includes(window.__mediaGateUrl)) {
        const res = await __origFetch(input, { ...(init || {}), signal: undefined });
        await new Promise((resolve) => { window.__mediaGateResolve = resolve; });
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


def _make_image_bytes(color: tuple[int, int, int], fmt: str, size: tuple[int, int] = (16, 12)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _seed_conv(db, suffix: str) -> tuple[Account, Conversation]:
    acc = Account(id=f"acc_m11_{suffix}", name=f"Nick M11 {suffix}", channel_type=ChannelType.FANPAGE.value)
    conv = Conversation(
        id=f"conv_m11_{suffix}",
        account_id=acc.id,
        channel_type=acc.channel_type,
        external_thread_id=f"meta_msg:page_{suffix}:psid_{suffix}",
        customer_name=f"Khách {suffix}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
    )
    db.add_all([
        acc,
        conv,
        ExternalConnection(
            id=f"conn_m11_{suffix}",
            label=f"Page {suffix}",
            connector_type="meta_page",
            external_id=f"page_{suffix}",
            account_id=acc.id,
            enabled=True,
            status="CONNECTED",
        ),
    ])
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
    content_kind: str = "TEXT",
    metadata: dict | None = None,
    media_urls: list[str] | None = None,
    sender_id: str = "cust_1",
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
    db.add(
        MessageContent(
            message_id=m.id,
            content_kind=content_kind,
            caption_text=text,
            sender_id=sender_id,
            media_urls_json=json.dumps(media_urls or []),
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
    media_handler=None,
):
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

        if u.path.startswith("/api/media/") or u.path.startswith("/api/desk/v1/media/"):
            if media_handler is not None:
                resp = media_handler(u.path, u.query, req.headers)
                if resp is not None:
                    status, body, content_type, extra_headers = resp
                    hdrs = {"Cache-Control": "private, no-store"}
                    if extra_headers:
                        hdrs.update(extra_headers)
                    return route.fulfill(
                        status=status,
                        body=body,
                        content_type=content_type,
                        headers=hdrs,
                    )
            return route.fulfill(status=404, body=b"Not Found", content_type="text/plain")

        if u.path.startswith("/api/chat/") and "/messages" in u.path and req.method == "GET":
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


def test_p11_media_copy_image_bytes_jpeg_to_png_album_cells_and_safe_file_save(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "copy_ok")
    red_jpg = _make_image_bytes((220, 30, 30), "JPEG")
    green_jpg = _make_image_bytes((30, 210, 40), "JPEG")
    blue_png = _make_image_bytes((25, 60, 230), "PNG", size=(12, 12))
    pdf_bytes = b"%PDF-1.4\nCitiLap-Exact-Binary-\x00\x01\xfe\xff\n%%EOF"

    # Two-cell album with distinct JPEG assets.
    _add_msg(
        db_session,
        conv,
        msg_id="m_alb_0",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=1),
        content_kind="IMAGE",
        media_urls=["/api/media/files/alb_red"],
        metadata={
            "media_metadata": {"album_layout": {"id": "alb_1", "index": 0, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/alb_red", "file_name": "red.jpg"}],
        },
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_alb_1",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=2),
        content_kind="IMAGE",
        media_urls=["/api/media/files/alb_green"],
        metadata={
            "media_metadata": {"album_layout": {"id": "alb_1", "index": 1, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/alb_green", "file_name": "green.jpg"}],
        },
    )
    # Direct PNG image.
    _add_msg(
        db_session,
        conv,
        msg_id="m_png",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=3),
        content_kind="IMAGE",
        media_urls=["/api/media/files/blue_png"],
        metadata={
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/blue_png", "file_name": "blue.png"}],
        },
    )
    # File attachment.
    _add_msg(
        db_session,
        conv,
        msg_id="m_file",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=4),
        content_kind="FILE",
        media_urls=["/api/media/files/doc_pdf"],
        metadata={
            "attachments": [
                {"kind": "FILE", "url": "/api/media/files/doc_pdf", "file_name": "bao_gia_x1.pdf"}
            ],
        },
    )
    # External image (must fail closed / disabled for image copy & safe save).
    _add_msg(
        db_session,
        conv,
        msg_id="m_ext",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=5),
        content_kind="IMAGE",
        media_urls=["https://cdn.external.example/pic.jpg"],
        metadata={
            "attachments": [
                {"kind": "IMAGE", "url": "https://cdn.external.example/pic.jpg", "file_name": "ext.jpg"}
            ],
        },
    )
    db_session.commit()

    # Read-only user: view + read_attachments, send=False.
    user, session, _tok = create_desk_user(
        db_session,
        username="p11_media_ro",
        display_name="Sale Media RO",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={
            "view": True,
            "send": False,
            "read_attachments": True,
            "view_phone": False,
            "ai": False,
        },
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    assets = {
        "/api/media/files/alb_red": (red_jpg, "image/jpeg"),
        "/api/media/files/alb_green": (green_jpg, "image/jpeg"),
        "/api/media/files/blue_png": (blue_png, "image/png"),
        "/api/media/files/doc_pdf": (pdf_bytes, "application/pdf"),
    }

    def media_handler(path, query, headers):
        if path in assets:
            body, ctype = assets[path]
            return 200, body, ctype, {"Content-Length": str(len(body))}
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        media_handler=media_handler,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        expect(page.locator('.pk-bubble[data-msg-id="m_file"]')).to_be_visible()

        # External image must NOT get an inline copy-image button.
        assert page.locator('[data-pk-copy-img-msg-id="m_ext"]').count() == 0

        requests_log.clear()
        # 1. Explicit copy of album cell 0 (JPEG -> PNG conversion, real PNG bytes, never URL text).
        page.locator('[data-pk-copy-img-msg-id="m_alb_0"]').click(force=True)
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép ảnh.")
        copied_imgs = page.evaluate("() => window.__copiedImages")
        assert len(copied_imgs) == 1
        assert copied_imgs[0]["type"] == "image/png"
        cell0_bytes = base64.b64decode(copied_imgs[0]["b64"])
        assert cell0_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert page.evaluate("() => window.__copiedTexts") == []

        # Verify no-store and redirect=error on media fetch + smallest around revalidation.
        fetch_meta = page.evaluate("() => window.__fetchMeta")
        alb0_fetch = [x for x in fetch_meta if x["url"].endswith("/api/media/files/alb_red")]
        assert alb0_fetch and alb0_fetch[-1]["cache"] == "no-store"
        assert alb0_fetch[-1]["redirect"] == "error"
        assert any(
            m == "GET" and p == f"/api/chat/{conv.id}/messages/around/m_alb_0" and q == "before_limit=0&after_limit=0"
            for m, p, q in requests_log
        )

        # 2. Open Lightbox on album cell 1 (green JPEG) and copy via #pk-lightbox-copy-img.
        page.locator('.pk-bubble[data-msg-id="m_alb_1"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_be_visible()
        expect(page.locator("#pk-lightbox-copy-img")).to_be_enabled()
        page.locator("#pk-lightbox-copy-img").click()
        page.wait_for_function("() => window.__copiedImages.length === 2", timeout=5000)
        cell1_bytes = base64.b64decode(page.evaluate("() => window.__copiedImages[1].b64"))
        assert cell1_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert cell1_bytes != cell0_bytes
        page.locator('#pk-image-lightbox button[type="submit"]').click()

        # 3. Direct PNG image preserves exact PNG bytes.
        page.locator('[data-pk-copy-img-msg-id="m_png"]').click()
        page.wait_for_function("() => window.__copiedImages.length === 3", timeout=5000)
        png_copied = base64.b64decode(page.evaluate("() => window.__copiedImages[2].b64"))
        assert png_copied == blue_png

        # 4. External image opened in lightbox disables copy/save controls (fail closed).
        page.evaluate("() => window.__openInboxLightbox('https://cdn.external.example/pic.jpg', 'ext.jpg', 'm_ext')")
        expect(page.locator("#pk-image-lightbox")).to_be_visible()
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()
        expect(page.locator("#pk-lightbox-save-img")).to_be_disabled()
        page.locator('#pk-image-lightbox button[type="submit"]').click()

        # 5. Safe file save preserves exact raw binary bytes and keeps existing "Mở tệp ↗" link.
        expect(page.locator('.pk-bubble[data-msg-id="m_file"] a.pk-att-link')).to_have_attribute(
            "href", "/api/media/files/doc_pdf"
        )
        page.locator('[data-pk-save-file-url="/api/media/files/doc_pdf"]').click()
        expect(page.locator("#app-toast-text")).to_have_text("Đã lưu tệp bao_gia_x1.pdf.")
        saved = page.evaluate("() => window.__savedFiles")
        assert len(saved) == 1
        assert saved[0]["name"] == "bao_gia_x1.pdf"
        assert base64.b64decode(saved[0]["b64"]) == pdf_bytes

        # Zero implicit mark-read or send, zero page errors.
        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()

    db_session.expire_all()
    ist = db_session.get(ConversationInboxState, conv.id)
    assert ist is not None and ist.is_unread is True and ist.unread_count == 3
    assert db_session.scalars(select(StaffRead).where(StaffRead.user_id == user.id)).all() == []


def test_p11_media_copy_errors_absent_clipboard_denied_recalled_oversize_redirect_bad_mime_and_403(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "copy_err")
    valid_png = _make_image_bytes((10, 120, 200), "PNG")
    items = [
        ("m_no_ci", "/api/media/files/ok_1"),
        ("m_denied_cb", "/api/media/files/ok_2"),
        ("m_rec", "/api/media/files/ok_3"),
        ("m_bad_mime", "/api/media/files/svg_1"),
        ("m_oversize", "/api/media/files/huge_1"),
        ("m_redirect", "/api/media/files/redir_1"),
        ("m_403_att", "/api/media/files/forbidden_1"),
    ]
    for idx, (mid, url) in enumerate(items):
        _add_msg(
            db_session,
            conv,
            msg_id=mid,
            text="",
            created_at=BASE_STAMP + timedelta(seconds=idx),
            content_kind="IMAGE",
            media_urls=[url],
            metadata={"attachments": [{"kind": "IMAGE", "url": url, "file_name": f"{mid}.png"}]},
        )
    db_session.commit()

    user, session, _tok = create_desk_user(
        db_session,
        username="p11_media_err",
        display_name="Sale Media Err",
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

    def media_handler(path, query, headers):
        if path in ("/api/media/files/ok_1", "/api/media/files/ok_2", "/api/media/files/ok_3"):
            return 200, valid_png, "image/png", {"Content-Length": str(len(valid_png))}
        if path == "/api/media/files/svg_1":
            return 200, b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml", None
        if path == "/api/media/files/huge_1":
            return 200, valid_png, "image/png", {"Content-Length": str(20 * 1024 * 1024)}
        if path == "/api/media/files/redir_1":
            return 302, b"", "text/plain", {"Location": "https://evil.example/leak.png"}
        if path == "/api/media/files/forbidden_1":
            return 403, b"Forbidden", "text/plain", None
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        media_handler=media_handler,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m_403_att"]')).to_be_visible()

        draft_text = "Nháp còn nguyên sau mọi lỗi ảnh"
        page.locator("#pk-live-reply-input").fill(draft_text)

        # Recall m_rec on server before clicking copy.
        mc_rec = db_session.get(MessageContent, "m_rec")
        assert mc_rec is not None
        mc_rec.content_kind = "RECALLED"
        mc_rec.metadata_json = json.dumps({"is_recalled": True})
        db_session.commit()

        requests_log.clear()
        # 1. Absent ClipboardItem.
        page.evaluate("() => { window.__savedCI = window.ClipboardItem; window.ClipboardItem = undefined; }")
        page.locator('[data-pk-copy-img-msg-id="m_no_ci"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Trình duyệt không hỗ trợ sao chép ảnh vào bộ nhớ tạm (thiếu ClipboardItem)."
        )
        page.evaluate("() => { window.ClipboardItem = window.__savedCI; }")

        # 2. Denied navigator.clipboard.write.
        page.evaluate("() => { window.__clipboardWriteFail = true; }")
        page.locator('[data-pk-copy-img-msg-id="m_denied_cb"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Không thể sao chép ảnh vào bộ nhớ tạm — trình duyệt đã từ chối quyền clipboard."
        )
        page.evaluate("() => { window.__clipboardWriteFail = false; }")

        # 3. Recalled item rejected before media fetch.
        page.locator('[data-pk-copy-img-msg-id="m_rec"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Tin nhắn đã bị thu hồi — không thể sao chép ảnh."
        )
        fetch_meta = page.evaluate("() => window.__fetchMeta")
        assert not any("/api/media/files/ok_3" in x["url"] for x in fetch_meta)

        # 4. Unsupported SVG MIME.
        page.locator('[data-pk-copy-img-msg-id="m_bad_mime"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Định dạng ảnh không được hỗ trợ để sao chép."
        )

        # 5. Oversize Content-Length (> 12 MiB).
        page.locator('[data-pk-copy-img-msg-id="m_oversize"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Ảnh quá lớn để sao chép vào bộ nhớ tạm."
        )

        # 6. Redirect blocked (redirect: "error", never follows to evil.example).
        page.locator('[data-pk-copy-img-msg-id="m_redirect"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Không thể tải ảnh để sao chép. Vui lòng thử lại."
        )

        # 7. 403 attachment denial does NOT wipe the conversation thread!
        page.locator('[data-pk-copy-img-msg-id="m_403_att"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Bạn không có quyền sao chép tệp đính kèm này."
        )
        expect(page.locator('.pk-bubble[data-msg-id="m_403_att"]')).to_be_visible()

        # 8. Revoking read_attachments on server (while keeping view=True) also keeps thread intact!
        update_desk_user_policy(
            db_session,
            user.id,
            allowed_account_ids=[acc.id],
            explicit_account_scope=True,
            permissions={
                "view": True,
                "send": True,
                "read_attachments": False,
                "view_phone": True,
                "ai": False,
            },
        )
        page.locator('[data-pk-copy-img-msg-id="m_no_ci"]').click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Bạn không có quyền xem hoặc sao chép ảnh tệp đính kèm này."
        )
        expect(page.locator('.pk-bubble[data-msg-id="m_no_ci"]')).to_be_visible()

        assert page.evaluate("() => window.__copiedImages") == []
        assert page.evaluate("() => window.__copiedTexts") == []
        expect(page.locator("#pk-live-reply-input")).to_have_value(draft_text)
        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()


def test_p11_save_album_401_403_and_concurrent_switch_abort_stale_writes(
    api_client, admin_headers, db_session,
):
    acc_a, conv_a = _seed_conv(db_session, "alb_a")
    acc_b, conv_b = _seed_conv(db_session, "alb_b")
    img_bytes = _make_image_bytes((80, 140, 220), "PNG")

    _add_msg(
        db_session,
        conv_a,
        msg_id="ma_0",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=1),
        content_kind="IMAGE",
        media_urls=["/api/media/files/sw_alb_0"],
        metadata={
            "media_metadata": {"album_layout": {"id": "sw_alb", "index": 0, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/sw_alb_0", "file_name": "a0.png"}],
        },
    )
    _add_msg(
        db_session,
        conv_a,
        msg_id="ma_1",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=2),
        content_kind="IMAGE",
        media_urls=["/api/media/files/sw_alb_1"],
        metadata={
            "media_metadata": {"album_layout": {"id": "sw_alb", "index": 1, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/sw_alb_1", "file_name": "a1.png"}],
        },
    )
    _add_msg(
        db_session,
        conv_b,
        msg_id="mb_only",
        text="Hội thoại B an toàn",
        created_at=BASE_STAMP + timedelta(seconds=3),
        content_kind="TEXT",
    )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_alb_switch",
        display_name="Sale Alb Switch",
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

    state = {"media_status": 200}

    def media_handler(path, query, headers):
        if path.startswith("/api/media/files/sw_alb_"):
            if state["media_status"] == 200:
                return 200, img_bytes, "image/png", {"Content-Length": str(len(img_bytes))}
            return state["media_status"], b"Denied", "text/plain", None
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        media_handler=media_handler,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?focus={conv_a.id}")
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.pk-photo-album img')).every(i => i.complete && i.naturalWidth > 0)",
            timeout=5000,
        )

        # 1. 403 on saveAlbum shows attachment denial toast, saves 0 files, and keeps thread intact.
        state["media_status"] = 403
        page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả").click()
        expect(page.locator("#app-toast-text")).to_have_text("Bạn không có quyền tải tệp đính kèm.")
        assert page.evaluate("() => window.__albumSaved") == []
        expect(page.locator('.pk-bubble[data-msg-id="ma_0"]')).to_be_visible()

        # 2. Switch conversation during delayed saveAlbum fetch -> zero stale writes!
        state["media_status"] = 200
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/sw_alb_0'; }")
        page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả").click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)

        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="mb_only"]')).to_be_visible()

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__albumSaved") == []
        expect(page.locator('.pk-bubble[data-msg-id="mb_only"]')).to_be_visible()

        # 3. Switch back to conv_a; hold copyRevalidatedImage fetch and switch to conv_b -> 0 clipboard writes!
        page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/sw_alb_0'; }")
        page.locator('[data-pk-copy-img-msg-id="ma_0"]').click(force=True)
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)

        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="mb_only"]')).to_be_visible()
        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__copiedImages") == []

        # 4. Switch back to conv_a; 401 on saveAlbum invalidates session & purges inbox storage!
        page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.evaluate("""() => {
            sessionStorage.setItem("citilap_inbox_drafts_v1:other", "reply");
            sessionStorage.setItem("citilap_inbox_note_drafts_v1:other", "note");
            localStorage.setItem("citilap_saved_views_other", "view");
            sessionStorage.setItem("unrelated", "keep");
        }""")
        state["media_status"] = 401
        page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả").click()
        expect(page.locator(".pk-bubble")).to_have_count(0)
        expect(page.locator("#pk-live-messages")).to_contain_text(
            "Bạn không còn quyền xem hội thoại này."
        )
        expect(page.locator("#app-toast-text")).to_have_text(
            "Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể tải album."
        )
        assert page.evaluate("() => window.__albumSaved") == []
        assert page.evaluate("""() => [
            sessionStorage.getItem("citilap_inbox_drafts_v1:other"),
            sessionStorage.getItem("citilap_inbox_note_drafts_v1:other"),
            localStorage.getItem("citilap_saved_views_other"),
            sessionStorage.getItem("unrelated"),
        ]""") == [None, None, None, "keep"]

        assert not errors, errors
        assert not any("/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()


def test_p11_stale_writable_aborts_and_save_album_revalidates_per_cell_recall_mime_oversize(
    api_client, admin_headers, db_session,
):
    acc_a, conv_a = _seed_conv(db_session, "wr_a")
    acc_b, conv_b = _seed_conv(db_session, "wr_b")
    img_bytes = _make_image_bytes((40, 180, 120), "PNG")
    file_bytes = b"CitiLap-File-Bytes-12345"

    _add_msg(
        db_session,
        conv_a,
        msg_id="wa_alb_0",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=1),
        content_kind="IMAGE",
        media_urls=["/api/media/files/wr_alb_0"],
        metadata={
            "media_metadata": {"album_layout": {"id": "wr_alb", "index": 0, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/wr_alb_0", "file_name": "w0.png"}],
        },
    )
    _add_msg(
        db_session,
        conv_a,
        msg_id="wa_alb_1",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=2),
        content_kind="IMAGE",
        media_urls=["/api/media/files/wr_alb_1"],
        metadata={
            "media_metadata": {"album_layout": {"id": "wr_alb", "index": 1, "total": 2}},
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/wr_alb_1", "file_name": "w1.png"}],
        },
    )
    _add_msg(
        db_session,
        conv_a,
        msg_id="wa_file",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=3),
        content_kind="FILE",
        media_urls=["/api/media/files/wr_doc"],
        metadata={
            "attachments": [{"kind": "FILE", "url": "/api/media/files/wr_doc", "file_name": "spec.txt"}],
        },
    )
    _add_msg(
        db_session,
        conv_b,
        msg_id="wb_only",
        text="Hội thoại B kiểm thử stream",
        created_at=BASE_STAMP + timedelta(seconds=4),
        content_kind="TEXT",
    )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_wr_sale",
        display_name="Sale Writable",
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

    state = {"alb0_mode": "ok"}

    def media_handler(path, query, headers):
        if path == "/api/media/files/wr_doc":
            return 200, file_bytes, "text/plain", {"Content-Length": str(len(file_bytes))}
        if path == "/api/media/files/wr_alb_0":
            if state["alb0_mode"] == "svg":
                return 200, b"<svg/>", "image/svg+xml", None
            if state["alb0_mode"] == "oversize":
                return 200, img_bytes, "image/png", {"Content-Length": str(30 * 1024 * 1024)}
            return 200, img_bytes, "image/png", {"Content-Length": str(len(img_bytes))}
        if path == "/api/media/files/wr_alb_1":
            return 200, img_bytes, "image/png", {"Content-Length": str(len(img_bytes))}
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        media_handler=media_handler,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?focus={conv_a.id}")
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.pk-photo-album img')).every(i => i.complete && i.naturalWidth > 0)",
            timeout=5000,
        )

        # 1. File save: createWritable() delayed while user switches conv_a -> conv_b => abort, 0 write, 0 close!
        page.evaluate("""() => {
            window.__wrStats = { write: 0, close: 0, abort: 0 };
            window.__cwGate = null;
            window.showSaveFilePicker = async () => ({
                createWritable: async () => {
                    await new Promise((resolve) => { window.__cwGate = resolve; });
                    return {
                        write: async () => { window.__wrStats.write += 1; },
                        close: async () => { window.__wrStats.close += 1; },
                        abort: async () => { window.__wrStats.abort += 1; },
                    };
                },
            });
        }""")
        page.locator('[data-pk-save-file-url="/api/media/files/wr_doc"]').click()
        page.wait_for_function("() => typeof window.__cwGate === 'function'", timeout=5000)
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="wb_only"]')).to_be_visible()
        page.evaluate("() => window.__cwGate()")
        page.wait_for_timeout(120)
        assert page.evaluate("() => window.__wrStats") == {"write": 0, "close": 0, "abort": 1}

        # 2. File save: write() delayed while user switches conv_a -> conv_b => abort, 0 close!
        page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.evaluate("""() => {
            window.__wrStats = { write: 0, close: 0, abort: 0 };
            window.__wGate = null;
            window.showSaveFilePicker = async () => ({
                createWritable: async () => ({
                    write: async () => {
                        window.__wrStats.write += 1;
                        await new Promise((resolve) => { window.__wGate = resolve; });
                    },
                    close: async () => { window.__wrStats.close += 1; },
                    abort: async () => { window.__wrStats.abort += 1; },
                }),
            });
        }""")
        page.locator('[data-pk-save-file-url="/api/media/files/wr_doc"]').click()
        page.wait_for_function("() => typeof window.__wGate === 'function'", timeout=5000)
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="wb_only"]')).to_be_visible()
        page.evaluate("() => window.__wGate()")
        page.wait_for_timeout(120)
        assert page.evaluate("() => window.__wrStats") == {"write": 1, "close": 0, "abort": 1}

        # 3. saveAlbum: file.createWritable() delayed while switching conv_a -> conv_b => abort, 0 write, 0 close!
        page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.evaluate("""() => {
            window.__albStats = { write: 0, close: 0, abort: 0 };
            window.__albCwGate = null;
            window.showDirectoryPicker = async () => ({
                getFileHandle: async () => ({
                    createWritable: async () => {
                        await new Promise((resolve) => { window.__albCwGate = resolve; });
                        return {
                            write: async () => { window.__albStats.write += 1; },
                            close: async () => { window.__albStats.close += 1; },
                            abort: async () => { window.__albStats.abort += 1; },
                        };
                    },
                }),
            });
        }""")
        page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả").click()
        page.wait_for_function("() => typeof window.__albCwGate === 'function'", timeout=5000)
        page.locator(f'[data-pk-conv-item="{conv_b.id}"]').click()
        expect(page.locator('.pk-bubble[data-msg-id="wb_only"]')).to_be_visible()
        page.evaluate("() => window.__albCwGate()")
        page.wait_for_timeout(120)
        assert page.evaluate("() => window.__albStats") == {"write": 0, "close": 0, "abort": 1}

        # 4. saveAlbum: non-image MIME (svg) & oversize Content-Length rejected cleanly!
        page.locator(f'[data-pk-conv-item="{conv_a.id}"]').click()
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        page.evaluate("""() => {
            window.__albCommitted = [];
            window.showDirectoryPicker = async () => ({
                getFileHandle: async (name) => ({
                    createWritable: async () => ({
                        write: async () => {},
                        close: async () => { window.__albCommitted.push(name); },
                        abort: async () => {},
                    }),
                }),
            });
        }""")
        # Both failures report the same toast. Wait for this attempt's response
        # and completion before changing the fixture for the next download.
        save_album = page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả")
        for mode in ("svg", "oversize"):
            state["alb0_mode"] = mode
            with page.expect_response(
                lambda res: urlsplit(res.url).path == "/api/media/files/wr_alb_0"
                and res.request.resource_type == "fetch"
            ) as received:
                save_album.click()
            headers = received.value.headers
            if mode == "svg":
                assert headers["content-type"].startswith("image/svg+xml")
            else:
                assert int(headers["content-length"]) == 30 * 1024 * 1024
            expect(save_album).to_be_enabled()
            expect(page.locator("#app-toast-text")).to_contain_text("Đã lưu 0/2 ảnh.")
            assert page.evaluate("() => window.__albCommitted") == []

        # 5. saveAlbum: cell 1 recalled on server before download => cell 0 commits, cell 1 blocked before media fetch!
        state["alb0_mode"] = "ok"
        mc1 = db_session.get(MessageContent, "wa_alb_1")
        assert mc1 is not None
        mc1.content_kind = "RECALLED"
        mc1.metadata_json = json.dumps({"is_recalled": True})
        db_session.commit()
        page.evaluate("() => { window.__fetchMeta = []; }")
        page.locator(".pk-photo-album").get_by_role("button", name="Tải tất cả").click()
        expect(page.locator("#app-toast-text")).to_have_text(
            "Tin nhắn đã bị thu hồi — không thể lưu album."
        )
        assert len(page.evaluate("() => window.__albCommitted")) == 1
        fmeta = page.evaluate("() => window.__fetchMeta")
        assert any("/messages/around/wa_alb_0" in x["url"] for x in fmeta)
        assert any("/messages/around/wa_alb_1" in x["url"] for x in fmeta)
        assert not any("/api/media/files/wr_alb_1" in x["url"] for x in fmeta)

        assert not errors, errors
        assert not any("/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()


def test_p11_lightbox_switch_close_stale_finally_and_png_signature_mismatch(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "lb_race")
    valid_png = _make_image_bytes((50, 90, 210), "PNG")
    jpeg_disguised_as_png = _make_image_bytes((210, 90, 50), "JPEG")

    _add_msg(
        db_session,
        conv,
        msg_id="m_lb_int",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=1),
        content_kind="IMAGE",
        media_urls=["/api/media/files/lb_int_1"],
        metadata={
            "attachments": [{"kind": "IMAGE", "url": "/api/media/files/lb_int_1", "file_name": "int1.png"}],
        },
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_lb_ext",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=2),
        content_kind="IMAGE",
        media_urls=["https://cdn.external.example/slide2.jpg"],
        metadata={
            "attachments": [
                {"kind": "IMAGE", "url": "https://cdn.external.example/slide2.jpg", "file_name": "ext2.jpg"}
            ],
        },
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_lb_mismatch",
        text="",
        created_at=BASE_STAMP + timedelta(seconds=3),
        content_kind="IMAGE",
        media_urls=["/api/media/files/lb_fake_png"],
        metadata={
            "attachments": [
                {"kind": "IMAGE", "url": "/api/media/files/lb_fake_png", "file_name": "fake.png"}
            ],
        },
    )
    _add_msg(
        db_session,
        conv,
        msg_id="m_bad_file_url",
        text="[Tệp đính kèm: bad.pdf](/api/media/files/bad_1?extra=1)",
        created_at=BASE_STAMP + timedelta(seconds=4),
        content_kind="TEXT",
    )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session,
        username="p11_lb_sale",
        display_name="Sale LB",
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

    def media_handler(path, query, headers):
        if path == "/api/media/files/lb_int_1":
            return 200, valid_png, "image/png", {"Content-Length": str(len(valid_png))}
        if path == "/api/media/files/lb_fake_png":
            # JPEG bytes served with image/png Content-Type -> must be re-encoded to real PNG!
            return 200, jpeg_disguised_as_png, "image/png", {"Content-Length": str(len(jpeg_disguised_as_png))}
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    base_handle = _make_bridge_router(
        api_client,
        sale_cookie=sale_cookie,
        csrf_tok=csrf_tok,
        requests_log=requests_log,
        media_handler=media_handler,
    )

    def handle(route):
        # Serve synthetic image for external <img> preview so it stays in lightboxItems as slide 2,
        # while verifying lightbox still disables copy/save and never fetches external via JS.
        if route.request.url == "https://cdn.external.example/slide2.jpg" and route.request.resource_type == "image":
            return route.fulfill(status=200, body=valid_png, content_type="image/png")
        return base_handle(route)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator('.pk-bubble[data-msg-id="m_lb_mismatch"]')).to_be_visible()
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.pk-bubble img')).every(i => i.complete && i.naturalWidth > 0)",
            timeout=5000,
        )

        # Tightened save-button check: query-bearing /api/media/files/bad_1?extra=1 must NOT render save button.
        assert page.locator('.pk-bubble[data-msg-id="m_bad_file_url"] [data-pk-save-file-url]').count() == 0

        # 1. Open lightbox on internal slide 0; start copy (gated); press ArrowRight to external slide 1;
        # release gate -> 0 clipboard writes AND external slide buttons remain DISABLED!
        page.locator('.pk-bubble[data-msg-id="m_lb_int"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_be_visible()
        expect(page.locator("#pk-lightbox-copy-img")).to_be_enabled()
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/lb_int_1'; }")
        page.locator("#pk-lightbox-copy-img").click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)

        page.keyboard.press("ArrowRight")
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()
        expect(page.locator("#pk-lightbox-save-img")).to_be_disabled()

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__copiedImages") == []
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()
        expect(page.locator("#pk-lightbox-save-img")).to_be_disabled()

        # 2. Navigate Prev back to internal slide 0; start save (gated); close lightbox;
        # release gate -> 0 file writes!
        page.locator("#pk-lightbox-prev").click()
        expect(page.locator("#pk-lightbox-save-img")).to_be_enabled()
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/lb_int_1'; }")
        page.locator("#pk-lightbox-save-img").click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)

        # The browser queues close after open flips to false. Hold back its notification
        # to force the response to win that race even on a slow test runner.
        page.locator("#pk-image-lightbox").evaluate(
            """dialog => dialog.addEventListener('close', e => e.stopImmediatePropagation(),
                {capture: true, once: true})"""
        )
        page.locator('#pk-image-lightbox button[type="submit"]').click()
        expect(page.locator("#pk-image-lightbox")).to_be_hidden()

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        expect(page.locator("#pk-lightbox-save-img")).to_be_enabled()
        assert page.evaluate("() => window.__savedFiles") == []

        # 3. MIME mismatch: JPEG bytes labeled image/png must be re-encoded to real PNG signature!
        page.locator('[data-pk-copy-img-msg-id="m_lb_mismatch"]').click()
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép ảnh.")
        copied = page.evaluate("() => window.__copiedImages")
        assert len(copied) == 1
        out_bytes = base64.b64decode(copied[0]["b64"])
        assert out_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert out_bytes != jpeg_disguised_as_png

        # The conversation remains readable, but attachment access is withdrawn mid-view.
        page.route("**/messages/around/m_lb_int?*", lambda route: route.fulfill(json={
            "ok": True, "conversation": {"id": conv.id},
            "messages": [{"id": "m_lb_int", "attachments": [{"access_denied": True}]}],
        }))
        page.locator('.pk-bubble[data-msg-id="m_lb_int"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_be_visible()
        expect(page.locator("#pk-image-lightbox")).to_be_hidden(timeout=15000)
        assert page.locator("#pk-lightbox-img").get_attribute("src") is None
        assert page.locator("#pk-lightbox-open-raw").get_attribute("href") is None
        assert page.locator(".pk-bubble [data-pk-lightbox-src]").count() == 0

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()


def test_p11_cancelled_controls_reusable_across_text_image_file_album_and_lightbox(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_conv(db_session, "reuse_ctrl")
    png_a = _make_image_bytes((200, 40, 40), "PNG")
    png_b = _make_image_bytes((40, 200, 40), "PNG")
    file_a = b"FILE-A-BYTES"
    file_b = b"FILE-B-BYTES"

    _add_msg(db_session, conv, msg_id="m_txt_a", text="Văn bản A bị hủy", created_at=BASE_STAMP + timedelta(seconds=1))
    _add_msg(db_session, conv, msg_id="m_txt_b", text="Văn bản B thắng", created_at=BASE_STAMP + timedelta(seconds=2))
    _add_msg(
        db_session, conv, msg_id="m_img_a", text="", created_at=BASE_STAMP + timedelta(seconds=3),
        content_kind="IMAGE", media_urls=["/api/media/files/re_img_a"],
        metadata={"attachments": [{"kind": "IMAGE", "url": "/api/media/files/re_img_a", "file_name": "a.png"}]},
    )
    _add_msg(
        db_session, conv, msg_id="m_img_b", text="", created_at=BASE_STAMP + timedelta(seconds=4),
        content_kind="IMAGE", media_urls=["/api/media/files/re_img_b"],
        metadata={"attachments": [{"kind": "IMAGE", "url": "/api/media/files/re_img_b", "file_name": "b.png"}]},
    )
    _add_msg(
        db_session, conv, msg_id="m_file_a", text="", created_at=BASE_STAMP + timedelta(seconds=5),
        content_kind="FILE", media_urls=["/api/media/files/re_file_a"],
        metadata={"attachments": [{"kind": "FILE", "url": "/api/media/files/re_file_a", "file_name": "a.txt"}]},
    )
    _add_msg(
        db_session, conv, msg_id="m_file_b", text="", created_at=BASE_STAMP + timedelta(seconds=6),
        content_kind="FILE", media_urls=["/api/media/files/re_file_b"],
        metadata={"attachments": [{"kind": "FILE", "url": "/api/media/files/re_file_b", "file_name": "b.txt"}]},
    )
    # Album 1 (2 cells) and Album 2 (2 cells)
    for idx, aid in enumerate(["re_alb1_0", "re_alb1_1"]):
        _add_msg(
            db_session, conv, msg_id=f"m_a1_{idx}", text="", created_at=BASE_STAMP + timedelta(seconds=10 + idx),
            content_kind="IMAGE", media_urls=[f"/api/media/files/{aid}"],
            metadata={
                "media_metadata": {"album_layout": {"id": "re_alb1", "index": idx, "total": 2}},
                "attachments": [{"kind": "IMAGE", "url": f"/api/media/files/{aid}", "file_name": f"{aid}.png"}],
            },
        )
    for idx, aid in enumerate(["re_alb2_0", "re_alb2_1"]):
        _add_msg(
            db_session, conv, msg_id=f"m_a2_{idx}", text="", created_at=BASE_STAMP + timedelta(seconds=20 + idx),
            content_kind="IMAGE", media_urls=[f"/api/media/files/{aid}"],
            metadata={
                "media_metadata": {"album_layout": {"id": "re_alb2", "index": idx, "total": 2}},
                "attachments": [{"kind": "IMAGE", "url": f"/api/media/files/{aid}", "file_name": f"{aid}.png"}],
            },
        )
    db_session.commit()

    _u, session, _tok = create_desk_user(
        db_session, username="p11_reuse_sale", display_name="Sale Reuse", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)

    assets = {
        "/api/media/files/re_img_a": (png_a, "image/png"),
        "/api/media/files/re_img_b": (png_b, "image/png"),
        "/api/media/files/re_file_a": (file_a, "text/plain"),
        "/api/media/files/re_file_b": (file_b, "text/plain"),
        "/api/media/files/re_alb1_0": (png_a, "image/png"),
        "/api/media/files/re_alb1_1": (png_a, "image/png"),
        "/api/media/files/re_alb2_0": (png_b, "image/png"),
        "/api/media/files/re_alb2_1": (png_b, "image/png"),
    }

    def media_handler(path, query, headers):
        if path in assets:
            body, ctype = assets[path]
            return 200, body, ctype, {"Content-Length": str(len(body))}
        return None

    requests_log: list[tuple[str, str, str]] = []
    errors: list[str] = []
    handle = _make_bridge_router(
        api_client, sale_cookie=sale_cookie, csrf_tok=csrf_tok,
        requests_log=requests_log, media_handler=media_handler,
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.add_init_script(MOCK_MEDIA_APIS_INIT_SCRIPT)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)

        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator(".pk-photo-album")).to_have_count(2)

        # 1. Text copy A superseded by B -> A immediately re-enabled, no stale write, A reusable.
        btn_txt_a = page.locator('[data-pk-copy-msg-id="m_txt_a"]')
        btn_txt_b = page.locator('[data-pk-copy-msg-id="m_txt_b"]')
        page.evaluate("() => { window.__mediaGateUrl = '/messages/around/m_txt_a'; }")
        btn_txt_a.click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)
        expect(btn_txt_a).to_be_disabled()

        btn_txt_b.click()
        expect(btn_txt_a).to_be_enabled()
        expect(page.locator("#app-toast-text")).to_have_text("Đã sao chép tin nhắn.")
        assert page.evaluate("() => window.__copiedTexts") == ["Văn bản B thắng"]

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(100)
        assert page.evaluate("() => window.__copiedTexts") == ["Văn bản B thắng"]
        btn_txt_a.click()
        page.wait_for_function("() => window.__copiedTexts.length === 2", timeout=5000)
        assert page.evaluate("() => window.__copiedTexts[1]") == "Văn bản A bị hủy"

        # 2. Image copy A superseded by B -> A immediately re-enabled, no stale write, A reusable.
        btn_img_a = page.locator('[data-pk-copy-img-msg-id="m_img_a"]')
        btn_img_b = page.locator('[data-pk-copy-img-msg-id="m_img_b"]')
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/re_img_a'; }")
        btn_img_a.click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)
        expect(btn_img_a).to_be_disabled()

        btn_img_b.click()
        expect(btn_img_a).to_be_enabled()
        page.wait_for_function("() => window.__copiedImages.length === 1", timeout=5000)
        assert base64.b64decode(page.evaluate("() => window.__copiedImages[0].b64")) == png_b

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(100)
        assert len(page.evaluate("() => window.__copiedImages")) == 1
        btn_img_a.click()
        page.wait_for_function("() => window.__copiedImages.length === 2", timeout=5000)
        assert base64.b64decode(page.evaluate("() => window.__copiedImages[1].b64")) == png_a

        # 3. File save A superseded by B -> A immediately re-enabled, no stale write, A reusable.
        btn_file_a = page.locator('[data-pk-save-file-url="/api/media/files/re_file_a"]')
        btn_file_b = page.locator('[data-pk-save-file-url="/api/media/files/re_file_b"]')
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/re_file_a'; }")
        btn_file_a.click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)
        expect(btn_file_a).to_be_disabled()

        btn_file_b.click()
        expect(btn_file_a).to_be_enabled()
        page.wait_for_function("() => window.__savedFiles.length === 1", timeout=5000)
        assert base64.b64decode(page.evaluate("() => window.__savedFiles[0].b64")) == file_b

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(100)
        assert len(page.evaluate("() => window.__savedFiles")) == 1
        btn_file_a.click()
        page.wait_for_function("() => window.__savedFiles.length === 2", timeout=5000)
        assert base64.b64decode(page.evaluate("() => window.__savedFiles[1].b64")) == file_a

        # 4. Album 1 (at 1/2 progress) superseded by Album 2 -> Album 1 button immediately enabled & reset to "Tải tất cả".
        alb1_btn = page.locator(".pk-photo-album").nth(0).locator(".pk-album-heading button")
        alb2_btn = page.locator(".pk-photo-album").nth(1).locator(".pk-album-heading button")
        page.evaluate("() => { window.__mediaGateUrl = '/api/media/files/re_alb1_1'; }")
        alb1_btn.click()
        page.wait_for_function("() => typeof window.__mediaGateResolve === 'function'", timeout=5000)
        expect(alb1_btn).to_be_disabled()
        expect(alb1_btn).to_have_text("1/2")

        alb2_btn.click()
        expect(alb1_btn).to_be_enabled()
        expect(alb1_btn).to_have_text("Tải tất cả")
        expect(page.locator("#app-toast-text")).to_have_text("Đã lưu 2 ảnh.")

        page.evaluate("() => { window.__mediaGateResolve(); window.__mediaGateUrl = ''; window.__mediaGateResolve = null; }")
        page.wait_for_timeout(100)
        expect(alb1_btn).to_be_enabled()
        expect(alb1_btn).to_have_text("Tải tất cả")

        # 5. Same lightbox button re-owned by newer action: older stale completion must NOT enable button!
        page.evaluate("""() => {
            window.__copiedImages = [];
            window.__lbGates = [];
            const prevFetch = window.fetch;
            window.fetch = async (input, init) => {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.includes('/api/media/files/re_img_a')) {
                    const res = await prevFetch(input, { ...(init || {}), signal: undefined });
                    await new Promise((resolve) => { window.__lbGates.push(resolve); });
                    return res;
                }
                return prevFetch(input, init);
            };
        }""")
        page.locator('.pk-bubble[data-msg-id="m_img_a"] .pk-msg-img-link').click()
        expect(page.locator("#pk-image-lightbox")).to_be_visible()
        page.locator("#pk-lightbox-copy-img").click()
        page.wait_for_function("() => window.__lbGates.length === 1", timeout=5000)
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()

        # Close and reopen same slide, start newer action (gate #2) while gate #1 is still pending.
        page.locator('#pk-image-lightbox button[type="submit"]').click()
        page.locator('.pk-bubble[data-msg-id="m_img_a"] .pk-msg-img-link').click()
        expect(page.locator("#pk-lightbox-copy-img")).to_be_enabled()
        page.locator("#pk-lightbox-copy-img").click()
        page.wait_for_function("() => window.__lbGates.length === 2", timeout=5000)
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()

        # Release older gate #1 -> button MUST STAY DISABLED because newer action #2 owns it!
        page.evaluate("() => window.__lbGates[0]()")
        page.wait_for_timeout(120)
        expect(page.locator("#pk-lightbox-copy-img")).to_be_disabled()
        assert page.evaluate("() => window.__copiedImages") == []

        # Release newer gate #2 -> succeeds and re-enables button!
        page.evaluate("() => window.__lbGates[1]()")
        page.wait_for_function("() => window.__copiedImages.length === 1", timeout=5000)
        expect(page.locator("#pk-lightbox-copy-img")).to_be_enabled()

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p, _ in requests_log), requests_log
        context.close()
        browser.close()
