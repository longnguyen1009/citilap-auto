"""ctdozlite v0.1.8 REST contract, no real sessions or sockets."""
import json
import sys

import httpx
import pytest
from test_inbox_r1_status import _csrf, admin_headers as admin_headers, api_client as api_client

from app.connectors import ctdozlite, zalo_mcp
from app.core.engine import set_stop_all
from app.core.models import (
    Account, Conversation, ConversationContext, ExternalConnection, Message, MessageContent, Task, utcnow,
)
from app.core.worker import AccountWorkerOrchestrator


@pytest.fixture
def native(monkeypatch, db_session):
    state = {"uid": "111", "sent": [], "receipt": "1234567"}
    ts = int(utcnow().timestamp() * 1000)

    def handle(req):
        assert req.url.host == "127.0.0.1" and req.url.port == 17890
        assert req.headers["Authorization"] == "Bearer test-only"
        path = req.url.path
        if path == "/api/v1/status":
            return httpx.Response(200, json={"ok": True, "app": "ctdozlite", "logged_in": bool(state["uid"]),
                                             "uin": state["uid"], "display_name": "Test"})
        if path == "/api/v1/threads":
            return httpx.Response(200, json={"threads": [
                {"id": "222", "is_group": True, "name": "Nhóm A", "member_count": 25,
                 "group_avatar": "https://s120-ava-talk.zadn.vn/group/1.jpg"},
                {"id": "333", "is_group": False, "name": "Khách"},
            ]})
        if path.endswith("/messages"):
            tid = path.split("/")[-2]
            return httpx.Response(200, json={"thread_id": tid, "messages": [{
                "thread_id": tid, "ts": ts, "msg_id": "10" + tid, "text": "Chào",
                "sender_id": "555", "sender_name": "An", "is_outgoing": tid == "333",
                "msg_type": "chat.photo", "raw_json": '{"photo_original_url":"https://photo.zdn.vn/a.jpg"}',
            }]})
        assert path == "/api/v1/messages/send" and req.method == "POST"
        state["sent"].append(json.loads(req.content))
        if state["receipt"] == "timeout":
            raise httpx.ReadTimeout("lost response")
        return httpx.Response(200, json={"ok": True, "to_id": state["sent"][-1]["to_id"],
                                        "response": {"error_code": 0, "data": {"msgId": state["receipt"]}}})

    monkeypatch.setattr(ctdozlite, "_client", lambda port: httpx.Client(
        base_url=f"http://127.0.0.1:{port}/api/v1/", headers={"Authorization": "Bearer test-only"},
        transport=httpx.MockTransport(handle)))
    state["id"] = ctdozlite.bind(db_session, 17890, readonly=True)
    return state


def test_link_import_and_filters(native, api_client, admin_headers, db_session):
    client = api_client
    csrf = _csrf(client, admin_headers)
    url = "/api/connections/ctdozlite"
    form = {"action": "write", "port": 17890}
    assert client.post(url, data=form, headers=admin_headers).status_code == 403
    assert client.post(url, data=dict(form, csrf_token=csrf, port=80), headers=admin_headers).status_code == 422
    conn = db_session.get(ExternalConnection, native["id"])
    assert conn.perm_level == "full"
    for expected in (2, 0):
        res = zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id)
        assert res["ok"] and res["imported_messages"] == expected
    assert db_session.query(Task).filter_by(account_id=conn.account_id).count() == 0
    msg = db_session.query(Message).filter_by(external_msg_id="10222").one()
    meta = db_session.get(MessageContent, msg.id)
    assert meta.sender_name == "An" and meta.sender_id == "555"
    assert "https://photo.zdn.vn/a.jpg" in msg.content_text
    assert db_session.get(ConversationContext, msg.conversation_id).peer_kind == "GROUP"
    assert db_session.query(Message).filter_by(external_msg_id="10333").one().sender_origin == "HUMAN_CHATWOOT"
    assert db_session.get(Account, conn.account_id).messenger_mode == "HUMAN_ONLY"
    for peer in ("PERSON", "GROUP"):
        data = client.get(f"/api/inbox/live?channel=ZALO&peer={peer}", headers=admin_headers).json()
        assert [c["peer_kind"] for c in data["conversations"]] == [peer]
    page = client.get("/inbox?peer=GROUP", headers=admin_headers).text
    assert 'data-layout="lite"' in page and 'data-conv-peer-kind="GROUP"' in page
    assert 'data-layout="classic"' in client.get("/inbox?view=classic", headers=admin_headers).text
    assert "ctdozlite" in client.get("/connections?tab=zalo", headers=admin_headers).text
    chat = f"/api/chat/{msg.conversation_id}"
    conn.enabled = False
    db_session.commit()
    assert client.get(chat + "/messages", headers=admin_headers).json()["conversation"]["ctdozlite_mode"] == "disabled"
    assert client.post(chat + "/human-reply", headers=admin_headers, data={
        "csrf_token": csrf, "reply_text": "test",
    }).status_code == 403
    conn.enabled = True
    db_session.commit()
    client.post(url, data=dict(form, csrf_token=csrf), headers=admin_headers)
    assert conn.perm_level == "full"
    assert client.post(chat + "/human-reply", headers=admin_headers, data={
        "csrf_token": csrf, "reply_text": "test", "media_asset_ids_csv": "image",
    }).status_code == 422
    assert native["sent"] == []


@pytest.mark.parametrize(("receipt", "status"), [
    ("1234567", "SUCCEEDED"), (None, "UNCERTAIN"), ("timeout", "UNCERTAIN"), ("0", "UNCERTAIN"),
])
def test_worker_one_attempt(native, db_session, receipt, status):
    native["receipt"] = receipt
    cid = ctdozlite.bind(db_session, 17890, readonly=False)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    task = Task(id="ctdo_task", account_id=conv.account_id, conversation_id=conv.id, origin="HUMAN",
                type="MESSENGER_SEND", idempotency_key="one", payload_json='{"text":"Chào An"}')
    db_session.add(task)
    db_session.commit()
    worker = AccountWorkerOrchestrator()
    for _ in range(2):
        worker.run_account_tick(db_session, account_id=conv.account_id)
    db_session.refresh(task)
    assert task.status == status, task.error_message
    assert native["sent"] == [{"to_id": "222", "is_group": True, "text": "Chào An"}]


def test_person_session_recovery(native, db_session):
    conn = db_session.get(ExternalConnection, native["id"])
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:333").one()
    for uid, reason in [("", "NEEDS_QR"), ("999", "WRONG_UIN")]:
        native["uid"] = uid
        assert ctdozlite.dispatch_text(db_session, conn, conv, "test")["error"] == f"CTDOZLITE_{reason}"
    assert not native["sent"]
    native.update(uid="111", receipt="1234567")
    assert ctdozlite.dispatch_text(db_session, conn, conv, "test")["ok"]
    assert native["sent"] == [{"to_id": "333", "is_group": False, "text": "test"}]


def test_identity_and_stop(native, db_session):
    conn = db_session.get(ExternalConnection, native["id"])
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:222").one()
    conn.enabled = False
    db_session.commit()
    assert not ctdozlite.dispatch_text(db_session, conn, conv, "test")["ok"]
    conn.enabled = True
    db_session.commit()
    assert zalo_mcp.zalo_send_message(
        db_session, connection_id=conn.id, thread_id="222", message="test",
    )["error"] == "CTDOZLITE_USE_INBOX"
    native["uid"] = "999"
    assert not zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id)["ok"]
    assert not ctdozlite.dispatch_text(db_session, conn, conv, "test")["ok"]
    native["uid"] = "111"
    set_stop_all(db_session, enabled=True, actor="test")
    assert not ctdozlite.dispatch_text(db_session, conn, conv, "test")["ok"]
    assert not native["sent"]



def test_migrate_and_restore_without_duplicate(native, db_session, api_client, admin_headers):
    conn = db_session.get(ExternalConnection, native["id"])
    conn.connector_type = "zalo_personal"
    conn.home_dir = "legacy"
    conn.meta_json = "{}"
    conn.perm_level = "safe"
    db_session.commit()
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.bind(db_session, 17890, True)
    zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id, raw_messages=[
        {"threadId": "222", "msgId": "10222", "threadType": 1, "text": "Chào"},
    ])
    first = db_session.query(Message).filter_by(external_msg_id="10222").one()
    conn.enabled = False
    db_session.commit()
    assert ctdozlite.bind(db_session, 17890, True) == conn.id
    assert not conn.enabled and conn.home_dir is None
    conn.enabled = True
    db_session.commit()
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id, history=True)["imported_messages"] == 1
    assert db_session.get(ConversationContext, first.conversation_id).provider == "ctdozlite"
    conn.enabled = False
    db_session.commit()
    api_client.post("/api/connections/ctdozlite", headers=admin_headers, data={
        "action": "restore", "conn_id": conn.id, "csrf_token": _csrf(api_client, admin_headers),
    })
    assert conn.connector_type == "zalo_personal" and conn.home_dir == "legacy"
    assert not conn.enabled and conn.perm_level == "safe"


def test_native_composer_dispatch(native, db_session, api_client, admin_headers):
    cid = ctdozlite.bind(db_session, 17890, readonly=False)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    response = api_client.post(f"/api/chat/{conv.id}/human-reply", headers={**admin_headers, "Accept": "application/json"}, data={
        "csrf_token": _csrf(api_client, admin_headers), "reply_text": "Chào An",
    })
    assert response.status_code == 200 and response.json()["delivery_status"] == "queued", response.text
    assert not native["sent"]
    task_id = response.json()["created_task_id"]
    AccountWorkerOrchestrator().run_account_tick(db_session, account_id=conv.account_id, only_task_id=task_id)
    assert db_session.get(Task, task_id).status == "SUCCEEDED"
    assert native["sent"] == [{"to_id": "222", "is_group": True, "text": "Chào An"}]


