"""Pytest fixtures for CitiLap Auto Bridge verification suites (T-01..T-05 & PoC-5..8)."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_CONFTEST_DEFAULT_RUNTIME_DIR = Path(tempfile.mkdtemp(prefix="citilap_pytest_default_runtime_"))
_CONFTEST_DEFAULT_DB_FILE = _CONFTEST_DEFAULT_RUNTIME_DIR / "default_test_runtime.sqlite"
_CONFTEST_DEFAULT_DB_URL = f"sqlite:///{_CONFTEST_DEFAULT_DB_FILE.as_posix()}"
_CONFTEST_DEFAULT_DIRS = {
    "PROFILES_BASE_DIR": _CONFTEST_DEFAULT_RUNTIME_DIR / "profiles",
    "MEDIA_CACHE_DIR": _CONFTEST_DEFAULT_RUNTIME_DIR / "media_cache",
    "SPEC_CARDS_DIR": _CONFTEST_DEFAULT_RUNTIME_DIR / "spec_cards",
    "BRAINS_DIR": _CONFTEST_DEFAULT_RUNTIME_DIR / "brains",
    "CONNECTORS_STATE_DIR": _CONFTEST_DEFAULT_RUNTIME_DIR / "connectors",
}
_CONFTEST_DEFAULT_MEDIA_LIBRARY_DIR = (_CONFTEST_DEFAULT_RUNTIME_DIR / "media_library").resolve()
_CONFTEST_DEFAULT_INBOUND_CACHE_DIR = (_CONFTEST_DEFAULT_MEDIA_LIBRARY_DIR / "inbound_cache").resolve()

os.environ["DATABASE_URL"] = _CONFTEST_DEFAULT_DB_URL
for _env_key, _dir_path in _CONFTEST_DEFAULT_DIRS.items():
    os.environ[_env_key] = str(_dir_path)

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.autosale.inbox_pro as _inbox_pro_mod  # noqa: E402
import app.db as _app_db_mod  # noqa: E402
from app.catalog.adapter import CatalogAdapter  # noqa: E402
from app.config import settings  # noqa: E402
from app.content.guardrail import seed_default_templates  # noqa: E402
from app.core.models import (  # noqa: E402
    Account,
    AccountStatus,
    Base,
    ChannelType,
    FacebookGroup,
    GroupMode,
    MessengerMode,
    SystemFlag,
)
from app.db import make_engine  # noqa: E402
from app.notify import notifier  # noqa: E402
from app.supervisor import supervisor as _supervisor  # noqa: E402

if (
    settings.database_url != _CONFTEST_DEFAULT_DB_URL
    or str(getattr(_app_db_mod.engine, "url", "")) != _CONFTEST_DEFAULT_DB_URL
):
    settings.database_url = _CONFTEST_DEFAULT_DB_URL
    _app_db_mod.engine = make_engine(_CONFTEST_DEFAULT_DB_URL)
    _app_db_mod.SessionLocal.configure(bind=_app_db_mod.engine)

_CONFTEST_DEFAULT_ENGINE = (
    _app_db_mod.engine
    if str(getattr(_app_db_mod.engine, "url", "")).endswith(_CONFTEST_DEFAULT_DB_FILE.name)
    else None
)

for _attr_name, _env_key in (
    ("profiles_base_dir", "PROFILES_BASE_DIR"),
    ("media_cache_dir", "MEDIA_CACHE_DIR"),
    ("spec_cards_dir", "SPEC_CARDS_DIR"),
    ("brains_dir", "BRAINS_DIR"),
    ("connectors_state_dir", "CONNECTORS_STATE_DIR"),
):
    setattr(settings, _attr_name, str(_CONFTEST_DEFAULT_DIRS[_env_key]))

_supervisor.profiles_base_dir = _CONFTEST_DEFAULT_DIRS["PROFILES_BASE_DIR"]
_inbox_pro_mod.MEDIA_LIBRARY_DIR = _CONFTEST_DEFAULT_MEDIA_LIBRARY_DIR
_inbox_pro_mod.INBOUND_MEDIA_CACHE_DIR = _CONFTEST_DEFAULT_INBOUND_CACHE_DIR


def _cleanup_conftest_default_runtime() -> None:
    try:
        if _CONFTEST_DEFAULT_ENGINE is not None and str(
            getattr(_CONFTEST_DEFAULT_ENGINE, "url", "")
        ).endswith(_CONFTEST_DEFAULT_DB_FILE.name):
            _CONFTEST_DEFAULT_ENGINE.dispose()
    except Exception:
        pass
    shutil.rmtree(_CONFTEST_DEFAULT_RUNTIME_DIR, ignore_errors=True)


atexit.register(_cleanup_conftest_default_runtime)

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
    monkeypatch.setattr(settings, "offline_test_mode", True)
    monkeypatch.setattr(settings, "smart_delay_seconds", 0)
    monkeypatch.setattr(settings, "ai_recent_messages_limit", 8)
    monkeypatch.setattr(settings, "ai_parallel_conversations_max", 16)
    monkeypatch.setattr(settings, "ai_sticky_conversation_routing", True)
    monkeypatch.setattr(settings, "ai_max_tool_rounds", 4)
    monkeypatch.setattr("app.ai.client._retry_after", {})
    monkeypatch.setattr(settings, "ai_approved_inbound_images", {})
    monkeypatch.setattr(settings, "ai_verified_product_images", {})
    monkeypatch.setattr(settings, "ninerouter_model_pool", "")
    monkeypatch.setattr(settings, "ninerouter_senior_model", "")
    monkeypatch.setattr(settings, "redis_url", "")
    monkeypatch.setattr(settings, "profiles_base_dir", str(tmp_path / "profiles"))
    monkeypatch.setattr(_supervisor, "profiles_base_dir", tmp_path / "profiles")
    monkeypatch.setattr(settings, "media_cache_dir", str(tmp_path / "media_cache"))
    monkeypatch.setattr(settings, "media_library_dir", "")
    monkeypatch.setattr(settings, "desk_sync_event_retention", 5000)
    monkeypatch.setattr(settings, "spec_cards_dir", str(tmp_path / "spec_cards"))
    monkeypatch.setattr(settings, "brains_dir", str(tmp_path / "brains"))
    monkeypatch.setattr(settings, "connectors_state_dir", str(tmp_path / "connectors"))
    test_media_lib = (tmp_path / "media_library").resolve()
    monkeypatch.setattr(_inbox_pro_mod, "MEDIA_LIBRARY_DIR", test_media_lib)
    monkeypatch.setattr(_inbox_pro_mod, "INBOUND_MEDIA_CACHE_DIR", (test_media_lib / "inbound_cache").resolve())
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    monkeypatch.setattr(settings, "chatwoot_api_access_token", "")
    monkeypatch.setattr(settings, "meta_page_access_token", "")
    monkeypatch.setattr(settings, "catalog_source_mode", "csv")
    monkeypatch.setattr(settings, "catalog_import_price_markup_vnd", 0)
    monkeypatch.setattr(settings, "google_sheets_spreadsheet_id", "")
    monkeypatch.setattr(settings, "dify_workflow_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(settings, "xai_api_key", "")
    monkeypatch.setattr(settings, "zalo_oa_app_id", "")
    monkeypatch.setattr(settings, "zalo_oa_app_secret", "")

    from app.ai.providers import reset_all_breakers
    from app.connectors.meta_graph import META_CLOCK

    reset_all_breakers()
    META_CLOCK.reset()

    import app.api.state as api_state

    sample = Path(__file__).resolve().parents[2] / "data" / "sample_catalog.csv"
    monkeypatch.setattr(settings, "catalog_local_csv_path", str(sample))
    monkeypatch.setattr(api_state.catalog_adapter, "csv_path", sample)
    monkeypatch.setattr(api_state.catalog_adapter, "source_mode", "csv")
    monkeypatch.setattr(api_state.catalog_adapter, "spreadsheet_id", "")
    monkeypatch.setattr(api_state.catalog_adapter, "import_price_markup_vnd", 0)
    monkeypatch.setattr(api_state.catalog_adapter, "_snapshot", None)
    monkeypatch.setattr(api_state.catalog_adapter, "_last_refresh_error", None)
    monkeypatch.setattr(api_state.catalog_adapter, "_last_refresh_error_at", None)
    monkeypatch.setattr(notifier, "bot_token", "")
    monkeypatch.setattr(notifier, "chat_id", "")
    monkeypatch.setattr(notifier, "sent_messages", [])
    monkeypatch.setattr(notifier, "sent_payloads", [])

    def _block_real_http(self, request):
        raise RuntimeError(f"REAL_NETWORK_BLOCKED_IN_TESTS:{request.method}:{request.url}")

    async def _block_real_async_http(self, request):
        raise RuntimeError(f"REAL_NETWORK_BLOCKED_IN_TESTS:{request.method}:{request.url}")

    for key in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _block_real_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _block_real_async_http)


@pytest.fixture()
def db_session(tmp_path) -> Session:
    db_file = tmp_path / "test_bridge.sqlite"
    eng = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    from app.core.desk_sync import DeskSyncBase

    DeskSyncBase.metadata.create_all(bind=eng)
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
def catalog_fixture(tmp_path: Path) -> CatalogAdapter:
    import csv

    # Pre-send refresh must read the same source as the initial catalog.
    source = tmp_path / "fixture.csv"
    with source.open("w", newline="", encoding="utf8") as f:
        writer = csv.DictWriter(f, fieldnames=SAMPLE_CATALOG_FIXTURE_ROWS[0].keys())
        writer.writeheader()
        writer.writerows(SAMPLE_CATALOG_FIXTURE_ROWS)
    adapter = CatalogAdapter(csv_path=source, policy_version="policy_v1.0")
    adapter.get_snapshot()
    return adapter
