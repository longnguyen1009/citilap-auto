"""Application Settings and Configuration (Pydantic v2)."""
from __future__ import annotations

from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "sqlite:///./citilap_bridge.db"

    # AI / 9Router / Dify
    ai_provider_mode: str = "direct_9router"  # direct_9router | dify_workflow | heuristic_fallback
    ninerouter_base_url: str = "http://127.0.0.1:20128/v1"
    ninerouter_api_key: str = "internal_9router_key"
    ninerouter_classify_model: str = "gemini-2.5-flash"
    ninerouter_select_model: str = "gpt-4o-mini"
    ninerouter_fallback_model: str = "deepseek-chat"
    ai_timeout_seconds: float = 25.0

    dify_base_url: str = "http://127.0.0.1:5001/v1"
    dify_workflow_api_key: str = "app-dify-workflow-secret"

    # Catalog (IMP-06: explicit "csv" | "google_sheets", fail-closed when google_sheets is selected)
    catalog_source_mode: str = "csv"
    google_sheets_spreadsheet_id: str = ""
    google_sheets_range: str = "Catalog!A1:I500"
    google_service_account_json_path: str = "./data/service_account.json"
    catalog_local_csv_path: str = str(
        Path(__file__).resolve().parents[2] / "data" / "sample_catalog.csv"
    )
    catalog_import_price_markup_vnd: int = 0
    catalog_cache_ttl_seconds: int = 300
    catalog_stale_seconds: int = 1800
    current_policy_version: str = "policy_v1.0"

    # Chatwoot
    chatwoot_base_url: str = "http://127.0.0.1:3000"
    chatwoot_api_access_token: str = ""
    chatwoot_account_id: int = 1
    # Fail closed when empty; never ship a hardcoded production webhook secret.
    chatwoot_webhook_secret: str = ""
    # "hmac" (Chatwoot >= v4.11.2 X-Chatwoot-Signature/Timestamp or local signing proxy)
    # or "v3_14_shared_token" (opt-in ?webhook_token=... compatibility for Chatwoot v3.14.0).
    chatwoot_webhook_auth_mode: str = "hmac"

    # Admin UI / API Authentication (fail closed when admin_api_token is empty)
    admin_username: str = "admin"
    admin_api_token: str = ""

    # Meta Pages API
    meta_graph_api_version: str = "v19.0"
    meta_page_id: str = ""
    meta_page_access_token: str = ""
    meta_app_secret: str = ""

    # Telegram Notify
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_alert_min_lead_score: int = 75

    # Playwright Supervisor
    profiles_base_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "profiles")
    media_cache_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "media_cache")
    playwright_headless: bool = False
    playwright_channel: str = "chrome"
    slice_max_seconds: int = 15
    enable_human_browser_pacing: bool = True
    group_scan_min_interval_seconds: int = Field(default=180, ge=0, le=3600)
    messenger_poll_min_interval_seconds: int = Field(default=25, ge=0, le=3600)
    messenger_ai_window_hours: int = Field(default=24, ge=1, le=168)

    # Safety & Rate Limits (F1, F2)
    default_shadow_mode: bool = True
    default_max_comments_per_hour: int = 3
    default_max_comments_per_day: int = 8
    default_max_posts_per_day: int = 2
    default_min_action_gap_seconds: int = 180
    author_cooldown_days: int = 3

    # AI Autonomous Sales Director & AUTO Sale Modules (v2.0)
    ai_autonomy_level: str = "SEMI_AUTO"  # ADVISORY | SEMI_AUTO | FULL_AUTO
    spec_cards_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "spec_cards")
    installment_monthly_fee_rate: float = 0.0  # 0% default (credit card 0% installment)

    # Multi-Sale Concurrent Post Commenting (Swarm Coverage)
    multi_sale_comment_mode: bool = False
    multi_sale_max_sales_per_post: int = 3
    multi_sale_stagger_seconds: int = 90

    # Opt-in Background Automation Schedulers (R3C3 — default OFF, bounded intervals)
    auto_followup_scheduler_enabled: bool = False
    auto_followup_interval_seconds: int = Field(default=300, ge=60, le=86400)
    auto_director_scheduler_enabled: bool = False
    auto_director_interval_seconds: int = Field(default=1800, ge=300, le=86400)
    # ChatbotX-inspired enhancements
    smart_delay_seconds: int = Field(default=0, ge=0, le=60)
    response_sla_target_seconds: int = Field(default=900, ge=60, le=86400)

    # Javis OS-inspired Second Brain (Obsidian-compatible Markdown Vault)
    brains_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "brains")
    default_brain_name: str = "CitiLap Default"
    brain_memory_index_max_chars: int = Field(default=20000, ge=2000, le=100000)

    # Javis OS-inspired Connectors Hub (Meta Pages/Messenger/Ads, Zalo Agent MCP, Pancake Chat)
    connectors_state_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "connectors")
    meta_webhook_verify_token: str = "citilap_meta_verify_token"
    meta_oauth_public_base_url: str = ""
    zalo_cli_package: str = "https://codeload.github.com/blogminhquy/javis-zalo/tar.gz/refs/tags/v1.14.0"
    pancake_api_base_url: str = "https://pages.fm/api"
    pancake_webhook_secret: str = ""

    @model_validator(mode="after")
    def _resolve_repo_relative_paths(self) -> "Settings":
        for attr in (
            "catalog_local_csv_path",
            "google_service_account_json_path",
            "profiles_base_dir",
            "media_cache_dir",
            "brains_dir",
            "connectors_state_dir",
        ):
            raw = str(getattr(self, attr) or "").strip()
            if not raw:
                continue
            p = Path(raw)
            if not p.is_absolute():
                repo_candidate = REPO_ROOT / p
                if repo_candidate.exists() or raw.replace("\\", "/").lstrip("./").startswith("data/"):
                    setattr(self, attr, str(repo_candidate.resolve()))
        return self


settings = Settings()
