"""P0.3 contract: synthetic phone resolver, real Bridge authorization and send queue."""
from __future__ import annotations

from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.api import app
from app.api.auth import CSRF_COOKIE_NAME, SALE_SESSION_COOKIE_NAME, issue_csrf_token, issue_sale_session_cookie_value
from app.api.routes_inbox_v2 import get_phone_lookup_connector
from app.config import settings
from app.core.desk_collab import create_desk_user, issue_desk_session_token, update_desk_user_policy
from app.core.models import Account, Conversation, ExternalConnection, InboxPhoneLookup, Message, Task, MessengerMode
from app.core.phone_lookup import PhoneLookupResult

V2 = "/api/inbox/v2"
A, B = "acc_zalo_777001", "acc_zalo_777002"
PHONE = "0912345678"


def setup(db):
    for a in (A, B):
        db.add(Account(id=a, name=a, channel_type="ZALO", messenger_mode=MessengerMode.HUMAN_ONLY.value))
        db.flush()
        db.add(ExternalConnection(id=f"conn_{a}", account_id=a, external_id=a.removeprefix("acc_zalo_"),
                                  label="Synthetic", connector_type="zalo_ctdozlite", status="CONNECTED",
                                  enabled=True, meta_json='{"relay_mode":true}'))
    db.commit()
    return create_desk_user(db, username="p03_sale", display_name="Sale mẫu", role="SALE",
                            allowed_account_ids=[A, B], explicit_account_scope=True,
                            permissions={"view": True, "send": True, "view_phone": True, "lookup_phone": True})


class Fake:
    def __init__(self):
        self.calls = []
        self.hook = None

    def lookup(self, account_id, connection_id, uin, phone):
        self.calls.append((account_id, connection_id, uin, phone))
        if self.hook:
            self.hook()
        return PhoneLookupResult(status="FOUND", uid="123456789", display_name="Synthetic person")


def lookup(client, auth, account=A, request="req1", phone=PHONE):
    return client.post(f"{V2}/zalo/phone-lookups", headers=auth,
                       json={"account_id": account, "phone": phone, "request_id": request})


def open_chat(client, auth, lookup_id, account=A):
    return client.post(f"{V2}/zalo/open-conversation", headers=auth,
                       json={"account_id": account, "lookup_id": lookup_id})


def test_phone_bootstrap_reports_stopped_host_without_exposing_health(api_client, admin_headers, db_session):
    import json

    _, _, token = setup(db_session)
    reasons = {A: "REBOOT_RECOVERY_NOT_ENABLED", B: "NEEDS_QR"}
    for aid, reason in reasons.items():
        conn = db_session.get(ExternalConnection, f"conn_{aid}")
        conn.meta_json = "{}"
        conn.health_json = json.dumps({"supervisor": {"reason": reason, "private": "hidden-value"}})
    db_session.commit()
    result = api_client.get(f"{V2}/bootstrap", headers={"Authorization": f"Bearer {token}"})
    assert result.status_code == 200 and "hidden-value" not in result.text
    assert result.json()["permissions"]["lookup_phone"]
    assert {a["id"]: a["lookup_reason"] for a in result.json()["accounts"] if not a["lookup_available"]} == reasons