@pytest.mark.skipif(ctdozlite.os.name != "nt", reason="Windows portable")
def test_launcher_pins_binary_and_separates_account_secrets(monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setattr(ctdozlite.settings, "connectors_state_dir", str(tmp_path))
    monkeypatch.setattr(ctdozlite.settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", ())
    monkeypatch.setenv("ADMIN_API_TOKEN", "test-only")
    binary = tmp_path / "ctdozlite" / "ctdozlite-0.1.8.exe"
    binary.parent.mkdir()
    binary.write_bytes(b"fixture")
    from app.connectors import ctdozlite_supervisor as _sup

    def _refused(*_a, **_kw):
        raise ConnectionRefusedError("offline test port free")

    monkeypatch.setattr(_sup.socket, "create_connection", _refused)
    launches = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))
    with pytest.raises(ctdozlite.NativeError):
        ctdozlite.start(17890)
    assert not launches
    monkeypatch.setattr(ctdozlite, "SHA256", hashlib.sha256(b"fixture").hexdigest())
    for port in (17890, 17891):
        ctdozlite.start(port)
        argv, kw = launches[-1]
        assert kw["env"]["CTDOZLITE_API_TOKEN"] == ctdozlite._token(port)
        assert "ADMIN_API_TOKEN" not in kw["env"] and ctdozlite._token(port) not in argv
        assert (kw["cwd"] / "api.key").read_text("ascii").startswith("enc:")
        assert argv == [str(binary), "--gui", "--api-port", str(port), "--data-dir", str(kw["cwd"])]
    assert ctdozlite._token(17890) != ctdozlite._token(17891)


def test_desk_push_and_rest_poll_share_receipt(native, db_session, api_client, admin_headers):
    body = {"uin":"111", "messages":[{
        "threadId":"222", "threadType":1, "msgId":"10222", "msgType":"chat.photo",
        "senderId":"555", "senderName":"An", "imageUrl":"https://photo.zdn.vn/a.jpg", "replyToId":"10220",
    }]}
    res = api_client.post("/api/desk/v1/zalo/events", json=body, headers=admin_headers)
    assert res.json()["imported_messages"] == 1
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=native["id"], history=True)["imported_messages"] == 1
    assert db_session.query(Message).count() == 2
    msg = db_session.query(Message).filter_by(external_msg_id="10222").one()
    data = api_client.get(f"/api/desk/v1/threads/{msg.conversation_id}/messages", headers=admin_headers).json()
    assert data["conversation"]["peer_kind"] == "GROUP"
    assert data["conversation"]["member_count"] == 25
    assert data["conversation"]["avatar_url"] == "https://s120-ava-talk.zadn.vn/group/1.jpg"
    web = api_client.get(f"/api/chat/{msg.conversation_id}/messages", headers=admin_headers).json()
    assert web["conversation"]["member_count"] == 25
    assert web["conversation"]["peer_display_name"] == "Nhóm A"
    media = data["messages"][0]
    assert media["sender_id"] == "555" and media["caption_text"] == ""
    assert media["media_urls"] == ["https://photo.zdn.vn/a.jpg"] and media["reply_to"] == "10220"
    historical = db_session.query(Message).filter_by(external_msg_id="10333").one()
    assert json.loads(db_session.get(MessageContent, historical.id).metadata_json)["is_historical"]
    assert db_session.query(Task).count() == 0


# ---------------------------------------------------------------------------
# ctdozlite v0.2.0-beta (v2 APIs) regression & safety coverage
# ---------------------------------------------------------------------------


def _make_png_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (12, 12), color=(245, 158, 11)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def native_v2(monkeypatch, db_session, tmp_path):
    from app.autosale import inbox_pro
    from app.config import settings
    from app.connectors import zalo_sent_ledger

    media_cache = tmp_path / "media_cache"
    spec_cards = tmp_path / "spec_cards"
    media_library = tmp_path / "media_library"
    connectors_state = tmp_path / "connectors_state"
    profiles_dir = tmp_path / "profiles"
    brains_dir = tmp_path / "brains"
    outside_dir = tmp_path / "outside"
    for d in (media_cache, spec_cards, media_library, connectors_state, profiles_dir, brains_dir, outside_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "media_cache_dir", str(media_cache))
    monkeypatch.setattr(settings, "spec_cards_dir", str(spec_cards))
    monkeypatch.setattr(settings, "connectors_state_dir", str(connectors_state))
    monkeypatch.setattr(settings, "profiles_base_dir", str(profiles_dir))
    monkeypatch.setattr(settings, "brains_dir", str(brains_dir))
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_library.resolve())
    zalo_sent_ledger.clear()

    state = {
        "uid": "111",
        "version": "0.2.0-beta",
        "sent": [],
        "sent_files": [],
        "read_calls": [],
        "unread_calls": [],
        "http_calls": [],
        "receipt": "1234567",
        "file_receipt": "7654321",
        "file_status": 200,
        "file_error": "",
        "read_status": 200,
        "unread_payload": None,
        "threads": [
            {"id": "222", "is_group": True, "name": "Nhóm A"},
            {"id": "333", "is_group": False, "name": "Khách"},
        ],
        "dirs": {
            "media_cache": media_cache,
            "spec_cards": spec_cards,
            "media_library": media_library,
            "connectors_state": connectors_state,
            "profiles": profiles_dir,
            "brains": brains_dir,
            "outside": outside_dir,
        },
    }
    ts = int(utcnow().timestamp() * 1000)

    def handle(req):
        assert req.url.host == "127.0.0.1" and req.url.port == 17890
        assert req.headers["Authorization"] == "Bearer test-only"
        path = req.url.path
        state["http_calls"].append((req.method, path))
        if path == "/api/v1/status":
            status_body = {
                "ok": True, "app": "ctdozlite", "logged_in": True,
                "uin": state["uid"], "display_name": "Test v2",
            }
            if state["version"] is not None:
                status_body["version"] = state["version"]
            return httpx.Response(200, json=status_body)
        if path == "/api/v1/threads":
            if state.get("paged"):
                start = int(req.url.params.get("offset", 0))
                end = start + int(req.url.params["limit"])
                return httpx.Response(200, json={"threads": state["threads"][start:end],
                                                 "offset": start, "total": len(state["threads"])})
            return httpx.Response(200, json={"threads": state["threads"]})
        if path.endswith("/messages"):
            tid = path.split("/")[-2]
            return httpx.Response(200, json={"thread_id": tid, "messages": [{
                "thread_id": tid, "ts": ts, "msg_id": "10" + tid, "text": "Chào",
                "sender_id": "555", "sender_name": "An", "is_outgoing": tid == "333",
                "msg_type": "webchat",
            }]})
        if path == "/api/v1/messages/send" and req.method == "POST":
            body = json.loads(req.content)
            state["sent"].append(body)
            return httpx.Response(200, json={
                "ok": True, "to_id": body["to_id"],
                "response": {"error_code": 0, "data": {"msgId": state["receipt"]}},
            })
        if path == "/api/v1/messages/send-file" and req.method == "POST":
            body = json.loads(req.content)
            state["sent_files"].append(body)
            if state["file_receipt"] == "timeout":
                raise httpx.ReadTimeout("lost file response")
            if state["file_status"] != 200:
                return httpx.Response(state["file_status"], json={"error": state["file_error"]})
            return httpx.Response(200, json={
                "ok": True, "to_id": body["to_id"], "file_name": "img.png",
                "response": {"error_code": 0, "data": {"msgId": state["file_receipt"]}},
            })
        if path.startswith("/api/v1/threads/") and path.endswith("/read") and req.method == "POST":
            tid = path.split("/")[-2]
            body = json.loads(req.content)
            state["read_calls"].append((tid, body))
            if state["read_status"] != 200:
                return httpx.Response(state["read_status"], json={"error": "read failed"})
            return httpx.Response(200, json={
                "ok": True, "thread_id": tid, "msg_id": body.get("msg_id") or "10" + tid,
                "is_group": bool(body.get("is_group", False)), "seen_receipt_sent": True,
            })
        if path == "/api/v1/unread" and req.method == "GET":
            state["unread_calls"].append(req.url.params.get("limit"))
            if state["unread_payload"] is not None:
                return httpx.Response(200, json=state["unread_payload"])
            return httpx.Response(200, json={
                "ok": True, "total_unread": 3,
                "threads": [{"thread_id": "222", "unread_count": 3}],
            })
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    monkeypatch.setattr(ctdozlite, "_client", lambda port: httpx.Client(
        base_url=f"http://127.0.0.1:{port}/api/v1/", headers={"Authorization": "Bearer test-only"},
        transport=httpx.MockTransport(handle),
    ))
    state["id"] = ctdozlite.bind(db_session, 17890, readonly=False)
    try:
        yield state
    finally:
        zalo_sent_ledger.clear()


def test_poll_rotates_beyond_first_page(native_v2, db_session):
    conn = db_session.get(ExternalConnection, native_v2["id"])
    native_v2.update(paged=True, threads=[{"id": str(1000 + n), "is_group": False} for n in range(507)])
    conn.meta_json = json.dumps(dict(json.loads(conn.meta_json), offset=492))
    first = ctdozlite.poll_messages(conn)
    assert json.loads(conn.meta_json)["offset"] == 500
    assert "1499" in {m["threadId"] for m in first["messages"]}
    second = ctdozlite.poll_messages(conn)
    assert {"1000", "1500", "1506"} <= {m["threadId"] for m in second["messages"]}
    assert json.loads(conn.meta_json)["offset"] == 0


