"""Offline Z02 tests. No provider, account session, or native app."""
import json

import pytest
from sqlalchemy import select
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client
from test_p11_reply_safety import _add_zalo_msg, _csrf_cookie_and_token, _seed_zalo_conv

from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.engine import set_stop_all
from app.core.models import ConversationContext, Message, Task


@pytest.fixture
def channel(db_session):
    acc, conv, conn = _seed_zalo_conv(db_session, "z02", connector_type="zalo_ctdozlite",
                                     account_id="acc_zalo_61001")
    conn.external_id = "61001"
    conn.meta_json = json.dumps({"relay_mode": True, "own_id": "61001", "version": "0.2.0-beta"})
    conv.external_thread_id = f"zalo:{conn.id}:774411"
    ctx = ConversationContext(conversation_id=conv.id, peer_kind="GROUP", native_thread_id="774411",
                              display_name="Nhóm", provider="ctdozlite")
    db_session.add(ctx)
    m, meta = _add_zalo_msg(db_session, conv, msg_id="m_z02", ext_id="9007199254740993",
                            text_body="Tin gốc", metadata={"cli_msg_id": "9222"})
    db_session.commit()
    return conv, conn, m, meta


def lease(client, headers, enabled=True):
    result = client.post("/api/desk/v1/zalo/outbound-lease", headers=headers,
                         json={"uin": "61001", "reaction_v1": enabled})
    assert result.status_code == 200, result.text
    return result.json()["leased"]


def request(icon="👍", prior=""):
    return {"request_id": "request_12345678" + prior, "icon": icon, "previous_task_id": prior,
            "expected_handoff_version": 1, "expected_context_version": 1}


@pytest.mark.parametrize("ack", [True, False, "timeout", "restarted", "revoked", "wrong_thread"])
def test_managed_reaction_fence(channel, db_session, api_client, admin_headers, monkeypatch, ack):
    import time
    from types import SimpleNamespace

    import httpx

    from app.connectors import ctdozlite
    from app.core.worker import worker_manager
    from app.core.zalo_reactions import dispatch_managed

    conv, conn, msg, _ = channel
    cid, aid, uin = conn.id, conn.account_id, conn.external_id
    conn.meta_json = json.dumps({"api_port": 17890, "managed_supervisor": {
        "connection_id": cid, "account_id": aid, "uin": uin, "port": 17890, "generation": "g1",
        "enrolled": True, "enrolled_at": int(time.time()),
    }})
    db_session.commit()
    child = SimpleNamespace(binding=(cid, aid, uin, 17890, "g1"), pid=44, uin=uin, port=17890,
                            process=SimpleNamespace(poll=lambda: None), lookup_token="k"*42,
                            lookup_verified_at=time.monotonic(), reaction_token="r"*42,
                            reaction_verified_at=time.monotonic(), launch_id="one")
    monkeypatch.setattr(worker_manager.zalo_supervisor, "get_owned_child", lambda key: child if key == cid else None)
    monkeypatch.setattr(ctdozlite, "_find_loopback_listener_pid", lambda _: 44)
    calls = []

    def post(self, req):
        calls.append((str(req.url), req.headers["authorization"], json.loads(req.content)))
        if ack == "timeout":
            raise httpx.ReadTimeout("offline")
        if ack == "wrong_thread":
            return httpx.Response(200, json={**json.loads(req.content), "reaction_ack": True, "thread": "999"})
        return httpx.Response(200, json={**json.loads(req.content), "reaction_ack": ack})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", post)
    user, _, token = create_desk_user(db_session, username="sale_managed", display_name="Sale", role="SALE",
                                      explicit_account_scope=True, allowed_account_ids=[aid],
                                      permissions={"view": True, "send": True})
    db_session.commit()
    url = f"/api/desk/v1/threads/{conv.id}/messages/{msg.id}/reaction"
    headers = {"Authorization": f"Bearer {token}"}
    result = api_client.post(url, headers=headers, json=request())
    assert result.status_code == 200, result.text
    if ack == "restarted":
        child.launch_id = "two"
    if ack == "revoked":
        update_desk_user_policy(db_session, user.id, allowed_account_ids=[aid], permissions={"view": True, "send": False})
        db_session.commit()
    for _ in range(2):
        dispatch_managed(db_session, cid)
    task = db_session.get(Task, result.json()["task_id"])
    if ack in ("restarted", "revoked"):
        assert not calls and task.status == "CANCELLED_STALE"
    else:
        assert calls == [("http://127.0.0.1:17890/api/v1/managed/reaction", "Bearer " + "r"*42,
                          {"uin": uin, "thread": "774411", "is_group": True,
                           "reaction": {"message_id": "9007199254740993", "client_id": "9222", "icon": "👍"}})]
        assert task.status == ("SUCCEEDED" if ack is True else "UNCERTAIN")


