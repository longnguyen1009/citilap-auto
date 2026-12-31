"""P0.8 synthetic parity across Native storage, Bridge ingest, both APIs and UI clients."""
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from check_desk_web_parity import history_pages
from test_desk_zalo_sync import _bind_fake_desk, _new_state
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.connectors.zalo_mcp import sync_zalo_messages_to_inbox
from app.core.models import Conversation, Message, MessageContent, Task


def _source():
    rows = []
    for i in range(150):
        payload = {}
        if i == 74:
            payload["vanished"] = True
        if i == 148:
            payload["reply_to_id"] = "80001"
        photo = i in (37, 38, 39, 40)
        if photo:
            payload["photo_original_url"] = f"https://photo.zdn.vn/p08/{i}.jpg"
        rows.append({
            "thread_id": "333001", "msg_id": str(80000 + i), "ts": 1796000000000 + 1000 * i,
            "sender_id": str(501 + i % 2), "sender_name": "Anh Nam", "is_outgoing": False,
            "msg_type": "chat.photo" if photo else "chat.text",
            "text": "" if photo else f"Mẫu {i}" + (" điện thoại" if i in (0, 74, 149) else ""),
            "raw_json": json.dumps(payload, separators=(",", ":")),
        })
    return rows


def _rust(tmp_path, native, pages=None):
    fixture = tmp_path / "p08.json"
    fixture.write_text(json.dumps({"native": native, "pages": pages}), encoding="utf8")
    run = subprocess.run(
        ["cargo", "test", "--offline", "--locked", "--test", "p08_history", "--", "--ignored", "--nocapture"],
        cwd=Path(__file__).resolve().parents[2] / "desk",
        env={**os.environ, "P08_FIXTURE": str(fixture)}, capture_output=True, timeout=600,
    )
    assert run.returncode == 0 and b"1 passed" in run.stdout, (run.stdout[-1600:], run.stderr[-1600:])
    if pages is None:
        return json.loads(next(line.split(b"P08_NATIVE=", 1)[1] for line in run.stdout.splitlines()
                               if b"P08_NATIVE=" in line))


@pytest.fixture
def history(api_client, admin_headers, db_session, monkeypatch, tmp_path):
    native = _source()
    if os.environ.get("P08_RUST") == "1":
        native = _rust(tmp_path, native)
    state = _new_state(uid="88101", version="0.2.1")
    state["threads"] = [{"id": "333001", "name": "Nhóm P08", "is_group": True, "member_count": 25}]
    state["messages_by_thread"]["333001"] = native[:80]
    connection = _bind_fake_desk(monkeypatch, db_session, state)

    def sync():
        return sync_zalo_messages_to_inbox(db_session, connection_id=connection, history=True)

    assert sync()["imported_messages"] == 80
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{connection}:333001").one()
    conv.customer_name = "Khách CRM P08"
    db_session.commit()
    state["threads"][0]["name"] = "Nhóm mới P08"
    state["messages_by_thread"]["333001"] = native

    def disconnect(_state):
        raise httpx.ReadTimeout("synthetic disconnect")

    state["on_status"] = disconnect
    assert not sync()["ok"]
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 80
    del state["on_status"]
    state["status_uid"] = "88102"
    assert not sync()["ok"]
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 80
    state["status_uid"] = "88101"
    assert sync()["imported_messages"] == 70
    replay = sync()
    assert replay["imported_messages"] == 0 and replay["deduped_messages"] == 150
    assert not state["sent"] and not state["read_calls"] and not db_session.query(Task).count()
    db_rows = (db_session.query(Message, MessageContent).join(MessageContent, MessageContent.message_id == Message.id)
               .filter(Message.conversation_id == conv.id).order_by(Message.created_at, Message.id).all())
    web_path = f"/api/chat/{conv.id}/messages"

    def get(path, params):
        res = api_client.get(path, params=params, headers=admin_headers)
        assert res.status_code == 200
        return res.json()

    web, desk = zip(*history_pages(get, conv.id, limit=37), strict=True)
    assert [len(p["messages"]) for p in web] == [37, 37, 37, 37, 2]
    thread = web[0]["conversation"]
    assert thread["member_count"] == 25 and thread["customer_name"] == "Nhóm mới P08"
    assert thread["crm_alias"] == "Khách CRM P08"
    web_rows = [m for page in reversed(web) for m in page["messages"]]
    desk_rows = [m for page in reversed(desk) for m in page["messages"]]
    for src, (msg, content), a, b in zip(native, db_rows, web_rows, desk_rows, strict=True):
        assert msg.id == a["id"] == b["id"]
        assert src["msg_id"] == msg.external_msg_id == a["external_msg_id"] == b["external_msg_id"]
        assert src["sender_id"] == content.sender_id == a["sender_id"] == b["sender_id"]
        raw = json.loads(src["raw_json"])
        if "photo_original_url" in raw:
            assert raw["photo_original_url"] in a["media_urls"]
        elif raw.get("vanished"):
            assert a["is_recalled"] and src["text"] not in a["content_text"]
        else:
            assert src["text"] == msg.content_text == a["content_text"]
        if "reply_to_id" in raw:
            assert a["reply_to"]["external_msg_id"] == raw["reply_to_id"]
    return native, desk, web, web_path, conv.id


