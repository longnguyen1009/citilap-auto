"""Application Settings and Configuration (Pydantic v2)."""
from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


COMMENT_HOURLY_CAP = 150
COMMENT_DAILY_CAP = 500


def normalize_safe_admin_base_url(raw: str | None) -> str:
    """Validate optional CITILAP_ADMIN_BASE_URL: HTTPS only, no credentials/query/fragment/unsafe chars.

    Returns normalized base URL without trailing slash, or empty string (disabled) when unset/invalid.
    """
    if not isinstance(raw, str):
        return ""
    candidate = raw.strip()
    if not candidate or len(candidate) > 512:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in ' \t\r\n<>"\'`\\' for ch in candidate):
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https":
        return ""
    if not parsed.hostname or parsed.username or parsed.password:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    path = parsed.path or ""
    if any(seg in (".", "..") for seg in path.split("/")):
        return ""
    clean_path = path.rstrip("/")
    return f"https://{parsed.netloc}{clean_path}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "sqlite:///./citilap_bridge.db"

    # AI / 9Router / Cloud AI Multi-Provider / Dify
    ai_provider_mode: str = "direct_9router"  # direct_9router | cloud_ai | dify_workflow | heuristic_fallback
    ninerouter_base_url: str = "http://127.0.0.1:20128/v1"
    ninerouter_api_key: str = "internal_9router_key"
    ninerouter_classify_model: str = "gemini-2.5-flash"
    ninerouter_select_model: str = "gpt-4o-mini"
    ninerouter_fallback_model: str = "deepseek-chat"
    ninerouter_model_pool: str = ""
    ninerouter_senior_model: str = ""
    ai_sticky_conversation_routing: bool = True
    ai_approved_inbound_images: dict[str, str] = {}
    ai_verified_product_images: dict[str, str] = {}
    ai_recent_messages_limit: int = Field(default=8, ge=2, le=50)
    ai_max_tool_rounds: int = Field(default=4, ge=1, le=8)
    ai_parallel_conversations_max: int = Field(default=16, ge=1, le=128)
    ai_timeout_seconds: float = 25.0
    ai_chat_timeout_seconds: float = Field(default=90.0, gt=0, le=180)

    # Cloud AI Multi-Provider Gateway (adapted from Javis OS provider_presets & model_routing)
    gemini_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    deepseek_api_key: str = ""
    xai_api_key: str = ""
    ai_provider_order: str = "gemini,openai,claude,9router,openrouter,deepseek,grok"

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
    # Optional CitiLap Admin dashboard HTTPS base URL (disabled when unset/invalid)
    citilap_admin_base_url: str = ""

    # Meta Pages API
    meta_graph_api_version: str = "v19.0"
    meta_app_id: str = ""
    meta_page_id: str = ""
    meta_page_access_token: str = ""
    meta_app_secret: str = ""

    # Zalo OA & TikTok Business Messaging OAuth (Option C 1-click Connectors)
    server_port: int = Field(default=8080, ge=1, le=65535)
    zalo_oa_app_id: str = ""
    zalo_oa_app_secret: str = ""
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""

    # Telegram Notify
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_alert_min_lead_score: int = 75

    # Playwright Supervisor
    profiles_base_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "profiles")
    media_cache_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "media_cache")
    media_library_dir: str = ""
    media_min_free_bytes: int = Field(default=512 * 1024 * 1024, ge=0)
    media_thumb_budget_bytes: int = Field(default=256 * 1024 * 1024, ge=0)
    desk_sync_event_retention: int = Field(default=5000, ge=10, le=100000)
    # Advisory only: an observed catch-up window target never overrides the row cap.
    desk_sync_retention_target_hours: int = Field(default=0, ge=0, le=168)
    playwright_headless: bool = False
    playwright_channel: str = "chrome"
    slice_max_seconds: int = 15
    enable_human_browser_pacing: bool = True
    group_scan_min_interval_seconds: int = Field(default=180, ge=0, le=3600)
    messenger_poll_min_interval_seconds: int = Field(default=25, ge=0, le=3600)
    messenger_ai_window_hours: int = Field(default=24, ge=1, le=168)

    # Safety & Rate Limits (F1, F2)
    default_shadow_mode: bool = True
    default_max_comments_per_hour: int = Field(default=3, ge=1, le=COMMENT_HOURLY_CAP)
    default_max_comments_per_day: int = Field(default=8, ge=1, le=COMMENT_DAILY_CAP)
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
    # ChatbotX-inspired enhancements (3s default burst coalescing; conftest sets 0 for instant unit tests)
    smart_delay_seconds: int = Field(default=3, ge=0, le=60)
    response_sla_target_seconds: int = Field(default=900, ge=60, le=86400)

    # Javis OS-inspired Second Brain (Obsidian-compatible Markdown Vault)
    brains_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "brains")
    default_brain_name: str = "CitiLap Default"
    brain_memory_index_max_chars: int = Field(default=20000, ge=2000, le=100000)

    # Javis OS-inspired Connectors Hub (Meta Pages/Messenger/Ads, Zalo Agent MCP, Pancake Chat)
    connectors_state_dir: str = str(Path(__file__).resolve().parents[2] / "data" / "connectors")
    meta_webhook_verify_token: str = "citilap_meta_verify_token"
    meta_oauth_public_base_url: str = ""
    # Javis OS 0.708.1 pins javis-zalo v1.16.0 (group photos readable again, safe name-only matching from 1.15.0).
    zalo_cli_package: str = "https://codeload.github.com/blogminhquy/javis-zalo/tar.gz/refs/tags/v1.16.0"
    pancake_api_base_url: str = "https://pages.fm/api"
    pancake_webhook_secret: str = ""
    # VietQR / bank deposit webhook HMAC-SHA256 secret (fail-closed when empty)
    vietqr_bank_webhook_secret: str = ""
    # Carrier shipment webhook HMAC-SHA256 secret (fail-closed when empty)
    carrier_webhook_secret: str = ""
    connector_sync_interval_seconds: int = Field(default=2, ge=1, le=300)
    auto_omnichannel_sync_enabled: bool = True

    # Unified Startup Sync & Distributed Realtime (Docker Postgres + Redis 7)
    redis_url: str = ""
    sync_history_lookback_days: int = Field(default=7, ge=1, le=90)
    auto_sync_on_startup: bool = True
    offline_test_mode: bool = False

    # Multi-Sale Desk Collaboration, SLA Rotation, Night-Shift & Split Process Role
    sale_handoff_sla_seconds: int = Field(default=180, ge=30, le=3600)
    sale_max_waiting_conversations: int = Field(default=20, ge=1, le=1000)
    shop_work_start_hour_vn: int = Field(default=8, ge=0, le=23)
    shop_work_end_hour_vn: int = Field(default=22, ge=1, le=24)
    night_shift_autopilot_enabled: bool = False
    bridge_process_role: Literal["all", "api_only", "worker_only"] = "all"

    # Cloudflare R2 Object Storage (Optional S3-compatible CDN for Media Library & VietQR images)
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""
    r2_public_base_url: str = ""

    @model_validator(mode="after")
    def _resolve_repo_relative_paths(self) -> "Settings":
        for attr in (
            "catalog_local_csv_path",
            "google_service_account_json_path",
            "profiles_base_dir",
            "media_cache_dir",
            "media_library_dir",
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
        self.citilap_admin_base_url = normalize_safe_admin_base_url(self.citilap_admin_base_url)
        return self


settings = Settings()
