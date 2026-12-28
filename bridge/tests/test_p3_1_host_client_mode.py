"""P3.1 offline tests: Host vs Client separation, server-side Host RBAC, Host-off Client reads, and --mode host launch."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.connectors import ctdozlite, ctdozlite_supervisor
from app.core.desk_collab import create_desk_user
from app.core.desk_media import save_durable_media_blob
from app.core.desk_sync import ensure_desk_sync_tables
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ExternalConnection,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    utcnow,
)
from app.db import get_db


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(24, 140, 230)).save(buf, format="PNG")
    return buf.getvalue()


def _seed_zalo_fixture(db_session: Session, *, conn_enabled: bool = True) -> dict[str, str]:
    ensure_desk_sync_tables(db_session)
    acc = Account(
        id="acc_zalo_901122",
        name="Zalo Long P31",
        channel_type=ChannelType.ZALO.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_DRAFT.value,
    )
    conn = ExternalConnection(
        id="conn_ctdo_901122",
        connector_type="zalo_ctdozlite",
        label="Long Citilap",
        account_id=acc.id,
        external_id="901122",
        perm_level="full",
        enabled=conn_enabled,
        status="CONNECTED" if conn_enabled else "DISCONNECTED",
        meta_json=json.dumps({"api_port": 17890}),
    )
    conv = Conversation(
        id="conv_p31_zalo_1",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id="zalo:conn_ctdo_901122:778899",
        customer_name="Khach Hang P31",
    )
    db_session.add_all([acc, conn, conv])
    db_session.commit()

    asset, _, _ = save_durable_media_blob(
        db_session,
        raw_bytes=_tiny_png_bytes(),
        original_filename="laptop.png",
        title="Ảnh laptop P31",
    )
    msg = Message(
        id="msg_p31_1",
        conversation_id=conv.id,
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        sender_origin=SenderOrigin.CUSTOMER.value,
        external_msg_id="zalo_ext_p31_1",
        content_text="Cho em hoi ThinkPad X1 Carbon",
        created_at=utcnow(),
    )
    db_session.add(msg)
    db_session.flush()
    db_session.add(
        MessageContent(
            message_id=msg.id,
            sender_name="Khach Hang P31",
            content_kind="IMAGE",
            media_urls_json=json.dumps([f"/api/desk/v1/media/{asset.id}/bytes"]),
            metadata_json=json.dumps(
                {
                    "attachments": [
                        {
                            "asset_id": asset.id,
                            "desk_url": f"/api/desk/v1/media/{asset.id}/bytes",
                        }
                    ]
                }
            ),
        )
    )
    db_session.commit()
    return {
        "account_id": acc.id,
        "connection_id": conn.id,
        "conversation_id": conv.id,
        "asset_id": asset.id,
    }


def _issue_user_token(
    db_session: Session,
    *,
    username: str,
    role: str,
    allowed_account_ids: list[str],
) -> str:
    _user, _sess, raw_tok = create_desk_user(
        db_session,
        username=username,
        display_name=username,
        role=role,
        allowed_account_ids=allowed_account_ids,
        explicit_account_scope=bool(allowed_account_ids),
        permissions={
            "view": True,
            "send": True,
            "read_attachments": True,
            "assign": role != "SALE",
            "ai": True,
            "admin": role in ("OWNER", "ADMIN"),
            "export": role != "SALE",
        },
    )
    assert raw_tok
    return raw_tok


def test_p31_bootstrap_reports_server_authoritative_host_authorized(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p31-master-token")
    ids = _seed_zalo_fixture(db_session, conn_enabled=True)
    sale_tok = _issue_user_token(
        db_session,
        username="sale_p31_boot",
        role="SALE",
        allowed_account_ids=[ids["account_id"]],
    )
    admin_tok = _issue_user_token(
        db_session,
        username="admin_p31_boot",
        role="ADMIN",
        allowed_account_ids=[],
    )
    owner_tok = _issue_user_token(
        db_session,
        username="owner_p31_boot",
        role="OWNER",
        allowed_account_ids=[],
    )

    client = _make_client(db_session)
    try:
        r_sale = client.get("/api/desk/v1/bootstrap", headers={"Authorization": f"Bearer {sale_tok}"})
        assert r_sale.status_code == 200, r_sale.text
        b_sale = r_sale.json()
        assert b_sale["host_authorized"] is False
        assert b_sale["server_role"] == "SALE"

        r_admin = client.get("/api/desk/v1/bootstrap", headers={"Authorization": f"Bearer {admin_tok}"})
        assert r_admin.status_code == 200, r_admin.text
        b_admin = r_admin.json()
        assert b_admin["host_authorized"] is True
        assert b_admin["server_role"] == "ADMIN"

        r_owner = client.get("/api/desk/v1/bootstrap", headers={"Authorization": f"Bearer {owner_tok}"})
        assert r_owner.status_code == 200, r_owner.text
        b_owner = r_owner.json()
        assert b_owner["host_authorized"] is True
        assert b_owner["server_role"] == "OWNER"

        r_master = client.get(
            "/api/desk/v1/bootstrap",
            headers={"Authorization": "Bearer p31-master-token"},
        )
        assert r_master.status_code == 200, r_master.text
        b_master = r_master.json()
        assert b_master["host_authorized"] is True
        assert b_master["server_role"] == "OWNER"
    finally:
        app.dependency_overrides.clear()


def test_p31_sale_blocked_from_host_only_zalo_and_open_desk_endpoints(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p31-master-token")
    ids = _seed_zalo_fixture(db_session, conn_enabled=True)
    sale_tok = _issue_user_token(
        db_session,
        username="sale_p31_blocked",
        role="SALE",
        allowed_account_ids=[ids["account_id"]],
    )
    h_sale = {"Authorization": f"Bearer {sale_tok}"}
    h_master = {"Authorization": "Bearer p31-master-token"}

    client = _make_client(db_session)
    try:
        r_bind = client.post(
            "/api/desk/v1/zalo/auto-bind",
            headers=h_sale,
            json={"uin": "901122", "display_name": "Long", "api_port": 17890, "version": "0.2.0-beta"},
        )
        assert r_bind.status_code == 403
        assert r_bind.json()["detail"] == "HOST_ROLE_REQUIRED"

        r_lease = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers=h_sale,
            json={"uin": "901122", "lease_seconds": 30},
        )
        assert r_lease.status_code == 403
        assert r_lease.json()["detail"] == "HOST_ROLE_REQUIRED"

        r_complete = client.post(
            "/api/desk/v1/zalo/outbound-complete",
            headers=h_sale,
            json={
                "uin": "901122",
                "task_id": "task_fake",
                "task_lease_generation": 1,
                "account_lock_generation": 1,
                "outcome": "FAILED",
                "error_message": "test",
            },
        )
        assert r_complete.status_code == 403
        assert r_complete.json()["detail"] == "HOST_ROLE_REQUIRED"

        r_open_desk = client.post(
            "/api/connections/open-desk",
            headers=h_sale,
            data={"port": "17890"},
        )
        assert r_open_desk.status_code in (401, 403)

        # Master token is allowed to call Host lease endpoint (returns ok with leased=None when queue empty)
        r_master_lease = client.post(
            "/api/desk/v1/zalo/outbound-lease",
            headers=h_master,
            json={"uin": "901122", "lease_seconds": 30},
        )
        assert r_master_lease.status_code == 200, r_master_lease.text
        assert r_master_lease.json()["ok"] is True
    finally:
        app.dependency_overrides.clear()


def test_p31_host_off_client_can_still_read_history_search_media_and_sees_send_blocked(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_api_token", "p31-master-token")
    ids = _seed_zalo_fixture(db_session, conn_enabled=True)
    # Simulate Host turned off / paused on Bridge (connection disconnected & account paused)
    conn = db_session.get(ExternalConnection, ids["connection_id"])
    acc = db_session.get(Account, ids["account_id"])
    assert conn is not None and acc is not None
    conn.status = "DISCONNECTED"
    conn.perm_level = "read_only"
    acc.stop_flag = True
    db_session.commit()

    sale_tok = _issue_user_token(
        db_session,
        username="sale_p31_host_off",
        role="SALE",
        allowed_account_ids=[ids["account_id"]],
    )
    h_sale = {"Authorization": f"Bearer {sale_tok}"}

    client = _make_client(db_session)
    try:
        r_threads = client.get("/api/desk/v1/threads", headers=h_sale)
        assert r_threads.status_code == 200, r_threads.text
        threads = r_threads.json()["threads"]
        assert len(threads) == 1
        assert threads[0]["id"] == ids["conversation_id"]
        assert threads[0]["capabilities"]["send_text"] is False
        assert threads[0]["send_block_reason"]

        r_search = client.get("/api/desk/v1/threads?q=ThinkPad", headers=h_sale)
        assert r_search.status_code == 200, r_search.text
        assert any(t["id"] == ids["conversation_id"] for t in r_search.json()["threads"])

        r_msgs = client.get(
            f"/api/desk/v1/threads/{ids['conversation_id']}/messages?mark_read=false",
            headers=h_sale,
        )
        assert r_msgs.status_code == 200, r_msgs.text
        msg_body = r_msgs.json()
        assert len(msg_body["messages"]) == 1
        assert "ThinkPad" in (
            msg_body["messages"][0].get("content_text")
            or msg_body["messages"][0].get("caption_text")
            or ""
        )
        assert msg_body["conversation"]["capabilities"]["send_text"] is False
        assert msg_body["conversation"]["send_block_reason"]

        r_media = client.get(f"/api/desk/v1/media/{ids['asset_id']}/bytes", headers=h_sale)
        assert r_media.status_code == 200
        assert r_media.headers["content-type"].startswith("image/png")

        # Also verify when connection is completely disabled (enabled=False), direct history & media remain readable and send is blocked
        conn.enabled = False
        db_session.commit()
        r_msgs_dis = client.get(
            f"/api/desk/v1/threads/{ids['conversation_id']}/messages?mark_read=false",
            headers=h_sale,
        )
        assert r_msgs_dis.status_code == 200, r_msgs_dis.text
        assert r_msgs_dis.json()["conversation"]["capabilities"]["send_text"] is False
        assert r_msgs_dis.json()["conversation"]["send_block_reason"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.skipif(ctdozlite.os.name != "nt", reason="Windows Desk launcher")
def test_p31_ctdozlite_start_local_fork_passes_explicit_mode_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ctdozlite.settings, "connectors_state_dir", str(tmp_path))
    monkeypatch.setattr(ctdozlite.settings, "offline_test_mode", False)
    fake_fork = tmp_path / "citilap-desk.exe"
    fake_fork.write_bytes(b"local-desk-fork")
    monkeypatch.setattr(ctdozlite, "DESK_LOCAL_BINARIES", (fake_fork,))
    monkeypatch.setattr(ctdozlite_supervisor, "_is_desk_instance_lock_held", lambda _h: False)
    monkeypatch.setattr(ctdozlite_supervisor, "_is_loopback_port_listening", lambda _p: False)
    launches: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(ctdozlite.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))

    assert ctdozlite.start(17890) is True
    assert len(launches) == 1
    argv, _kw = launches[0]
    assert argv[:4] == [str(fake_fork), "--mode", "host", "--gui"]
    assert "--api-port" in argv and "17890" in argv