def test_v2_version_parsing_and_poll_updates_meta(native_v2, db_session):
    assert ctdozlite.parse_version_tuple(None) is None
    assert ctdozlite.parse_version_tuple("") is None
    assert ctdozlite.parse_version_tuple("bad") is None
    assert ctdozlite.parse_version_tuple("0.1.8") == (0, 1, 8)
    assert ctdozlite.parse_version_tuple("0.2.0-beta") == (0, 2, 0)
    assert ctdozlite.parse_version_tuple("v0.3.1+build.4") == (0, 3, 1)

    assert ctdozlite.supports_v2_api(None) is False
    assert ctdozlite.supports_v2_api({}) is False
    assert ctdozlite.supports_v2_api({"supports_v2_api": True}) is False
    assert ctdozlite.supports_v2_api({"api_version": "0.1.8", "supports_v2_api": True}) is False
    assert ctdozlite.supports_v2_api({"api_version": "0.2.0-beta", "supports_v2_api": False}) is False
    assert ctdozlite.supports_v2_api({"api_version": "0.2.0-beta"}) is True
    assert ctdozlite.supports_v2_api({"api_version": "0.2.0", "supports_v2_api": True}) is True
    assert ctdozlite.supports_v2_api({"api_version": "0.3.0", "supports_v2_api": True}) is True

    conn = db_session.get(ExternalConnection, native_v2["id"])
    meta = json.loads(conn.meta_json)
    assert meta["api_version"] == "0.2.0-beta" and meta["supports_v2_api"] is True
    assert ctdozlite.supports_v2_api(conn) is True

    # Non-ctdozlite connector type fails closed even with v0.2.0 metadata
    wrong_conn = ExternalConnection(
        id="conn_wrong", connector_type="zalo_personal", meta_json=json.dumps({"api_version": "0.2.0", "supports_v2_api": True}),
    )
    assert ctdozlite.supports_v2_api(wrong_conn) is False

    # poll_messages updates version on downgrade and upgrade while preserving offset
    native_v2["threads"] = [{"id": str(1000 + i), "is_group": False, "name": f"T{i}"} for i in range(15)]
    native_v2["version"] = "0.1.8"
    assert ctdozlite.poll_messages(conn, history=False)["ok"] is True
    meta_down = json.loads(conn.meta_json)
    assert meta_down["api_version"] == "0.1.8" and meta_down["supports_v2_api"] is False
    assert meta_down["offset"] == 12
    assert ctdozlite.supports_v2_api(conn) is False

    native_v2["version"] = "0.2.0"
    assert ctdozlite.poll_messages(conn, history=False)["ok"] is True
    meta_up = json.loads(conn.meta_json)
    assert meta_up["api_version"] == "0.2.0" and meta_up["supports_v2_api"] is True
    assert meta_up["offset"] == 9


def test_allowed_file_roots_and_fork_launcher_env(monkeypatch, tmp_path):
    import os

    from app.autosale import inbox_pro
    from app.config import REPO_ROOT, settings

    media_cache = tmp_path / "media_cache"
    spec_cards = tmp_path / "spec_cards"
    media_library = tmp_path / "media_library"
    connectors_state = tmp_path / "connectors_state"
    profiles_dir = tmp_path / "profiles"
    brains_dir = tmp_path / "brains"

    monkeypatch.setattr(settings, "media_cache_dir", str(media_cache))
    monkeypatch.setattr(settings, "spec_cards_dir", str(spec_cards))
    monkeypatch.setattr(settings, "connectors_state_dir", str(connectors_state))
    monkeypatch.setattr(settings, "profiles_base_dir", str(profiles_dir))
    monkeypatch.setattr(settings, "brains_dir", str(brains_dir))
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_library.resolve())

    roots = ctdozlite.allowed_file_roots()
    assert roots == [media_cache.resolve(), spec_cards.resolve(), media_library.resolve()]
    for forbidden in (connectors_state, profiles_dir, brains_dir, REPO_ROOT, REPO_ROOT / "data", connectors_state / "ctdozlite" / "17890"):
        assert forbidden.resolve(strict=False) not in roots

    # Pointing a media root at a secret/state dir or REPO_ROOT must be excluded
    monkeypatch.setattr(settings, "media_cache_dir", str(connectors_state / "ctdozlite" / "17890"))
    monkeypatch.setattr(settings, "spec_cards_dir", str(REPO_ROOT))
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", profiles_dir.resolve())
    assert ctdozlite.allowed_file_roots() == []

    if os.name == "nt":
        monkeypatch.setattr(settings, "media_cache_dir", str(media_cache))
        monkeypatch.setattr(settings, "spec_cards_dir", str(spec_cards))
        monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_library.resolve())
        monkeypatch.setattr(settings, "offline_test_mode", False)
        fake_fork = tmp_path / "ctdozlite.exe"
        fake_fork.write_bytes(b"desk-fork")
        monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_fork,))
        from app.connectors import ctdozlite_supervisor as _sup

        def _refused(*_a, **_kw):
            raise ConnectionRefusedError("offline test port free")

        monkeypatch.setattr(_sup.socket, "create_connection", _refused)
        launches = []
        monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))
        ctdozlite.start(17890)
        _argv, kw = launches[-1]
        env_roots = kw["env"]["CTDOZLITE_MCP_FILE_ROOTS"].split(os.pathsep)
        assert env_roots == [str(media_cache.resolve()), str(spec_cards.resolve()), str(media_library.resolve())]
        assert str(connectors_state.resolve()) not in kw["env"]["CTDOZLITE_MCP_FILE_ROOTS"]
        assert str(kw["cwd"].resolve()) not in kw["env"]["CTDOZLITE_MCP_FILE_ROOTS"]


def test_v2_capabilities_and_quote_still_422(native_v2, api_client, admin_headers, db_session):
    cid = native_v2["id"]
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    msg = db_session.query(Message).filter_by(conversation_id=conv.id).first()

    desk_detail = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()
    caps = desk_detail["conversation"]["capabilities"]
    assert caps["send_text"] is True
    assert caps["send_media"] is True
    assert caps["spec_card"] is True
    assert caps["read_receipt"] is True
    assert caps["quote"] is False

    ops_detail = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
    assert ops_detail["conversation"]["ctdozlite_mode"] == "text"
    assert ops_detail["conversation"]["ctdozlite_v2"] is True

    # reply_to_id must still return 422 on both Desk and Ops endpoints
    assert api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "quote", "reply_to_id": msg.id},
    ).status_code == 422
    assert api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers=admin_headers,
        data={"csrf_token": _csrf(api_client, admin_headers), "reply_text": "quote", "reply_to_id": msg.id},
    ).status_code == 422

    # Downgrade metadata to v0.1.8: media/spec_card/read_receipt revert to False and media returns 422
    conn = db_session.get(ExternalConnection, cid)
    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.1.8", "supports_v2_api": False})
    db_session.commit()
    legacy_caps = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]["capabilities"]
    assert legacy_caps["send_media"] is False
    assert legacy_caps["spec_card"] is False
    assert legacy_caps["read_receipt"] is False
    assert api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()["conversation"]["ctdozlite_v2"] is False
    assert api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers=admin_headers,
        data={"csrf_token": _csrf(api_client, admin_headers), "reply_text": "test", "media_asset_ids_csv": "med_1"},
    ).status_code == 422
    assert api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "test", "media_asset_ids": ["med_1"]},
    ).status_code == 422