def complete(client, headers, cmd, outcome="SUCCEEDED", **changes):
    body = {k: cmd[k] for k in ("task_id", "uin", "task_lease_generation", "account_lock_generation")}
    body.update(outcome=outcome, reaction_ack=outcome == "SUCCEEDED")
    return client.post("/api/desk/v1/zalo/outbound-complete", headers=headers, json={**body, **changes})


def test_z02_change_clear_replay_and_fenced_receipts(channel, db_session, api_client, admin_headers):
    conv, _, msg, _ = channel
    url = f"/api/chat/{conv.id}/messages/{msg.id}/reaction"
    headers = {**admin_headers, "X-CSRF-Token": _csrf_cookie_and_token(api_client)}
    assert api_client.post(url, headers=admin_headers, json=request()).status_code == 403
    assert api_client.post(url, headers=headers, json=request()).status_code == 409
    assert lease(api_client, admin_headers) is None
    prior = ""
    for icon in ("👍", "❤️", "clear"):
        body = request(icon, prior)
        res = api_client.post(url, headers=headers, json=body)
        assert res.status_code == 200, res.text
        task = res.json()
        assert task["status"] == "PENDING"
        assert api_client.post(url, headers=headers, json=body).json() == task
        assert api_client.post(url, headers=headers, json={**body, "icon": "😢"}).status_code == 409
        assert lease(api_client, admin_headers, enabled=False) is None
        command = lease(api_client, admin_headers)
        assert command and command["reaction"] == {
            "icon": icon, "message_id": msg.external_msg_id, "client_id": "9222",
        }
        assert command["is_group"] and command["raw_thread_id"] == "774411"
        assert not command["text"] and not command["attachments"]
        assert complete(api_client, admin_headers, command, account_lock_generation=9999).status_code == 409
        assert complete(api_client, admin_headers, command, reaction_ack=False).status_code == 422
        result = complete(api_client, admin_headers, command)
        assert result.status_code == 200, result.text
        assert complete(api_client, admin_headers, command).status_code == 409
        prior = task["task_id"]
        data = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
        assert data["messages"][0]["reaction_action"] == {"icon": icon, "status": "SUCCEEDED", "task_id": prior}
        assert "reactions" not in data["messages"][0]
    assert len(db_session.scalars(select(Task)).all()) == 3
    assert db_session.scalars(select(Message)).one().id == msg.id


def test_z02_uncertain_stop_and_identity(channel, db_session, api_client, admin_headers):
    conv, conn, msg, meta = channel
    url = f"/api/desk/v1/threads/{conv.id}/messages/{msg.id}/reaction"
    lease(api_client, admin_headers)
    assert api_client.post(url, headers=admin_headers, json=request("random")).status_code == 422
    assert api_client.post(url, headers=admin_headers, json={**request(), "client_id": "123"}).status_code == 422
    for info in ({}, {"cli_msg_id": "0"}, {"cli_msg_id": "1", "vanished": True}):
        meta.metadata_json = json.dumps(info)
        db_session.commit()
        assert api_client.post(url, headers=admin_headers, json=request()).status_code == 422
    meta.metadata_json = json.dumps({"cli_msg_id": "9222"})
    set_stop_all(db_session, True)
    db_session.commit()
    assert api_client.post(url, headers=admin_headers, json=request()).status_code == 423
    set_stop_all(db_session, False)
    db_session.commit()
    res = api_client.post(url, headers=admin_headers, json=request())
    assert res.status_code == 200, res.text
    cmd = lease(api_client, admin_headers)
    assert complete(api_client, admin_headers, cmd, "UNCERTAIN").status_code == 200
    assert api_client.post(url, headers=admin_headers, json=request("clear", cmd["task_id"])).status_code == 409
    assert lease(api_client, admin_headers) is None


