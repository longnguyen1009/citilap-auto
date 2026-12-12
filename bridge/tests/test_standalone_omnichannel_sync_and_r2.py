"""Offline verification for standalone Omnichannel Sync (Meta Fanpage 2-way, Zalo, Cloudflare R2)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.catalog.adapter import CatalogAdapter
from app.catalog.r2_storage import build_r2_object_key, build_r2_public_url, upload_bytes_to_r2
from app.config import settings
from app.connectors.meta_graph import sync_meta_page_conversations_to_inbox
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    ExternalConnection,
    GroupMode,
    MediaAsset,
    MediaFolder,
    MessengerMode,
    utcnow,
)
from app.core.sync import InboxType, handle_chatwoot_message_webhook
from app.core.worker import AccountWorkerOrchestrator


def test_cloudflare_r2_sigv4_upload_and_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "r2_account_id", "cf_acct_123456")
    monkeypatch.setattr(settings, "r2_access_key_id", "R2_KEY_ID_TEST")
    monkeypatch.setattr(settings, "r2_secret_access_key", "R2_SECRET_TEST_VALUE")
    monkeypatch.setattr(settings, "r2_bucket_name", "citilap-media")
    monkeypatch.setattr(settings, "r2_public_base_url", "https://media.citilap.vn")

    captured: list[httpx.Request] = []

    def _mock_r2(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, text="")

    with httpx.Client(transport=httpx.MockTransport(_mock_r2)) as cli:
        res = upload_bytes_to_r2(
            object_key=build_r2_object_key("med_test123.png"),
            raw_bytes=b"\x89PNG\r\n\x1a\nfakepng",
            content_type="image/png",
            client=cli,
        )

    assert res["ok"] is True
    assert res["public_url"] == "https://media.citilap.vn/media/med_test123.png"
    assert build_r2_public_url("med_test123.png") == "https://media.citilap.vn/media/med_test123.png"
    assert len(captured) == 1
    assert captured[0].method == "PUT"
    assert "cf_acct_123456.r2.cloudflarestorage.com/citilap-media/media/med_test123.png" in str(captured[0].url)
    assert str(captured[0].headers.get("authorization", "")).startswith("AWS4-HMAC-SHA256 Credential=R2_KEY_ID_TEST/")


def test_meta_fanpage_standalone_inbound_sync_and_outbound_text_plus_r2_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_fixture: CatalogAdapter,
) -> None:
    monkeypatch.setattr(settings, "r2_account_id", "cf_acct_123456")
    monkeypatch.setattr(settings, "r2_access_key_id", "R2_KEY_ID_TEST")
    monkeypatch.setattr(settings, "r2_secret_access_key", "R2_SECRET_TEST_VALUE")
    monkeypatch.setattr(settings, "r2_bucket_name", "citilap-media")
    monkeypatch.setattr(settings, "r2_public_base_url", "https://media.citilap.vn")

    db_file = tmp_path / "standalone_meta.db"
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _mock_meta_pull(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "t_1001",
                        "senders": {
                            "data": [
                                {"id": "psid_998877", "name": "Anh Khoa ThinkPad"},
                                {"id": "page_777", "name": "CitiLap Official"},
                            ]
                        },
                        "messages": {
                            "data": [
                                {
                                    "id": "m_fb_1",
                                    "message": "Shop tư vấn ThinkPad giúp anh, số anh 0988.222.333",
                                    "from": {"id": "psid_998877", "name": "Anh Khoa ThinkPad"},
                                }
                            ]
                        },
                    }
                ]
            },
        )

    sent_texts: list[dict[str, Any]] = []
    sent_images: list[dict[str, Any]] = []

    import app.connectors.meta_graph as mg_mod

    monkeypatch.setattr(
        mg_mod,
        "fb_page_send_messenger_reply",
        lambda db, **kw: (sent_texts.append(kw) or {"ok": True, "message_id": "mid_txt_1"}),
    )
    monkeypatch.setattr(
        mg_mod,
        "fb_page_send_messenger_image",
        lambda db, **kw: (sent_images.append(kw) or {"ok": True, "message_id": "mid_img_1"}),
    )

    try:
        with SessionFactory() as db:
            set_stop_all(db, enabled=False, actor="test")
            acc = Account(
                id="acc_meta_page_777",
                name="Fanpage CitiLap",
                persona_id="sale_1",
                channel_type=ChannelType.FANPAGE.value,
                group_mode=GroupMode.OFF.value,
                messenger_mode=MessengerMode.AI_DRAFT.value,
                status=AccountStatus.ACTIVE.value,
                stop_flag=False,
                created_at=utcnow(),
            )
            db.add(acc)
            db.add(
                ExternalConnection(
                    id="conn_meta_777",
                    connector_type="meta_page",
                    label="CitiLap Official",
                    external_id="page_777",
                    account_id="acc_meta_page_777",
                    perm_level="full",
                    comment_mode="inbox_only",
                    enabled=True,
                    status="CONNECTED",
                    credentials_encrypted=encrypt_credentials_dict(
                        {"page_id": "page_777", "page_token": "EAA_TEST_TOK"}
                    ),
                    meta_json="{}",
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
            db.add(MediaFolder(id="fld_t", name="ThinkPad", slug="tp", color="#f59e0b", sort_order=1, created_at=utcnow()))
            db.add(
                MediaAsset(
                    id="med_tp01",
                    folder_id="fld_t",
                    sku="CL-TP-T14G2-01",
                    title="Ảnh T14 thật",
                    file_name="med_tp01.png",
                    mime_type="image/png",
                    width=800,
                    height=600,
                    size_bytes=1024,
                    sha256_hex="a" * 64,
                    created_at=utcnow(),
                )
            )
            db.commit()

            # 1. Inbound direct Meta Graph API pull (without Pancake!)
            with httpx.Client(transport=httpx.MockTransport(_mock_meta_pull)) as cli:
                sync_res = sync_meta_page_conversations_to_inbox(db, connection_id="conn_meta_777", client=cli)
            assert sync_res["ok"] is True
            assert sync_res["imported_messages"] == 1

            conv = db.query(Conversation).filter(Conversation.external_thread_id == "meta_msg:page_777:psid_998877").one()
            assert conv.customer_name == "Anh Khoa ThinkPad"

            # 2. Outbound reply from /inbox or Chatwoot with attached photo -> queues P0 META_API_CHANNEL task
            wh_out = handle_chatwoot_message_webhook(
                db,
                inbox_type=InboxType.META_API_CHANNEL.value,
                account_id="acc_meta_page_777",
                external_thread_id=conv.external_thread_id,
                external_msg_id="m_sale_reply_1",
                message_type="outgoing",
                private=False,
                source_id=None,
                content_text="Dạ em gửi ảnh thật máy T14 cho anh Khoa ạ!\n[Ảnh đính kèm: Ảnh T14 thật](/api/media/files/med_tp01)",
            )
            assert wh_out.action == "HUMAN_DISPATCH_QUEUED"
            assert wh_out.created_task_id is not None

            # 3. Worker dispatches text + Cloudflare R2 public image URL directly to Meta Send API!
            orch = AccountWorkerOrchestrator(catalog_adapter=catalog_fixture)
            tick_res = orch.run_account_tick(db, account_id="acc_meta_page_777")
            assert tick_res["ok"] is True
            assert tick_res["action"] == "EXECUTED_CONNECTOR_REPLY"
            assert len(sent_texts) == 1
            assert sent_texts[0]["recipient_psid"] == "psid_998877"
            assert "Dạ em gửi ảnh thật máy T14" in sent_texts[0]["message"]
            assert len(sent_images) == 1
            assert sent_images[0]["image_url"] == "https://media.citilap.vn/media/med_tp01.png"
    finally:
        engine.dispose()