def test_p03_phone_to_send_receipt(api_client, admin_headers, db_session, monkeypatch):
    user, session, token = setup(db_session)
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    auth = {"Authorization": f"Bearer {token}"}
    boot = api_client.get(f"{V2}/bootstrap", headers=auth)
    assert boot.status_code == 200
    assert {a["id"] for a in boot.json()["accounts"]} == {A, B}
    assert all(a["lookup_available"] for a in boot.json()["accounts"])
    assert boot.json()["permissions"]["lookup_phone"] is True
    res = lookup(api_client, auth)
    assert res.status_code == 200, res.text
    lid = res.json()["lookup_id"]
    assert res.json()["status"] == "FOUND"
    assert PHONE not in res.text
    assert lookup(api_client, auth, phone="+84912345678").json()["lookup_id"] == lid
    assert len(fake.calls) == 1 and fake.calls[0][0] == A
    assert lookup(api_client, auth, phone="0987654321").status_code == 409
    assert open_chat(api_client, auth, lid, B).status_code == 403
    assert db_session.query(Conversation).count() == 0
    opened = open_chat(api_client, auth, lid)
    assert opened.status_code == 200, opened.text
    cid = opened.json()["conversation_id"]
    assert open_chat(api_client, auth, lid).json()["conversation_id"] == cid
    assert db_session.query(Conversation).count() == 1
    assert db_session.query(Task).count() == db_session.query(Message).count() == 0
    crm = api_client.post(f"{V2}/crm/search", headers=auth, json={"account_id": A, "query": "Synthetic person"})
    assert crm.status_code == 200 and [t["id"] for t in crm.json()["threads"]] == [cid], crm.text
    h = api_client.get(f"{V2}/conversations/{cid}/messages", headers=auth)
    assert h.status_code == 200
    c = h.json()["conversation"]
    assert c["account_id"] == A and c["capabilities"]["send_text"]
    assert c["context_version"] > 0 and c["handoff_version"] > 0
    other = lookup(api_client, auth, B, "req2").json()["lookup_id"]
    assert open_chat(api_client, auth, other, B).json()["conversation_id"] != cid
    conv = db_session.get(Conversation, cid)
    body = {"request_id": "send1", "text": "Synthetic message",
            "expected_context_version": conv.context_version, "expected_handoff_version": conv.handoff_version}
    url = f"{V2}/conversations/{cid}/messages"
    first = api_client.post(url, headers=auth, json=body)
    assert first.status_code == 200, first.text
    task_id = first.json()["created_task_id"]
    assert api_client.post(url, headers=auth, json=body).json()["created_task_id"] == task_id
    assert db_session.query(Task).count() == 1
    receipt = api_client.get(f"{V2}/operations/{task_id}", headers=auth)
    assert receipt.status_code == 200 and receipt.json()["created_task_id"] == task_id
    assert receipt.json()["delivery_status"] == "queued"
    assert receipt.json()["request_id"] == "send1"
    recover_url = f"{V2}/conversations/{cid}/operations"
    expected = {"operation_id": task_id, "request_id": "send1", "delivery_status": "queued"}
    assert api_client.get(recover_url, headers=auth).json()["operations"] == [expected]
    # New employee session, same user: recover the existing operation, not send again.
    _, reopened = issue_desk_session_token(db_session, user_id=user.id)
    assert api_client.get(recover_url, headers={"Authorization": f"Bearer {reopened}"},
                          params={"request_id": "send1"}).json()["operations"] == [expected]
    unknown = api_client.get(recover_url, headers=auth, params={"request_id": "unknown_request"})
    assert unknown.status_code == 200 and unknown.json()["reconciliation_required"] is True
    assert db_session.query(Task).count() == 1
    assert api_client.post(url, headers=auth, json={**body, "text": "Changed"}).status_code == 409
    # Actual Bridge lease and completion path, no channel transport.
    _, _, host_token = create_desk_user(db_session, username="p03_host", display_name="Host",
                                        role="ADMIN", allowed_account_ids=[A], explicit_account_scope=True)
    host = {"Authorization": f"Bearer {host_token}"}
    lease = api_client.post("/api/desk/v1/zalo/outbound-lease", headers=host, json={"uin": "777001"})
    assert lease.status_code == 200 and lease.json()["leased"], lease.text
    command = lease.json()["leased"]
    assert command["task_id"] == task_id and command["raw_thread_id"] == "123456789"
    ack = {"uin": "777001", "task_id": task_id, "task_lease_generation": command["task_lease_generation"],
           "account_lock_generation": command["account_lock_generation"], "outcome": "SUCCEEDED",
           "external_msg_id": "9000000123"}
    assert api_client.post("/api/desk/v1/zalo/outbound-complete", headers=host, json=ack).status_code == 200
    assert api_client.post("/api/desk/v1/zalo/outbound-complete", headers=host, json=ack).status_code == 409
    assert api_client.get(f"{V2}/operations/{task_id}", headers=auth).json()["delivery_status"] == "sent"
    assert api_client.get(f"{V2}/operations/{task_id}", headers=host).status_code == 403
    assert api_client.get(recover_url, headers=host).json()["operations"] == []
    assert api_client.get(recover_url, headers=auth).json()["operations"] == [{**expected, "delivery_status": "sent"}]
    assert api_client.post(url, headers=auth, json=body).json()["created_task_id"] == task_id
    assert db_session.query(Task).count() == 1
    history = api_client.get(url, headers=auth)
    assert history.status_code == 200
    update_desk_user_policy(db_session, user.id, allowed_account_ids=[B], explicit_account_scope=True)
    assert api_client.get(f"{V2}/operations/{task_id}", headers=auth).status_code == 403
    assert api_client.get(recover_url, headers=auth).status_code == 403
    assert api_client.get(url, headers=auth).status_code == 403
    assert open_chat(api_client, auth, lid).status_code == 403