@pytest.mark.parametrize("change", ["recall", "revoke", "target", "session"])
def test_z02_dispatch_rechecks_sale_and_source(channel, db_session, api_client, admin_headers, change):
    conv, conn, msg, meta = channel
    url = f"/api/desk/v1/threads/{conv.id}/messages/{msg.id}/reaction"
    lease(api_client, admin_headers)
    user, _, token = create_desk_user(db_session, username="sale_rx", display_name="Sale", role="SALE",
                                      explicit_account_scope=True, allowed_account_ids=[conv.account_id],
                                      permissions={"view": True, "send": True})
    db_session.commit()
    headers = {"Authorization": f"Bearer {token}"}
    assert api_client.post("/api/desk/v1/zalo/outbound-lease", headers=headers,
                           json={"uin": "61001", "reaction_v1": True}).status_code == 403
    result = api_client.post(url, headers=headers, json=request())
    assert result.status_code == 200, result.text
    if change == "session":
        from app.core.desk_collab import revoke_all_user_sessions

        assert revoke_all_user_sessions(db_session, user.id) == 1
    elif change == "recall":
        meta.metadata_json = '{"cli_msg_id":"9222","recalledAt":123}'
    elif change == "target":
        meta.metadata_json = '{"cli_msg_id":"8888"}'
    else:
        update_desk_user_policy(db_session, user.id, allowed_account_ids=[conv.account_id],
                                permissions={"view": True, "send": False})
    db_session.commit()
    assert lease(api_client, admin_headers) is None
    assert db_session.get(Task, result.json()["task_id"], populate_existing=True).status == "CANCELLED_STALE"


def test_actor_snapshots_deduplicate_without_counting_own_ack():
    from app.core.message_parity import extract_p1_message_metadata, extract_p1_public_fields, merge_p1_metadata

    events = [{"sender_id": "1", "icon": "👍"}, {"sender_id": "2", "icon": "👍"},
              {"sender_id": "1", "icon": "❤️"}]
    state = {}
    incoming = extract_p1_message_metadata({"reactions": events + events})
    assert merge_p1_metadata(state, incoming)
    assert not merge_p1_metadata(state, incoming)
    assert state["reactions"] == [{"icon": "❤️", "sender_id": "1"}, {"icon": "👍", "sender_id": "2"}]
    assert extract_p1_message_metadata({"reactions": {"👍": ["1", "1", "2"]}})["reactions"][0]["count"] == 2
    assert "reactions" not in extract_p1_public_fields(
        {**state, "vanished": True}, can_read_attachments=True, can_view_phone=True,
    )
    summary = {"icon": "❤️", "count": 2}
    withdrawn = {"vanished": True, "reactions": [
        summary, {"icon": "private", "count": 3}, {"icon": "👍", "count": 1, "sender_id": "7"},
    ]}
    assert extract_p1_public_fields(withdrawn, can_read_attachments=False, can_view_phone=False)["reactions"] == [summary]
    assert merge_p1_metadata(state, extract_p1_message_metadata({"reactions": []}))
    assert state["reactions"] == []


