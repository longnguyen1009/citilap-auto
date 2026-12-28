"""Actual subprocess lifecycle fixture + Bridge API/engine offline integration."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.core.connector_contract import RelayLeaseCommand, relay_worker_prefix
from app.core.desk_collab import create_desk_user
from app.core.engine import mark_crashed_sending_tasks_uncertain
from app.core.models import Account, Conversation, Message, MessengerMode, OutboundDispatch, Task, TaskStatus

UIN = "77700202"
ACCOUNT = f"acc_zalo_{UIN}"
TARGET = "7000202"
SCRIPT = Path(__file__).parent / "fixtures" / "p02_connector_process.py"


class Child:
    def __init__(self, journal, prefix):
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        env["CITILAP_P02_FIXTURE_ONLY"] = "1"
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-u", str(SCRIPT), "--journal", str(journal),
             "--uin", UIN, "--worker-prefix", prefix, "--target", TARGET],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env,
        )
        self.responses = queue.Queue()
        def read():
            for line in self.process.stdout:
                self.responses.put(json.loads(line))
            self.responses.put(None)
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        try:
            self.ready = self.get()
        except BaseException:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait(timeout=10)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()
            raise

    def get(self):
        result = self.responses.get(timeout=15)
        assert result is not None, "Fixture connector exited unexpectedly"
        return result

    def call(self, op, **kwargs):
        self.process.stdin.write(json.dumps({"op": op, **kwargs}) + "\n")
        self.process.stdin.flush()
        return self.get()

    def close(self):
        try:
            if self.process.poll() is None:
                if self.ready.get("ok"):
                    assert self.call("stop")["ok"]
                self.process.wait(timeout=10)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=10)
            self.reader.join(timeout=2)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def desk_probe():
    """Separate disposable UI placeholder; no session or transport."""
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
    return subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def close_probe(proc):
    proc.stdin.close()
    proc.wait(timeout=10)


def synthetic_message(mid, number):
    return {"threadId": TARGET, "threadName": "Synthetic person", "threadType": 0, "msgId": mid,
            "senderId": "7000001", "senderName": "Fixture", "msgType": "webchat",
            "text": f"offline fixture {number}", "ts": 1796114100000 + number * 1000}


def test_connector_process_independent_and_bridge_replay(api_client, admin_headers, db_session, tmp_path):
    user, session, token = create_desk_user(
        db_session, username="p02_connector_host", display_name="Fixture host", role="ADMIN",
        allowed_account_ids=[ACCOUNT], explicit_account_scope=True,
    )
    assert session and token
    host = {"Authorization": f"Bearer {token}"}
    prefix = relay_worker_prefix(user.id, session.id, UIN)
    base = "/api/desk/v1/zalo"
    bound = api_client.post(f"{base}/auto-bind", headers=host,
                            json={"uin": UIN, "api_port": 17890, "relay_mode": True,
                                  "display_name": "Fixture", "version": "0.2.0-beta"})
    assert bound.status_code == 200, bound.text
    conn = bound.json()["connection_id"]
    account = db_session.get(Account, ACCOUNT)
    account.messenger_mode = MessengerMode.HUMAN_ONLY.value
    db_session.commit()

    def bridge_push(child, *, history=False, acknowledge=True):
        data = child.call("drain")["messages"]
        r = api_client.post(f"{base}/events", headers=host,
                            json={"uin": UIN, "history": history, "messages": data})
        assert r.status_code == 200, r.text
        response = r.json()
        assert response["ok"]
        if acknowledge:
            assert child.call("ack", account_id=ACCOUNT, message_ids=response["acked_msg_ids"])["ok"]
        return response

    with Child(tmp_path, prefix) as connector:
        assert connector.ready["ok"]
        pid = connector.ready["pid"]
        with Child(tmp_path, prefix) as other:
            assert other.ready == {"ok": False, "error": "OWNER_EXISTS"}
        desk = desk_probe()
        try:
            assert connector.call("receive", account_id=ACCOUNT, message=synthetic_message("7001", 1))["new"]
            assert bridge_push(connector, acknowledge=False)["imported_messages"] == 1
            # UI stops and Bridge ACK to connector is lost. The connector remains
            # alive and persists another inbound independently of the UI.
        finally:
            close_probe(desk)
        assert connector.call("status")["pid"] == pid
        assert connector.call("receive", account_id=ACCOUNT, message=synthetic_message("7002", 2))["new"]
        assert not connector.call("receive", account_id=ACCOUNT, message=synthetic_message("7001", 1))["new"]
        assert not connector.call("receive", account_id="other-account", message=synthetic_message("7003", 3))["ok"]
        assert not connector.call("ack", account_id="other-account", message_ids=["7001"])["ok"]
        assert not connector.call("ack", account_id=ACCOUNT, message_ids=["7001", "unknown"])["ok"]
        assert connector.call("status")["unacked"] == 2
        replay = bridge_push(connector, history=True)
        assert replay["imported_messages"] == 1
        assert set(replay["acked_msg_ids"]) == {"7001", "7002"}
        assert connector.call("status")["unacked"] == 0
        conv = db_session.query(Conversation).filter_by(external_thread_id=f"zalo:{conn}:{TARGET}").one()
        before = db_session.query(Message).filter_by(conversation_id=conv.id).count()
        assert before == 2
        desk2 = desk_probe()
        try:
            web = api_client.get(f"/api/chat/{conv.id}/messages", headers=admin_headers).json()
            native = api_client.get(f"/api/desk/v1/threads/{conv.id}/messages", headers=host).json()
            assert [m["id"] for m in web["messages"]] == [m["id"] for m in native["messages"]]
            assert web["latest_cursor"] == native["latest_cursor"]
        finally:
            close_probe(desk2)

        # Queue three synthetic human tasks through the actual engine/relay API.
        conv.handoff_state = "HUMAN_ACTIVE"
        for idx in (1, 2, 3):
            tid = f"p02-fixture-{idx}"
            db_session.add(Task(id=tid, account_id=ACCOUNT, conversation_id=conv.id, origin="HUMAN",
                                type="MESSENGER_SEND", status="PENDING", priority=idx,
                                idempotency_key=tid, payload_json=json.dumps(
                                    {"text": "synthetic", "external_thread_id": conv.external_thread_id})))
            db_session.flush()
            db_session.add(OutboundDispatch(dispatch_id=f"dsp-{tid}", task_id=tid, account_id=ACCOUNT,
                                            channel_type="ZALO", source_id=f"br:{tid}", delivery_status="queued"))
        db_session.commit()
        r = api_client.post(f"{base}/outbound-lease", headers=host, json={"uin": UIN})
        assert r.status_code == 200 and r.json()["leased"], r.text
        first = r.json()["leased"]
        first_receipt = connector.call("execute", command=first)["receipt"]
        for field in ("task_lease_generation", "account_lock_generation"):
            invalid = api_client.post(f"{base}/outbound-complete", headers=host, json={**first_receipt, field: True})
            assert invalid.status_code == 422
        completed = api_client.post(f"{base}/outbound-complete", headers=host, json=first_receipt)
        assert completed.status_code == 200 and completed.json()["status"] == "SUCCEEDED"
        duplicate = api_client.post(f"{base}/outbound-complete", headers=host, json=first_receipt)
        assert duplicate.status_code == 409
        r = api_client.post(f"{base}/outbound-lease", headers=host, json={"uin": UIN})
        assert r.status_code == 200 and r.json()["leased"], r.text
        command = r.json()["leased"]
        typed = RelayLeaseCommand.model_validate(command)
        assert typed.task_id == "p02-fixture-2"
        for diff in (
            {"account_id": "other-account"}, {"uin": "123"}, {"raw_thread_id": "different-target"},
            {"worker_id": relay_worker_prefix(user.id, "another-session", UIN) + "a" * 32},
            {"task_lease_generation": True}, {"account_lock_generation": 0},
        ):
            assert not connector.call("execute", command={**command, **diff})["ok"]
        receipt = connector.call("execute", command=command)
        assert receipt["ok"] and not receipt["replayed"]
        assert connector.call("status")["executions"] == 2
        # Drop the actual fixture receipt, model Bridge restart using its real
        # recovery function; the original task can NEVER be leased again.
        assert mark_crashed_sending_tasks_uncertain(db_session) >= 1
        assert db_session.get(Task, typed.task_id, populate_existing=True).status == TaskStatus.UNCERTAIN.value
        late = api_client.post(f"{base}/outbound-complete", headers=host, json=receipt["receipt"])
        assert late.status_code == 409
        replayed = connector.call("execute", command=command)
        assert replayed["replayed"] and replayed["receipt"] == receipt["receipt"]
        assert not connector.call("execute", command={**command, "task_lease_generation": typed.task_lease_generation + 1})["ok"]
        assert connector.call("status")["executions"] == 2
        blocked = api_client.post(f"{base}/outbound-lease", headers=host, json={"uin": UIN}).json()
        assert blocked["leased"] is None  # unresolved owner retained for reconciliation
        assert db_session.get(Task, typed.task_id, populate_existing=True).status == "UNCERTAIN"
        assert db_session.get(Task, "p02-fixture-3", populate_existing=True).status == "PENDING"

    with Child(tmp_path, prefix) as restarted:
        assert restarted.ready["ok"]
        assert restarted.call("status")["executions"] == 2
        assert restarted.call("status")["received"] == 2
        assert restarted.call("status")["unacked"] == 0
        assert restarted.call("execute", command=command)["replayed"]
        assert restarted.call("status")["executions"] == 2


def test_connector_crash_preserves_unacked_and_requires_explicit_fence(tmp_path):
    prefix = relay_worker_prefix("fixture-user", "fixture-session", UIN)
    with Child(tmp_path, prefix) as connector:
        assert connector.ready["ok"]
        assert connector.call("receive", account_id=ACCOUNT, message=synthetic_message("8001", 1))["new"]
        connector.process.kill()
        connector.process.wait(timeout=10)
    owner = tmp_path / f"{ACCOUNT}.owner"
    assert owner.exists()  # abrupt stop cannot prove closure from a stale journal alone
    with Child(tmp_path, prefix) as blocked:
        assert blocked.ready == {"ok": False, "error": "OWNER_EXISTS"}
    # Test coordinator verifies the exact known child PID exited. This is an
    # explicit fixture-only reconciliation, not an automatic production fence.
    assert connector.process.poll() is not None
    owner.unlink()
    with Child(tmp_path, prefix) as restarted:
        assert restarted.ready["ok"]
        assert restarted.call("drain")["messages"] == [synthetic_message("8001", 1)]
        assert restarted.call("receive", account_id=ACCOUNT, message=synthetic_message("8001", 1))["new"] is False
        assert restarted.call("status")["received"] == 1
        assert restarted.call("status")["unacked"] == 1