def test_lookup_session_csrf_revoke_and_limit(api_client, admin_headers, db_session, monkeypatch):
    user, session, token = setup(db_session)
    auth = {"Authorization": f"Bearer {token}"}
    assert lookup(api_client, auth).status_code == 503
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    assert lookup(api_client, auth, phone="not-a-phone").status_code == 422
    assert lookup(api_client, auth, "acc_zalo_999999").status_code == 403
    lid = lookup(api_client, auth).json()["lookup_id"]
    _, other_token = issue_desk_session_token(db_session, user_id=user.id)
    assert open_chat(api_client, {"Authorization": f"Bearer {other_token}"}, lid).status_code == 403
    api_client.cookies.set(SALE_SESSION_COOKIE_NAME, issue_sale_session_cookie_value(session.id, settings.admin_api_token))
    assert open_chat(api_client, {}, lid).status_code == 403
    csrf = issue_csrf_token(settings.admin_api_token)
    api_client.cookies.set(CSRF_COOKIE_NAME, csrf)
    web = {"X-CSRF-Token": csrf}
    assert open_chat(api_client, web, lid).status_code == 200
    api_client.cookies.clear()
    fake.hook = lambda: update_desk_user_policy(db_session, user.id, allowed_account_ids=[A], explicit_account_scope=True)
    assert lookup(api_client, auth, B, "revoked").status_code == 403
    assert db_session.query(Conversation).count() == 1


def test_expiry_quota_no_raw_phone_and_separate_permission(api_client, admin_headers, db_session, monkeypatch):
    import app.core.phone_lookup as service

    user, _, token = setup(db_session)
    auth = {"Authorization": f"Bearer {token}"}
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    now = [1000000]
    monkeypatch.setattr(service, "time", type("Clock", (), {"time": staticmethod(lambda: now[0])}))
    first = lookup(api_client, auth, request="q0")
    assert first.status_code == 200, first.text
    lid = first.json()["lookup_id"]
    row = db_session.get(InboxPhoneLookup, lid)
    assert PHONE not in str(row.__dict__)
    for idx in range(1, 6):
        assert lookup(api_client, auth, A if idx % 2 else B, f"q{idx}").status_code == 200
    assert lookup(api_client, auth, B, "q6").status_code == 429
    assert len(fake.calls) == 6
    assert lookup(api_client, auth, request="q0").status_code == 200  # no new connector call
    assert len(fake.calls) == 6
    now[0] += 121
    assert open_chat(api_client, auth, lid).status_code == 410
    assert lookup(api_client, auth, request="q0").status_code == 410
    assert lookup(api_client, auth, request="fresh").status_code == 200
    update_desk_user_policy(db_session, user.id, permissions={"view": True, "send": True, "view_phone": True})
    assert lookup(api_client, auth, request="no_grant").status_code == 403


def test_not_found_vs_offline_and_two_sales_open_same_id(api_client, admin_headers, db_session, monkeypatch):
    user, _, token = setup(db_session)
    auth = {"Authorization": f"Bearer {token}"}
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    result = [PhoneLookupResult("NOT_FOUND")]
    monkeypatch.setattr(fake, "lookup", lambda *_: result[0])
    absent = lookup(api_client, auth, request="absent")
    assert absent.status_code == 200 and absent.json()["status"] == "NOT_FOUND"
    assert open_chat(api_client, auth, absent.json()["lookup_id"]).status_code == 409
    result[0] = PhoneLookupResult("RATE_LIMITED")
    assert lookup(api_client, auth, request="limited").status_code == 429
    result[0] = PhoneLookupResult("OFFLINE")
    assert lookup(api_client, auth, request="offline").status_code == 503
    result[0] = PhoneLookupResult("FOUND", uid="123456789", display_name="Synthetic")
    lid_a = lookup(api_client, auth, request="found").json()["lookup_id"]
    _, _, token_b = create_desk_user(db_session, username="p03_sale_b", display_name="Sale khác",
                                    role="SALE", allowed_account_ids=[A], explicit_account_scope=True,
                                    permissions={"view": True, "send": True, "view_phone": True, "lookup_phone": True})
    auth_b = {"Authorization": f"Bearer {token_b}"}
    assert open_chat(api_client, auth_b, lid_a).status_code == 403
    lid_b = lookup(api_client, auth_b, request="found").json()["lookup_id"]
    assert open_chat(api_client, auth, lid_a).json()["conversation_id"] == open_chat(api_client, auth_b, lid_b).json()["conversation_id"]
    assert db_session.query(Conversation).count() == 1
    assert db_session.query(Task).count() == db_session.query(Message).count() == 0


