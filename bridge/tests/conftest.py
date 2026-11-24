"""Pytest fixtures for CitiLap Auto Bridge verification suites (T-01..T-05 & PoC-5..8)."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import seed_default_templates
from app.core.models import (
    Account,
    AccountStatus,
    Base,
    ChannelType,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    SystemFlag,
)
from app.db import make_engine
from app.notify import notifier

SAMPLE_CATALOG_FIXTURE_ROWS = [
    {
        "sku": "CL-DL-5420-01",
        "model_name": "Dell Latitude 5420",
        "specs_summary": "i5-1135G7 / RAM 16GB / SSD 256GB",
        "price_vnd": "10500000",
        "status": "CON_HANG",
        "image_urls": "https://images.citilap.vn/dl-5420-1.jpg",
        "warranty_note": "BH 6 tháng",
        "battery_test": None,
        "source_updated_at": "2026-11-21T08:00:00+07:00",
    },
    {
        "sku": "CL-DL-7420-02",
        "model_name": "Dell Latitude 7420 Carbon",
        "specs_summary": "i7-1185G7 / RAM 16GB / SSD 512GB",
        "price_vnd": "12000000",
        "status": "CON_HANG",
        "image_urls": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view?usp=sharing",
        "warranty_note": "BH 6 tháng",
        "battery_test": "Pin thực tế ~5h văn phòng",
        "source_updated_at": "2026-11-21T08:00:00+07:00",
    },
    {
        "sku": "CL-HP-ZBOOK-01",
        "model_name": "HP ZBook Firefly 14 G8",
        "specs_summary": "i7-1165G7 / RAM 16GB / SSD 512GB / T500 4GB",
        "price_vnd": "13900000",
        "status": "DAT_COC",
        "image_urls": "https://images.citilap.vn/hp-zbook-1.jpg",
        "warranty_note": "BH 6 tháng",
        "battery_test": None,
        "source_updated_at": "2026-11-21T08:00:00+07:00",
    },
]


@pytest.fixture(autouse=True)
def _isolate_offline_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """
    Guarantee all pytest runs remain strictly offline:
    - Force test-only AI heuristic mode.
    - Neutralize Telegram and other upstream tokens on settings and global notifier
      even if the host environment has tokens configured (without reading credentials).
    - Block outbound HTTP sockets via httpx.HTTPTransport / AsyncHTTPTransport while
      keeping FastAPI TestClient in-process ASGI transport working.
    """
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")
    monkeypatch.setattr(settings, "brains_dir", str(tmp_path / "brains"))
    monkeypatch.setattr(settings, "connectors_state_dir", str(tmp_path / "connectors"))
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "")
    monkeypatch.setattr(settings, "meta_page_access_token", "")
    monkeypatch.setattr(settings, "catalog_source_mode", "csv")
    monkeypatch.setattr(settings, "catalog_import_price_markup_vnd", 0)
    monkeypatch.setattr(settings, "google_sheets_spreadsheet_id", "")
    monkeypatch.setattr(settings, "dify_workflow_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")

    import app.api.state as api_state

    monkeypatch.setattr(api_state.catalog_adapter, "source_mode", "csv")
    monkeypatch.setattr(api_state.catalog_adapter, "spreadsheet_id", "")
    monkeypatch.setattr(api_state.catalog_adapter, "import_price_markup_vnd", 0)
    monkeypatch.setattr(api_state.catalog_adapter, "_snapshot", None)
    monkeypatch.setattr(api_state.catalog_adapter, "_last_refresh_error", None)
    monkeypatch.setattr(api_state.catalog_adapter, "_last_refresh_error_at", None)
    monkeypatch.setattr(notifier, "bot_token", "")
    monkeypatch.setattr(notifier, "chat_id", "")
    monkeypatch.setattr(notifier, "sent_messages", [])

    def _block_real_http(self, request):
        raise RuntimeError(f"REAL_NETWORK_BLOCKED_IN_TESTS:{request.method}:{request.url}")

    async def _block_real_async_http(self, request):
        raise RuntimeError(f"REAL_NETWORK_BLOCKED_IN_TESTS:{request.method}:{request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _block_real_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _block_real_async_http)


@pytest.fixture()
def db_session(tmp_path) -> Session:
    db_file = tmp_path / "test_bridge.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    TestingSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    session = TestingSession()
    seed_default_templates(session)

    # Seed default personal account + fanpage account + group
    session.add(
        Account(
            id="acc_sale_1",
            name="Sale 1",
            persona_id="sale_1",
            channel_type=ChannelType.PERSONAL.value,
            chatwoot_inbox_id=101,
            group_mode=GroupMode.AI_AUTO.value,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
        )
    )
    session.add(
        Account(
            id="acc_sale_2",
            name="Sale 2",
            persona_id="sale_2",
            channel_type=ChannelType.PERSONAL.value,
            chatwoot_inbox_id=102,
            group_mode=GroupMode.AI_AUTO.value,
            messenger_mode=MessengerMode.AI_AUTO.value,  # Phase 2 enabled for race tests
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
        )
    )
    session.add(
        Account(
            id="acc_fanpage",
            name="Fanpage",
            persona_id="sale_3",
            channel_type=ChannelType.FANPAGE.value,
            chatwoot_inbox_id=100,
            group_mode=GroupMode.OFF.value,
            messenger_mode=MessengerMode.AI_AUTO.value,
            stop_flag=False,
            status=AccountStatus.ACTIVE.value,
        )
    )
    session.add(
        FacebookGroup(
            id="grp_sv",
            fb_group_id="fb_grp_1001",
            name="Chợ Laptop Sinh Viên",
            allow_comment=True,
            allow_post=True,
            assigned_account_id="acc_sale_1",
        )
    )
    # Explicit non-autouse fixture seed for runnable unit/integration scenarios;
    # production init_db/seed_initial_demo_data still bootstrap STOP_ALL=TRUE (fail-closed).
    session.add(SystemFlag(key="STOP_ALL", value="FALSE"))
    session.commit()
    try:
        yield session
    finally:
        session.close()
        eng.dispose()


@pytest.fixture()
def catalog_fixture() -> CatalogAdapter:
    adapter = CatalogAdapter(policy_version="policy_v1.0")
    adapter.set_snapshot_from_rows(SAMPLE_CATALOG_FIXTURE_ROWS, policy_version="policy_v1.0")
    return adapter
