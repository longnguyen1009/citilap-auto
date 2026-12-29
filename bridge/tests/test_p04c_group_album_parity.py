"""P0.4C offline regressions for F01-F04 group metadata, CRM alias, photo albums, ACL, and Desk can_quote parity."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from test_inbox_r1_status import _seed_meta_conv, admin_headers as admin_headers, api_client as api_client

from app.config import settings
from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core.desk_collab import create_desk_user
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ExternalConnection,
    HandoffState,
    Message,
    MessageContent,
    SyncState,
)

STATIC = Path(__file__).parents[1] / "app/web/static"
ORIGIN = "https://inbox.test"
BASE_STAMP = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)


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


def _seed_zalo_conn(db, suffix: str, uin: str) -> tuple[Account, ExternalConnection]:
    acc = Account(id=f"acc_p04c_{suffix}", name=f"Zalo Nick {suffix}", channel_type=ChannelType.ZALO.value)
    conn = ExternalConnection(
        id=f"conn_p04c_{suffix}",
        connector_type="zalo_ctdozlite",
        label=f"Zalo {suffix}",
        external_id=uin,
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"own_id": uin, "version": "0.2.0", "supports_v2_api": True}),
    )
    db.add_all([acc, conn])
    db.flush()
    return acc, conn


def test_p04c_f02_group_source_rename_crm_alias_member_count_and_avatar_acl_parity(
    api_client, admin_headers, db_session,
):
    acc_a, conn_a = _seed_zalo_conn(db_session, "a", "99001")
    acc_b, conn_b = _seed_zalo_conn(db_session, "b", "99002")
    ts_ms = int(BASE_STAMP.timestamp() * 1000)

    # 1. Group starts with placeholder name and unknown memberCount (None).
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_a.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": "88001",
            "threadType": 1,
            "threadName": "Nhóm 88001",
            "msgId": "70001",
            "ts": ts_ms,
            "text": "Chào cả nhóm",
            "senderId": "501",
            "senderName": "Anh Nam",
        }],
    )
    conv_a = db_session.query(Conversation).filter_by(account_id=acc_a.id).one()

    # Unknown member_count stays None across Desk and Web.
    desk_init = api_client.get(f"/api/desk/v1/threads/{conv_a.id}/messages", params={"mark_read": "false"}, headers=admin_headers).json()
    web_init = api_client.get(f"/api/chat/{conv_a.id}/messages", headers=admin_headers).json()
    assert desk_init["conversation"]["member_count"] is None
    assert web_init["conversation"]["member_count"] is None

    # 2. CRM sets a custom alias on conv_a.customer_name (with a phone to test view_phone masking).
    conv_a.customer_name = "Biệt danh CRM VIP 0901234567"
    db_session.commit()

    # 3. Group source renames to official title, sets official total=25, and sets groupAvatar.
    avatar_url = "https://s120-ava-talk.zadn.vn/group/88001.jpg"
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_a.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": "88001",
            "threadType": 1,
            "threadName": "Nhóm Khách Hàng Chính Thức",
            "memberCount": 25,
            "groupAvatar": avatar_url,
            "msgId": "70002",
            "ts": ts_ms + 1000,
            "text": "Đã đổi tên nhóm",
            "senderId": "501",
            "senderName": "Anh Nam",
        }],
    )
    # Account B has same threadId="88001" with different title and unknown count (F01 isolation).
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn_b.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": "88001",
            "threadType": 1,
            "threadName": "Nhóm Nick B Riêng",
            "msgId": "70001",
            "ts": ts_ms,
            "text": "Tin nick B",
            "senderId": "601",
            "senderName": "Chị Lan",
        }],
    )
    db_session.expire_all()
    conv_a = db_session.get(Conversation, conv_a.id)
    assert conv_a is not None
    assert conv_a.customer_name == "Biệt danh CRM VIP 0901234567"  # CRM alias never overwritten!

    # Permitted vs restricted Sale principals scoped to acc_a.
    _, _, tok_ok = create_desk_user(
        db_session, username="p04c_sale_ok", display_name="Sale OK", role="SALE",
        allowed_account_ids=[acc_a.id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True, "ai": False},
    )
    _, _, tok_res = create_desk_user(
        db_session, username="p04c_sale_res", display_name="Sale Restricted", role="SALE",
        allowed_account_ids=[acc_a.id], explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    hdr_ok = {"Authorization": f"Bearer {tok_ok}"}
    hdr_res = {"Authorization": f"Bearer {tok_res}"}

    for permitted, hdrs in ((True, hdr_ok), (False, hdr_res)):
        expected_alias = "Biệt danh CRM VIP 0901234567" if permitted else "Biệt danh CRM VIP [SĐT đã ẩn]"
        expected_avatar = avatar_url if permitted else ""

        desk_list = api_client.get("/api/desk/v1/threads", headers=hdrs).json()["threads"]
        assert [t["id"] for t in desk_list] == [conv_a.id]
        desk_msg = api_client.get(
            f"/api/desk/v1/threads/{conv_a.id}/messages", params={"mark_read": "false"}, headers=hdrs,
        ).json()["conversation"]
        web_list = api_client.get("/api/inbox/live", headers=hdrs).json()["conversations"]
        assert [t["id"] for t in web_list] == [conv_a.id]
        web_msg = api_client.get(f"/api/chat/{conv_a.id}/messages", headers=hdrs).json()["conversation"]

        for obj in (desk_list[0], desk_msg, web_list[0], web_msg):
            assert obj["customer_name"] == "Nhóm Khách Hàng Chính Thức"
            assert obj["crm_alias"] == expected_alias
            assert obj["member_count"] == 25
            assert obj["avatar_url"] == expected_avatar
            assert "Nhóm Nick B Riêng" not in json.dumps(obj)


def test_p04c_routes_desk_can_quote_uses_shared_recall_predicate_and_allows_permitted_image(
    api_client, admin_headers, db_session, monkeypatch,
):
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")
    acc = Account(id="acc_p04c_quote", name="Zalo Nick quote", channel_type=ChannelType.ZALO.value)
    conn = ExternalConnection(
        id="conn_p04c_quote",
        connector_type="zalo_personal",
        label="Zalo quote",
        external_id="99003",
        account_id=acc.id,
        enabled=True,
        status="CONNECTED",
        meta_json=json.dumps({"own_id": "99003"}),
    )
    db_session.add_all([acc, conn])
    db_session.flush()
    conv = Conversation(
        id="conv_p04c_quote",
        account_id=acc.id,
        channel_type=ChannelType.ZALO.value,
        external_thread_id=f"zalo:{conn.id}:88099",
        customer_name="Nhóm Quote",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
    )
    db_session.add(conv)
    db_session.flush()

    recall_cases = [
        ("m_rec_kind", "80001", "RECALLED", {}),
        ("m_rec_vanished", "80002", "TEXT", {"vanished": True}),
        ("m_rec_recalled", "80003", "TEXT", {"recalled": True}),
        ("m_rec_is_undo", "80004", "TEXT", {"is_undo": True}),
        ("m_rec_msgtype", "80005", "TEXT", {"msgType": "chat.undo"}),
        ("m_rec_ts", "80006", "TEXT", {"undone_at": 1735000012000}),
    ]
    for idx, (mid, ext, kind, md) in enumerate(recall_cases):
        db_session.add(Message(
            id=mid, account_id=acc.id, conversation_id=conv.id,
            channel_type=ChannelType.ZALO.value, external_msg_id=ext,
            content_text=f"OldSecret_{mid}", created_at=BASE_STAMP + timedelta(seconds=idx),
        ))
        db_session.add(MessageContent(
            message_id=mid, content_kind=kind, caption_text=f"OldCap_{mid}",
            media_urls_json=json.dumps(["/api/media/files/old_rec_img"]),
            metadata_json=json.dumps({**md, "reply_to_id": "80010"}),
        ))

    # Non-recalled IMAGE message (quotable ONLY when read_attachments=True).
    db_session.add(Message(
        id="m_img_ok", account_id=acc.id, conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value, external_msg_id="80010",
        content_text="[Hình ảnh]", created_at=BASE_STAMP + timedelta(seconds=20),
    ))
    db_session.add(MessageContent(
        message_id="m_img_ok", content_kind="IMAGE", caption_text="[Hình ảnh]",
        media_urls_json=json.dumps(["/api/media/files/img_80010"]),
        metadata_json=json.dumps({"attachments": [{"kind": "IMAGE", "url": "/api/media/files/img_80010"}]}),
    ))
    db_session.commit()

    _, _, tok_ok = create_desk_user(
        db_session, username="p04c_q_ok", display_name="Sale Q OK", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": True, "view_phone": True, "ai": False},
    )
    _, _, tok_no_att = create_desk_user(
        db_session, username="p04c_q_noatt", display_name="Sale Q NoAtt", role="SALE",
        allowed_account_ids=[acc.id], explicit_account_scope=True,
        permissions={"view": True, "send": True, "read_attachments": False, "view_phone": True, "ai": False},
    )

    r_ok = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"},
        headers={"Authorization": f"Bearer {tok_ok}"},
    )
    assert r_ok.status_code == 200
    by_id_ok = {m["id"]: m for m in r_ok.json()["messages"]}
    for mid, *_ in recall_cases:
        row = by_id_ok[mid]
        assert row["can_quote"] is False, mid
        assert row.get("is_recalled") is True, mid
        assert row["content_text"] == "[Tin nhắn đã thu hồi]"
        assert row["caption_text"] == ""
        assert row["media_urls"] == [] and row["attachments"] == []
        assert row["reply_to"] is None
    assert by_id_ok["m_img_ok"]["can_quote"] is True

    r_no_att = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"},
        headers={"Authorization": f"Bearer {tok_no_att}"},
    )
    assert r_no_att.status_code == 200
    by_id_no_att = {m["id"]: m for m in r_no_att.json()["messages"]}
    assert by_id_no_att["m_img_ok"]["can_quote"] is False


def _album_photos(
    start_id: int,
    album_id: str,
    slots: list[int],
    total: int,
    *,
    minute: int = 1,
    sender_id: str = "uid_1",
    sender_name: str = "Anh Hùng",
    can_quote: bool = True,
):
    out = []
    for offset, slot in enumerate(slots):
        mid = str(start_id + offset)
        url = f"/api/media/files/alb_{mid}"
        out.append({
            "id": mid,
            "external_msg_id": mid,
            "sender_origin": "CUSTOMER",
            "sender_id": sender_id,
            "sender_name": sender_name,
            "can_quote": can_quote,
            "content_kind": "IMAGE",
            "caption_text": "[Hình ảnh]",
            "created_at": f"2026-12-20T10:{minute:02d}:{offset:02d}Z",
            "content_text": f"[Hình ảnh]\n[Ảnh đính kèm: Zalo]({url}?legacy)",
            "attachments": [{"kind": "IMAGE", "url": url}],
            "media_metadata": {"album_layout": {"id": album_id, "index": slot, "total": total}},
        })
    return out


def test_p04c_f02_f03_f04_web_browser_group_header_albums_quote_middle_and_acl_download(
    api_client, admin_headers, db_session,
):
    _, conv = _seed_meta_conv(db_session, conv_id="conv_p04c_web")
    path = f"/api/chat/{conv.id}/messages"
    html = api_client.get(f"/inbox?conv={conv.id}", headers=admin_headers)
    assert html.status_code == 200

    # F04: 5 photos split across older page (slots 0,1) and latest page (slots 2,3,4) -> 2+3 once older page loads
    f04_five = _album_photos(400, "alb_five", [0, 1, 2, 3, 4], 5, minute=1, sender_id="uid_five", sender_name="Chị Hoa")
    # F03: 4 photos arriving in slot order [3, 1, 0, 2] -> slot 0=300, slot 1=301, slot 2=302, slot 3=303
    f03_arrival = []
    for arrival_idx, slot in enumerate([3, 1, 0, 2]):
        item = _album_photos(300 + slot, "alb_f03", [slot], 4, minute=2, sender_id="uid_f03", sender_name="Anh Minh")[0]
        item["created_at"] = f"2026-12-20T10:02:{arrival_idx:02d}Z"
        f03_arrival.append(item)
    # F04: Missing photo (3 of 4) -> safe fallback (NOT grouped)
    f04_missing = _album_photos(600, "alb_miss", [0, 1, 3], 4, minute=3, sender_id="uid_miss", sender_name="Khách Thiếu")
    # F04: Two same-name senders with DIFFERENT UIDs sharing album_layout.id -> NEVER mixed!
    same_name_a = _album_photos(700, "alb_same_name", [0], 2, minute=4, sender_id="uid_hung_A", sender_name="Anh Hùng")
    same_name_b = _album_photos(701, "alb_same_name", [1], 2, minute=4, sender_id="uid_hung_B", sender_name="Anh Hùng")
    same_name_b[0]["created_at"] = "2026-12-20T10:04:01Z"
    # M2 negative controls: missing UID, whitespace UID, placeholder UID ("0"), and duplicate external_msg_id replay NEVER group!
    missing_uid_pair = _album_photos(710, "alb_missing_uid", [0, 1], 2, minute=4, sender_id="", sender_name="Anh Hùng")
    whitespace_uid_pair = _album_photos(712, "alb_ws_uid", [0, 1], 2, minute=4, sender_id="   ", sender_name="Anh Hùng")
    zero_uid_pair = _album_photos(714, "alb_zero_uid", [0, 1], 2, minute=4, sender_id="0", sender_name="Anh Hùng")
    dup_ext_pair = _album_photos(716, "alb_dup_ext", [0, 1], 2, minute=4, sender_id="uid_dup_ok", sender_name="Anh Hùng")
    dup_ext_pair[1]["external_msg_id"] = dup_ext_pair[0]["external_msg_id"]
    # F04: 9 photos -> 3x3
    f04_nine = _album_photos(500, "alb_nine", list(range(9)), 9, minute=5, sender_id="uid_nine", sender_name="Anh Tuấn")

    older_page = [*f04_five[:2]]
    latest_page = [
        *f04_five[2:], *f03_arrival, *f04_missing,
        *same_name_a, *same_name_b, *missing_uid_pair, *whitespace_uid_pair, *zero_uid_pair, *dup_ext_pair,
        *f04_nine,
    ]

    requests_log: list[tuple[str, str]] = []
    errors: list[str] = []
    state = {"deny_download": False, "member_count": 25}

    def handle(route):
        req = route.request
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        u = urlsplit(req.url)
        requests_log.append((req.method, u.path))
        if u.path == "/inbox":
            return route.fulfill(body=html.content, content_type="text/html")
        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)
        if u.path.startswith("/api/media/files/alb_"):
            if req.resource_type == "fetch":
                if state["deny_download"]:
                    return route.fulfill(status=403, json={"detail": "PERMISSION_DENIED:read_attachments"})
                return route.fulfill(body=u.path, content_type="image/jpeg")
            return route.fulfill(
                body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"/>',
                content_type="image/svg+xml",
            )
        if u.path.startswith(f"{path}/around/") and req.method == "GET":
            mid = u.path.rsplit("/", 1)[-1]
            all_msgs = [*older_page, *latest_page]
            found = [m for m in all_msgs if str(m.get("id")) == mid]
            if not found:
                return route.fulfill(status=404, json={"detail": "Message not found"})
            return route.fulfill(
                headers={"Cache-Control": "no-store, private"},
                json={
                    "ok": True,
                    "conversation": {"id": conv.id},
                    "messages": found,
                },
            )
        if u.path == path:
            older = parse_qs(u.query).get("before") == ["cur_old"]
            return route.fulfill(json={
                "ok": True,
                "conversation": {
                    "id": conv.id,
                    "customer_name": "Nhóm Chính Thức",
                    "crm_alias": "Biệt danh CRM VIP",
                    "peer_kind": "GROUP",
                    "member_count": state["member_count"],
                    "peer_display_name": "Nhóm Chính Thức",
                    "source_refs": {"verified": True},
                    "capabilities": {"quote": True, "send_text": True},
                },
                "messages": older_page if older else latest_page,
                "has_more": not older,
                "next_cursor": None if older else "cur_old",
            })
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=_chromium_executable())
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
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

        # F02: Header shows official renamed source name, preserved CRM alias, and official total 25.
        expect(page.locator("#pk-active-name")).to_have_text("Nhóm Chính Thức")
        expect(page.locator("#pk-crm-alias")).to_have_text("CRM: Biệt danh CRM VIP")
        expect(page.locator("#pk-group-count")).to_have_text("25 thành viên")

        # Initial load has 2 complete albums: F03 (4 photos) and F04 (9 photos).
        # Missing (3/4), split 5-photo (only 3/5 so far), and same-name different-UID (uid_hung_A vs uid_hung_B)
        # all stay safely ungrouped!
        albums = page.locator(".pk-photo-album")
        expect(albums).to_have_count(2)

        # F03: 4 photos [3,1,0,2] -> stable 2x2 grid with DOM order [300, 301, 302, 303]; 3rd cell is ID 302!
        f03_album = albums.first
        assert f03_album.locator(".pk-bubble").evaluate_all(
            "els => els.map(e => e.dataset.msgId)"
        ) == ["300", "301", "302", "303"]
        f03_rows = f03_album.locator("img").evaluate_all("els => els.map(e => e.y)")
        assert f03_rows == [f03_rows[0]] * 2 + [f03_rows[-1]] * 2 and f03_rows[0] < f03_rows[-1]
        third_cell = f03_album.locator(".pk-bubble").nth(2)
        expect(third_cell).to_have_attribute("data-msg-id", "302")
        expect(third_cell.locator(".pk-msg-img-link")).to_have_attribute("href", "/api/media/files/alb_302")

        # Quoting 3rd cell targets ID 302 without sending!
        third_cell.locator('[data-pk-native-quote="302"]').click(force=True)
        expect(page.locator("#pk-reply-to-id")).to_have_value("302")

        # F04: 9 photos -> 3x3 grid.
        f04_nine_album = albums.last
        expect(f04_nine_album.locator("img")).to_have_count(9)
        nine_ys = f04_nine_album.locator("img").evaluate_all("els => els.map(e => e.y)")
        assert len(set(nine_ys)) == 3

        # Load older page -> completes the cross-page 5-photo album into 2+3!
        # Dispatch the click event directly after asserting visibility so Playwright's
        # scrollIntoViewIfNeeded() does not race with pkMsgsBox's scrollTop<48 auto-loader
        # and detach the button mid-click under CPU load.
        older_btn = page.locator("[data-pk-load-older]")
        expect(older_btn).to_be_visible()
        older_btn.dispatch_event("click")
        expect(albums).to_have_count(3)
        five_rows = albums.first.locator("img").evaluate_all("els => els.map(e => e.y)")
        assert five_rows == [five_rows[0]] * 2 + [five_rows[-1]] * 3 and five_rows[0] < five_rows[-1]

        # Same-name different-UID, missing-UID, whitespace-UID, zero-UID, and duplicate external_msg_id photos never group!
        for ungrouped_mid in ("700", "701", "710", "711", "712", "713", "714", "715", "716", "717"):
            assert page.locator(f'.pk-photo-album .pk-bubble[data-msg-id="{ungrouped_mid}"]').count() == 0

        # ACL download check: 403 on fetch during "Tải tất cả" aborts cleanly with 0 files saved!
        state["deny_download"] = True
        albums.nth(1).get_by_role("button", name="Tải tất cả").click()
        page.wait_for_timeout(150)
        assert page.evaluate("window.saved") == []

        # Permitted download succeeds in exact display order [300, 301, 302, 303].
        state["deny_download"] = False
        albums.nth(1).get_by_role("button", name="Tải tất cả").click()
        page.wait_for_function("window.saved.length === 4", timeout=5000)
        assert page.evaluate("window.saved") == [
            "/api/media/files/alb_300",
            "/api/media/files/alb_301",
            "/api/media/files/alb_302",
            "/api/media/files/alb_303",
        ]

        assert not errors, errors
        assert not any("mark-read" in p or "/send" in p for _, p in requests_log)
        context.close()
        browser.close()


def test_p04c_h1_source_rename_a_to_b_to_c_distinguishes_auto_copied_title_from_crm_alias(
    api_client, admin_headers, db_session,
):
    acc, conn = _seed_zalo_conn(db_session, "rename_abc", "99010")
    ts_ms = int(BASE_STAMP.timestamp() * 1000)

    def push_group(tid: str, msg_id: str, thread_name: str, offset_s: int, member_count: int | None = None):
        payload = {
            "threadId": tid,
            "threadType": 1,
            "threadName": thread_name,
            "msgId": msg_id,
            "ts": ts_ms + offset_s * 1000,
            "text": f"msg {msg_id}",
            "senderId": "501",
            "senderName": "Anh Nam",
        }
        if member_count is not None:
            payload["memberCount"] = member_count
        sync_zalo_messages_to_inbox(db_session, connection_id=conn.id, allow_desk_push=True, raw_messages=[payload])

    def assert_both_surfaces(conv_id: str, *, expected_title: str, expected_alias: str):
        desk_msg = api_client.get(
            f"/api/desk/v1/threads/{conv_id}/messages", params={"mark_read": "false"}, headers=admin_headers,
        ).json()["conversation"]
        web_msg = api_client.get(f"/api/chat/{conv_id}/messages", headers=admin_headers).json()["conversation"]
        desk_list = {
            t["id"]: t for t in api_client.get("/api/desk/v1/threads", headers=admin_headers).json()["threads"]
        }[conv_id]
        web_list = {
            t["id"]: t for t in api_client.get("/api/inbox/live", headers=admin_headers).json()["conversations"]
        }[conv_id]
        for surface in (desk_msg, web_msg, desk_list, web_list):
            assert surface["customer_name"] == expected_title
            assert surface["crm_alias"] == expected_alias

    # Case 1: NO explicit CRM alias — source renames A -> B -> partial sync -> C never fabricate crm_alias!
    push_group("91001", "m1", "Nhóm Bảo Hành A", 1, member_count=12)
    conv_no_alias = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:91001").one()
    assert_both_surfaces(conv_no_alias.id, expected_title="Nhóm Bảo Hành A", expected_alias="")

    push_group("91001", "m2", "Nhóm Bảo Hành B", 2)
    assert_both_surfaces(conv_no_alias.id, expected_title="Nhóm Bảo Hành B", expected_alias="")

    # Partial sync with missing/placeholder threadName preserves B and still has no fake crm_alias.
    push_group("91001", "m3", "", 3)
    assert_both_surfaces(conv_no_alias.id, expected_title="Nhóm Bảo Hành B", expected_alias="")

    push_group("91001", "m4", "Nhóm Bảo Hành C", 4)
    assert_both_surfaces(conv_no_alias.id, expected_title="Nhóm Bảo Hành C", expected_alias="")

    # Case 2: Explicit CRM alias — preserved across A -> B -> partial sync -> C!
    push_group("91002", "n1", "Nhóm Nguồn A", 1)
    conv_with_alias = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:91002").one()
    conv_with_alias.customer_name = "Biệt danh CRM Chính Chủ"
    db_session.commit()

    push_group("91002", "n2", "Nhóm Nguồn B", 2)
    assert_both_surfaces(conv_with_alias.id, expected_title="Nhóm Nguồn B", expected_alias="Biệt danh CRM Chính Chủ")

    push_group("91002", "n3", "", 3)
    assert_both_surfaces(conv_with_alias.id, expected_title="Nhóm Nguồn B", expected_alias="Biệt danh CRM Chính Chủ")

    push_group("91002", "n4", "Nhóm Nguồn C", 4)
    assert_both_surfaces(conv_with_alias.id, expected_title="Nhóm Nguồn C", expected_alias="Biệt danh CRM Chính Chủ")


def test_p04c_m1_placeholder_names_never_leak_as_crm_alias_and_custom_names_preserved(
    api_client, admin_headers, db_session,
):
    from app.core.message_semantics import is_generated_zalo_placeholder_name

    acc, conn = _seed_zalo_conn(db_session, "m1_ph", "99011")
    ts_ms = int(BASE_STAMP.timestamp() * 1000)
    tid = "12345678"
    last6 = tid[-6:]  # "345678"

    # Direct predicate unit checks: exact generated shapes vs legitimate prefixed & wrong-suffix names.
    for legit_name in (
        "Nhóm Zalo VIP CitiLap",
        "Khách Zalo bảo hành",
        "Nhóm Zalo 99999",
        "Khách Zalo 99999",
        "Nhom Zalo 999999",
        "Nhóm 99999",
    ):
        assert is_generated_zalo_placeholder_name(legit_name, tid, is_group=True) is False, legit_name

    for generated in (
        tid,
        f"Nhóm {tid}",
        f"Nhom {tid}",
        f"Khach Zalo {tid}",
        f"Khách Zalo {tid}",
        f"Kh?ch Zalo {tid}",
        f"Nhom Zalo {tid}",
        f"Nhóm Zalo {tid}",
        f"Nh?m Zalo {tid}",
        f"Khach Zalo {last6}",
        f"Khách Zalo {last6}",
        f"Kh?ch Zalo {last6}",
        f"Nhom Zalo {last6}",
        f"Nhóm Zalo {last6}",
        f"Nh?m Zalo {last6}",
    ):
        assert is_generated_zalo_placeholder_name(generated, tid, is_group=True) is True, generated

    # 1. Legitimate prefixed source title ("Nhóm Zalo VIP CitiLap") is NOT treated as placeholder during ingest/display.
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": tid,
            "threadType": 1,
            "threadName": "Nhóm Zalo VIP CitiLap",
            "msgId": "p1",
            "ts": ts_ms,
            "text": "hello",
            "senderId": "501",
            "senderName": "Anh Nam",
        }],
    )
    conv = db_session.query(Conversation).filter_by(account_id=acc.id).one()
    web_init = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    desk_init = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=admin_headers,
    ).json()["conversation"]
    assert web_init["customer_name"] == "Nhóm Zalo VIP CitiLap" and web_init["crm_alias"] == ""
    assert desk_init["customer_name"] == "Nhóm Zalo VIP CitiLap" and desk_init["crm_alias"] == ""

    # 2. Operator sets legitimate prefixed CRM alias ("Khách Zalo bảo hành") -> preserved across source rename + partial sync!
    conv.customer_name = "Khách Zalo bảo hành"
    db_session.commit()
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": tid,
            "threadType": 1,
            "threadName": "Nhóm Zalo 99999",  # wrong numeric suffix -> legitimate source title!
            "msgId": "p2",
            "ts": ts_ms + 1000,
            "text": "rename to wrong-suffix title",
            "senderId": "501",
            "senderName": "Anh Nam",
        }],
    )
    # Partial sync with empty threadName must NOT overwrite source title or CRM alias.
    sync_zalo_messages_to_inbox(
        db_session,
        connection_id=conn.id,
        allow_desk_push=True,
        raw_messages=[{
            "threadId": tid,
            "threadType": 1,
            "threadName": "",
            "msgId": "p3",
            "ts": ts_ms + 2000,
            "text": "partial sync",
            "senderId": "501",
            "senderName": "Anh Nam",
        }],
    )
    db_session.expire_all()
    conv = db_session.get(Conversation, conv.id)
    assert conv is not None and conv.customer_name == "Khách Zalo bảo hành"
    web_c = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    desk_c = api_client.get(
        f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=admin_headers,
    ).json()["conversation"]
    assert web_c["customer_name"] == "Nhóm Zalo 99999" and web_c["crm_alias"] == "Khách Zalo bảo hành"
    assert desk_c["customer_name"] == "Nhóm Zalo 99999" and desk_c["crm_alias"] == "Khách Zalo bảo hành"

    # 3. Generated placeholders for this tid never leak as crm_alias.
    for placeholder in (
        tid,
        f"Nhóm {tid}",
        f"Nhom {tid}",
        f"Khach Zalo {last6}",
        f"Khách Zalo {last6}",
        f"Kh?ch Zalo {last6}",
        f"Nhom Zalo {last6}",
        f"Nhóm Zalo {last6}",
        f"Nh?m Zalo {last6}",
    ):
        conv.customer_name = placeholder
        db_session.commit()
        w = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()["conversation"]
        d = api_client.get(
            f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=admin_headers,
        ).json()["conversation"]
        assert w["crm_alias"] == "", placeholder
        assert d["crm_alias"] == "", placeholder

    # 4. Legitimate custom CRM aliases (including prefixed & wrong-suffix) are never swallowed.
    for legitimate in ("Nhóm Zalo VIP Mới", "Khách Zalo bảo hành", "Nhóm Zalo 88888", "Khách VIP Sài Gòn"):
        conv.customer_name = legitimate
        db_session.commit()
        w = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()["conversation"]
        d = api_client.get(
            f"/api/desk/v1/threads/{conv.id}/messages", params={"mark_read": "false"}, headers=admin_headers,
        ).json()["conversation"]
        assert w["crm_alias"] == legitimate
        assert d["crm_alias"] == legitimate