def test_z02_web_browser_reaction_confirmation_and_receipt(channel, db_session, api_client, admin_headers):
    from playwright.sync_api import expect, sync_playwright
    from test_p11_reply_safety import (
        CSRF_COOKIE_NAME, MOCK_REPLY_SAFETY_INIT_SCRIPT, ORIGIN, _chromium_executable, _mount_inbox_routes,
    )

    conv, _, m, _ = channel
    lease(api_client, admin_headers)
    csrf = _csrf_cookie_and_token(api_client)
    requests = []

    def relay(req, path, query):
        if path.endswith("/reaction"):
            requests.append(req.post_data_json)
            headers = {**admin_headers, "X-CSRF-Token": req.headers["x-csrf-token"]}
            response = api_client.post(path, headers=headers, json=req.post_data_json)
            return response.status_code, response.content, "application/json"

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium_executable(), headless=True)
        page = browser.new_page()
        page.set_default_timeout(8000)
        page.add_init_script(MOCK_REPLY_SAFETY_INIT_SCRIPT)
        _mount_inbox_routes(page, api_client, admin_headers, cookies={CSRF_COOKIE_NAME: csrf}, override_handler=relay)
        page.goto(f"{ORIGIN}/inbox?conv={conv.id}")
        picker = page.locator(f'[data-reaction-for="{m.id}"]')
        expect(picker).to_be_enabled()
        draft = page.locator("#pk-live-reply-input")
        draft.fill("Giữ bản nháp")
        menu = page.locator(".pk-context-tools")
        assert picker.evaluate("""el => {
            const content = el.closest(".pk-bubble").querySelector(".pk-bubble-content");
            const selection = window.getSelection();
            selection.selectAllChildren(content);
            const event = new MouseEvent("contextmenu", {bubbles: true, cancelable: true});
            const native = content.dispatchEvent(event) && selection.toString().includes("Tin gốc");
            selection.removeAllRanges();
            return native;
        }""")
        expect(menu).to_have_count(0)
        picker.click(button="right")
        menu.click(position={"x": 3, "y": 3})
        page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
        page.evaluate("""() => {
            const row = document.createElement("div");
            row.className = "pk-bubble";
            row.dataset.msgId = "file_only";
            row.innerHTML = '<button data-pk-save-file-url="/api/media/files/test">Save</button>';
            document.querySelector("#pk-live-messages").appendChild(row);
        }""")
        file_row = page.locator('[data-msg-id="file_only"]')
        file_row.dispatch_event("contextmenu")
        expect(menu.get_by_role("button", name="Save")).to_be_visible()
        file_row.evaluate("row => row.remove()")
        expect(menu).to_have_count(0)
        picker.click(button="right")
        page.once("dialog", lambda dialog: dialog.dismiss())
        menu.locator("select").select_option("😮")
        expect(menu).to_have_count(0)
        expect(draft).to_have_value("Giữ bản nháp")
        assert not requests
        picker.click(button="right")
        expect(menu).to_be_visible()
        draft.click()
        expect(menu).to_have_count(0)
        page.once("dialog", lambda dialog: dialog.dismiss())
        picker.select_option("😢")
        assert not requests
        page.once("dialog", lambda dialog: dialog.accept())
        picker.select_option("👍")
        status = page.locator(".pk-reaction-status")
        expect(status).to_contain_text("Đang chờ")
        expect(picker).to_be_disabled()
        cmd = lease(api_client, admin_headers)
        assert cmd["reaction"]["icon"] == "👍"
        assert complete(api_client, admin_headers, cmd).status_code == 200
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        expect(status).to_contain_text("đã thả")
        expect(picker).to_be_enabled()
        expect(draft).to_have_value("Giữ bản nháp")
        picker.click(button="right")
        expect(menu).to_be_visible()
        picker.evaluate("el => el.closest('.pk-bubble').remove()")
        expect(menu).to_have_count(0)
        assert len(requests) == 1
        assert not any("/mark-read" in u or "/human-reply" in u
                       for u in page.evaluate("() => window.__fetchLog.map(f => f.url)"))
        browser.close()


def test_z02_relay_capability_expires(channel, db_session, api_client, admin_headers, monkeypatch):
    from types import SimpleNamespace

    from app.core import zalo_reactions

    conv, conn, msg, _ = channel
    lease(api_client, admin_headers)
    stamp = json.loads(conn.health_json)["reaction_v1"]["at"]
    clock = SimpleNamespace(time=lambda: stamp + 89)
    monkeypatch.setattr(zalo_reactions, "time", clock)
    assert zalo_reactions.relay_ready(conn)
    clock.time = lambda: stamp + 90
    assert not zalo_reactions.relay_ready(conn)
    url = f"/api/desk/v1/threads/{conv.id}/messages/{msg.id}/reaction"
    assert api_client.post(url, headers=admin_headers, json=request()).status_code == 409
    assert db_session.query(Task).count() == 0