def test_v2_dispatch_file_happy_paths_spec_card_and_ledger(native_v2, api_client, admin_headers, db_session, monkeypatch):
    from pathlib import Path

    from app.api.state import catalog_adapter
    from app.catalog.adapter import CatalogItem, CatalogSnapshot, CatalogStatus
    from app.connectors import zalo_sent_ledger

    cid = native_v2["id"]
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    conn = db_session.get(ExternalConnection, cid)
    worker = AccountWorkerOrchestrator(catalog_adapter=catalog_adapter)

    up = api_client.post("/api/desk/v1/media/upload", headers=admin_headers, content=_make_png_bytes())
    assert up.status_code == 200, up.text
    asset_id = up.json()["id"]

    # 1. Image-only via Desk /send
    r_img = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "", "media_asset_ids": [asset_id], "client_request_id": "v2_img_only"},
    )
    assert r_img.status_code == 200, r_img.text
    t_img = r_img.json()["created_task_id"]
    worker.run_account_tick(db_session, account_id=conv.account_id, only_task_id=t_img)
    assert db_session.get(Task, t_img).status == "SUCCEEDED"
    assert native_v2["sent"] == [] and len(native_v2["sent_files"]) == 1
    assert native_v2["sent_files"][0]["to_id"] == "222" and native_v2["sent_files"][0]["is_group"] is True

    # 2. Text + image via /api/chat/{id}/human-reply
    native_v2["receipt"] = "1234568"
    native_v2["file_receipt"] = "7654322"
    r_both = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        headers={**admin_headers, "Accept": "application/json"},
        data={"csrf_token": _csrf(api_client, admin_headers), "reply_text": "Gửi anh ảnh máy", "media_asset_ids_csv": asset_id},
    )
    assert r_both.status_code == 200, r_both.text
    t_both = r_both.json()["created_task_id"]
    worker.run_account_tick(db_session, account_id=conv.account_id, only_task_id=t_both)
    assert db_session.get(Task, t_both).status == "SUCCEEDED"
    assert len(native_v2["sent"]) == 1 and len(native_v2["sent_files"]) == 2

    # 3. Spec-Card via Desk /send-spec-card
    native_v2["receipt"] = "1234569"
    native_v2["file_receipt"] = "7654323"
    in_stock = CatalogItem(
        sku="TP-T14-V2",
        model_name="ThinkPad T14 Gen 3",
        specs_summary="i5-1245U / 16GB / 512GB",
        status=CatalogStatus.CON_HANG.value,
        price_vnd=14500000,
    )
    snap = CatalogSnapshot(
        items_by_sku={"TP-T14-V2": in_stock},
        warnings=[],
        fetched_at=utcnow(),
        snapshot_version="v_test_v2",
        policy_version=ctdozlite.settings.current_policy_version,
    )
    monkeypatch.setattr(catalog_adapter, "_snapshot", snap)
    monkeypatch.setattr(catalog_adapter, "_last_refresh_error", None)
    monkeypatch.setattr(catalog_adapter, "get_snapshot", lambda now=None, force_refresh=False: snap)
    monkeypatch.setattr(catalog_adapter, "prepare_snapshot", lambda now=None, force_refresh=False: snap)
    r_card = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send-spec-card",
        headers=admin_headers,
        json={"sku": "TP-T14-V2", "persona_id": "sale_1", "client_request_id": "v2_spec_card"},
    )
    assert r_card.status_code == 200, r_card.text
    assert r_card.json()["price_vnd"] == 14500000
    t_card = r_card.json()["created_task_id"]
    worker.run_account_tick(db_session, account_id=conv.account_id, only_task_id=t_card)
    assert db_session.get(Task, t_card).status == "SUCCEEDED"
    assert len(native_v2["sent_files"]) == 3
    sent_card_path = Path(native_v2["sent_files"][2]["file_path"])
    assert sent_card_path.is_file() and sent_card_path.is_relative_to(native_v2["dirs"]["media_library"].resolve())

    # 4. Direct dispatch_file records msgId & media count in zalo_sent_ledger
    zalo_sent_ledger.clear()
    direct_img = native_v2["dirs"]["spec_cards"] / "direct_card.png"
    direct_img.write_bytes(_make_png_bytes())
    native_v2["file_receipt"] = "987654321"
    res = ctdozlite.dispatch_file(db_session, conn, conv, direct_img, caption="Bảng giá chuẩn", origin="HUMAN")
    assert res == {"ok": True, "message_id": "987654321"}
    assert native_v2["sent_files"][-1]["caption"] == "Bảng giá chuẩn"
    echo = zalo_sent_ledger.take(conn.id, "222", message_id="987654321", is_media=True)
    assert echo is not None and echo["origin"] == "HUMAN"


def test_v2_dispatch_file_pre_http_rejections(native_v2, db_session, monkeypatch):
    from pathlib import Path

    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=native_v2["id"])["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{native_v2['id']}:222").one()
    conn = db_session.get(ExternalConnection, native_v2["id"])
    outside = native_v2["dirs"]["outside"] / "secret.png"
    outside.write_bytes(_make_png_bytes())
    assert ctdozlite.dispatch_file(db_session, conn, conv, outside) == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}

    # Empty 0-byte file
    empty = native_v2["dirs"]["media_cache"] / "empty.png"
    empty.write_bytes(b"")
    assert ctdozlite.dispatch_file(db_session, conn, conv, empty) == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}

    # Windows ADS path
    good = native_v2["dirs"]["media_cache"] / "good.png"
    good.write_bytes(_make_png_bytes())
    assert ctdozlite.dispatch_file(db_session, conn, conv, f"{good}:ads") == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}

    # Sensitive filenames inside allowed root
    for bad_name in (
        "session.json", "session.json.bak", "app_settings.json", "my_cookie.png",
        "session_vault.png", "store.db", "store.db-wal", "x.sqlite", "k.pem", "k.key",
        "k.pfx", "k.p12", "app.log",
    ):
        bad_file = native_v2["dirs"]["media_cache"] / bad_name
        bad_file.write_bytes(b"sensitive")
        assert ctdozlite.dispatch_file(db_session, conn, conv, bad_file) == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}, bad_name

    # Real symlink escape when OS allows creating symlinks
    link_path = native_v2["dirs"]["media_cache"] / "escape_link.png"
    try:
        link_path.symlink_to(outside)
    except OSError:
        pass
    else:
        assert ctdozlite.dispatch_file(db_session, conn, conv, link_path) == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}

    # Deterministic symlink-escape simulation (works on Windows without symlink privilege)
    orig_resolve = Path.resolve
    sym_target = native_v2["dirs"]["media_cache"] / "fake_symlink.png"
    sym_target.write_bytes(_make_png_bytes())

    def fake_resolve(self, strict=False):
        if self == sym_target:
            return orig_resolve(outside, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    assert ctdozlite.dispatch_file(db_session, conn, conv, sym_target) == {"ok": False, "error": "CTDOZLITE_INVALID_FILE"}
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    # Legacy v0.1.8 connection rejected before HTTP
    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.1.8", "supports_v2_api": False})
    db_session.commit()
    assert ctdozlite.dispatch_file(db_session, conn, conv, good) == {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}
    assert native_v2["sent_files"] == []


@pytest.mark.parametrize(("status_code", "err_text", "file_receipt", "expected_task_status", "expected_err", "expect_ledger_kept"), [
    (400, "Tệp nằm ngoài thư mục được phép gửi (CTDOZLITE_MCP_FILE_ROOTS)", "7654321", "FAILED", "CTDOZLITE_FILE_REJECTED", False),
    (400, "server error 500: upload failed", "7654321", "UNCERTAIN", "CTDOZLITE_FILE_UNCONFIRMED", True),
    (502, "gateway error", "7654321", "UNCERTAIN", "CTDOZLITE_FILE_UNCONFIRMED", True),
    (200, "", "timeout", "UNCERTAIN", "CTDOZLITE_FILE_UNCONFIRMED", True),
    (200, "", None, "UNCERTAIN", "CTDOZLITE_FILE_UNCONFIRMED", True),
    (200, "", "0", "UNCERTAIN", "CTDOZLITE_FILE_UNCONFIRMED", True),
])
def test_v2_dispatch_file_http_errors_and_single_attempt(
    native_v2, api_client, admin_headers, db_session, status_code, err_text, file_receipt, expected_task_status, expected_err, expect_ledger_kept,
):
    from app.connectors import zalo_sent_ledger

    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=native_v2["id"])["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{native_v2['id']}:222").one()
    conn = db_session.get(ExternalConnection, native_v2["id"])

    # Direct check confirms ledger forget vs preserve
    direct_img = native_v2["dirs"]["media_cache"] / "err_check.png"
    direct_img.write_bytes(_make_png_bytes())
    native_v2["file_status"] = status_code
    native_v2["file_error"] = err_text
    native_v2["file_receipt"] = file_receipt
    zalo_sent_ledger.clear()
    direct_res = ctdozlite.dispatch_file(db_session, conn, conv, direct_img)
    assert direct_res["ok"] is False and direct_res["error"] == expected_err
    assert bool(direct_res.get("uncertain")) is expect_ledger_kept
    assert (zalo_sent_ledger.pending_count() > 0) is expect_ledger_kept

    # Worker single-attempt invariant for image-only task
    native_v2["sent_files"].clear()
    up = api_client.post("/api/desk/v1/media/upload", headers=admin_headers, content=_make_png_bytes())
    asset_id = up.json()["id"]
    r_send = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "", "media_asset_ids": [asset_id], "client_request_id": f"err_{status_code}_{str(file_receipt)}"},
    )
    tid = r_send.json()["created_task_id"]
    worker = AccountWorkerOrchestrator()
    for _ in range(2):
        worker.run_account_tick(db_session, account_id=conv.account_id)
    task = db_session.get(Task, tid)
    assert task.status == expected_task_status, task.error_message
    assert len(native_v2["sent_files"]) == 1


def test_v2_partial_send_records_sent_text_and_marks_uncertain(native_v2, api_client, admin_headers, db_session):
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=native_v2["id"])["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{native_v2['id']}:222").one()
    up = api_client.post("/api/desk/v1/media/upload", headers=admin_headers, content=_make_png_bytes())
    asset_id = up.json()["id"]
    native_v2["file_status"] = 400
    native_v2["file_error"] = "server error 500: attachment failed"
    r_send = api_client.post(
        f"/api/desk/v1/threads/{conv.id}/send",
        headers=admin_headers,
        json={"text": "Tin chữ đi trước", "media_asset_ids": [asset_id], "client_request_id": "v2_partial_1"},
    )
    tid = r_send.json()["created_task_id"]
    AccountWorkerOrchestrator().run_account_tick(db_session, account_id=conv.account_id, only_task_id=tid)
    task = db_session.get(Task, tid)
    assert task.status == "UNCERTAIN"
    saved = json.loads(task.payload_json)
    assert saved["sent_meta_message_ids"] == ["1234567"]
    assert saved["partial_sent_count"] == 1
    assert len(native_v2["sent"]) == 1 and len(native_v2["sent_files"]) == 1


