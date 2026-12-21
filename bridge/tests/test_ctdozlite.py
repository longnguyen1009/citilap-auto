"""ctdozlite v0.1.8 REST contract, no real sessions or sockets."""
import json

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
            return httpx.Response(200, json={"ok": True, "app": "ctdozlite", "logged_in": True,
                                             "uin": state["uid"], "display_name": "Test"})
        if path == "/api/v1/threads":
            return httpx.Response(200, json={"threads": [
                {"id": "222", "is_group": True, "name": "Nhóm A"},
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
        return httpx.Response(200, json={"ok": True, "to_id": "222",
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
    assert conn.perm_level == "readonly"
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
    assert client.get(chat + "/messages", headers=admin_headers).json()["conversation"]["ctdozlite_mode"] == "readonly"
    assert client.post(chat + "/human-reply", headers=admin_headers, data={
        "csrf_token": csrf, "reply_text": "test",
    }).status_code == 403
    client.post(url, data=dict(form, csrf_token=csrf), headers=admin_headers)
    assert conn.perm_level == "safe"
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


def test_identity_and_stop(native, db_session):
    conn = db_session.get(ExternalConnection, native["id"])
    assert zalo_mcp.sync_zalo_messages_to_inbox(db_session, connection_id=conn.id)["ok"]
    conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn.id}:222").one()
    assert not ctdozlite.dispatch_text(db_session, conn, conv, "test")["ok"]
    conn.perm_level = "safe"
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
