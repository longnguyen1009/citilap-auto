"""Automated offline verification for CitiLap Auto v2.2 Closing & Protection Suite (A1..A5, B1, B2, B4)."""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.api as api_mod
import app.api.routes_ops as ops_mod
import app.api.routes_ui as ui_mod
import app.api.state as state_mod
import app.autosale.inbox_pro as inbox_pro_mod
import app.db as db_mod
from app.autosale.closing_suite import build_emvco_vietqr_payload, crc16_ccitt_false, extract_vietnam_phones
from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.connectors.meta_graph import ingest_meta_webhook_payload
from app.connectors.secrets_store import encrypt_credentials_dict
from app.core.engine import ensure_stop_all_flag_bootstrapped, set_stop_all
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    Conversation,
    DealPipelineItem,
    DiscoveredPost,
    DiscoveredPostStatus,
    ExternalConnection,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    PublishPlan,
    PublishPlanStatus,
    utcnow,
)


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m is not None, "Missing csrf_token in rendered HTML"
    return m.group(1)


@pytest.fixture()
def v22_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_fixture: CatalogAdapter):
    db_file = tmp_path / "v22_closing_suite.db"
    media_dir = tmp_path / "media_library"
    media_dir.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _init_test_db(target_engine=None) -> None:
        eng = target_engine or engine
        Base.metadata.create_all(bind=eng)
        with eng.begin() as conn:
            ensure_stop_all_flag_bootstrapped(conn, default_value="FALSE")

    def _override_get_db():
        with TestingSession() as s:
            yield s

    monkeypatch.setattr(inbox_pro_mod, "MEDIA_LIBRARY_DIR", media_dir.resolve())
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(api_mod, "init_db", _init_test_db)
    monkeypatch.setattr(api_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(settings, "admin_api_token", "test_v22_secret_token")
    monkeypatch.setattr(state_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ops_mod, "catalog_adapter", catalog_fixture)
    monkeypatch.setattr(ui_mod, "catalog_adapter", catalog_fixture)
    api_mod.app.dependency_overrides[api_mod.get_db] = _override_get_db

    try:
        with TestClient(api_mod.app) as client:
            r_login = client.post(
                "/login",
                data={"username": settings.admin_username, "password": "test_v22_secret_token", "next": "/"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            yield client, TestingSession, catalog_fixture
    finally:
        api_mod.app.dependency_overrides.pop(api_mod.get_db, None)
        engine.dispose()


def test_phone_extraction_and_emvco_vietqr_crc() -> None:
    # Excludes CitiLap own hotlines (0899.188.186, 0842.044.999) while capturing spaced/dotted VN phones
    txt = "Shop 0899.188.186 ơi gọi giúp mình số 0987.654.321 hoặc +84 912 345 678 nhé!"
    phones = extract_vietnam_phones(txt)
    assert phones == ["0987654321", "0912345678"]

    emv = build_emvco_vietqr_payload(
        bank_bin="970422",
        account_no="0123456789",
        amount_vnd=500000,
        memo="COC CL-TP-T14 654321",
    )
    assert emv.startswith("00020101021238")
    assert "A000000727" in emv
    assert "530370454065000005802VN" in emv
    assert emv[-4:] == crc16_ccitt_false(emv[:-4])


def test_fanpage_comment_phone_shield_and_customer_360_zalo_vietqr_soldout(v22_env) -> None:
    client, SessionFactory, cat = v22_env
    sellable = cat.get_sellable_items(limit=5)
    assert len(sellable) >= 1
    sku = sellable[0].sku
    price_vnd = int(sellable[0].price_vnd)

    hidden_calls: list[str] = []

    def _mock_graph_handler(req: httpx.Request) -> httpx.Response:
        hidden_calls.append(str(req.url))
        return httpx.Response(200, json={"success": True})

    mock_client = httpx.Client(transport=httpx.MockTransport(_mock_graph_handler))

    with SessionFactory() as db:
        set_stop_all(db, enabled=False, actor="test")
        if db.get(Account, "acc_sale_1") is None:
            db.add(
                Account(
                    id="acc_sale_1",
                    name="Sale 1",
                    persona_id="sale_1",
                    channel_type=ChannelType.PERSONAL.value,
                    group_mode=GroupMode.AI_AUTO.value,
                    messenger_mode=MessengerMode.AI_DRAFT.value,
                    status=AccountStatus.ACTIVE.value,
                    stop_flag=False,
                    created_at=utcnow(),
                )
            )
        db.add(
            FacebookGroup(
                id="grp_test_v22",
                fb_group_id="999888777",
                name="Chợ Laptop Test v2.2",
                assigned_account_id="acc_sale_1",
                allow_comment=True,
                allow_post=True,
            )
        )
        db.add(
            ExternalConnection(
                id="conn_meta_v22",
                connector_type="meta_page",
                label="Fanpage CitiLap Test",
                external_id="1122334455",
                perm_level="safe",
                comment_mode="inbox_only",
                enabled=True,
                status="CONNECTED",
                credentials_encrypted=encrypt_credentials_dict(
                    {"page_id": "1122334455", "page_token": "EAA_FAKE_PAGE_TOKEN_V22"}
                ),
                meta_json="{}",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.add(
            DiscoveredPost(
                id="post_v22_phone",
                fb_post_id="fbp_v22_1",
                group_id="grp_test_v22",
                author_name="Anh Tuấn",
                content_text="Cần mua ThinkPad làm văn phòng tầm 12tr, alo mình 0977.111.222",
                intent="BUY_LAPTOP",
                lead_score=90,
                recommended_skus_json=json.dumps([sku]),
                status=DiscoveredPostStatus.SHADOW_LOGGED.value,
                assigned_account_id="acc_sale_1",
                created_at=utcnow(),
            )
        )
        db.add(
            PublishPlan(
                id="pub_v22_soldout",
                account_id="acc_sale_1",
                target_type="GROUP",
                target_id="grp_test_v22",
                rendered_text="Bài cũ bán máy đã hết",
                referenced_skus_json=json.dumps(["CL-SOLDOUT-999"]),
                image_paths_json="[]",
                status=PublishPlanStatus.APPROVED.value,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.commit()

        # 1. A1: Ingest Fanpage public comment containing customer phone 0977111222 -> auto-hides comment!
        webhook_res = ingest_meta_webhook_payload(
            db,
            {
                "object": "page",
                "entry": [
                    {
                        "id": "1122334455",
                        "changes": [
                            {
                                "field": "feed",
                                "value": {
                                    "item": "comment",
                                    "verb": "add",
                                    "post_id": "1122334455_999",
                                    "comment_id": "1122334455_cmt_phone1",
                                    "message": "Shop tư vấn giúp anh mẫu này qua số 0977 111 222 nhé",
                                    "from": {"id": "user_tuan_1", "name": "Tuấn Nguyễn"},
                                },
                            }
                        ],
                    }
                ],
            },
            client=mock_client,
        )
        assert webhook_res["ok"] is True
        assert webhook_res["ingested_comments"] == 1
        assert webhook_res["hidden_phone_comments"] == 1
        assert any("1122334455_cmt_phone1" in u for u in hidden_calls)

        cmt_conv = (
            db.query(Conversation)
            .filter(Conversation.external_thread_id == "meta_cmt:1122334455:1122334455_999")
            .one()
        )
        cmt_conv_id = cmt_conv.id
    mock_client.close()

    r_inbox_html = client.get("/inbox")
    assert r_inbox_html.status_code == 200
    assert 'id="vietqr-deposit-dialog"' in r_inbox_html.text
    assert 'id="pk-customer-360-box"' in r_inbox_html.text
    csrf = _extract_csrf(r_inbox_html.text)
    json_hdrs = {"Accept": "application/json"}

    # 2. A4: Bridge the Group post phone 0977111222 into Zalo draft thread
    r_zl = client.post(
        "/api/discovered-posts/post_v22_phone/zalo-reachout",
        data={"csrf_token": csrf, "send_now": "false"},
        headers=json_hdrs,
    )
    assert r_zl.status_code == 200
    zl_data = r_zl.json()
    assert zl_data["ok"] is True
    assert zl_data["phone"] == "0977111222"
    zl_conv_id = zl_data["conversation_id"]

    # 3. A2: Customer 360 does NOT auto-merge unverified same-phone candidate (neither threads nor group posts)
    r_360_before = client.get(f"/api/chat/{cmt_conv_id}/crm-extras?tab_id=tab_alpha", headers=json_hdrs)
    assert r_360_before.status_code == 200
    c360_before = r_360_before.json()["customer_360"]
    assert "0977111222" in c360_before["phones"]
    assert not any(lc["conversation_id"] == zl_conv_id for lc in c360_before["linked_conversations"])
    assert not any(lp["post_id"] == "post_v22_phone" for lp in c360_before["linked_group_posts"])

    # Explicitly propose & verify the identity link (with CSRF) -> now combined Customer 360 includes Zalo thread
    r_prop = client.post(
        f"/api/chat/{cmt_conv_id}/identity-links/propose",
        data={"csrf_token": csrf},
        headers=json_hdrs,
    )
    assert r_prop.status_code == 200
    prop_links = r_prop.json()["links"]
    zl_link = next(lnk for lnk in prop_links if lnk["peer_conversation_id"] == zl_conv_id)
    assert zl_link["status"] == "PROPOSED"

    r_ver = client.post(
        f"/api/chat/identity-links/{zl_link['id']}/status",
        data={
            "csrf_token": csrf,
            "status": "VERIFIED",
            "expected_status": "PROPOSED",
            "conversation_id": cmt_conv_id,
        },
        headers=json_hdrs,
    )
    assert r_ver.status_code == 200
    c360 = r_ver.json()["customer_360"]
    assert "0977111222" in c360["phones"]
    assert any(lc["conversation_id"] == zl_conv_id for lc in c360["linked_conversations"])
    assert any(lp["post_id"] == "post_v22_phone" for lp in c360["linked_group_posts"])

    # 4. A5: Multi-Sale Collision Heartbeat (Tab Alpha typing -> Tab Beta sees collision warning)
    r_hb_a = client.post(
        f"/api/chat/{zl_conv_id}/heartbeat",
        data={"csrf_token": csrf, "tab_id": "tab_alpha", "viewer_label": "Sale Minh", "is_typing": "true"},
        headers=json_hdrs,
    )
    assert r_hb_a.json()["other_viewers"] == []

    r_hb_b = client.post(
        f"/api/chat/{zl_conv_id}/heartbeat",
        data={"csrf_token": csrf, "tab_id": "tab_beta", "viewer_label": "Sale Lan", "is_typing": "false"},
        headers=json_hdrs,
    )
    others_for_b = r_hb_b.json()["other_viewers"]
    assert len(others_for_b) == 1
    assert others_for_b[0]["viewer"] == "Sale Minh"
    assert others_for_b[0]["is_typing"] is True

    # 5. A3: Upload real photo tagged with `sku` -> `/api/inbox/quick-replies?q=anh` returns `photo_packs`
    img_buf = io.BytesIO()
    Image.new("RGB", (120, 90), (40, 120, 200)).save(img_buf, format="PNG")
    r_up = client.post(
        "/api/media/upload",
        data={"csrf_token": csrf, "folder_id": "fld_thinkpad", "sku": sku, "title": "Ảnh góc máy thật"},
        files=[("files", ("real_laptop.png", img_buf.getvalue(), "image/png"))],
        headers=json_hdrs,
    )
    assert r_up.status_code == 200 and r_up.json()["ok"] is True

    r_slash_anh = client.get(f"/api/inbox/quick-replies?q=anh%20{sku.lower()}", headers=json_hdrs)
    assert r_slash_anh.status_code == 200
    packs = r_slash_anh.json()["photo_packs"]
    assert len(packs) >= 1
    assert packs[0]["sku"] == sku
    assert len(packs[0]["media_assets"]) >= 1

    # 6. B1: Generate VietQR Deposit Card -> blocks > catalog price, succeeds for 500.000đ & moves Deal to DEPOSIT_BOOKED
    r_qr_bad = client.post(
        f"/api/chat/{zl_conv_id}/vietqr-deposit",
        data={
            "csrf_token": csrf,
            "sku": sku,
            "deposit_amount_vnd": str(price_vnd + 1_000_000),
            "bank_bin": "970422",
            "account_no": "0899188186",
            "account_name": "HO KINH DOANH CITI LAP",
        },
        headers=json_hdrs,
    )
    assert r_qr_bad.json()["ok"] is False

    r_qr_ok = client.post(
        f"/api/chat/{zl_conv_id}/vietqr-deposit",
        data={
            "csrf_token": csrf,
            "sku": sku,
            "deposit_amount_vnd": "500000",
            "bank_bin": "970422",
            "account_no": "0899188186",
            "account_name": "HO KINH DOANH CITI LAP",
        },
        headers=json_hdrs,
    )
    qr_res = r_qr_ok.json()
    assert qr_res["ok"] is True
    assert qr_res["deposit_amount_vnd"] == 500000
    assert sku in qr_res["memo"]
    assert qr_res["media_asset"]["url"].startswith("/api/media/files/")

    with SessionFactory() as db_chk:
        deal = db_chk.query(DealPipelineItem).filter(DealPipelineItem.conversation_id == zl_conv_id).one()
        assert deal.stage_key == "DEPOSIT_BOOKED"

    # 7. B4 & B2: Golden-Hour SKU recommender, Publish UI badges & Sold-Out Post update drafter
    r_pub_html = client.get("/publish")
    assert r_pub_html.status_code == 200
    assert "CL-SOLDOUT-999" in r_pub_html.text

    r_rec = client.get("/api/publish-plans/recommend-skus?limit=3", headers=json_hdrs)
    assert r_rec.status_code == 200 and r_rec.json()["ok"] is True
    assert len(r_rec.json()["recommended_skus"]) >= 1

    r_so = client.post(
        "/api/publish-plans/pub_v22_soldout/sold-out-sync",
        data={"csrf_token": csrf},
        headers=json_hdrs,
    )
    assert r_so.status_code == 200 and r_so.json()["ok"] is True
    assert "CL-SOLDOUT-999" in r_so.json()["draft_comment"]
    assert "ĐÃ BÁN" in r_so.json()["draft_comment"]
