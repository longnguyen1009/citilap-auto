"""Z03 two clients confirming one preview concurrently on disposable PostgreSQL 16."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p04_postgres import _assert_real_postgres16, _override_pg_db
from test_p11_reply_safety import _add_zalo_msg, _seed_zalo_conv
from test_postgres_concurrency import pg_session_factory as pg_session_factory

from app.api import app
from app.config import settings
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import Task
from app.db import get_db


def test_z03_concurrent_confirmation_creates_one_task(pg_session_factory, monkeypatch):
    engine, factory = pg_session_factory
    _assert_real_postgres16(engine, factory)
    monkeypatch.setattr(settings, "admin_api_token", "forward-fixture-only")
    monkeypatch.setattr(settings, "ai_provider_mode", "9router")
    monkeypatch.setitem(app.dependency_overrides, get_db, _override_pg_db(factory))
    with factory() as db:
        ensure_desk_sync_tables(db)
        _, source, _ = _seed_zalo_conv(db, "pgsrc")
        _, target, _ = _seed_zalo_conv(db, "pgdst")
        msg, _ = _add_zalo_msg(db, source, msg_id="pgoriginal", ext_id="81234", text_body="Hẹn gặp")
        path = f"/api/desk/v1/threads/{source.id}/messages/{msg.id}/forward"
        target_id = target.id
        db.commit()

    def post(ticket=""):
        client = TestClient(app, headers={"Authorization": f"Bearer {settings.admin_api_token}"})
        try:
            response = client.post(path, json={"target_id": target_id, "confirmation": ticket})
            assert response.status_code == 200, response.text
            return response.json()
        finally:
            client.close()

    confirmation = post()["confirmation"]
    ready = Barrier(2)

    def confirm():
        ready.wait(timeout=10)
        return post(confirmation)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm) for _ in range(2)]
        results = [f.result(timeout=30) for f in futures]
    assert sum(r["action"] == "IDEMPOTENT_REPLAY" for r in results) == 1
    with factory() as db:
        task = db.scalars(select(Task).where(Task.conversation_id == target_id)).one()
        assert {r["created_task_id"] for r in results} == {task.id}