def test_v2_dispatch_file_safety_blocks(native_v2, db_session):
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=native_v2["id"])["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{native_v2['id']}:222").one()
    conn = db_session.get(ExternalConnection, native_v2["id"])
    acc = db_session.get(Account, conv.account_id)
    img = native_v2["dirs"]["media_cache"] / "safe.png"
    img.write_bytes(_make_png_bytes())

    conn.enabled = False
    db_session.commit()
    assert ctdozlite.dispatch_file(db_session, conn, conv, img)["error"] == "CTDOZLITE_SEND_BLOCKED"
    conn.enabled = True
    db_session.commit()

    acc.stop_flag = True
    db_session.commit()
    assert ctdozlite.dispatch_file(db_session, conn, conv, img)["error"] == "CTDOZLITE_SEND_BLOCKED"
    acc.stop_flag = False
    db_session.commit()

    set_stop_all(db_session, enabled=True, actor="test")
    assert ctdozlite.dispatch_file(db_session, conn, conv, img)["error"] == "CTDOZLITE_SEND_BLOCKED"
    set_stop_all(db_session, enabled=False, actor="test")

    native_v2["uid"] = "999"
    assert ctdozlite.dispatch_file(db_session, conn, conv, img)["error"] == "CTDOZLITE_WRONG_UIN"
    assert native_v2["sent_files"] == []


def test_v2_mark_read_and_desk_best_effort_sync(native_v2, api_client, admin_headers, db_session):
    from app.autosale.inbox_pro import mark_conversation_unread

    cid = native_v2["id"]
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    conn = db_session.get(ExternalConnection, cid)
    acc = db_session.get(Account, conv.account_id)

    ok_res = ctdozlite.mark_read(db_session, conn, conv, msg_id="10222")
    assert ok_res == {"ok": True, "thread_id": "222", "msg_id": "10222", "is_group": True, "seen_receipt_sent": True}
    assert native_v2["read_calls"][-1] == ("222", {"is_group": True, "msg_id": "10222"})

    # Non-numeric msg_id is omitted rather than failing or injecting junk
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="not_a_num")["ok"] is True
    assert native_v2["read_calls"][-1] == ("222", {"is_group": True})

    # Safety blocks
    acc.stop_flag = True
    db_session.commit()
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222")["ok"] is False
    acc.stop_flag = False
    db_session.commit()

    set_stop_all(db_session, enabled=True, actor="test")
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222")["ok"] is False
    set_stop_all(db_session, enabled=False, actor="test")

    native_v2["uid"] = "999"
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222")["ok"] is False
    native_v2["uid"] = "111"

    # Desk /read happy path syncs read receipt
    mark_conversation_unread(db_session, conv.id, commit=True)
    d1 = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    r1 = api_client.post(f"/api/desk/v1/threads/{conv.id}/read", headers=admin_headers, json={
        "expected_context_version": d1["context_version"],
        "expected_unread_version": d1["unread_version"],
        "last_seen_message_id": d1["last_message_id"],
    })
    assert r1.status_code == 200 and r1.json()["provider_read_synced"] is True

    # Desk /read still succeeds in Bridge DB if ctdozlite returns 502
    native_v2["read_status"] = 502
    mark_conversation_unread(db_session, conv.id, commit=True)
    d2 = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    r2 = api_client.post(f"/api/desk/v1/threads/{conv.id}/read", headers=admin_headers, json={
        "expected_context_version": d2["context_version"],
        "expected_unread_version": d2["unread_version"],
        "last_seen_message_id": d2["last_message_id"],
    })
    assert r2.status_code == 200 and r2.json()["provider_read_synced"] is False
    d2_after = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    assert d2_after["is_unread"] is False

    # Legacy v0.1.8 skips provider read sync cleanly
    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.1.8", "supports_v2_api": False})
    db_session.commit()
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222")["error"] == "CTDOZLITE_V2_REQUIRED"


def test_v2_list_unread(native_v2, db_session):
    conn = db_session.get(ExternalConnection, native_v2["id"])
    res = ctdozlite.list_unread(conn, limit=0)
    assert res == {"ok": True, "total_unread": 3, "threads": [{"thread_id": "222", "unread_count": 3}]}
    assert native_v2["unread_calls"][-1] == "1"

    assert ctdozlite.list_unread(conn, limit=999)["ok"] is True
    assert native_v2["unread_calls"][-1] == "500"

    native_v2["unread_payload"] = {"ok": True, "total_unread": "bad", "threads": []}
    assert ctdozlite.list_unread(conn) == {"ok": False, "error": "CTDOZLITE_LIST_UNREAD_FAILED"}

    native_v2["unread_payload"] = {"ok": True, "total_unread": True, "threads": []}
    assert ctdozlite.list_unread(conn) == {"ok": False, "error": "CTDOZLITE_LIST_UNREAD_FAILED"}

    native_v2["unread_payload"] = None
    native_v2["uid"] = "999"
    assert ctdozlite.list_unread(conn) == {"ok": False, "error": "CTDOZLITE_LIST_UNREAD_FAILED"}
    native_v2["uid"] = "111"

    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.1.8", "supports_v2_api": False})
    db_session.commit()
    assert ctdozlite.list_unread(conn) == {"ok": False, "error": "CTDOZLITE_V2_REQUIRED"}


def test_v2_sync_zalo_messages_persists_version_upgrade_and_downgrade(native_v2, db_session):
    cid = native_v2["id"]
    conn = db_session.get(ExternalConnection, cid)
    conn.meta_json = json.dumps({"api_port": 17890, "api_version": "0.1.8", "supports_v2_api": False})
    db_session.commit()

    # Initial sync on legacy v0.1.8 stays v0.1.8 / False in DB
    native_v2["version"] = "0.1.8"
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    db_session.expire_all()
    meta = json.loads(db_session.get(ExternalConnection, cid).meta_json)
    assert meta["api_version"] == "0.1.8" and meta["supports_v2_api"] is False

    # Upgrade via sync_zalo_messages_to_inbox persists across db.refresh(with_for_update=True)
    native_v2["version"] = "0.2.0-beta"
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    db_session.expire_all()
    meta_up = json.loads(db_session.get(ExternalConnection, cid).meta_json)
    assert meta_up["api_version"] == "0.2.0-beta" and meta_up["supports_v2_api"] is True

    # Downgrade to v0.1.8 persists across db.refresh
    native_v2["version"] = "0.1.8"
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    db_session.expire_all()
    meta_down = json.loads(db_session.get(ExternalConnection, cid).meta_json)
    assert meta_down["api_version"] == "0.1.8" and meta_down["supports_v2_api"] is False

    # Re-upgrade then remove version field from /status -> persists empty api_version & False
    native_v2["version"] = "0.2.0-beta"
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    db_session.expire_all()
    assert json.loads(db_session.get(ExternalConnection, cid).meta_json)["supports_v2_api"] is True

    native_v2["version"] = None
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"] is True
    db_session.expire_all()
    meta_missing = json.loads(db_session.get(ExternalConnection, cid).meta_json)
    assert meta_missing["api_version"] == "" and meta_missing["supports_v2_api"] is False


def test_v2_readonly_blocks_mark_read_and_read_receipt(native_v2, api_client, admin_headers, db_session):
    from app.autosale.inbox_pro import mark_conversation_unread

    cid = native_v2["id"]
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()
    conn = db_session.get(ExternalConnection, cid)
    conn.enabled = False
    db_session.commit()

    # Disabled v2 reports capabilities.read_receipt == False
    detail = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    assert detail["capabilities"]["read_receipt"] is False

    # Desk /read marks Bridge DB read WITHOUT calling ctdozlite HTTP
    mark_conversation_unread(db_session, conv.id, commit=True)
    d_unread = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    native_v2["http_calls"].clear()
    native_v2["read_calls"].clear()
    res = api_client.post(f"/api/desk/v1/threads/{conv.id}/read", headers=admin_headers, json={
        "expected_context_version": d_unread["context_version"],
        "expected_unread_version": d_unread["unread_version"],
        "last_seen_message_id": d_unread["last_message_id"],
    })
    assert res.status_code == 200 and res.json()["provider_read_synced"] is False
    assert native_v2["http_calls"] == [] and native_v2["read_calls"] == []
    d_after = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=admin_headers).json()["conversation"]
    assert d_after["is_unread"] is False

    # Direct ctdozlite.mark_read refuses disabled connection without HTTP call
    assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222") == {"ok": False, "error": "CTDOZLITE_READ_BLOCKED"}
    assert native_v2["http_calls"] == []


def test_v2_invalid_native_thread_ids_rejected_pre_http(native_v2, db_session):
    conn = db_session.get(ExternalConnection, native_v2["id"])
    img = native_v2["dirs"]["media_cache"] / "valid_tid_test.png"
    img.write_bytes(_make_png_bytes())

    for idx, bad_tid in enumerate(("group_222", "../222")):
        conv = Conversation(
            id=f"conv_bad_tid_{idx}",
            channel_type="ZALO",
            account_id=conn.account_id,
            external_thread_id=f"zalo:{conn.id}:{bad_tid}",
            customer_name="Bad TID",
            created_at=utcnow(),
        )
        ctx = ConversationContext(
            conversation_id=conv.id,
            provider="ctdozlite",
            peer_kind="PERSON",
            native_thread_id=bad_tid,
        )
        db_session.add_all([conv, ctx])
        db_session.commit()
        native_v2["http_calls"].clear()
        assert ctdozlite.dispatch_file(db_session, conn, conv, img) == {
            "ok": False,
            "error": "CTDOZLITE_INVALID_TARGET_OR_TEXT",
        }
        assert ctdozlite.mark_read(db_session, conn, conv, msg_id="10222") == {
            "ok": False,
            "error": "CTDOZLITE_INVALID_TARGET",
        }
        assert native_v2["http_calls"] == []


