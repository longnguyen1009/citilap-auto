"""Offline acceptance checks for the sales controls."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.autosale.inbox_control import configure, dispatch_block, mode_for, panel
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
    task.referenced_skus_json = '["A"]'
    for snapshot in ('{"A":{"sku":"B","status":"CON_HANG"}}', '{"A":{"sku":"A","status":"SAP_VE"}}'):
        task.catalog_snapshot_json = snapshot
        assert dispatch_block(db, task, conv) == "INBOX_V5_STOCK"
    task.catalog_snapshot_json = '{"A":{"sku":"A","status":"CON_HANG"}}'
    assert dispatch_block(db, task, conv) is None
    task.payload_json = '{"text":"test","customer_text":"Khác"}'
    assert dispatch_block(db, task, conv) == "INBOX_V5_CONTEXT"
    batch = {"text": "test", "last_customer_message_id": "m", "customer_text": "Shop ơi\nCòn máy không?"}
    task.payload_json = json.dumps(batch)
    assert dispatch_block(db, task, conv) is None
    for mismatch in ({"last_customer_message_id": "older"}, {"customer_text": "Khác"}, {"external_thread_id": "other"}):
        task.payload_json = json.dumps({**batch, **mismatch})
        assert dispatch_block(db, task, conv) == "INBOX_V5_CONTEXT"
    task.payload_json = json.dumps(batch)
    task.idempotency_key = "followup:abc"
    assert dispatch_block(db, task, conv) == "INBOX_V5_FOLLOWUP"


def test_review_never_auto_sends(db_session):
    configure(db_session, "acc_sale_2", "review", "default")
    task = Task(account_id="acc_sale_2", created_at=utcnow() + timedelta(seconds=1))
    assert dispatch_block(db_session, task, None) == "INBOX_V5_REVIEW"
