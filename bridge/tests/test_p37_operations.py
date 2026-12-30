"""Synthetic Mini PC role gates, observability and isolated recovery drill."""
import errno
import io
import os
import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from threading import Event, current_thread
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import cli
from app.config import settings
from app.core import desk_media, mini_pc
from app.core.engine import is_stop_all_enabled, post_restore_quarantine
from app.core.models import Conversation, MediaAsset, Message, Task, utcnow
from app.core.observability_rollout import build_observability_snapshot
from app.core.worker import worker_manager


@pytest.mark.parametrize(("role", "offline"), [("api_only", False), ("worker_only", False), ("all", True)])
def test_no_duplicate_maintenance(monkeypatch, role, offline):
    monkeypatch.setattr(mini_pc, "settings", SimpleNamespace(bridge_process_role=role, offline_test_mode=offline))
    monkeypatch.setattr(mini_pc, "Thread", lambda **kw: pytest.fail("unexpected scheduler"))
    with mini_pc.periodic_maintenance(lambda: pytest.fail("unexpected DB")):
        pass


def test_all_maintenance_isolated_jobs_and_shutdown(monkeypatch, caplog):
    from app.core import desk_collab

    # Only replace the scheduler's settings. Global offline guards remain enabled.
    monkeypatch.setattr(mini_pc, "settings", SimpleNamespace(bridge_process_role="all", offline_test_mode=False))
    busy, rotated, release, finished = (Event() for _ in range(4))
    owners, opened, closed = set(), [], []

    @contextmanager
    def factory():
        owners.add(current_thread())
        session = object()
        opened.append(session)
        try:
            yield session
        finally:
            closed.append(session)

    def sla(db):
        if busy.is_set():
            rotated.set()
        return ["fixture"]

    def media(db, *, limit):
        assert limit == 15
        if not busy.is_set():
            busy.set()
            raise OSError("private-fixture")
        assert release.wait(3)
        finished.set()
        return {"mirrored": 1}

    monkeypatch.setattr(desk_collab, "escalate_overdue_waiting_conversations", sla)
    monkeypatch.setattr(desk_media, "mirror_inbound_cdn_images", media)
    with mini_pc.periodic_maintenance(factory, interval=0.01):
        try:
            assert rotated.wait(2)
        finally:
            release.set()
        assert finished.wait(2)
    assert len(owners) == 2 and all(not t.is_alive() for t in owners)
    assert set(opened) == set(closed)
    assert "OSError" in caplog.text and "private-fixture" not in caplog.text


def test_admin_disk_usage_and_unknown(db_session, tmp_path, monkeypatch):
    root = tmp_path / "fake-vault"
    (root / "thumbs").mkdir(parents=True)
    (root / "orphan").write_bytes(b"12345")
    (root / "thumbs" / "thumb").write_bytes(b"67")
    monkeypatch.setattr(settings, "media_library_dir", str(root))
    monkeypatch.setattr(mini_pc, "shutil", SimpleNamespace(
        disk_usage=lambda path: SimpleNamespace(total=100, used=100, free=0)))
    def snapshot(**kwargs):
        return build_observability_snapshot(db_session, system_probe=lambda: {}, **kwargs)

    storage = snapshot()["storage"]
    assert storage["media_asset_bytes"] == 0 and storage["media_folder_bytes"] == 7
    assert storage["volume_total_bytes"] == storage["volume_used_bytes"] == 100
    assert storage["volume_free_bytes"] == 0
    assert storage["media_min_free_bytes"] == settings.media_min_free_bytes
    assert storage["media_thumb_budget_bytes"] == settings.media_thumb_budget_bytes
    assert str(root) not in str(storage)
    monkeypatch.setattr(mini_pc.shutil, "disk_usage", lambda path: pytest.fail("scoped disk access"))
    assert "storage" not in snapshot(allowed_account_ids=("acc_sale_1",))
    assert "storage" not in snapshot(include_host_resources=False)

    def unavailable(path):
        raise PermissionError(str(path))

    monkeypatch.setattr(mini_pc.shutil, "disk_usage", unavailable)
    storage = snapshot()["storage"]
    assert storage["media_folder_bytes"] is None and storage["volume_free_bytes"] is None
    assert str(root) not in str(storage)