# ---------------------------------------------------------------------------
# Stage 4A regression tests: bind auto-activate, window focus, human dispatch
# ---------------------------------------------------------------------------


def test_bind_activates_paused_account_only_when_enabled_and_not_stopped(native, db_session):
    from app.core.models import AccountStatus

    conn = db_session.get(ExternalConnection, native["id"])
    acc = db_session.get(Account, conn.account_id)

    # 1. Existing enabled connection with PAUSED account (stop_flag=False) -> auto-ACTIVE on bind
    acc.status = AccountStatus.PAUSED.value
    acc.stop_flag = False
    conn.enabled = True
    db_session.commit()
    assert ctdozlite.bind(db_session, 17890, readonly=False) == conn.id
    db_session.refresh(acc)
    assert acc.status == AccountStatus.ACTIVE.value

    # 2. Existing enabled connection with PAUSED account AND stop_flag=True -> stays PAUSED
    acc.status = AccountStatus.PAUSED.value
    acc.stop_flag = True
    db_session.commit()
    assert ctdozlite.bind(db_session, 17890, readonly=False) == conn.id
    db_session.refresh(acc)
    assert acc.status == AccountStatus.PAUSED.value

    # 3. Disabled connection migration (enabled=False, stop_flag=False) -> stays PAUSED
    acc.stop_flag = False
    conn.enabled = False
    db_session.commit()
    assert ctdozlite.bind(db_session, 17890, readonly=True) == conn.id
    db_session.refresh(acc)
    assert acc.status == AccountStatus.PAUSED.value
    assert conn.enabled is False

    # 4. Initial bind of a pre-existing PAUSED Zalo account (no ExternalConnection yet) -> auto-ACTIVE
    db_session.delete(conn)
    db_session.commit()
    acc.status = AccountStatus.PAUSED.value
    acc.stop_flag = False
    db_session.commit()
    new_conn_id = ctdozlite.bind(db_session, 17890, readonly=False)
    assert new_conn_id == conn.id
    db_session.refresh(acc)
    assert acc.status == AccountStatus.ACTIVE.value


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-only WindowsPath/Win32 ctdozlite desktop window focus test; runs on Windows CI",
)
def test_start_focuses_existing_window_and_routes_flash_message(
    monkeypatch, tmp_path, api_client, admin_headers,
):
    from urllib.parse import unquote

    monkeypatch.setattr(ctdozlite.settings, "connectors_state_dir", str(tmp_path))
    monkeypatch.setattr(ctdozlite.settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite.os, "name", "nt")

    from app.connectors import ctdozlite_supervisor as _sup

    def _refused(*_a, **_kw):
        raise ConnectionRefusedError("offline test port free")

    monkeypatch.setattr(_sup.socket, "create_connection", _refused)
    launches = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))
    monkeypatch.setattr(ctdozlite, "_focus_existing_ctdozlite_window", lambda port: port == 17890)
    assert ctdozlite.start(17890) is False
    assert launches == []

    # Routes flash message distinguishes already-running focus vs fresh launch
    csrf = _csrf(api_client, admin_headers)
    monkeypatch.setattr(ctdozlite, "start", lambda port: False)
    r_focus = api_client.post(
        "/api/connections/ctdozlite",
        headers=admin_headers,
        data={"action": "start", "port": 17890, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_focus.status_code == 303
    assert "Đã đưa cửa sổ CitiLap Desk (cổng 17890) lên trước." in unquote(r_focus.headers["location"])

    monkeypatch.setattr(ctdozlite, "start", lambda port: True)
    r_launch = api_client.post(
        "/api/connections/ctdozlite",
        headers=admin_headers,
        data={"action": "start", "port": 17890, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_launch.status_code == 303
    assert "Đã yêu cầu mở ctdozlite trên máy chủ Windows, cổng 17890." in unquote(r_launch.headers["location"])


def test_dispatch_connector_human_task_isolated_and_stop_all(native, db_session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from app.core.realtime_bus import get_latest_inbox_seq
    from app.core.worker import BackgroundWorkerManager

    cid = ctdozlite.bind(db_session, 17890, readonly=False)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()

    old_pending = Task(
        id="task_ctdo_old_pending",
        account_id=conv.account_id,
        conversation_id=conv.id,
        origin="HUMAN",
        type="MESSENGER_SEND",
        status="PENDING",
        idempotency_key="ctdo_old_pending",
        payload_json='{"text":"Tin cũ"}',
    )
    uncertain_task = Task(
        id="task_ctdo_uncertain",
        account_id=conv.account_id,
        conversation_id=conv.id,
        origin="HUMAN",
        type="MESSENGER_SEND",
        status="UNCERTAIN",
        idempotency_key="ctdo_uncertain",
        payload_json='{"text":"Tin không rõ"}',
    )
    target_task = Task(
        id="task_ctdo_target",
        account_id=conv.account_id,
        conversation_id=conv.id,
        origin="HUMAN",
        type="MESSENGER_SEND",
        status="PENDING",
        idempotency_key="ctdo_target",
        payload_json='{"text":"Tin mới gửi ngay"}',
    )
    db_session.add_all([old_pending, uncertain_task, target_task])
    db_session.commit()

    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False, expire_on_commit=False)
    mgr = BackgroundWorkerManager()
    assert mgr.is_running is False

    # 1. STOP_ALL blocks immediate dispatch without touching any task
    set_stop_all(db_session, enabled=True, actor="test")
    assert mgr.dispatch_connector_human_task(
        conv.account_id, target_task.id, session_factory=factory, async_dispatch=False
    ) is False
    assert native["sent"] == []
    db_session.expire_all()
    assert db_session.get(Task, target_task.id).status == "PENDING"
    assert db_session.get(Task, old_pending.id).status == "PENDING"
    assert db_session.get(Task, uncertain_task.id).status == "UNCERTAIN"
    set_stop_all(db_session, enabled=False, actor="test")

    # 2. Stopped worker dispatches ONLY target_task, leaves older PENDING & UNCERTAIN untouched
    seq_before = get_latest_inbox_seq()
    assert mgr.dispatch_connector_human_task(
        conv.account_id, target_task.id, session_factory=factory, async_dispatch=False
    ) is True
    assert mgr.is_running is False
    assert native["sent"] == [{"to_id": "222", "is_group": True, "text": "Tin mới gửi ngay"}]
    db_session.expire_all()
    assert db_session.get(Task, target_task.id).status == "SUCCEEDED"
    assert db_session.get(Task, old_pending.id).status == "PENDING"
    assert db_session.get(Task, uncertain_task.id).status == "UNCERTAIN"
    assert get_latest_inbox_seq() > seq_before

    # 3. When worker loop is already running, just calls wake_connector_outbound()
    woke = []
    monkeypatch.setattr("app.core.realtime_bus.wake_connector_outbound", lambda: woke.append(True))
    tick_calls = []
    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", lambda *a, **kw: tick_calls.append(kw))
    mgr._running = True
    try:
        assert mgr.dispatch_connector_human_task(
            conv.account_id, old_pending.id, session_factory=factory, async_dispatch=False
        ) is True
        assert woke == [True]
        assert tick_calls == []
    finally:
        mgr._running = False


# ---------------------------------------------------------------------------
# Stage 4C blocker follow-up regression tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-only ctypes.WinDLL Win32 window focus safety test; runs on Windows CI",
)
def test_focus_existing_ctdozlite_window_win32_safety(monkeypatch, tmp_path):
    import ctypes
    from ctypes import wintypes

    monkeypatch.setattr(ctdozlite.settings, "offline_test_mode", False)
    monkeypatch.setattr(ctdozlite.settings, "connectors_state_dir", str(tmp_path))

    # 1. os.name != "nt" returns False immediately without probing network/Win32
    monkeypatch.setattr(ctdozlite.os, "name", "posix")
    assert ctdozlite._focus_existing_ctdozlite_window(17890) is False
    assert ctdozlite._focus_window_for_pid(1234) is False

    # Fake WinDLL harness verifying isolated instances (never mutating ctypes.windll)
    monkeypatch.setattr(ctdozlite.os, "name", "nt")
    original_windll = getattr(ctypes, "windll", None)
    loaded_dlls = []
    focus_ops = []

    class _FakeFn:
        def __init__(self, name, impl):
            self.name = name
            self.impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.impl(*args)

    state = {
        "listener_pids": {},  # port -> (pid, image_path)
        "windows": [],  # list of dicts
        "status_code": 200,
        "status_app": "ctdozlite",
    }

    def _fake_get_table(buf, size_ptr, _order, _af, _tbl_cls, _res):
        import socket
        import struct

        entries = [
            (2, 0x0100007F, socket.htons(port), 0, 0, pid)
            for port, (pid, _img) in state["listener_pids"].items()
        ]
        needed = 4 + len(entries) * 24
        size_ptr._obj.value = needed
        if buf is None:
            return 122  # ERROR_INSUFFICIENT_BUFFER
        struct.pack_into("<I", buf, 0, len(entries))
        for idx, row in enumerate(entries):
            struct.pack_into("<6I", buf, 4 + idx * 24, *row)
        return 0

    def _fake_open_process(_access, _inherit, pid):
        for _p, (lpid, img) in state["listener_pids"].items():
            if lpid == pid and img:
                return 0x1000 + pid
        return None

    def _fake_query_image(handle, _flags, buf, size_ptr):
        pid = int(handle) - 0x1000
        for _p, (lpid, img) in state["listener_pids"].items():
            if lpid == pid and img:
                buf.value = img
                size_ptr._obj.value = len(img)
                return True
        return False

    def _fake_enum_windows(cb, lparam):
        for w in state["windows"]:
            if not cb(w["hwnd"], lparam):
                break
        return True

    def _win_by_hwnd(hwnd):
        val = hwnd.value if hasattr(hwnd, "value") else int(hwnd)
        return next(w for w in state["windows"] if w["hwnd"] == val)

    def _fake_win_dll(name):
        loaded_dlls.append(name)

        class _Dll:
            pass

        d = _Dll()
        if name == "iphlpapi":
            d.GetExtendedTcpTable = _FakeFn("GetExtendedTcpTable", _fake_get_table)
        elif name == "kernel32":
            d.OpenProcess = _FakeFn("OpenProcess", _fake_open_process)
            d.QueryFullProcessImageNameW = _FakeFn("QueryFullProcessImageNameW", _fake_query_image)
            d.CloseHandle = _FakeFn("CloseHandle", lambda _h: True)
        elif name == "user32":
            d.AllowSetForegroundWindow = _FakeFn(
                "AllowSetForegroundWindow", lambda arg: focus_ops.append(("allow", int(arg))) or True
            )
            d.EnumWindows = _FakeFn("EnumWindows", _fake_enum_windows)
            d.GetWindowThreadProcessId = _FakeFn(
                "GetWindowThreadProcessId",
                lambda hwnd, pid_ptr: setattr(pid_ptr._obj, "value", _win_by_hwnd(hwnd)["pid"]) or 1,
            )
            d.IsWindowVisible = _FakeFn("IsWindowVisible", lambda hwnd: _win_by_hwnd(hwnd)["visible"])
            d.IsIconic = _FakeFn("IsIconic", lambda hwnd: _win_by_hwnd(hwnd)["iconic"])
            d.GetWindow = _FakeFn("GetWindow", lambda hwnd, _cmd: _win_by_hwnd(hwnd)["owner"])
            d.GetWindowLongPtrW = _FakeFn("GetWindowLongPtrW", lambda hwnd, _idx: _win_by_hwnd(hwnd)["ex_style"])
            d.GetWindowTextLengthW = _FakeFn(
                "GetWindowTextLengthW", lambda hwnd: len(_win_by_hwnd(hwnd)["title"])
            )
            d.GetWindowTextW = _FakeFn(
                "GetWindowTextW",
                lambda hwnd, buf, n: setattr(buf, "value", _win_by_hwnd(hwnd)["title"][: n - 1])
                or len(_win_by_hwnd(hwnd)["title"][: n - 1]),
            )
            d.GetClassNameW = _FakeFn(
                "GetClassNameW",
                lambda hwnd, buf, n: setattr(buf, "value", _win_by_hwnd(hwnd)["cls"][: n - 1])
                or len(_win_by_hwnd(hwnd)["cls"][: n - 1]),
            )
            d.ShowWindow = _FakeFn(
                "ShowWindow", lambda hwnd, cmd: focus_ops.append(("show", hwnd.value, cmd)) or True
            )
            d.BringWindowToTop = _FakeFn(
                "BringWindowToTop", lambda hwnd: focus_ops.append(("top", hwnd.value)) or True
            )
            d.SetForegroundWindow = _FakeFn(
                "SetForegroundWindow", lambda hwnd: focus_ops.append(("fg", hwnd.value)) or True
            )
        return d

    monkeypatch.setattr(ctypes, "WinDLL", _fake_win_dll)
    if not hasattr(ctypes, "WINFUNCTYPE"):
        monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *a: (lambda fn: fn), raising=False)

    def _mock_status(req):
        if state["status_code"] == 200:
            return httpx.Response(200, json={"app": state["status_app"]})
        return httpx.Response(state["status_code"], json={"error": "auth"})

    orig_client_cls = httpx.Client
    monkeypatch.setattr(
        ctdozlite.httpx,
        "Client",
        lambda **kw: orig_client_cls(transport=httpx.MockTransport(_mock_status), **{
            k: v for k, v in kw.items() if k != "transport"
        }),
    )

    # Verify global ctypes.windll reference wasn't replaced and WinDLL is used
    assert getattr(ctypes, "windll", None) is original_windll

    # 2. Unrelated PID image (notepad.exe) rejected even if status returns 200
    state["listener_pids"] = {17890: (101, r"C:\Windows\notepad.exe")}
    state["windows"] = [
        {"hwnd": 1, "pid": 101, "owner": 0, "ex_style": 0, "cls": "Notepad", "title": "CitiLap Desk", "visible": True, "iconic": False},
    ]
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17890) is False
    assert focus_ops == []

    # 3. Empty proc_name (access denied) fails closed
    state["listener_pids"] = {17890: (102, "")}
    state["windows"] = [
        {"hwnd": 2, "pid": 102, "owner": 0, "ex_style": 0, "cls": "eframe", "title": "CitiLap Desk", "visible": True, "iconic": False},
    ]
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17890) is False
    assert focus_ops == []

    # 4. Multi-port isolation: unbound port returns False, port 17891 focuses ONLY PID 202 (never PID 201)
    state["listener_pids"] = {
        17890: (201, r"C:\apps\ctdozlite.exe"),
        17891: (202, r"C:\apps\citilap-desk.exe"),
    }
    state["windows"] = [
        {"hwnd": 10, "pid": 201, "owner": 0, "ex_style": 0, "cls": "eframe", "title": "CitiLap Desk 17890", "visible": True, "iconic": False},
        {"hwnd": 20, "pid": 202, "owner": 0, "ex_style": 0, "cls": "eframe", "title": "CitiLap Desk 17891", "visible": False, "iconic": True},
    ]
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17892) is False
    assert focus_ops == []
    assert ctdozlite._focus_existing_ctdozlite_window(17891) is True
    assert ("show", 20, 9) in focus_ops and ("fg", 20) in focus_ops
    assert all(op[1] != 10 for op in focus_ops if op[0] != "allow")

    # 5. Exclude invisible IME/COM/tool/owned helper windows; only restore hidden-to-tray app window
    state["listener_pids"] = {17890: (301, r"C:\apps\ctdozlite.exe")}
    state["windows"] = [
        {"hwnd": 31, "pid": 301, "owner": 0, "ex_style": 0, "cls": "IME", "title": "Default IME", "visible": False, "iconic": False},
        {"hwnd": 32, "pid": 301, "owner": 0, "ex_style": 0, "cls": "MSCTFIME UI", "title": "MSCTFIME UI", "visible": False, "iconic": False},
        {"hwnd": 33, "pid": 301, "owner": 0, "ex_style": 0x80, "cls": "eframe", "title": "CitiLap Desk", "visible": True, "iconic": False},
        {"hwnd": 34, "pid": 301, "owner": 99, "ex_style": 0, "cls": "eframe", "title": "CitiLap Desk Dialog", "visible": True, "iconic": False},
        {"hwnd": 35, "pid": 301, "owner": 0, "ex_style": 0, "cls": "eframe", "title": "Helper", "visible": False, "iconic": False},
    ]
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17890) is False
    assert focus_ops == []

    # Add hidden-to-tray main window with explicit app title -> restores & focuses it
    state["windows"].append(
        {"hwnd": 36, "pid": 301, "owner": 0, "ex_style": 0, "cls": "eframe", "title": "CitiLap Desk", "visible": False, "iconic": False}
    )
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17890) is True
    assert ("show", 36, 9) in focus_ops and ("top", 36) in focus_ops and ("fg", 36) in focus_ops
    state["windows"] = [
        {"hwnd": 37, "pid": 301, "owner": 0, "ex_style": 0x80, "cls": "ctdozlite.NotificationArea",
         "title": "ctdozlite", "visible": False, "iconic": False},
        {"hwnd": 38, "pid": 301, "owner": 0, "ex_style": 0x190, "cls": "Window Class",
         "title": "(1292) ctdozlite", "visible": True, "iconic": False},
    ]
    focus_ops.clear()
    assert ctdozlite._focus_existing_ctdozlite_window(17890)
    assert ("fg", 38) in focus_ops
    assert "iphlpapi" in loaded_dlls and "kernel32" in loaded_dlls and "user32" in loaded_dlls
    assert getattr(ctypes, "windll", None) is original_windll
    assert wintypes.HANDLE is not None


