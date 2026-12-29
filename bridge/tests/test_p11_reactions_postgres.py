"""Z02 two clients reacting to one message concurrently on disposable PostgreSQL 16."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p04_postgres import _assert_real_postgres16, _override_pg_db
from test_p11_reply_safety import _add_zalo_msg, _seed_zalo_conv
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.api import app
from app.config import settings
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import ConversationContext, Task
from app.core.zalo_reactions import observe_relay
from app.db import get_db


def test_z02_concurrent_reaction_creates_one_task(pg_session_factory, monkeypatch):
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    monkeypatch.setattr(settings, "admin_api_token", "reaction-fixture-only")
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    monkeypatch.setitem(app.dependency_overrides, get_db, _override_pg_db(factory))
    with factory() as db:
        ensure_desk_sync_tables(db)
        _, conv, conn = _seed_zalo_conv(db, "rxpg", connector_type="zalo_ctdozlite", account_id="acc_zalo_61001")
        conn.external_id = "61001"
        conn.meta_json = json.dumps({"relay_mode": True, "own_id": "61001", "version": "0.2.0-beta"})
        conv.external_thread_id = f"zalo:{conn.id}:774411"
        db.add(ConversationContext(conversation_id=conv.id, peer_kind="GROUP", native_thread_id="774411",
                                   display_name="Group", provider="ctdozlite"))
        msg, _ = _add_zalo_msg(db, conv, msg_id="rxpgmsg", ext_id="9007199254740993",
                                text_body="Original", metadata={"cli_msg_id": "9222"})
        cid = conv.id
        path = f"/api/desk/v1/threads/{cid}/messages/{msg.id}/reaction"
        db.commit()
        observe_relay(db, conn)

    ready = Barrier(2)

    def react(index):
        client = TestClient(app, headers={"Authorization": f"Bearer {settings.admin_api_token}"})
        try:
            ready.wait(timeout=10)
            return client.post(path, json={
                "icon": ["👍", "😢"][index], "request_id": f"concurrent_request_{index}", "previous_task_id": "",
                "expected_context_version": 1, "expected_handoff_version": 1,
            })
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(react, i) for i in range(2)]
        results = [f.result(timeout=30) for f in futures]
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    winner = next(r.json() for r in results if r.status_code == 200)
    with factory() as db:
        task = db.scalars(select(Task).where(Task.conversation_id == cid)).one()
        assert task.id == winner["task_id"]
        assert json.loads(task.payload_json)["icon"] == winner["icon"]