@pytest.mark.parametrize(("role", "command"), [("api_only", "worker"), ("worker_only", "serve")])
def test_role_rejection_before_db(monkeypatch, role, command):
    monkeypatch.setattr(settings, "bridge_process_role", role)
    monkeypatch.setattr(cli, "init_db", lambda: pytest.fail("opened DB"))
    with pytest.raises(SystemExit) as error:
        cli.main([command])
    assert error.value.code == 2
    if role == "api_only":
        assert worker_manager.start() == (False, "API_ONLY")
        assert worker_manager.run_single_cycle()["action"] == "API_ONLY"
        assert worker_manager.orchestrator.run_account_tick(None, account_id="blocked")["action"] == "API_ONLY"
        assert not worker_manager.dispatch_connector_human_task("blocked", "task")
        assert not worker_manager.dispatch_personal_human_task("blocked", "task")
        assert not worker_manager.start_omnichannel_sync_daemon()


def test_one_worker_per_profile_root(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "profiles_base_dir", str(tmp_path / "isolated"))
    with mini_pc.worker_owner():
        with pytest.raises(RuntimeError, match="WORKER_OWNERSHIP_UNAVAILABLE"):
            with mini_pc.worker_owner():
                pytest.fail("duplicate worker")
    with mini_pc.worker_owner():
        pass


def test_admin_metrics_and_recovery(db_session, monkeypatch):
    from app.core.models import ExternalConnection

    now = utcnow()
    monkeypatch.setattr(settings, "sale_handoff_sla_seconds", 180)
    db_session.add(ExternalConnection(id="fake37", connector_type="zalo_ctdozlite", label="Test",
                                      external_id="9037", account_id="acc_sale_1", enabled=True))
    task = Task(id="old", type="MESSENGER_SEND", account_id="acc_sale_1", idempotency_key="old",
                created_at=now-timedelta(seconds=179))
    db_session.add(task)
    db_session.commit()
    mini_pc.record_push("fake37", now, {"total_ms": 12, "token": "sensitive"}, True)
    mini_pc.record_push("fake37", now, {"total_ms": 14}, False)

    def snapshot(seconds, **kwargs):
        return build_observability_snapshot(db_session, now=now+timedelta(seconds=seconds),
                                            system_probe=lambda: {}, **kwargs)

    before = snapshot(0)
    assert before["storage"]["database_bytes"] > 0
    assert not before["queue"]["age_alert"] and snapshot(1)["queue"]["age_alert"]
    push = next(c for c in before["connections"] if c["id"] == "fake37")["host_push"]
    assert push["ack_ready_at"] and push["stages"]["total_ms"] == 14 and "token" not in push["stages"]
    scoped = snapshot(1, include_host_resources=False, allowed_account_ids=("acc_sale_1",))
    assert "storage" not in scoped and all("host_push" not in c for c in scoped["connections"])
    task.status = "UNCERTAIN"
    db_session.commit()
    after = snapshot(2)
    assert not after["queue"]["age_alert"] and after["queue"]["uncertain_count"] == 1


def _image():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(out, "PNG")
    return out.getvalue()


def test_connector_isolation_and_recovery(db_session, monkeypatch):
    from collections import OrderedDict

    from app.core.models import ExternalConnection

    monkeypatch.setattr(mini_pc, "_push", OrderedDict())
    now = utcnow()
    for i in (1, 2):
        db_session.add(ExternalConnection(id=f"synthetic{i}", connector_type="zalo_ctdozlite",
                                         label=f"Test{i}", external_id=f"9037{i}", account_id="acc_sale_1",
                                         enabled=True, status="CONNECTED"))
    db_session.commit()

    def snapshot():
        result = build_observability_snapshot(db_session, system_probe=lambda: {})
        return {c["id"]: c for c in result["connections"]}

    first = db_session.get(ExternalConnection, "synthetic1")
    first.enabled = False
    db_session.commit()
    mini_pc.record_push("synthetic2", now, {"commit_ms": 4}, True)
    disabled = snapshot()
    assert disabled["synthetic1"]["state"] == "DISABLED"
    assert disabled["synthetic1"]["host_push"] is None
    assert disabled["synthetic2"]["host_push"]["ack_ready_at"]
    first.enabled = True
    db_session.commit()
    mini_pc.record_push("synthetic1", now, {"commit_ms": 9}, True)
    recovered = snapshot()
    assert recovered["synthetic1"]["state"] != "DISABLED"
    assert recovered["synthetic1"]["host_push"]["stages"]["commit_ms"] == 9
    assert recovered["synthetic2"]["host_push"] == disabled["synthetic2"]["host_push"]


