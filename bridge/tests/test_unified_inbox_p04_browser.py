"""Real inbox, intercepted history. No external network or channel writes."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from test_inbox_r1_status import _seed_meta_conv, admin_headers as admin_headers, api_client as api_client

STATIC = Path(__file__).parents[1] / "app/web/static"
ORIGIN = "https://inbox.test"


def photos(start, slots, *, sender_id="uid_test"):
    result = []
    for offset, slot in enumerate(slots):
        uid = start + offset
        url = f"/api/media/files/p04_{uid}"
        result.append(dict(
            id=str(uid), sender_origin="CUSTOMER", sender_id=sender_id, sender_name="Test", external_msg_id=str(uid),
            content_kind="IMAGE", caption_text="[Hình ảnh]", created_at=f"2026-12-28T10:00:{uid:02}Z",
            content_text=f"[Hình ảnh]\r\n[Ảnh đính kèm: Zalo]({url}?legacy)",
            attachments=[dict(kind="IMAGE", url=url)],
            media_metadata=dict(album_layout=dict(id=str(start), index=slot, total=len(slots))),
        ))
    return result


def test_album_and_history(api_client, admin_headers, db_session):
    _, conv = _seed_meta_conv(db_session)
    path = f"/api/chat/{conv.id}/messages"
    html = api_client.get(f"/inbox?conv={conv.id}", headers=admin_headers)
    assert html.status_code == 200
    four = photos(2, [2, 1, 3, 0])
    mixed = photos(8, [0, 1])
    mixed[1]["sender_id"] = "uid_other"
    mixed[1]["sender_name"] = "Someone else"
    history = [dict(id="1", sender_origin="CUSTOMER", content_kind="TEXT", content_text="Đổi máy",
                    created_at="2026-12-28T10:00:01Z"), *four[:2]]
    latest = [*four[2:], *photos(6, [0, 0]), *mixed, *photos(10, range(5)), *photos(15, range(9))]
    requests, errors = [], []

    def handle(route):
        req = route.request
        u = urlsplit(req.url)
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        requests.append((req.method, u.path))
        if u.path == "/inbox":
            return route.fulfill(body=html.content, content_type="text/html")
        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)
        if u.path.startswith("/api/media/files/p04_"):
            if req.resource_type == "fetch":
                return route.fulfill(body=u.path, content_type="image/jpeg")
            return route.fulfill(body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"/>',
                                 content_type="image/svg+xml")
        if u.path == path:
            older = parse_qs(u.query).get("before") == ["abc"]
            return route.fulfill(json=dict(ok=True, conversation=dict(id=conv.id, peer_kind="GROUP",
                                                                    member_count=25, peer_display_name="Test Group"),
                                           messages=history if older else latest, has_more=not older,
                                           next_cursor=None if older else "abc"))
        if u.path == f"{path}/search" and req.method == "POST":
            body = req.post_data_json or {}
            q = str(body.get("query") or "").strip().lower()
            hits = [history[0]] if "doi may" in q else []
            return route.fulfill(
                headers={"Cache-Control": "no-store, private"},
                json=dict(
                    ok=True,
                    conversation_id=conv.id,
                    query=body.get("query") or "",
                    match_count=len(hits),
                    scanned_count=len(history) + len(latest),
                    has_more=False,
                    next_cursor=None,
                    delivery_updates={},
                    messages=hits,
                ),
            )
        if u.path.startswith(f"{path}/around/") and req.method == "GET":
            mid = u.path.rsplit("/", 1)[-1]
            if mid == "1":
                return route.fulfill(
                    headers={"Cache-Control": "no-store, private"},
                    json=dict(
                        ok=True,
                        conversation=dict(id=conv.id, peer_kind="GROUP", member_count=25, peer_display_name="Test Group"),
                        around_message_id="1",
                        messages=[*history, *latest],
                        has_more=False,
                        has_older=False,
                        has_newer=False,
                        next_cursor=None,
                        older_cursor=None,
                        newer_cursor=None,
                        latest_cursor="cur_latest",
                    ),
                )
            found = [m for m in [*history, *latest] if str(m.get("id")) == mid]
            if not found:
                return route.fulfill(status=404, json=dict(detail="Message not found"))
            return route.fulfill(
                headers={"Cache-Control": "no-store, private"},
                json=dict(
                    ok=True,
                    conversation=dict(id=conv.id, peer_kind="GROUP", member_count=25, peer_display_name="Test Group"),
                    around_message_id=mid,
                    messages=found,
                ),
            )
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("P03_CHROMIUM_PATH"))
        page = browser.new_page()
        page.add_init_script("""
            window.saved = [];
            window.showDirectoryPicker = async () => ({
              getFileHandle: async name => ({
                createWritable: async () => new WritableStream({
                  write(bytes) { window.saved.push(new TextDecoder().decode(bytes)); }
                })
              })
            });
        """)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        albums = page.locator(".pk-photo-album")
        expect(albums).to_have_count(2)
        assert not errors, errors
        expect(page.locator("#pk-group-count")).to_have_text("25 thành viên")
        expect(page.locator("#pk-active-name")).to_have_text("Test Group")
        assert page.locator(".pk-msg-img-link[href*=legacy]").count() == 0
        rows = albums.first.locator("img").evaluate_all("els => els.map(e => e.y)")
        assert rows == [rows[0]] * 2 + [rows[-1]] * 3 and rows[0] < rows[-1]
        expect(albums.last.locator("img")).to_have_count(9)
        sizes = albums.last.locator("img").evaluate_all("els => els.map(e => [e.x,e.y,e.width,e.height])")
        assert len({x for x,y,w,h in sizes}) == len({y for x,y,w,h in sizes}) == 3
        assert all(w == h and w > 50 for x,y,w,h in sizes), sizes
        page.locator("#pk-find-toggle").click(timeout=3000)
        requests.clear()
        page.locator("#pk-find-query").fill("doi may")
        page.locator("#pk-find-query").press("Enter")
        expect(page.locator("#pk-find-count")).to_have_text("1/1")
        expect(page.locator(".pk-focus-hit")).to_have_attribute("data-msg-id", "1")
        expect(albums).to_have_count(3)
        rows = albums.first.locator("img").evaluate_all("els => els.map(e => e.y)")
        assert rows == [rows[0]] * 2 + [rows[-1]] * 2 and rows[0] < rows[-1]
        assert albums.first.locator(".pk-bubble").evaluate_all(
            "els => els.map(e => e.dataset.msgId)") == ["5", "3", "2", "4"]
        expect(page.locator("#pk-find-older")).to_be_hidden()
        # Context actions must still address the cell, not its visual index or album head.
        cell = albums.first.locator('.pk-bubble[data-msg-id="3"]')
        menu = page.locator(".pk-context-tools")
        copy = cell.locator('[data-pk-copy-img-msg-id="3"]')
        for width, height in [(1280, 800), (1600, 900)]:
            page.set_viewport_size({"width": width, "height": height})
            cell.scroll_into_view_if_needed()
            cell.click(button="right")
            expect(menu).to_be_visible()
            assert menu.evaluate("""el => {
                const box = el.getBoundingClientRect();
                const grid = document.querySelector(".pk-photo-album").getBoundingClientRect();
                return box.top >= 0 && box.bottom <= innerHeight && box.left >= 0 && box.right <= innerWidth
                    && (box.right <= grid.left || box.left >= grid.right);
            }""")
            page.keyboard.press("Escape")
            expect(menu).to_have_count(0)
            expect(page.locator("#pk-find-query")).to_be_visible()
        copy.focus()
        page.keyboard.press("Shift+F10")
        expect(menu).to_be_visible()
        page.keyboard.press("Escape")
        expect(copy).to_be_focused()
        page.evaluate("""() => {
            window.invoked = [];
            document.addEventListener("click", e => {
                const id = e.target.dataset.pkCopyImgMsgId;
                if (id) { e.stopImmediatePropagation(); window.invoked.push(id); }
            }, true);
        }""")
        cell.click(button="right")
        menu.get_by_role("button", name="Sao chép ảnh", exact=True).click()
        expect(menu).to_have_count(0)
        assert page.evaluate("window.invoked") == ["3"]
        albums.first.get_by_role("button", name="Tải tất cả").click(timeout=3000)
        page.wait_for_function("window.saved.length === 4", timeout=5000)
        assert page.evaluate("window.saved") == [
            "/api/media/files/p04_5",
            "/api/media/files/p04_3",
            "/api/media/files/p04_2",
            "/api/media/files/p04_4",
        ]
        assert not errors
        assert all(
            method == "GET" or (method == "POST" and req_path == f"{path}/search")
            for method, req_path in requests
        ), requests
        assert ("POST", f"{path}/search") in requests
        assert ("GET", f"{path}/around/1") in requests
        browser.close()


def test_group_album_missing_uid_never_groups_by_name_or_time(api_client, admin_headers, db_session):
    _, conv = _seed_meta_conv(db_session, conv_id="conv_p04_missing_uid")
    path = f"/api/chat/{conv.id}/messages"
    html = api_client.get(f"/inbox?conv={conv.id}", headers=admin_headers)
    assert html.status_code == 200

    missing_uid = photos(20, [0, 1], sender_id="")
    whitespace_uid = photos(24, [0, 1], sender_id="   ")
    valid_same_uid = photos(30, [0, 1], sender_id="uid_verified_1")
    msgs = [*missing_uid, *whitespace_uid, *valid_same_uid]
    errors = []

    def handle(route):
        req = route.request
        u = urlsplit(req.url)
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        if u.path == "/inbox":
            return route.fulfill(body=html.content, content_type="text/html")
        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)
        if u.path.startswith("/api/media/files/p04_"):
            return route.fulfill(
                body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"/>',
                content_type="image/svg+xml",
            )
        if u.path == path:
            return route.fulfill(json=dict(
                ok=True,
                conversation=dict(id=conv.id, peer_kind="GROUP", member_count=10, peer_display_name="UID Test Group"),
                messages=msgs,
                has_more=False,
                next_cursor=None,
            ))
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("P03_CHROMIUM_PATH"))
        page = browser.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator(".pk-photo-album")).to_have_count(1)
        assert page.locator(".pk-photo-album .pk-bubble").evaluate_all(
            "els => els.map(e => e.dataset.msgId)"
        ) == ["30", "31"]
        for ungrouped_id in ("20", "21", "24", "25"):
            expect(page.locator(f'.pk-bubble[data-msg-id="{ungrouped_id}"] [data-photo-slot]')).to_have_count(1)
            assert page.locator(f'.pk-photo-album .pk-bubble[data-msg-id="{ungrouped_id}"]').count() == 0
        assert not errors, errors
        browser.close()


def test_12_photo_album_refresh_reuses_decoded_images_and_preserves_scroll_anchor(api_client, admin_headers, db_session):
    _, conv = _seed_meta_conv(db_session, conv_id="conv_p04_album12_anchor")
    path = f"/api/chat/{conv.id}/messages"
    html = api_client.get(f"/inbox?conv={conv.id}", headers=admin_headers)
    assert html.status_code == 200

    album12 = photos(40, range(12), sender_id="uid_album_12")
    top_msgs = [
        dict(
            id=f"pre_{i}",
            sender_origin="CUSTOMER",
            sender_id="uid_album_12",
            sender_name="Test",
            content_kind="TEXT",
            content_text=f"Tin trước album số {i}\nDòng mở rộng để tạo chiều cao cuộn rõ ràng.",
            created_at=f"2026-12-28T09:00:{i:02}Z",
        )
        for i in range(12)
    ]
    tail_msgs = [
        dict(
            id=f"post_{i}",
            sender_origin="CUSTOMER",
            sender_id="uid_album_12",
            sender_name="Test",
            content_kind="TEXT",
            content_text=f"Tin sau album số {i}\nDòng mở rộng để tạo vùng cuộn bên dưới.",
            created_at=f"2026-12-28T10:10:{i:02}Z",
        )
        for i in range(14)
    ]
    poll_round = {"n": 0}
    errors = []

    def handle(route):
        req = route.request
        u = urlsplit(req.url)
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        if u.path == "/inbox":
            return route.fulfill(body=html.content, content_type="text/html")
        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)
        if u.path.startswith("/api/media/files/p04_"):
            return route.fulfill(
                body='<svg xmlns="http://www.w3.org/2000/svg" width="240" height="180"><rect width="240" height="180" fill="#3a6"/></svg>',
                content_type="image/svg+xml",
            )
        if u.path == path:
            poll_round["n"] += 1
            mutated_top = [dict(m) for m in top_msgs]
            if poll_round["n"] >= 2:
                # Force samePrefix=false on refresh (simulating metadata update / resync burst)
                mutated_top[0]["reactions"] = [{"icon": "👍", "count": 1, "sender_name": "Sale"}]
            return route.fulfill(json=dict(
                ok=True,
                conversation=dict(id=conv.id, peer_kind="GROUP", member_count=12, peer_display_name="Album 12 Group"),
                messages=[*mutated_top, *album12, *tail_msgs],
                has_more=False,
                next_cursor=None,
                latest_cursor="cur_latest_12",
            ))
        if u.path == "/api/inbox/live":
            return route.fulfill(json=dict(ok=True, items=[], who_counts={}, filter_counts={}, channel_counts={}, account_counts={}))
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("P03_CHROMIUM_PATH"))
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        expect(page.locator(".pk-photo-album .pk-bubble")).to_have_count(12)

        # Scroll so the 12-photo album sits in the middle of the viewport (not at bottom), wait for all 12 images to decode
        page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const album = box.querySelector('.pk-photo-album');
            box.scrollTop = Math.max(0, album.offsetTop - 60);
            box.dispatchEvent(new Event('scroll'));
        }""")
        page.wait_for_function("""() => {
            const imgs = Array.from(document.querySelectorAll('.pk-photo-album img'));
            return imgs.length === 12 && imgs.every(i => i.complete && i.naturalWidth > 0);
        }""")

        before = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const album = box.querySelector('.pk-photo-album');
            for (const img of album.querySelectorAll('img')) {
                img.__preservedAlbumNode = true;
            }
            return {
                scrollTop: box.scrollTop,
                albumTop: album.getBoundingClientRect().top - box.getBoundingClientRect().top,
            };
        }""")

        # Trigger a refresh via visibilitychange -> pollInboxRealtime -> loadSelectedConversation (samePrefix=false)
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function("() => document.querySelectorAll('.pk-msg-reactions').length >= 1")

        after = page.evaluate("""() => {
            const box = document.getElementById('pk-live-messages');
            const album = box.querySelector('.pk-photo-album');
            const imgs = Array.from(album.querySelectorAll('img'));
            return {
                imgCount: imgs.length,
                reusedCount: imgs.filter(i => i.__preservedAlbumNode === true && i.complete && i.naturalWidth > 0).length,
                scrollTop: box.scrollTop,
                albumTop: album.getBoundingClientRect().top - box.getBoundingClientRect().top,
            };
        }""")
        assert after["imgCount"] == 12
        assert after["reusedCount"] == 12, f"all 12 decoded album images must be reused without teardown/reload: {after}"
        assert abs(after["albumTop"] - before["albumTop"]) <= 4.0, f"timeline jumped on refresh: before={before}, after={after}"
        assert not errors, errors
        browser.close()