def test_ensure_thread_conversation_integrity_error_recovery_and_bind_non_paused(
    native, db_session, monkeypatch,
):
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker

    from app.core.models import AccountStatus

    conn = db_session.get(ExternalConnection, native["id"])
    acc = db_session.get(Account, conn.account_id)

    # Non-PAUSED account states remain untouched by bind() even when enabled=True and stop_flag=False
    conn.enabled = True
    acc.stop_flag = False
    for state in (AccountStatus.NEEDS_HUMAN_AUTH.value, AccountStatus.RESTRICTED.value, "BANNED", "CHECKPOINT"):
        acc.status = state
        db_session.commit()
        assert ctdozlite.bind(db_session, 17890, readonly=False) == conn.id
        db_session.refresh(acc)
        assert acc.status == state
    acc.status = AccountStatus.ACTIVE.value
    db_session.commit()

    other_factory = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False, expire_on_commit=False)

    # 1. Canonical creation IntegrityError recovery
    canonical_1 = f"zalo:{conn.id}:700111"
    orig_flush = db_session.flush
    raised_1 = {"done": False}

    def _race_insert_canonical(*args, **kwargs):
        if not raised_1["done"]:
            pending_new = [o for o in db_session.new if isinstance(o, Conversation) and o.external_thread_id == canonical_1]
            if pending_new:
                raised_1["done"] = True
                with other_factory() as other:
                    other.add(Conversation(
                        id="conv_race_winner_1",
                        channel_type="ZALO",
                        account_id=conn.account_id,
                        external_thread_id=canonical_1,
                        customer_name="Winner 1",
                        created_at=utcnow(),
                    ))
                    other.commit()
                raise IntegrityError("INSERT INTO conversations", {}, Exception("UNIQUE constraint failed"))
        return orig_flush(*args, **kwargs)

    monkeypatch.setattr(db_session, "flush", _race_insert_canonical)
    conv1, _imp1 = ctdozlite.ensure_thread_conversation(
        db_session, conn, thread_id="700111", thread_name="Race 1", is_group=False
    )
    monkeypatch.setattr(db_session, "flush", orig_flush)
    assert raised_1["done"] is True
    assert conv1.id == "conv_race_winner_1"
    assert db_session.query(Conversation).filter_by(external_thread_id=canonical_1).count() == 1

    # 2. Orphan migration IntegrityError recovery (orphan row not left mutated in memory)
    canonical_2 = f"zalo:{conn.id}:700222"
    orphan = Conversation(
        id="conv_race_orphan_2",
        channel_type="ZALO",
        account_id=conn.account_id,
        external_thread_id="zalo:conn_deleted_old:700222",
        customer_name="Legacy Orphan",
        created_at=utcnow(),
    )
    db_session.add(orphan)
    db_session.commit()

    raised_2 = {"done": False}

    def _race_migrate_orphan(*args, **kwargs):
        if not raised_2["done"] and orphan in db_session.dirty and orphan.external_thread_id == canonical_2:
            raised_2["done"] = True
            with other_factory() as other:
                other.add(Conversation(
                    id="conv_race_winner_2",
                    channel_type="ZALO",
                    account_id=conn.account_id,
                    external_thread_id=canonical_2,
                    customer_name="Winner 2",
                    created_at=utcnow(),
                ))
                other.commit()
            raise IntegrityError("UPDATE conversations", {}, Exception("UNIQUE constraint failed"))
        return orig_flush(*args, **kwargs)

    monkeypatch.setattr(db_session, "flush", _race_migrate_orphan)
    conv2, _imp2 = ctdozlite.ensure_thread_conversation(
        db_session, conn, thread_id="700222", thread_name="Race 2", is_group=False
    )
    monkeypatch.setattr(db_session, "flush", orig_flush)
    assert raised_2["done"] is True
    assert conv2.id == "conv_race_winner_2"
    db_session.refresh(orphan)
    assert orphan.external_thread_id == "zalo:conn_deleted_old:700222"
    assert db_session.query(Conversation).filter_by(external_thread_id=canonical_2).count() == 1


