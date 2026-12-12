"""Offline acceptance checks for the sales controls."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.autosale.inbox_control import configure, dispatch_block, mode_for, panel, restrict_reply
from app.config import settings
from app.core.models import Account, AuditLog, Conversation, Message, SystemFlag, Task, utcnow


def test_control_page_and_post(db_session, monkeypatch):
    from app.api import app
    from app.db import get_db

    monkeypatch.setattr(settings, "admin_api_token", "offline_test_v5")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db_session)
    with TestClient(app, follow_redirects=False) as client:
        url = "/api/brain/sales/control"
        data = dict(account_id="acc_sale_1", mode="pilot", expected="default")
        assert client.post(url, data=data).status_code in (401, 403)
        client.headers.update({"Authorization": "Bearer offline_test_v5"})
        page = client.get("/brain?tab=sales")
        assert page.status_code == 200 and url in page.text
        assert client.post(url, data=data).status_code == 403
        data["csrf_token"] = client.cookies["bridge_csrf"]
        assert client.post(url, data=data).status_code == 303
        assert mode_for(db_session, "acc_sale_1") == "pilot"
        assert db_session.get(Account, "acc_sale_1").messenger_mode == "HUMAN_ONLY"
        assert mode_for(db_session, "acc_sale_2") == "inherit"
        stale = client.post(url, data=dict(data, mode="inherit"))
        assert "kind=danger" in stale.headers["location"]
        assert db_session.query(AuditLog).filter_by(action="INBOX_V5_MODE").count() == 1


def test_change_fences_old_tasks_even_after_revert(db_session):
    db = db_session
    aid = "acc_sale_2"
    db.get(SystemFlag, "STOP_ALL").value = "TRUE"
    task = Task(account_id=aid, created_at=utcnow() - timedelta(minutes=1))
    with pytest.raises(ValueError):
        configure(db, aid, "unknown", "default")
    configure(db, aid, "review", "default")
    token = next(r["expected"] for r in panel(db)["rows"] if r["account"].id == aid)
    configure(db, aid, "inherit", token)
    assert panel(db)["stopped"]
    assert dispatch_block(db, task, None) == "INBOX_V5_CHANGED"


def test_pilot_requires_versions_latest_customer_and_stock(db_session):
    db = db_session
    aid = "acc_sale_2"
    configure(db, aid, "pilot", "default")
    conv = Conversation(id="c", account_id=aid, channel_type="PERSONAL", external_thread_id="ext")
    db.add(conv)
    db.flush()
    task = Task(account_id=aid, created_at=utcnow() + timedelta(seconds=1), payload_json='{"text":"test"}')
    assert dispatch_block(db, task, conv) == "INBOX_V5_CONTEXT"
    task.expected_context_v = task.expected_handoff_v = 1
    task.expected_policy_v = "v1"
    assert dispatch_block(db, task, conv) == "INBOX_V5_CONTEXT"
    db.add(Message(id="m", conversation_id="c", account_id=aid, channel_type="PERSONAL",
                   sender_origin="CUSTOMER", external_msg_id="msg", content_text="Còn máy không?"))
    db.flush()
    task.payload_json = '{"text":"test","customer_text":"Còn máy không?"}'
    assert dispatch_block(db, task, conv) == "INBOX_V5_STOCK"
    task.idempotency_key = "followup:abc"
    assert dispatch_block(db, task, conv) == "INBOX_V5_FOLLOWUP"


@pytest.mark.parametrize(("score", "intent", "status", "expected"), [
    (95, "stock", "CON_HANG", "auto"), (94, "price", "CON_HANG", "draft"),
    (100, "close", "CON_HANG", "draft"), (100, "price", "SAP_VE", "draft"),
])
def test_pilot_boundary(score, intent, status, expected):
    quality = dict(route="auto", score=score, summary="")
    restrict_reply("pilot", dict(shortlist=[dict(sku="A")], intent_hint=intent),
                   quality, [dict(sku="A", status=status)], "OPEN")
    assert quality["route"] == expected
    quality["route"] = "handoff"
    restrict_reply("review", {}, quality, [], "OPEN")
    assert quality["route"] == "handoff"
