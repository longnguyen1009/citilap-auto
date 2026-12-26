import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import app
from app.api.routes_connections import _local_poll_label
from app.config import settings
from app.connectors import ctdozlite
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import Account, ExternalConnection
from app.core.worker import BackgroundWorkerManager
from app.db import get_db


def test_zalo_local_ports_and_remote_relays(db_session, monkeypatch):
    db = db_session
    ensure_desk_sync_tables(db)
    monkeypatch.setattr(settings, "admin_api_token", "phase9-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    client = TestClient(app, headers={"Authorization": "Bearer phase9-offline"})

    def bind(uid, port=17890, relay=False):
        return client.post("/api/desk/v1/zalo/auto-bind", json={
            "uin": uid, "api_port": port, "relay_mode": relay,
        })

    assert bind("101", relay=True).status_code == 200
    assert bind("102").status_code == 200
    assert bind("102").status_code == 200
    assert bind("103").status_code == 409
    assert db.get(Account, "acc_zalo_103") is None
    assert bind("103", 17891).status_code == 200
    assert bind("103").status_code == 409
    assert bind("104", 17909, relay=True).status_code == 200
    assert set(ctdozlite.local_ports(db)) == {17890, 17891}

    page = client.get("/connections?tab=zalo")
    assert 'name="port" value="17892"' in page.text
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert csrf
    form = {"csrf_token": csrf[1], "port": 17890, "action": "write"}
    monkeypatch.setattr(ctdozlite, "_client", lambda port: nullcontext())
    monkeypatch.setattr(ctdozlite, "_identity", lambda client: {"uin": "105"})
    assert client.post("/api/connections/ctdozlite", data=form).status_code == 409
    launched = []
    monkeypatch.setattr(ctdozlite, "start", lambda port: launched.append(port))
    assert client.post("/api/connections/open-desk", data=form).status_code == 409
    assert launched == [17890]
    inbox = client.get("/inbox")
    assert 'name="desk_connection_id"' in inbox.text
    assert 'value="conn_ctdo_103"' in inbox.text
    assert 'value="conn_ctdo_101"' not in inbox.text
    selected = dict(form, desk_connection_id="conn_ctdo_103")
    headers = {"Accept": "application/json"}
    url = "/api/connections/open-desk"
    assert client.post(url, data=dict(selected, desk_connection_id="missing")).status_code == 404
    assert launched == [17890]
    with monkeypatch.context() as patch:
        def check_identity(client, expected):
            assert expected == "103"
            raise ctdozlite.SessionProblem("WRONG_UIN")

        patch.setattr(ctdozlite, "_identity", check_identity)
        result = client.post(url, data=selected, headers=headers).json()
        assert not result["ok"] and not result["bound_connection_id"]
        assert launched[-1] == 17891
        patch.setattr(ctdozlite, "_identity", lambda client, expected: {"uin": expected})
        result = client.post(url, data=selected, headers=headers).json()
        assert result["bound_connection_id"] == "conn_ctdo_103"
        assert result["port"] == 17891
    toggle = "/api/connections/conn_ctdo_102/toggle"
    assert client.post(toggle, follow_redirects=False).status_code == 403
    assert client.post(toggle, data=form, follow_redirects=False).is_redirect
    assert client.post("/api/connections/ctdozlite", data=form, follow_redirects=False).is_redirect
    assert ctdozlite.bind(db, 17890) == "conn_ctdo_105"
    assert client.post(toggle, data=form).status_code == 409
    assert not db.get(ExternalConnection, "conn_ctdo_102").enabled


def test_worker_local_poll_isolated_from_relay_and_delivery(db_session, monkeypatch):
    db = db_session
    ensure_desk_sync_tables(db)
    monkeypatch.setattr(settings, "admin_api_token", "phase9-offline")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    client = TestClient(app, headers={"Authorization": "Bearer phase9-offline"})
    for uid, port, relay in [("201", 17890, False), ("202", 17891, False), ("203", 17890, True)]:
        assert client.post("/api/desk/v1/zalo/auto-bind", json={
            "uin": uid, "api_port": port, "relay_mode": relay,
        }).status_code == 200
    calls = []

    def poll(conn, **kwargs):
        calls.append(conn.external_id)
        if conn.external_id == "201":
            raise ctdozlite.SessionProblem("NEEDS_QR")
        return {"ok": True, "messages": [], "partial_read": True}

    monkeypatch.setattr(ctdozlite, "poll_messages", poll)
    monkeypatch.setattr(settings, "offline_test_mode", False)
    mgr = BackgroundWorkerManager()
    factory = sessionmaker(bind=db.get_bind())
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)
    db.expire_all()
    first = db.get(ExternalConnection, "conn_ctdo_201")
    second = db.get(ExternalConnection, "conn_ctdo_202")
    assert sorted(calls) == ["201", "202"]
    assert first.status == "CONNECTED" and first.last_synced_at is None
    assert second.last_synced_at is None
    health = json.loads(first.health_json)
    assert health["local_poll"]["retry_seconds"] == 2
    assert json.loads(second.health_json)["local_poll"]["state"] == "PARTIAL"
    page = client.get("/connections?tab=zalo").text
    assert "Cần đăng nhập lại" in page and "Đồng bộ chưa đủ" in page
    assert "/api/connections/zalo/conn_ctdo_203/sync" not in page
    assert _local_poll_label(health, 17891) == "Chưa kiểm tra"
    health["local_poll"]["checked_at"] = int(time.time()) - 1000
    assert _local_poll_label(health, 17890) == "Kết quả kiểm tra đã cũ"
    mgr._last_connector_sync_mono = 0
    mgr._channel_health["zalo:conn_ctdo_201"]["retry_at"] = time.monotonic() + 60
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)
    assert calls.count("201") == 1 and calls.count("202") == 2
    mgr._last_connector_sync_mono = 0
    mgr._channel_health["zalo:conn_ctdo_201"]["retry_at"] = 0
    monkeypatch.setattr(ctdozlite, "poll_messages", lambda *a, **kw: {"ok": True, "messages": []})
    with ThreadPoolExecutor(max_workers=1) as pool:
        mgr._run_omnichannel_connectors_tick(factory, pool=pool)
    db.refresh(first)
    recovered = json.loads(first.health_json)["local_poll"]
    assert recovered["state"] == "OK" and recovered["retry_seconds"] == 0
    assert first.last_synced_at is not None


@pytest.mark.parametrize("logged_in, expected", [(False, "NEEDS_QR"), (True, "WRONG_UIN")])
def test_poll_identity_reason(logged_in, expected):
    def status(request):
        return httpx.Response(200, json={"app": "ctdozlite", "logged_in": logged_in, "uin": "202"})

    with httpx.Client(transport=httpx.MockTransport(status), base_url="http://localhost") as client:
        with pytest.raises(ctdozlite.SessionProblem, match=expected):
            ctdozlite._identity(client, "201")