def test_dispatch_connector_human_task_errors_retries_and_serialization(
    native, db_session, monkeypatch, caplog,
):
    import logging
    import threading
    import time

    from sqlalchemy.orm import sessionmaker

    from app.core.realtime_bus import get_latest_inbox_seq
    from app.core.worker import BackgroundWorkerManager

    cid = ctdozlite.bind(db_session, 17890, readonly=False)
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=cid)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{cid}:222").one()

    def _make_task(tid: str, text: str) -> Task:
        t = Task(
            id=tid,
            account_id=conv.account_id,
            conversation_id=conv.id,
            origin="HUMAN",
            type="MESSENGER_SEND",
            status="PENDING",
            idempotency_key=f"idem_{tid}",
            payload_json=json.dumps({"text": text}),
        )
        db_session.add(t)
        db_session.commit()
        return t

    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False, autocommit=False, expire_on_commit=False)
    mgr = BackgroundWorkerManager()

    # 1. Exception inside pre_db is logged at ERROR, returns False, and emits SSE
    t_pre = _make_task("task_err_pre", "pre fail")
    seq_pre = get_latest_inbox_seq()

    def _boom_factory():
        raise RuntimeError("pre_db boom")

    with caplog.at_level(logging.ERROR):
        assert mgr.dispatch_connector_human_task(
            conv.account_id, t_pre.id, session_factory=_boom_factory, async_dispatch=False
        ) is False
    assert "pre_db boom" in caplog.text
    assert get_latest_inbox_seq() > seq_pre

    # 2. Exception inside exec_db (run_account_tick) is logged at ERROR, returns False, emits SSE
    caplog.clear()
    t_exec = _make_task("task_err_exec", "exec fail")
    seq_exec = get_latest_inbox_seq()

    def _boom_tick(*_a, **_kw):
        raise RuntimeError("exec_db boom")

    orig_tick = mgr.orchestrator.run_account_tick
    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", _boom_tick)
    with caplog.at_level(logging.ERROR):
        assert mgr.dispatch_connector_human_task(
            conv.account_id, t_exec.id, session_factory=factory, async_dispatch=False
        ) is False
    assert "exec_db boom" in caplog.text
    assert get_latest_inbox_seq() > seq_exec

    # Async daemon thread catches and logs exception cleanly without raising unhandled crash
    caplog.clear()
    assert mgr.dispatch_connector_human_task(
        conv.account_id, t_exec.id, session_factory=factory, async_dispatch=True
    ) is True
    time.sleep(0.1)
    assert "exec_db boom" in caplog.text

    # 3. SKIPPED_LOCK_BUSY retries and succeeds once lock clears
    t_retry = _make_task("task_lock_retry", "retry ok")
    attempts = {"n": 0}

    def _flaky_lock_tick(_db, *, account_id, only_task_id):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return {"ok": True, "account_id": account_id, "action": "SKIPPED_LOCK_BUSY"}
        return orig_tick(_db, account_id=account_id, only_task_id=only_task_id)

    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", _flaky_lock_tick)
    assert mgr.dispatch_connector_human_task(
        conv.account_id, t_retry.id, session_factory=factory, async_dispatch=False,
        max_lock_retries=4, lock_retry_delay_s=0.0,
    ) is True
    assert attempts["n"] == 3
    db_session.expire_all()
    assert db_session.get(Task, t_retry.id).status == "SUCCEEDED"

    # 4. SKIPPED_LOCK_BUSY stops immediately without further retries if STOP_ALL flips on
    t_stop_retry = _make_task("task_lock_stop", "stop during retry")
    stop_attempts = {"n": 0}

    def _busy_then_stop(_db, *, account_id, only_task_id):
        stop_attempts["n"] += 1
        set_stop_all(_db, enabled=True, actor="test")
        return {"ok": True, "account_id": account_id, "action": "SKIPPED_LOCK_BUSY"}

    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", _busy_then_stop)
    assert mgr.dispatch_connector_human_task(
        conv.account_id, t_stop_retry.id, session_factory=factory, async_dispatch=False,
        max_lock_retries=4, lock_retry_delay_s=0.0,
    ) is False
    assert stop_attempts["n"] == 1
    set_stop_all(db_session, enabled=False, actor="test")

    # 5. Stays SKIPPED_LOCK_BUSY past max retries -> logs WARNING and publishes SSE
    caplog.clear()
    t_exhaust = _make_task("task_lock_exhaust", "still busy")
    seq_exhaust = get_latest_inbox_seq()
    exhaust_attempts = {"n": 0}

    def _always_busy(_db, *, account_id, only_task_id):
        exhaust_attempts["n"] += 1
        return {"ok": True, "account_id": account_id, "action": "SKIPPED_LOCK_BUSY"}

    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", _always_busy)
    with caplog.at_level(logging.WARNING):
        assert mgr.dispatch_connector_human_task(
            conv.account_id, t_exhaust.id, session_factory=factory, async_dispatch=False,
            max_lock_retries=2, lock_retry_delay_s=0.0,
        ) is False
    assert exhaust_attempts["n"] == 3
    assert "stayed lock-busy" in caplog.text
    assert get_latest_inbox_seq() > seq_exhaust

    # 6. Concurrent sends on the same account serialize (max_in_flight == 1) and both succeed
    t_a = _make_task("task_conc_a", "A")
    t_b = _make_task("task_conc_b", "B")
    guard = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0, "done": []}

    def _serial_tick(_db, *, account_id, only_task_id):
        with guard:
            state["in_flight"] += 1
            state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
        try:
            time.sleep(0.05)
            res = orig_tick(_db, account_id=account_id, only_task_id=only_task_id)
            with guard:
                state["done"].append(only_task_id)
            return res
        finally:
            with guard:
                state["in_flight"] -= 1

    monkeypatch.setattr(mgr.orchestrator, "run_account_tick", _serial_tick)
    results = []
    th1 = threading.Thread(
        target=lambda: results.append(mgr.dispatch_connector_human_task(
            conv.account_id, t_a.id, session_factory=factory, async_dispatch=False,
        ))
    )
    th2 = threading.Thread(
        target=lambda: results.append(mgr.dispatch_connector_human_task(
            conv.account_id, t_b.id, session_factory=factory, async_dispatch=False,
        ))
    )
    th1.start()
    th2.start()
    th1.join(timeout=5)
    th2.join(timeout=5)
    assert results == [True, True]
    assert state["max_in_flight"] == 1
    assert set(state["done"]) == {t_a.id, t_b.id}
    db_session.expire_all()
    assert db_session.get(Task, t_a.id).status == "SUCCEEDED"
    assert db_session.get(Task, t_b.id).status == "SUCCEEDED"