def test_lookup_does_not_convert_group_or_orphan(api_client, admin_headers, db_session, monkeypatch):
    from app.core.models import ConversationContext

    _, _, token = setup(db_session)
    auth = {"Authorization": f"Bearer {token}"}
    fake = Fake()
    monkeypatch.setitem(app.dependency_overrides, get_phone_lookup_connector, lambda: fake)
    lid = lookup(api_client, auth).json()["lookup_id"]
    cid = "p03_group"
    conv = Conversation(id=cid, account_id=A, channel_type="ZALO",
                        external_thread_id=f"zalo:conn_{A}:123456789", customer_name="Group fixture")
    db_session.add(conv)
    db_session.flush()
    db_session.add(ConversationContext(conversation_id=cid, peer_kind="GROUP", native_thread_id="123456789"))
    db_session.commit()
    assert open_chat(api_client, auth, lid).status_code == 409
    assert db_session.get(ConversationContext, cid).peer_kind == "GROUP"
    conv.external_thread_id = "zalo:old_connector:123456789"
    db_session.commit()
    assert open_chat(api_client, auth, lid).status_code == 409
    assert db_session.get(Conversation, cid).external_thread_id == "zalo:old_connector:123456789"
    assert db_session.query(Conversation).count() == 1

def test_supervised_lookup_real_dependency(api_client, admin_headers, db_session, monkeypatch):
    import json
    import time
    from types import SimpleNamespace

    import httpx

    from app.connectors import ctdozlite
    from app.core.models import AccountLock, SystemFlag
    from app.core.worker import worker_manager

    _, _, token = setup(db_session)
    auth = {"Authorization": f"Bearer {token}"}
    cid, uin, port = f"conn_{A}", "777001", 17890
    conn = db_session.get(ExternalConnection, cid)
    conn.meta_json = json.dumps({"api_port": port, "managed_supervisor": {
        "connection_id": cid, "account_id": A, "uin": uin, "port": port, "generation": "g1",
        "enrolled": True, "enrolled_at": int(time.time()),
    }})
    db_session.commit()
    child = SimpleNamespace(binding=(cid, A, uin, port, "g1"), pid=44, uin=uin, port=port,
                            process=SimpleNamespace(poll=lambda: None), lookup_token="k"*42,
                            lookup_verified_at=time.monotonic())
    monkeypatch.setattr(worker_manager.zalo_supervisor, "get_owned_child", lambda key: child if key == cid else None)
    monkeypatch.setattr(ctdozlite, "_find_loopback_listener_pid", lambda _: 44)
    calls = []

    def handle(self, req):
        calls.append(req)
        assert str(req.url) == f"http://127.0.0.1:{port}/api/v1/lookup/phone"
        assert req.headers["authorization"] == "Bearer " + "k"*42
        assert json.loads(req.content) == {"uin": uin, "phone": PHONE}
        if len(calls) == 2:
            child.lookup_token = "r"*42
        return httpx.Response(200, json={"status": "FOUND", "uin": uin, "uid": "789", "display_name": "Test"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    boot = api_client.get(f"{V2}/bootstrap", headers=auth).json()
    assert [a["id"] for a in boot["accounts"] if a["lookup_available"]] == [A]
    result = lookup(api_client, auth)
    assert result.status_code == 200, result.text
    assert lookup(api_client, auth).json() == result.json()
    assert open_chat(api_client, auth, result.json()["lookup_id"]).status_code == 200
    assert lookup(api_client, auth, request="rotated").status_code == 503
    monkeypatch.setattr(ctdozlite, "_find_loopback_listener_pid", lambda _: 99)
    assert lookup(api_client, auth, request="foreign").status_code == 503
    monkeypatch.setattr(ctdozlite, "_find_loopback_listener_pid", lambda _: 44)
    flag = db_session.get(SystemFlag, "STOP_ALL")
    flag.value = "TRUE"
    db_session.commit()
    assert lookup(api_client, auth, request="stopped").status_code == 503
    flag.value = "FALSE"
    db_session.commit()
    child.binding = (*child.binding[:4], "g2")
    assert lookup(api_client, auth, request="replaced").status_code == 503
    child.binding = (*child.binding[:4], "g1")
    child.lookup_verified_at -= 90
    assert lookup(api_client, auth, request="stale").status_code == 503
    assert len(calls) == 2
    db_session.expire_all()
    assert db_session.get(AccountLock, A).lock_owner is None
    assert db_session.query(Task).count() == 0