def test_disk_full_then_retry(db_session, tmp_path, monkeypatch):
    folder = tmp_path / "vault"
    monkeypatch.setattr(settings, "media_library_dir", str(folder))
    with monkeypatch.context() as patch:
        def full(*args):
            raise OSError(errno.ENOSPC, "synthetic")
        patch.setattr(desk_media.os, "replace", full)
        with pytest.raises(OSError) as error:
            desk_media.save_durable_media_blob(db_session, raw_bytes=_image(), original_filename="x.png")
        assert error.value.errno == errno.ENOSPC
    assert not list(folder.glob("*.tmp"))
    assert db_session.query(MediaAsset).count() == 0
    asset, _, _ = desk_media.save_durable_media_blob(db_session, raw_bytes=_image(), original_filename="x.png")
    assert desk_media.resolve_desk_media_asset(db_session, asset.id)[1].read_bytes() == _image()


def test_encrypted_restore_offline(db_session, tmp_path, monkeypatch):
    # Fixed names and tiny synthetic data only. All writers quiescent during this snapshot.
    source = tmp_path / "source"
    monkeypatch.setattr(settings, "media_library_dir", str(source))
    db = db_session
    asset, _, _ = desk_media.save_durable_media_blob(db, raw_bytes=_image(), original_filename="x.png")
    asset_id, filename = asset.id, asset.file_name
    db.add(Conversation(id="c37", channel_type="PERSONAL", account_id="acc_sale_1", external_thread_id="peer37"))
    db.flush()
    db.add(Message(id="m37", conversation_id="c37", channel_type="PERSONAL", account_id="acc_sale_1",
                   external_msg_id="ext37", content_text="synthetic history"))
    for state in ("PENDING", "SENDING", "LEASED", "UNCERTAIN"):
        db.add(Task(id=state, status=state, account_id="acc_sale_1", conversation_id="c37",
                    type="MESSENGER_SEND", idempotency_key=state))
    db.commit()
    image = io.BytesIO()
    with ZipFile(image, "w") as archive:
        archive.writestr("db", db.connection().connection.driver_connection.serialize())
        archive.write(source / filename, "media")
    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    nonce = os.urandom(12)
    sealed = cipher.encrypt(nonce, image.getvalue(), b"p37-test")
    with pytest.raises(InvalidTag):
        cipher.decrypt(nonce, sealed[:-1], b"p37-test")
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    restored = isolated / "clone.sqlite"
    with ZipFile(io.BytesIO(cipher.decrypt(nonce, sealed, b"p37-test"))) as bundle:
        restored.write_bytes(bundle.read("db"))
        (isolated / filename).write_bytes(bundle.read("media"))
    monkeypatch.setattr(settings, "media_library_dir", str(isolated))
    with sqlite3.connect(restored) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    conn.close()
    engine = create_engine(f"sqlite:///{restored}")
    try:
        with Session(engine) as clone:
            assert post_restore_quarantine(clone) == 3
            assert is_stop_all_enabled(clone)
            assert clone.get(Message, "m37").content_text == "synthetic history"
            assert desk_media.resolve_desk_media_asset(clone, asset_id)[1].read_bytes() == _image()
            assert not (isolated / "thumbs").exists()
            restored_asset = clone.get(MediaAsset, asset_id)
            assert restored_asset is not None
            thumb = desk_media.ensure_image_thumbnail(
                isolated, restored_asset.sha256_hex, source_path=isolated / filename,
            )
            assert thumb and thumb.is_file() and thumb.parent == isolated / "thumbs"
            assert clone.get(Task, "UNCERTAIN").status == "UNCERTAIN"
            assert clone.query(Task).filter_by(status="QUARANTINED_RESTORE").count() == 3
        with Session(engine) as reopened:
            assert is_stop_all_enabled(reopened)
            assert reopened.get(Task, "UNCERTAIN").status == "UNCERTAIN"
            for state in ("PENDING", "LEASED", "SENDING"):
                assert reopened.get(Task, state).status == "QUARANTINED_RESTORE"
            assert reopened.get(Message, "m37").content_text == "synthetic history"
            assert desk_media.resolve_desk_media_asset(reopened, asset_id)[1].read_bytes() == _image()
        db.expire_all()
        assert db.get(Task, "SENDING").status == "SENDING"
    finally:
        engine.dispose()