@pytest.mark.skipif(os.environ.get("P08_RUST") != "1", reason="Set P08_RUST=1 to run Native and Desk")
def test_p08_rust_roundtrip(history, tmp_path):
    native, desk, *_ = history
    _rust(tmp_path, native, desk)


def test_p08_all_pages_and_replay(history, api_client, admin_headers):
    _, _, web, path, _ = history
    search = api_client.post(f"{path}/search", headers=admin_headers,
                             json={"query": "dien thoai", "limit": 10, "scan_limit": 200})
    assert search.status_code == 200
    assert [m["id"] for m in search.json()["messages"]] == [
        web[0]["messages"][-1]["id"], web[-1]["messages"][0]["id"],
    ]


def test_p08_web_pages(history, api_client, admin_headers):
    from playwright.sync_api import expect, sync_playwright
    from test_p04c_group_album_parity import ORIGIN, STATIC, _chromium_executable

    native, _, web, path, cid = history
    html = api_client.get(f"/inbox?conv={cid}", headers=admin_headers)
    assert html.status_code == 200
    pages = dict(zip([None, *(p["next_cursor"] for p in web[:-1])], web, strict=True))
    errors = []

    def handle(route):
        u = urlsplit(route.request.url)
        if route.request.method != "GET":
            return route.abort()
        if u.path == "/inbox":
            return route.fulfill(body=html.content, content_type="text/html")
        if u.path in ("/static/app.js", "/static/app.css"):
            return route.fulfill(path=STATIC / Path(u.path).name)
        if u.path == path:
            return route.fulfill(json=pages[parse_qs(u.query).get("before", [None])[0]])
        if route.request.resource_type == "image":
            return route.fulfill(body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"/>',
                                 content_type="image/svg+xml")
        return route.abort()

    with sync_playwright() as pw:
        executable = _chromium_executable() or pw.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Install Chromium or set P03_CHROMIUM_PATH")
        browser = pw.chromium.launch(headless=True, executable_path=executable)
        page = browser.new_page(service_workers="block")
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/inbox?conv={cid}")
        expect(page.locator("#pk-group-count")).to_have_text("25 thành viên")
        bubbles = page.locator(".pk-bubble[data-msg-id]")
        ids = []
        for i, payload in enumerate(web):
            if i:
                page.locator("[data-pk-load-older]").dispatch_event("click")
            ids[:0] = [str(m["id"]) for m in payload["messages"]]
            expect(bubbles).to_have_count(len(ids))
            assert bubbles.evaluate_all("els => els.map(e => e.dataset.msgId)") == ids
        expect(bubbles.first).to_contain_text(native[0]["text"])
        for i in range(37, 41):
            url = json.loads(native[i]["raw_json"])["photo_original_url"]
            expect(bubbles.nth(i).locator("img")).to_have_attribute("src", url)
        expect(bubbles.nth(74)).not_to_contain_text(native[74]["text"])
        expect(bubbles.nth(148)).to_contain_text(native[1]["text"])
        assert not errors
        browser.close()


@pytest.mark.parametrize("fault", ["sender_id", "delivery_status", "unread_version", "duplicate", "cursor"])
def test_p08_reject_second_page_divergence(fault):
    def get(path, params):
        second = "before" in params
        msg = {"id": 1 if second and fault != "duplicate" else 2}
        conv = dict.fromkeys(("account_id", "member_count", "peer_kind", "customer_name", "crm_alias",
                              "is_unread", "unread_count", "unread_version"))
        conv["id"] = 10
        if second and "/desk/" in path and fault not in ("duplicate", "cursor"):
            (conv if fault == "unread_version" else msg)[fault] = "sensitive"
        return {"ok": True, "messages": [msg], "conversation": conv, "delivery_updates": [],
                "has_more": True, "next_cursor": "same"}

    expected = {"duplicate": "Duplicate history ID", "cursor": "Invalid history cursor"}.get(fault, fault)
    with pytest.raises(ValueError) as exc:
        list(history_pages(get, 10))
    assert str(exc.value) == expected
